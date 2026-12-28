package account

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/golang-jwt/jwt/v5"
	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"ml-inference/internal/registry"
)

func TestPassword(t *testing.T) {
	password := "valid test passphrase"
	h := hashPassword(password, nil)
	if !strings.HasPrefix(h, prefix) || !matches(password, h) || matches("wrong", h) || matches(password, "!") || h == hashPassword(password, nil) {
		t.Fatal("password handling")
	}
	for _, s := range []string{"bad", "one@example.com\r\nBcc: another@example.com", "Name <one@example.com>"} {
		if address(s) != "" {
			t.Fatal("invalid address accepted")
		}
	}
}

func TestRejectBadAccess(t *testing.T) {
	s := &Service{key: []byte(token(""))}
	h := s.Access(http.HandlerFunc(func(http.ResponseWriter, *http.Request) { t.Fatal("accepted invalid token") }), nil)
	for _, kind := range []string{"expired", "issuer", "audience", "method", "unsigned", "signature", "no-expiry"} {
		t.Run(kind, func(t *testing.T) {
			c := jwt.RegisteredClaims{Subject: uuid.NewString(), ID: uuid.NewString(), Audience: jwt.ClaimStrings{audience}, Issuer: issuer, ExpiresAt: jwt.NewNumericDate(time.Now().Add(time.Hour))}
			method := jwt.SigningMethodHS256
			key := s.key
			switch kind {
			case "expired":
				c.ExpiresAt = jwt.NewNumericDate(time.Now().Add(-time.Minute))
			case "issuer":
				c.Issuer = "other"
			case "audience":
				c.Audience = jwt.ClaimStrings{"other"}
			case "method":
				method = jwt.SigningMethodHS384
			case "signature":
				key = []byte(token(""))
			case "no-expiry":
				c.ExpiresAt = nil
			}
			raw, err := jwt.NewWithClaims(method, c).SignedString(key)
			if err != nil {
				t.Fatal(err)
			}
			if kind == "unsigned" {
				raw = raw[:strings.LastIndex(raw, ".")+1]
			}
			req := httptest.NewRequest("GET", "/", nil)
			req.Header.Set("Authorization", "Bearer "+raw)
			w := httptest.NewRecorder()
			h.ServeHTTP(w, req)
			if w.Code != 401 {
				t.Fatalf("got %d", w.Code)
			}
		})
	}
}

func TestAccountLifecycle(t *testing.T) {
	if os.Getenv("ISOLATED_STACK") != "1" {
		t.Skip("use tests/run.py")
	}
	ctx := context.Background()
	cache := redis.NewClient(&redis.Options{Addr: os.Getenv("REDIS_ADDR")})
	defer cache.Close()
	db, err := registry.Open(ctx, cache)
	if err != nil {
		t.Fatal(err)
	}
	defer db.DB.Close()
	t.Setenv("JWT_SECRET", token(""))
	t.Setenv("SMTP_HOST", "")
	s := New(db.DB, cache)
	mux := http.NewServeMux()
	s.Register(mux)
	models := http.HandlerFunc(db.List)
	mux.Handle("/v1/models", s.Access(models, db.Auth(models)))
	call := func(code int, method, path, key, body string) string {
		t.Helper()
		req := httptest.NewRequest(method, "/v1/"+path, strings.NewReader(body))
		if key != "" {
			req.Header.Set("Authorization", "Bearer "+key)
		}
		w := httptest.NewRecorder()
		mux.ServeHTTP(w, req)
		if w.Code != code {
			t.Fatalf("%s %s got %d want %d", method, path, w.Code, code)
		}
		if code == 429 && w.Header().Get("Retry-After") == "" {
			t.Fatal("no Retry-After")
		}
		if path != "models" && w.Header().Get("Cache-Control") != "no-store" {
			t.Fatal("cacheable credentials")
		}
		return w.Body.String()
	}
	post := func(code int, path, body string) string {
		t.Helper()
		return call(code, "POST", "auth/"+path, "", body)
	}
	field := func(body, key string) string {
		t.Helper()
		var data map[string]any
		if json.Unmarshal([]byte(body), &data) != nil {
			t.Fatal("not json")
		}
		value, ok := data[key].(string)
		if !ok || value == "" {
			t.Fatal("missing " + key)
		}
		return value
	}
	const creds = `{"email":"Alice@Example.org","password":"test passphrase 1"}`
	post(503, "register", creds)
	inbox := make(chan string, 8)
	s.deliver = func(to, purpose, code string) error { inbox <- code; return nil }
	receive := func() string {
		select {
		case code := <-inbox:
			return code
		case <-time.After(3 * time.Second):
			t.Fatal("no mail")
			return ""
		}
	}
	post(400, "register", `{"email":"a@b.com","password":"bad"}`)
	post(400, "register", creds+"{}")
	post(400, "register", `{"email":"a@b.com","password":"valid passphrase","admin":true}`)
	accepted := post(202, "register", creds)
	code := receive()
	if !otpFormat.MatchString(code) || strings.Contains(accepted, code) {
		t.Fatal("invalid OTP or OTP in response")
	}
	post(401, "login", creds)
	confirm := fmt.Sprintf(`{"email":"alice@example.org","otp":"%s","password":"test passphrase 1"}`, code)
	post(400, "verify-email", `{"token":"legacy","password":"test passphrase 1"}`)
	post(400, "verify-email", strings.Replace(confirm, "alice@", "another@", 1))
	post(400, "verify-email", strings.Replace(confirm, code, "123", 1))
	post(400, "reset-password", confirm)
	post(400, "verify-email", strings.Replace(confirm, "passphrase", "incorrect", 1))
	post(204, "verify-email", confirm)
	post(400, "verify-email", confirm)
	if post(202, "register", creds) != accepted {
		t.Fatal("account disclosure")
	}
	post(202, "forgot-password", `{"email":"test@example.com"}`)
	post(202, "forgot-password", `{"email":"absent@example.com"}`)
	pair := post(200, "login", creds)
	access := field(pair, "access_token")
	refresh := fmt.Sprintf(`{"refresh_token":"%s"}`, field(pair, "refresh_token"))
	call(200, "GET", "models", access, "")
	call(401, "GET", "users/me", os.Getenv("API_KEY"), "")
	call(400, "PATCH", "users/me", access, `{"email":"change@example.com"}`)
	call(200, "PATCH", "users/me", access, `{"display_name":"Alice"}`)
	me := call(200, "GET", "users/me", access, "")
	if field(me, "email") != "alice@example.org" || field(me, "display_name") != "Alice" {
		t.Fatal("profile")
	}
	call(400, "POST", "api-keys", access, `{"name":" "}`)
	key := call(201, "POST", "api-keys", access, `{"name":"app"}`)
	secret, id := field(key, "api_key"), field(key, "id")
	call(200, "GET", "models", secret, "")
	call(401, "POST", "api-keys", secret, `{"name":"nested"}`)
	list := call(200, "GET", "api-keys", access, "")
	if strings.Contains(list, secret) || strings.Contains(list, "hash") || !strings.Contains(list, id) {
		t.Fatal("unsafe key listing")
	}
	other := strings.Replace(creds, "Alice", "bob", 1)
	post(202, "register", other)
	post(204, "verify-email", strings.Replace(strings.Replace(confirm, code, receive(), 1), "alice@", "bob@", 1))
	bob := field(post(200, "login", other), "access_token")
	call(404, "DELETE", "api-keys/"+id, bob, "")
	if call(200, "GET", "api-keys", bob, "") != "[]\n" {
		t.Fatal("other account keys")
	}
	call(204, "DELETE", "api-keys/"+id, access, "")
	call(401, "GET", "models", secret, "")
	rotated := post(200, "refresh", refresh)
	post(401, "refresh", refresh)
	call(401, "GET", "users/me", access, "")
	access = field(rotated, "access_token")
	call(204, "POST", "auth/logout", access, "")
	call(401, "GET", "users/me", access, "")
	post(401, "refresh", fmt.Sprintf(`{"refresh_token":"%s"}`, field(rotated, "refresh_token")))
	pair = post(200, "login", creds)
	post(202, "forgot-password", `{"email":"alice@example.org"}`)
	reset := fmt.Sprintf(`{"email":"alice@example.org","otp":"%s","password":"replacement passphrase"}`, receive())
	post(202, "forgot-password", `{"email":"alice@example.org"}`)
	fresh := receive()
	post(400, "reset-password", reset)
	reset = fmt.Sprintf(`{"email":"alice@example.org","otp":"%s","password":"replacement passphrase"}`, fresh)
	post(204, "reset-password", reset)
	post(400, "reset-password", reset)
	call(401, "GET", "users/me", field(pair, "access_token"), "")
	post(401, "refresh", fmt.Sprintf(`{"refresh_token":"%s"}`, field(pair, "refresh_token")))
	post(401, "login", creds)
	post(200, "login", strings.Replace(creds, "test passphrase 1", "replacement passphrase", 1))
	post(429, "login", creds)
	call(200, "GET", "users/me", bob, "")
	if _, err := db.DB.Exec(ctx, "UPDATE account_sessions SET expires_at=now()-interval '1 minute' WHERE user_id=(SELECT id FROM users WHERE email='bob@example.org')"); err != nil {
		t.Fatal(err)
	}
	call(401, "GET", "users/me", bob, "")
	post(202, "register", strings.Replace(creds, "Alice", "locked", 1))
	locked := receive()
	wrong := "00000000"
	if locked == wrong {
		wrong = "00000001"
	}
	attempt := strings.Replace(confirm, "alice@", "locked@", 1)
	for range 5 {
		post(400, "verify-email", strings.Replace(attempt, code, wrong, 1))
	}
	post(400, "verify-email", strings.Replace(attempt, code, locked, 1))
	post(202, "register", strings.Replace(creds, "Alice", "expire", 1))
	expired := receive()
	if _, err := db.DB.Exec(ctx, "UPDATE email_challenges SET expires_at=now()-interval '1 minute' WHERE token_hash=$1", s.otpHash("expire@example.org", verifyPurpose, expired)); err != nil {
		t.Fatal(err)
	}
	post(400, "verify-email", strings.Replace(strings.Replace(confirm, code, expired, 1), "alice@", "expire@", 1))
	call(200, "GET", "models", os.Getenv("API_KEY"), "")
}
