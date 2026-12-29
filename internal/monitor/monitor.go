// Package monitor serves private operational metrics independently of the public API.
package monitor

import (
	"context"
	"encoding/json"
	"net/http"
	"slices"
	"strconv"
	"time"

	"github.com/prometheus/client_golang/prometheus"
	"github.com/prometheus/client_golang/prometheus/promhttp"
	"ml-inference/internal/broker"
	"ml-inference/internal/contract"
	"ml-inference/internal/registry"
)

func Handlers(b *broker.Broker, public http.Handler) (http.Handler, http.Handler) {
	reg := prometheus.NewRegistry()
	latency := prometheus.NewHistogramVec(prometheus.HistogramOpts{Name: "inference_prediction_seconds", Help: "HTTP prediction submission through response, including sync waits.", Buckets: []float64{.001, .005, .01, .025, .05, .1, .25, .5, 1, 2, 5, 10, 16}}, []string{"code"})
	queue := prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "inference_queue_ready", Help: "Messages awaiting delivery."}, []string{"queue"})
	workers := prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "inference_workers", Help: "Connected local consumers or recent remote heartbeats."}, []string{"tier"})
	gpu := prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "inference_gpu_percent", Help: "Most recent device utilization and memory readings."}, []string{"worker", "resource"})
	reserved := prometheus.NewGaugeVec(prometheus.GaugeOpts{Name: "inference_r2_reserved", Help: "UTC calendar month reservations."}, []string{"class"})
	leases := prometheus.NewGauge(prometheus.GaugeOpts{Name: "inference_leases", Help: "Remote deliveries awaiting completion."})
	reg.MustRegister(latency, queue, workers, gpu, reserved, leases)
	measured := promhttp.InstrumentHandlerDuration(latency, public)
	handler := http.NewServeMux()
	handler.Handle("POST /v1/models/{owner}/{slug}/predict", measured)
	handler.Handle("/", public)
	scrape := promhttp.HandlerFor(reg, promhttp.HandlerOpts{})
	metrics := http.NewServeMux()
	metrics.HandleFunc("GET /metrics", func(w http.ResponseWriter, r *http.Request) {
		ctx, cancel := context.WithTimeout(r.Context(), 4*time.Second)
		defer cancel()
		fail := func() { http.Error(w, "metrics unavailable", 503) }
		ch, err := b.Channel()
		if err != nil {
			fail()
			return
		}
		defer ch.Close()
		for _, name := range append(slices.Clone(contract.LocalQueues), "gpu.t4", "cpu.remote", "inference.dlq") {
			q, err := ch.QueueInspect(name)
			if err != nil {
				fail()
				return
			}
			queue.WithLabelValues(name).Set(float64(q.Messages))
			if slices.Contains(contract.LocalQueues, name) {
				workers.WithLabelValues(name).Set(float64(q.Consumers))
			}
		}
		count, err := b.Cache.ZCard(ctx, "inflight_leases").Result()
		if err != nil {
			fail()
			return
		}
		leases.Set(float64(count))
		usage, err := b.Cache.HGetAll(ctx, registry.MonthlyKey()).Result()
		if err != nil {
			fail()
			return
		}
		for _, class := range []string{"A", "B"} {
			v, _ := strconv.Atoi(usage[class])
			reserved.WithLabelValues(class).Set(float64(v))
		}
		gpu.Reset()
		cpu, err := b.RemoteWorkers(ctx, "cpu.remote")
		if err != nil {
			fail()
			return
		}
		workers.WithLabelValues("cpu.remote").Set(float64(len(cpu)))
		ids, err := b.RemoteWorkers(ctx, "gpu.t4")
		if err != nil {
			fail()
			return
		}
		workers.WithLabelValues("gpu.t4").Set(float64(len(ids)))
		for _, id := range append(ids, "local", "gpu.small.pytorch", "gpu.small.transformers") {
			key := "worker:" + id
			raw, err := b.Cache.Get(ctx, key).Bytes()
			if err != nil {
				continue
			}
			var readings map[string]int
			if json.Unmarshal(raw, &readings) != nil {
				continue
			}
			for _, resource := range []string{"compute", "memory"} {
				if v, ok := readings[resource]; ok && v >= 0 && v <= 100 {
					gpu.WithLabelValues(key[7:], resource).Set(float64(v))
				}
			}
		}
		scrape.ServeHTTP(w, r)
	})
	return handler, metrics
}
