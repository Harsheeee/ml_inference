package registry

import (
	_ "embed"
	"github.com/redis/go-redis/v9"
	"net/http"
	"os"
	"time"
)

//go:embed budget.lua
var budgetLua string
var reserveScript = redis.NewScript(budgetLua)

func MonthlyKey() string { return "r2:reserved:" + time.Now().UTC().Format("2006-01") }

func limit(key, fallback string) string {
	if v, ok := os.LookupEnv(key); ok {
		return v
	}
	return fallback
}

func (s *Store) reserve(w http.ResponseWriter, r *http.Request, a, b int) bool {
	ok, err := reserveScript.Run(r.Context(), s.cache, []string{MonthlyKey()}, a, b,
		limit("R2_MONTHLY_A", "10000"), limit("R2_MONTHLY_B", "100000")).Int()
	if err != nil {
		http.Error(w, "storage budget unavailable", 503)
		return false
	}
	if ok != 1 {
		http.Error(w, "monthly storage budget exhausted", 429)
		return false
	}
	return true
}
