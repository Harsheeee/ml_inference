package account

import (
	"context"
	"errors"
	"net/http"
	"strings"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"ml-inference/internal/registry"
)

const issuer = "ml-inference"
const audience = "ml-inference-api"

func (s *Service) login(w http.ResponseWriter, r *http.Request) {
	c, ok := s.credentials(w, r)
	if !ok {
		return
	}
	ctx := r.Context()
	var user, hash string
	err := s.db.QueryRow(ctx, "SELECT id::text,password_hash FROM users WHERE email=$1 AND verified_at IS NOT NULL", c.Email).Scan(&user, &hash)
	if err != nil && !errors.Is(err, pgx.ErrNoRows) {
		unavailable(w)
		return
	}
	if !matches(c.Password, hash) {
		denied(w)
		return
	}
	refresh := token("rt_")
	var sid string
	err = pgx.BeginFunc(ctx, s.db, func(tx pgx.Tx) error {
		if err := tx.QueryRow(ctx, "SELECT id::text FROM users WHERE id=$1 AND password_hash=$2 FOR UPDATE", user, hash).Scan(&user); err != nil {
			return err
		}
		if _, err := tx.Exec(ctx, "DELETE FROM account_sessions WHERE expires_at<=now()"); err != nil {
			return err
		}
		return tx.QueryRow(ctx, "INSERT INTO account_sessions(user_id,refresh_hash) VALUES($1,$2) RETURNING id::text", user, digest(refresh)).Scan(&sid)
	})
	s.tokens(w, user, sid, refresh, time.Time{}, err)
}

func (s *Service) refresh(w http.ResponseWriter, r *http.Request) {
	var body struct {
		Refresh string `json:"refresh_token"`
	}
	if !read(w, r, &body) || body.Refresh == "" {
		invalid(w)
		return
	}
	next := token("rt_")
	var user, sid string
	var deadline time.Time
	// Updating both identifiers invalidates the previous access and refresh tokens.
	err := s.db.QueryRow(r.Context(), `UPDATE account_sessions SET id=gen_random_uuid(),refresh_hash=$2
 WHERE refresh_hash=$1 AND expires_at>now() RETURNING user_id::text,id::text,expires_at`, digest(body.Refresh), digest(next)).Scan(&user, &sid, &deadline)
	s.tokens(w, user, sid, next, deadline, err)
}

func (s *Service) tokens(w http.ResponseWriter, user, sid, refresh string, deadline time.Time, err error) {
	if errors.Is(err, pgx.ErrNoRows) {
		denied(w)
		return
	}
	if err != nil {
		unavailable(w)
		return
	}
	now := time.Now()
	expires := now.Add(15 * time.Minute)
	if !deadline.IsZero() && deadline.Before(expires) {
		expires = deadline
	}
	claims := jwt.RegisteredClaims{Subject: user, ID: sid, Issuer: issuer, Audience: jwt.ClaimStrings{audience},
		IssuedAt: jwt.NewNumericDate(now), ExpiresAt: jwt.NewNumericDate(expires)}
	access, err := jwt.NewWithClaims(jwt.SigningMethodHS256, claims).SignedString(s.key)
	if err != nil {
		unavailable(w)
		return
	}
	respond(w, 200, map[string]any{"access_token": access, "refresh_token": refresh, "token_type": "Bearer", "expires_in": int(expires.Sub(now).Seconds())})
}

type sessionKey struct{}

// Access protects account operations. Only model and job routes supply an API-key fallback.
func (s *Service) Access(next, byKey http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		raw, ok := strings.CutPrefix(r.Header.Get("Authorization"), "Bearer ")
		if byKey != nil && (!strings.HasPrefix(raw, "eyJ") || strings.Count(raw, ".") != 2) {
			byKey.ServeHTTP(w, r)
			return
		}
		w.Header().Set("Cache-Control", "no-store")
		if !ok || len(raw) > 4096 || len(s.key) < 32 {
			denied(w)
			return
		}
		var claims jwt.RegisteredClaims
		_, err := jwt.ParseWithClaims(raw, &claims, func(t *jwt.Token) (any, error) { return s.key, nil },
			jwt.WithValidMethods([]string{"HS256"}), jwt.WithExpirationRequired(), jwt.WithIssuer(issuer), jwt.WithAudience(audience))
		if err != nil || uuid.Validate(claims.Subject) != nil || uuid.Validate(claims.ID) != nil {
			denied(w)
			return
		}
		p := registry.Principal{User: claims.Subject, Key: "user:" + claims.Subject}
		err = s.db.QueryRow(r.Context(), `SELECT u.account_rpm FROM account_sessions a JOIN users u ON u.id=a.user_id
 WHERE a.id=$1 AND a.user_id=$2 AND a.expires_at>now()`, claims.ID, p.User).Scan(&p.AccountRPM)
		if errors.Is(err, pgx.ErrNoRows) {
			denied(w)
			return
		}
		if err != nil {
			unavailable(w)
			return
		}
		p.RPM = p.AccountRPM
		ctx := context.WithValue(registry.WithPrincipal(r.Context(), p), sessionKey{}, claims.ID)
		next.ServeHTTP(w, r.WithContext(ctx))
	})
}

func (s *Service) logout(w http.ResponseWriter, r *http.Request) {
	_, err := s.db.Exec(r.Context(), "DELETE FROM account_sessions WHERE id=$1", r.Context().Value(sessionKey{}))
	finish(w, err)
}
