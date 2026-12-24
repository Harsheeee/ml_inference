package registry

import (
	"context"
	"github.com/google/uuid"
	"github.com/joho/godotenv"
	"github.com/redis/go-redis/v9"
	"os"
	"testing"
)

func TestLiveBudget(t *testing.T) {
	if os.Getenv("LIVE_REDIS_TEST") != "1" {
		t.Skip("requires local Redis")
	}
	godotenv.Load("../../.env")
	c := redis.NewClient(&redis.Options{Addr: os.Getenv("REDIS_ADDR"), Password: os.Getenv("REDIS_PASSWORD")})
	defer c.Close()
	ctx := context.Background()
	key := "test:" + uuid.NewString()
	defer c.Del(ctx, key)
	run := func(a, b int) int {
		n, err := reserveScript.Run(ctx, c, []string{key}, a, b, 2, 3).Int()
		if err != nil {
			t.Fatal(err)
		}
		return n
	}
	if run(1, 1) != 1 || run(2, 1) != 0 || run(1, 3) != 0 || run(1, 2) != 1 || run(0, 1) != 0 {
		t.Fatal("reservation was not atomic")
	}
	if reserveScript.Run(ctx, c, []string{key}, 1, 1, 200001, 1).Err() == nil {
		t.Fatal("unsafe budget accepted")
	}
	if c.TTL(ctx, key).Val() <= 0 {
		t.Fatal("missing expiry")
	}
}
