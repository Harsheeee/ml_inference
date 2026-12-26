package broker

import (
	"context"
	"net/http/httptest"
	"os"
	"strings"
	"testing"
	"time"

	"github.com/google/uuid"
	"github.com/joho/godotenv"
	"github.com/redis/go-redis/v9"
	"ml-inference/internal/api"
	"ml-inference/internal/registry"
)

// Run with no local consumer. The single accepted demo is left for smoke testing.
func TestLiveBackpressure(t *testing.T) {
	if os.Getenv("LIVE_BROKER_TEST") != "1" {
		t.Skip("requires idle development services")
	}
	if err := godotenv.Load("../../.env"); err != nil && !os.IsNotExist(err) {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 15*time.Second)
	defer cancel()
	cache := redis.NewClient(&redis.Options{Addr: os.Getenv("REDIS_ADDR"), Password: os.Getenv("REDIS_PASSWORD")})
	defer cache.Close()
	s, err := registry.Open(ctx, cache)
	if err != nil {
		t.Fatal("Postgres unavailable")
	}
	defer s.DB.Close()
	b, err := Open(cache, s)
	if err != nil {
		t.Fatal("RabbitMQ unavailable")
	}
	defer b.Close()
	q, err := b.ch.QueueInspect("gpu.small")
	if err != nil || q.Messages != 0 || q.Consumers != 0 {
		t.Fatal("gpu.small must be empty and idle")
	}
	b.maxDepth = 1
	handler := s.Auth(api.Handler(b))
	call := func(key string, want int) {
		req := httptest.NewRequestWithContext(ctx, "POST", "/v1/models/demo/mean/predict", strings.NewReader(`{"inputs":[1,2]}`))
		req.Header.Set("Authorization", "Bearer "+key)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		if w.Code != want {
			t.Fatalf("got %d, want %d", w.Code, want)
		}
		if want == 429 && w.Header().Get("Retry-After") == "" {
			t.Fatal("missing Retry-After")
		}
	}
	call("invalid", 401)
	call(os.Getenv("API_KEY"), 202)
	call(os.Getenv("API_KEY"), 429)
}

// Run against Redis only. Exercise both sides of the subscribe/completion race.
func TestLiveResultDelivery(t *testing.T) {
	if os.Getenv("LIVE_BROKER_TEST") != "1" {
		t.Skip("requires development Redis")
	}
	if err := godotenv.Load("../../.env"); err != nil && !os.IsNotExist(err) {
		t.Fatal(err)
	}
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()
	cache := redis.NewClient(&redis.Options{Addr: os.Getenv("REDIS_ADDR"), Password: os.Getenv("REDIS_PASSWORD")})
	defer cache.Close()
	b := &Broker{Cache: cache, results: cache.PSubscribe(ctx, "result:*")}
	defer b.results.Close()
	if _, err := b.results.Receive(ctx); err != nil {
		t.Fatal(err)
	}
	go b.dispatch()
	id := uuid.NewString()
	key := "result:" + id
	defer cache.Del(context.Background(), key)
	done := make(chan string, 1)
	go func() { data, _ := b.Wait(ctx, id); done <- string(data) }()
	for {
		if _, ok := b.waiters.Load(key); ok {
			break
		}
		if ctx.Err() != nil {
			t.Fatal("waiter not registered")
		}
		time.Sleep(time.Millisecond)
	}
	const value = `{"status":"completed","result":42}`
	if err := cache.Set(ctx, key, value, time.Minute).Err(); err != nil {
		t.Fatal(err)
	}
	cache.Publish(ctx, key, value)
	if <-done != value {
		t.Fatal("missed live result")
	}
	if _, ok := b.waiters.Load(key); ok {
		t.Fatal("leaked waiter")
	}
	if data, err := b.Wait(ctx, id); err != nil || string(data) != value {
		t.Fatal("missed cached result")
	}
}

func TestIsolatedReconnectAndSlidingWindow(t *testing.T) {
	if os.Getenv("ISOLATED_STACK") != "1" {
		t.Skip("run tests/run.py")
	}
	c := redis.NewClient(&redis.Options{Addr: os.Getenv("REDIS_ADDR")})
	defer c.Close()
	ctx := context.Background()
	group := "account-rpm:" + uuid.NewString()
	for i, want := range []int{1, 1, 0} {
		// Separate credentials must share the account ceiling.
		actual, err := allow.Run(ctx, c, []string{"rpm:" + uuid.NewString(), group}, 100000, i, 60, 2).Int()
		if err != nil || actual != want {
			t.Fatal("account quota", actual, err)
		}
	}
	key := "rpm:" + uuid.NewString()
	for i, tc := range []struct{ at, want int }{{100000, 1}, {100001, 1}, {159999, 0}, {160000, 1}, {160001, 1}} {
		actual, err := allow.Run(ctx, c, []string{key}, tc.at, i, 2).Int()
		if err != nil || actual != tc.want {
			t.Fatal(tc, actual, err)
		}
	}
	b, err := Open(c, nil)
	if err != nil {
		t.Fatal(err)
	}
	defer b.Close()
	old := b.conn
	if err := old.Close(); err != nil {
		t.Fatal(err)
	}
	ch, err := b.Channel()
	if err != nil {
		t.Fatal(err)
	}
	defer ch.Close()
	if old == b.conn {
		t.Fatal("reused dead connection")
	}
	if _, err = ch.QueueInspect("gpu.t4"); err != nil {
		t.Fatal(err)
	}
	cancelled, cancel := context.WithCancel(ctx)
	cancel()
	if _, err = b.Wait(cancelled, uuid.NewString()); err == nil {
		t.Fatal("wait ignored cancellation")
	}
}
