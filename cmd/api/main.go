package main

import (
	"context"
	"log"
	"net/http"
	"os"
	"time"

	"github.com/joho/godotenv"
	"github.com/redis/go-redis/v9"
	"ml-inference/internal/account"
	"ml-inference/internal/api"
	"ml-inference/internal/broker"
	"ml-inference/internal/leases"
	"ml-inference/internal/monitor"
	"ml-inference/internal/registry"
)

func main() {
	if err := godotenv.Load(); err != nil && !os.IsNotExist(err) {
		log.Fatal("cannot load .env")
	}
	for _, k := range []string{"RABBITMQ_USER", "RABBITMQ_PASSWORD", "REDIS_PASSWORD", "WORKER_SECRET", "DATABASE_URL"} {
		if os.Getenv(k) == "" {
			log.Fatal("missing ", k)
		}
	}
	ctx := context.Background()
	addr := os.Getenv("REDIS_ADDR")
	if addr == "" {
		addr = "127.0.0.1:6379"
	}
	cache := redis.NewClient(&redis.Options{Addr: addr, Password: os.Getenv("REDIS_PASSWORD")})
	defer cache.Close()
	if cache.Ping(ctx).Err() != nil {
		log.Fatal("Redis unavailable")
	}
	store, err := registry.Open(ctx, cache)
	if err != nil {
		log.Fatal("Postgres unavailable")
	}
	defer store.DB.Close()
	b, err := broker.Open(cache, store)
	if err != nil {
		log.Fatal("RabbitMQ setup failed: ", err)
	}
	defer b.Close()
	bridge := &leases.Bridge{B: b}
	handler, metrics := routes(b, bridge)
	go func() {
		ticker := time.NewTicker(5 * time.Second)
		for range ticker.C {
			if bridge.Sweep(ctx) != nil {
				log.Print("lease sweep failed")
			}
		}
	}()
	go func() {
		ticker := time.NewTicker(time.Second)
		for i := 1; ; i++ {
			<-ticker.C
			if store.Flush(ctx, i%30 == 0) != nil {
				log.Print("metrics flush failed")
			}
		}
	}()
	host := "127.0.0.1"
	if os.Getenv("CONTAINER_BIND") == "true" {
		host = "0.0.0.0"
	}
	go func() {
		srv := http.Server{Addr: host + ":9108", Handler: metrics, ReadHeaderTimeout: 5 * time.Second, WriteTimeout: 10 * time.Second}
		log.Print(srv.ListenAndServe())
	}()
	server := http.Server{Addr: host + ":8000", Handler: handler, ReadHeaderTimeout: 5 * time.Second, ReadTimeout: 30 * time.Second, WriteTimeout: 60 * time.Second}
	log.Print("listening on ", server.Addr)
	log.Fatal(server.ListenAndServe())
}

func routes(b *broker.Broker, bridge *leases.Bridge) (http.Handler, http.Handler) {
	store := b.Store
	public := http.NewServeMux()
	store.RegisterAnalytics(public)
	public.HandleFunc("GET /v1/models", store.List)
	public.HandleFunc("GET /v1/models/{owner}/{slug}/schema", store.Schema)
	public.HandleFunc("POST /v1/models", store.Create)
	public.HandleFunc("POST /v1/models/{id}/finalize", store.Finalize)
	public.Handle("/", api.Handler(b))
	internal := http.NewServeMux()
	internal.HandleFunc("POST /internal/jobs/pull", bridge.Pull)
	internal.HandleFunc("POST /internal/jobs/renew", bridge.Renew)
	internal.HandleFunc("POST /internal/jobs/complete", bridge.Complete)
	internal.HandleFunc("POST /internal/workers/heartbeat", bridge.Heartbeat)
	internal.HandleFunc("GET /internal/models/{id}", store.Download)
	root := http.NewServeMux()
	root.Handle("/internal/", leases.Auth(os.Getenv("WORKER_SECRET"), internal))
	accounts := account.New(store.DB, b.Cache)
	accounts.Register(root)
	root.Handle("/v1/", accounts.Access(public, store.Auth(public)))
	return monitor.Handlers(b, root)
}
