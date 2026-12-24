package registry

import (
	"context"
	"encoding/json"
	"net/http"
	"net/http/httptest"
	"os"
	"testing"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/joho/godotenv"
	"github.com/redis/go-redis/v9"
)

func TestAnalyticsWindows(t *testing.T) {
	mux := http.NewServeMux()
	new(Store).RegisterAnalytics(mux)
	for _, q := range []string{"window=90d", "window=1h&window=7d", "owner=alice", "window="} {
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, httptest.NewRequest("GET", "/v1/models/alice/demo/analytics?"+q, nil))
		if w.Code != 400 {
			t.Errorf("%s: %d", q, w.Code)
		}
	}
}

func TestLiveAnalytics(t *testing.T) {
	if os.Getenv("LIVE_ANALYTICS_TEST") != "1" {
		t.Skip("requires Redis and Postgres temporary tables")
	}
	godotenv.Load("../../.env")
	ctx := context.Background()
	cfg, err := pgxpool.ParseConfig(os.Getenv("DATABASE_URL"))
	if err != nil {
		t.Fatal("invalid database configuration")
	}
	cfg.MaxConns = 1
	db, err := pgxpool.NewWithConfig(ctx, cfg)
	if err != nil {
		t.Fatal("cannot open database")
	}
	defer db.Close()
	cache := redis.NewClient(&redis.Options{Addr: os.Getenv("REDIS_ADDR"), Password: os.Getenv("REDIS_PASSWORD")})
	defer cache.Close()
	store := &Store{DB: db, cache: cache}
	mux := http.NewServeMux()
	store.RegisterAnalytics(mux)
	owner := uuid.NewString()
	_, err = db.Exec(ctx, `
 CREATE TEMP TABLE models(id int,slug text,owner_id uuid,is_public boolean);
 CREATE TEMP TABLE model_versions(id int,model_id int,version int);
 CREATE TEMP TABLE inference_jobs(model_version_id int,user_id uuid,status text,latency_ms int,completed_at timestamptz);
 INSERT INTO model_versions VALUES(11,1,1),(12,1,2),(13,2,1);
 INSERT INTO inference_jobs VALUES
 (11,gen_random_uuid(),'completed',10,now()-interval '2 min'),
 (12,gen_random_uuid(),'failed',30,now()-interval '3 min'),
 (11,gen_random_uuid(),'completed',90,now()-interval '2 days'),
 (11,gen_random_uuid(),'queued',null,now()-interval '1 min'),
 (13,gen_random_uuid(),'completed',99,now()-interval '1 min');`)
	if err != nil {
		t.Fatal(err)
	}
	_, err = db.Exec(ctx, `INSERT INTO pg_temp.models VALUES(1,'alice/demo',$1,true),(2,'alice/other',$1,false),(3,'alice/empty',$1,false)`, owner)
	if err != nil {
		t.Fatal(err)
	}
	call := func(user, route string, code int) report {
		req := httptest.NewRequest("GET", "/v1/models/alice/"+route, nil)
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, req.WithContext(context.WithValue(ctx, principalKey{}, Principal{User: user})))
		if w.Code != code {
			t.Fatalf("%s got %d %s", route, w.Code, w.Body)
		}
		var result report
		if code == 200 && json.Unmarshal(w.Body.Bytes(), &result) != nil {
			t.Fatal("invalid response")
		}
		return result
	}
	r := call(owner, "demo/analytics", 200)
	if r.Summary.Total != 2 || r.Summary.Failed != 1 || *r.Summary.P50 != 20 || *r.Summary.P95 != 29 || *r.Summary.Success != 50 {
		t.Fatal(r)
	}
	if cache.Exists(ctx, "analytics:v1:"+owner+":alice/demo:24h").Val() != 1 {
		t.Fatal("missing cache")
	}
	other := uuid.NewString()
	for _, suffix := range []string{"", "/versions", "/timeseries"} {
		call(other, "demo/analytics"+suffix, 404)
	}
	v := call(owner, "demo/analytics/versions", 200).Versions
	if len(v) != 2 || v[0].Successful != 1 || v[1].Failed != 1 {
		t.Fatal(v)
	}
	points := call(owner, "demo/analytics/timeseries?window=1h", 200).Series
	var count int64
	for _, pt := range points {
		count += pt.Total
	}
	if len(points) != 60 || count != 2 {
		t.Fatal("incorrect series")
	}
	if call(owner, "empty/analytics", 200).Summary.P95 != nil {
		t.Fatal("empty percentile")
	}
	call(owner, "missing/analytics", 404)
}
