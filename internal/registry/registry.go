package registry

import (
	"context"
	"crypto/sha256"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net/http"
	"os"
	"regexp"
	"strings"
	"time"

	"github.com/aws/aws-sdk-go-v2/aws"
	"github.com/aws/aws-sdk-go-v2/credentials"
	"github.com/aws/aws-sdk-go-v2/service/s3"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
	"ml-inference/internal/contract"
)

type Store struct {
	DB     *pgxpool.Pool
	cache  *redis.Client
	client *s3.Client
	sign   *s3.PresignClient
	bucket string
}

func Open(ctx context.Context, cache *redis.Client) (*Store, error) {
	db, err := pgxpool.New(ctx, os.Getenv("DATABASE_URL"))
	if err != nil {
		return nil, err
	}
	if err = db.Ping(ctx); err != nil {
		db.Close()
		return nil, err
	}
	if os.Getenv("R2_ENABLED") != "true" {
		return &Store{DB: db, cache: cache}, nil
	}
	for _, k := range []string{"R2_ENDPOINT", "R2_BUCKET", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY"} {
		if os.Getenv(k) == "" {
			db.Close()
			return nil, fmt.Errorf("missing %s", k)
		}
	}
	client := s3.New(s3.Options{BaseEndpoint: aws.String(os.Getenv("R2_ENDPOINT")), Region: "auto", UsePathStyle: true,
		Credentials:      credentials.NewStaticCredentialsProvider(os.Getenv("R2_ACCESS_KEY_ID"), os.Getenv("R2_SECRET_ACCESS_KEY"), ""),
		RetryMaxAttempts: 1, RequestChecksumCalculation: aws.RequestChecksumCalculationWhenRequired})
	return &Store{db, cache, client, s3.NewPresignClient(client), os.Getenv("R2_BUCKET")}, nil
}

type Principal struct {
	User, Key       string
	RPM, AccountRPM int
}
type principalKey struct{}

func WithPrincipal(ctx context.Context, p Principal) context.Context {
	return context.WithValue(ctx, principalKey{}, p)
}

func Current(ctx context.Context) Principal { return ctx.Value(principalKey{}).(Principal) }

func cached[T any](ctx context.Context, s *Store, key string, load func(*T) error) (T, error) {
	var v T
	if data, err := s.cache.Get(ctx, key).Bytes(); err == nil && json.Unmarshal(data, &v) == nil {
		return v, nil
	}
	if err := load(&v); err != nil {
		return v, err
	}
	data, _ := json.Marshal(v)
	s.cache.Set(ctx, key, data, 5*time.Minute)
	return v, nil
}

func (s *Store) Auth(next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		token, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		if !ok || token == "" {
			http.Error(w, "unauthorized", 401)
			return
		}
		digest := sha256.Sum256([]byte(token))
		load := func(p *Principal) error {
			return s.DB.QueryRow(r.Context(), "SELECT k.user_id::text,k.id::text,k.rate_limit_rpm,coalesce(u.account_rpm,0) FROM api_keys k JOIN users u ON u.id=k.user_id WHERE k.key_hash=$1 AND k.is_active", digest[:]).Scan(&p.User, &p.Key, &p.RPM, &p.AccountRPM)
		}
		var p Principal
		var err error
		// Managed keys are revocable by the owner. Check their current state.
		if strings.HasPrefix(token, "ml_live_") {
			err = load(&p)
		} else {
			p, err = cached(r.Context(), s, fmt.Sprintf("auth:%x", digest), load)
		}
		if errors.Is(err, pgx.ErrNoRows) {
			http.Error(w, "unauthorized", 401)
			return
		}
		if err != nil {
			http.Error(w, "database unavailable", 503)
			return
		}
		next.ServeHTTP(w, r.WithContext(context.WithValue(r.Context(), principalKey{}, p)))
	})
}

type Model struct {
	Version, Tier, Owner string
	Public               bool
	VRAM, Width          int
	Framework            string
	Schema               *contract.Schema
}

var builtins = map[string]string{
	"demo/digits":        "gpu.small",
	"demo/mean":          "gpu.small",
	"demo/local-double":  "gpu.small",
	"demo/remote-double": "gpu.t4",
	"demo/cpu-double":    "cpu.remote",
}

func (s *Store) Resolve(ctx context.Context, slug string) (Model, error) {
	if tier, ok := builtins[slug]; ok {
		width := 0
		if slug == "demo/digits" {
			width = 64
		}
		return Model{Tier: tier, Public: true, Width: width, Framework: "onnx"}, nil
	}
	m, err := cached(ctx, s, "model:"+slug, func(m *Model) error {
		return s.DB.QueryRow(ctx, `SELECT v.id::text,hardware_tier,owner_id::text,is_public,coalesce(vram_mb_estimate,0),coalesce((input_schema_json->>'width')::int,0),framework,v.input_schema
 FROM models m JOIN model_versions v ON m.id=v.model_id WHERE slug=$1 AND status='ready' ORDER BY version DESC LIMIT 1`, slug).Scan(&m.Version, &m.Tier, &m.Owner, &m.Public, &m.VRAM, &m.Width, &m.Framework, &m.Schema)
	})
	// A pre-migration Redis entry can only describe an ONNX model.
	if err == nil && m.Framework == "" {
		m.Framework = "onnx"
	}
	if err == nil && !m.Public && m.Owner != Current(ctx).User {
		return Model{}, pgx.ErrNoRows
	}
	return m, err
}

var slugPattern = regexp.MustCompile("^[a-z0-9][a-z0-9-]{0,62}/[a-z0-9][a-z0-9-]{0,62}$")
var filename = regexp.MustCompile("^[a-zA-Z0-9][a-zA-Z0-9._-]{0,95}$")

func expires(o *s3.PresignOptions) { o.Expires = 10 * time.Minute }
func reply(w http.ResponseWriter, code int, v any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	json.NewEncoder(w).Encode(v)
}
func (s *Store) Create(w http.ResponseWriter, r *http.Request) {
	var in struct {
		Slug, Framework string
		Schema          *contract.Schema `json:"input_schema"`
		Tier            string           `json:"hardware_tier"`
		Task            string           `json:"task_type"`
		Public          bool             `json:"is_public"`
		VRAM            int              `json:"vram_mb_estimate"`
		Width           int              `json:"input_width"`
		Files           []string         `json:"filenames"`
	}
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 65536))
	d.DisallowUnknownFields()
	if d.Decode(&in) != nil || d.Decode(new(any)) != io.EOF || !slugPattern.MatchString(in.Slug) || builtins[in.Slug] != "" || (in.Tier != "cpu.local" && in.Tier != "gpu.small" && in.Tier != "gpu.t4" && in.Tier != "cpu.remote") || in.Width < 0 || in.Width > 4096 || in.VRAM < 0 || in.VRAM > 16384 || len(in.Files) > 16 {
		http.Error(w, "invalid model metadata", 400)
		return
	}
	seen := map[string]bool{}
	for _, f := range in.Files {
		if !filename.MatchString(f) || seen[f] {
			http.Error(w, "invalid filename", 400)
			return
		}
		seen[f] = true
	}
	if err := contract.Check(in.Framework, in.Tier, seen, in.Schema, in.Width); err != nil {
		http.Error(w, err.Error(), 400)
		return
	}
	if s.sign == nil {
		http.Error(w, "R2 disabled", 503)
		return
	}
	ctx := r.Context()
	tx, err := s.DB.Begin(ctx)
	if err != nil {
		http.Error(w, "database unavailable", 503)
		return
	}
	defer tx.Rollback(ctx)
	var mid string
	err = tx.QueryRow(ctx, `INSERT INTO models(owner_id,slug,task_type,hardware_tier,is_public,input_schema_json) VALUES($1,$2,$3,$4,$5,jsonb_build_object('width',$6::int))
 ON CONFLICT(slug) DO UPDATE SET slug=excluded.slug WHERE models.owner_id=excluded.owner_id
 AND models.hardware_tier=excluded.hardware_tier AND models.is_public=excluded.is_public AND models.task_type=excluded.task_type AND coalesce((models.input_schema_json->>'width')::int,0)=$6 RETURNING id::text`, Current(ctx).User, in.Slug, in.Task, in.Tier, in.Public, in.Width).Scan(&mid)
	if errors.Is(err, pgx.ErrNoRows) {
		http.Error(w, "slug or metadata conflict", 409)
		return
	}
	if err != nil {
		http.Error(w, "model insert failed", 503)
		return
	}
	id := uuid.NewString()
	prefix := "models/" + id + "/"
	var version int
	err = tx.QueryRow(ctx, `INSERT INTO model_versions(id,model_id,version,r2_prefix,framework,vram_mb_estimate,files,input_schema)
 SELECT $1,$2,coalesce(max(version),0)+1,$3,$4,$5,$6,$7 FROM model_versions WHERE model_id=$2 RETURNING version`, id, mid, prefix, in.Framework, in.VRAM, in.Files, in.Schema).Scan(&version)
	if err != nil {
		http.Error(w, "version insert failed", 503)
		return
	}
	if !s.reserve(w, r, len(in.Files), 0) {
		return
	}
	urls := map[string]string{}
	for _, f := range in.Files {
		u, err := s.sign.PresignPutObject(ctx, &s3.PutObjectInput{Bucket: &s.bucket, Key: aws.String("uploads/" + id + "/" + f)}, expires)
		if err != nil {
			http.Error(w, "signing failed", 503)
			return
		}
		urls[f] = u.URL
	}
	if tx.Commit(ctx) != nil {
		http.Error(w, "commit failed", 503)
		return
	}
	reply(w, 201, map[string]any{"id": id, "version": version, "uploads": urls})
}

// Copy staging objects so an unexpired PUT cannot alter a ready version.
func (s *Store) Finalize(w http.ResponseWriter, r *http.Request) {
	if s.sign == nil {
		http.Error(w, "R2 disabled", 503)
		return
	}
	ctx := r.Context()
	id := r.PathValue("id")
	if uuid.Validate(id) != nil {
		http.NotFound(w, r)
		return
	}
	tx, err := s.DB.Begin(ctx)
	if err != nil {
		http.Error(w, "database unavailable", 503)
		return
	}
	defer tx.Rollback(ctx)
	var slug, prefix string
	var files []string
	err = tx.QueryRow(ctx, `SELECT slug,r2_prefix,files FROM model_versions v JOIN models m ON m.id=v.model_id
 WHERE v.id=$1 AND owner_id=$2 AND status='uploading' FOR UPDATE OF v`, id, Current(ctx).User).Scan(&slug, &prefix, &files)
	if err != nil {
		http.NotFound(w, r)
		return
	}
	if !s.reserve(w, r, len(files), len(files)) {
		return
	}
	for _, f := range files {
		key := "uploads/" + id + "/" + f
		head, err := s.client.HeadObject(ctx, &s3.HeadObjectInput{Bucket: &s.bucket, Key: &key})
		if err != nil || aws.ToInt64(head.ContentLength) <= 0 {
			http.Error(w, "missing or empty upload", 409)
			return
		}
		_, err = s.client.CopyObject(ctx, &s3.CopyObjectInput{Bucket: &s.bucket, Key: aws.String(prefix + f), CopySource: aws.String(s.bucket + "/" + key), CopySourceIfMatch: head.ETag})
		if err != nil {
			http.Error(w, "copy failed", 502)
			return
		}
	}
	if _, err = tx.Exec(ctx, "UPDATE model_versions SET status='ready' WHERE id=$1", id); err != nil || tx.Commit(ctx) != nil {
		http.Error(w, "commit failed", 503)
		return
	}
	s.cache.Del(ctx, "model:"+slug)
	for _, f := range files {
		s.client.DeleteObject(ctx, &s3.DeleteObjectInput{Bucket: &s.bucket, Key: aws.String("uploads/" + id + "/" + f)})
	}
	reply(w, 200, map[string]string{"status": "ready"})
}

func (s *Store) Download(w http.ResponseWriter, r *http.Request) {
	if s.sign == nil {
		http.Error(w, "R2 disabled", 503)
		return
	}
	ctx := r.Context()
	id := r.PathValue("id")
	if uuid.Validate(id) != nil {
		http.NotFound(w, r)
		return
	}
	var prefix string
	var files []string
	if s.DB.QueryRow(ctx, "SELECT r2_prefix,files FROM model_versions WHERE id=$1 AND status='ready'", id).Scan(&prefix, &files) != nil {
		http.NotFound(w, r)
		return
	}
	if !s.reserve(w, r, 0, len(files)) {
		return
	}
	urls := map[string]string{}
	for _, f := range files {
		u, err := s.sign.PresignGetObject(ctx, &s3.GetObjectInput{Bucket: &s.bucket, Key: aws.String(prefix + f)}, expires)
		if err != nil {
			http.Error(w, "signing failed", 503)
			return
		}
		urls[f] = u.URL
	}
	reply(w, 200, urls)
}

// List returns the latest ready version of each model visible to this account.
func (s *Store) List(w http.ResponseWriter, r *http.Request) {
	ctx := r.Context()
	rows, err := s.DB.Query(ctx, `SELECT DISTINCT ON (slug) slug,v.id::text,version,hardware_tier,framework,task_type,is_public
 FROM models m JOIN model_versions v ON v.model_id=m.id
 WHERE status='ready' AND (is_public OR owner_id=$1) AND slug>$2
 ORDER BY slug,version DESC LIMIT 100`, Current(ctx).User, r.URL.Query().Get("after"))
	if err != nil {
		http.Error(w, "database unavailable", 503)
		return
	}
	defer rows.Close()
	models := []map[string]any{}
	for rows.Next() {
		var slug, id, tier, framework, task string
		var version int
		var public bool
		if rows.Scan(&slug, &id, &version, &tier, &framework, &task, &public) != nil {
			http.Error(w, "invalid model record", 500)
			return
		}
		models = append(models, map[string]any{"slug": slug, "id": id, "version": version, "hardware_tier": tier, "framework": framework, "task_type": task, "is_public": public})
	}
	if rows.Err() != nil {
		http.Error(w, "database unavailable", 503)
		return
	}
	reply(w, 200, models)
}

// Schema uses the same visibility and version selection as prediction.
func (s *Store) Schema(w http.ResponseWriter, r *http.Request) {
	slug := r.PathValue("owner") + "/" + r.PathValue("slug")
	m, err := s.Resolve(r.Context(), slug)
	if errors.Is(err, pgx.ErrNoRows) {
		http.NotFound(w, r)
		return
	}
	if err != nil {
		http.Error(w, "database unavailable", 503)
		return
	}
	out := map[string]any{"slug": slug, "version_id": m.Version, "framework": m.Framework, "hardware_tier": m.Tier}
	if m.Schema != nil {
		example := map[string]any{}
		required := []string{}
		for _, f := range m.Schema.Fields {
			example[f.Name] = f.Example
			if f.Default == nil {
				required = append(required, f.Name)
			}
		}
		out["input_schema"] = m.Schema
		out["required"] = required
		out["example"] = map[string]any{"inputs": example}
	} else {
		width := m.Width
		if width == 0 {
			width = 1
		}
		out["input_width"] = m.Width
		out["example"] = map[string]any{"inputs": make([]float32, width)}
	}
	reply(w, 200, out)
}
