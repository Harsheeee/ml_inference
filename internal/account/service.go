// Package account manages verified accounts and revocable interactive sessions.
package account

import (
	"crypto/rand"
	"crypto/sha256"
	"crypto/subtle"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"net/http"
	"net/mail"
	"os"
	"strings"
	"unicode/utf8"

	"github.com/jackc/pgx/v5/pgxpool"
	"github.com/redis/go-redis/v9"
	"golang.org/x/crypto/argon2"
)

type Service struct {
	db      *pgxpool.Pool
	cache   *redis.Client
	key     []byte
	deliver func(email, purpose, token string) error
	slots   chan struct{}
}

func New(db *pgxpool.Pool, cache *redis.Client) *Service {
	return &Service{db: db, cache: cache, key: []byte(os.Getenv("JWT_SECRET")), deliver: mailer(), slots: make(chan struct{}, 4)}
}

func (s *Service) Register(mux *http.ServeMux) {
	for path, fn := range map[string]http.HandlerFunc{
		"register": s.register, "verify-email": s.verify, "login": s.login, "refresh": s.refresh,
		"forgot-password": s.forgot, "reset-password": s.reset,
	} {
		mux.Handle("POST /v1/auth/"+path, s.limited(path, fn))
	}
	for path, fn := range map[string]http.HandlerFunc{
		"POST /v1/auth/logout": s.logout, "GET /v1/users/me": s.profile, "PATCH /v1/users/me": s.profile,
		"POST /v1/api-keys": s.createKey, "GET /v1/api-keys": s.listKeys, "DELETE /v1/api-keys/{id}": s.deleteKey,
	} {
		mux.Handle(path, s.Access(fn, nil))
	}
}

func respond(w http.ResponseWriter, code int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	json.NewEncoder(w).Encode(value)
}
func unavailable(w http.ResponseWriter) { http.Error(w, "account service unavailable", 503) }
func denied(w http.ResponseWriter)      { http.Error(w, "unauthorized", 401) }
func invalid(w http.ResponseWriter)     { http.Error(w, "invalid request or expired token", 400) }
func read(w http.ResponseWriter, r *http.Request, v any) bool {
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 8192))
	d.DisallowUnknownFields()
	return d.Decode(v) == nil && d.Decode(new(any)) == io.EOF
}
func token(prefix string) string {
	b := make([]byte, 32)
	rand.Read(b)
	return prefix + base64.RawURLEncoding.EncodeToString(b)
}
func digest(value string) []byte {
	d := sha256.Sum256([]byte(value))
	return d[:]
}
func address(raw string) string {
	email := strings.ToLower(strings.TrimSpace(raw))
	a, err := mail.ParseAddress(email)
	if err != nil || a.Address != email || len(email) > 254 || strings.ContainsAny(email, "\r\n<>") {
		return ""
	}
	return email
}
func validPassword(p string) bool { return utf8.RuneCountInString(p) >= 12 && len(p) <= 256 }

const prefix = "$argon2id$v=19$m=65536,t=3,p=2$"

func hashPassword(p string, salt []byte) string {
	if salt == nil {
		salt = make([]byte, 16)
		rand.Read(salt)
	}
	hash := argon2.IDKey([]byte(p), salt, 3, 64*1024, 2, 32)
	return prefix + base64.RawStdEncoding.EncodeToString(salt) + "$" + base64.RawStdEncoding.EncodeToString(hash)
}
func matches(password, stored string) bool {
	enc, _, _ := strings.Cut(strings.TrimPrefix(stored, prefix), "$")
	salt, err := base64.RawStdEncoding.DecodeString(enc)
	if err != nil || len(salt) != 16 {
		salt = make([]byte, 16)
	}
	// Do the same expensive work when the account does not exist.
	candidate := hashPassword(password, salt)
	return subtle.ConstantTimeCompare([]byte(candidate), []byte(stored)) == 1
}

var attempts = redis.NewScript(`
local n=redis.call('INCR',KEYS[1])
if n==1 then redis.call('EXPIRE',KEYS[1],60) end
return n`)

func (s *Service) allow(w http.ResponseWriter, r *http.Request, key string, limit int) bool {
	n, err := attempts.Run(r.Context(), s.cache, []string{fmt.Sprintf("auth-limit:%x", digest(key))}).Int()
	if err != nil {
		unavailable(w)
		return false
	}
	if n > limit {
		w.Header().Set("Retry-After", "60")
		http.Error(w, "retry later", 429)
		return false
	}
	return true
}
func (s *Service) limited(path string, fn http.HandlerFunc) http.HandlerFunc {
	return func(w http.ResponseWriter, r *http.Request) {
		w.Header().Set("Cache-Control", "no-store")
		if len(s.key) < 32 {
			unavailable(w)
			return
		}
		host, _, err := net.SplitHostPort(r.RemoteAddr)
		if err != nil {
			host = r.RemoteAddr
		}
		if !s.allow(w, r, path+":ip:"+host, 30) {
			return
		}
		select {
		case s.slots <- struct{}{}:
			defer func() { <-s.slots }()
		default:
			unavailable(w)
			return
		}
		fn(w, r)
	}
}

type credentials struct {
	Email    string `json:"email"`
	Password string `json:"password"`
}

func (s *Service) credentials(w http.ResponseWriter, r *http.Request) (credentials, bool) {
	var c credentials
	if !read(w, r, &c) || address(c.Email) == "" || !validPassword(c.Password) {
		invalid(w)
		return c, false
	}
	c.Email = address(c.Email)
	return c, s.allow(w, r, r.URL.Path+":email:"+c.Email, 5)
}

var errInvalid = errors.New("invalid challenge")
