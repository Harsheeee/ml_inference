package account

import (
	"errors"
	"fmt"
	"net/http"
	"strings"
	"time"
	"unicode/utf8"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"ml-inference/internal/registry"
)

func (s *Service) profile(w http.ResponseWriter, r *http.Request) {
	user := registry.Current(r.Context()).User
	fields := "id::text,email,display_name,created_at,account_rpm"
	query := "SELECT " + fields + " FROM users WHERE id=$1"
	args := []any{user}
	if r.Method == "PATCH" {
		var body struct {
			Name *string `json:"display_name"`
		}
		if !read(w, r, &body) || body.Name == nil || utf8.RuneCountInString(*body.Name) > 80 || strings.ContainsRune(*body.Name, 0) {
			invalid(w)
			return
		}
		args = append(args, strings.TrimSpace(*body.Name))
		query = "UPDATE users SET display_name=$2 WHERE id=$1 RETURNING " + fields
	}
	var email, name string
	var created time.Time
	var rpm int
	if err := s.db.QueryRow(r.Context(), query, args...).Scan(&user, &email, &name, &created, &rpm); err != nil {
		unavailable(w)
		return
	}
	respond(w, 200, map[string]any{"id": user, "email": email, "display_name": name, "created_at": created, "account_rpm": rpm})
}

type keyInfo struct {
	ID      string    `json:"id"`
	Name    string    `json:"name"`
	Created time.Time `json:"created_at"`
	RPM     int       `json:"rate_limit_rpm"`
	Active  bool      `json:"is_active"`
	Secret  string    `json:"api_key,omitempty"`
}

func (s *Service) createKey(w http.ResponseWriter, r *http.Request) {
	p := registry.Current(r.Context())
	if !s.allow(w, r, "create-key:"+p.User, 10) {
		return
	}
	var body struct {
		Name string `json:"name"`
	}
	if !read(w, r, &body) || strings.TrimSpace(body.Name) == "" || utf8.RuneCountInString(body.Name) > 80 || strings.ContainsRune(body.Name, 0) {
		invalid(w)
		return
	}
	info := keyInfo{Secret: token("ml_live_")}
	err := s.db.QueryRow(r.Context(), `INSERT INTO api_keys(user_id,name,key_hash,rate_limit_rpm)
 VALUES ($1,$2,$3,$4) RETURNING id::text,name,created_at,rate_limit_rpm,is_active`,
		p.User, strings.TrimSpace(body.Name), digest(info.Secret), p.AccountRPM).Scan(&info.ID, &info.Name, &info.Created, &info.RPM, &info.Active)
	if err != nil {
		unavailable(w)
		return
	}
	respond(w, 201, info)
}

func (s *Service) listKeys(w http.ResponseWriter, r *http.Request) {
	rows, err := s.db.Query(r.Context(), `SELECT id::text,name,created_at,rate_limit_rpm,is_active FROM api_keys
 WHERE user_id=$1 ORDER BY created_at DESC`, registry.Current(r.Context()).User)
	if err != nil {
		unavailable(w)
		return
	}
	defer rows.Close()
	list := []keyInfo{}
	for rows.Next() {
		var k keyInfo
		if err := rows.Scan(&k.ID, &k.Name, &k.Created, &k.RPM, &k.Active); err != nil {
			unavailable(w)
			return
		}
		list = append(list, k)
	}
	if rows.Err() != nil {
		unavailable(w)
		return
	}
	respond(w, 200, list)
}

func (s *Service) deleteKey(w http.ResponseWriter, r *http.Request) {
	id := r.PathValue("id")
	if uuid.Validate(id) != nil {
		http.NotFound(w, r)
		return
	}
	var hash []byte
	err := s.db.QueryRow(r.Context(), `UPDATE api_keys SET is_active=false WHERE user_id=$1 AND id=$2 AND is_active RETURNING key_hash`, registry.Current(r.Context()).User, id).Scan(&hash)
	if errors.Is(err, pgx.ErrNoRows) {
		http.NotFound(w, r)
		return
	}
	if err != nil {
		unavailable(w)
		return
	}
	s.cache.Del(r.Context(), "auth:"+fmt.Sprintf("%x", hash))
	w.WriteHeader(204)
}
