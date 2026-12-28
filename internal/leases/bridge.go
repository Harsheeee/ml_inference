// Package leases coordinates remote deliveries for a single control plane.
package leases

import (
	"context"
	"crypto/subtle"
	"encoding/json"
	"fmt"
	"io"
	"net/http"
	"strconv"
	"sync"
	"time"

	"github.com/google/uuid"
	"github.com/redis/go-redis/v9"
	"ml-inference/internal/api"
	"ml-inference/internal/broker"
)

type Bridge struct {
	B  *broker.Broker
	mu sync.Mutex
}

func Auth(secret string, next http.Handler) http.Handler {
	return http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if secret == "" || subtle.ConstantTimeCompare([]byte(secret), []byte(r.Header.Get("X-Worker-Secret"))) != 1 {
			http.Error(w, "unauthorized", 401)
			return
		}
		worker := r.Header.Get("X-Worker-ID")
		if worker == "" || len(worker) > 100 {
			http.Error(w, "worker ID required", 400)
			return
		}
		next.ServeHTTP(w, r)
	})
}
func workerTier(r *http.Request) string {
	tier := r.Header.Get("X-Worker-Tier")
	if tier == "" {
		return "gpu.t4" // Legacy T4 workers omit the header.
	}
	if tier == "gpu.t4" || tier == "cpu.remote" {
		return tier
	}
	return ""
}

func (b *Bridge) Heartbeat(w http.ResponseWriter, r *http.Request) {
	var stats map[string]int
	if r.ContentLength != 0 && json.NewDecoder(http.MaxBytesReader(w, r.Body, 512)).Decode(&stats) != nil {
		http.Error(w, "bad heartbeat", 400)
		return
	}
	data, _ := json.Marshal(stats)
	ctx := r.Context()
	id := r.Header.Get("X-Worker-ID")
	tier := workerTier(r)
	if tier == "" || id == "local" {
		http.Error(w, "reserved worker ID", 400)
		return
	}
	now := time.Now().UnixMilli()
	_, err := b.B.Cache.TxPipelined(ctx, func(p redis.Pipeliner) error {
		p.Set(ctx, "worker:"+id, data, 30*time.Second)
		p.ZRemRangeByScore(ctx, broker.WorkerSet(tier), "-inf", strconv.FormatInt(now, 10))
		p.ZAdd(ctx, broker.WorkerSet(tier), redis.Z{Score: float64(now + 30000), Member: id})
		p.Expire(ctx, broker.WorkerSet(tier), time.Minute)
		return nil
	})
	if err != nil {
		http.Error(w, "unavailable", 503)
		return
	}
	w.WriteHeader(204)
}

type leased struct {
	Job     api.Job
	Worker  string
	Expires int64
	Started int64
}

func (b *Bridge) Pull(w http.ResponseWriter, r *http.Request) {
	query := r.URL.Query()
	n, err := strconv.Atoi(query.Get("max_batch"))
	tier := workerTier(r)
	if err != nil || n < 1 || n > 8 || tier == "" || query.Get("queue") != tier {
		http.Error(w, "invalid queue or batch size", 400)
		return
	}
	ch, err := b.B.Channel()
	if err != nil {
		http.Error(w, "queue unavailable", 503)
		return
	}
	defer ch.Close() // Return unmatched deliveries to RabbitMQ.
	ctx := r.Context()
	jobs := []api.Job{}
	deadline := time.Now().Add(25 * time.Millisecond)
	for len(jobs) < n && time.Now().Before(deadline) {
		d, ok, err := ch.Get(tier, false)
		if err != nil {
			http.Error(w, "queue unavailable", 503)
			return
		}
		if !ok {
			if len(jobs) == 0 {
				break
			}
			time.Sleep(time.Millisecond * 2)
			continue
		}
		var j api.Job
		if json.Unmarshal(d.Body, &j) != nil || len(j.ID) != 32 || j.Tier != tier {
			d.Reject(false)
			continue
		}
		if len(jobs) > 0 && (j.Model != jobs[0].Model || j.Version != jobs[0].Version || len(j.Inputs) != len(jobs[0].Inputs)) {
			break
		}
		added, err := b.claim(ctx, &j, r.Header.Get("X-Worker-ID"))
		if err != nil {
			http.Error(w, "lease unavailable", 503)
			return
		}
		if err = d.Ack(false); err != nil {
			http.Error(w, "ack failed", 503)
			return
		}
		if added {
			jobs = append(jobs, j)
		}
	}
	w.Header().Set("Content-Type", "application/json")
	json.NewEncoder(w).Encode(jobs)
}
func (b *Bridge) claim(ctx context.Context, j *api.Job, worker string) (bool, error) {
	b.mu.Lock()
	defer b.mu.Unlock()
	c := b.B.Cache
	// Redelivery after an interrupted ACK must not create a second live lease.
	state, err := c.Get(ctx, "job:"+j.ID).Result()
	if err == redis.Nil {
		return false, nil
	}
	if err != nil || state != `{"status":"queued"}` {
		return false, err
	}
	j.Lease = uuid.NewString()
	now := time.Now()
	l := leased{*j, worker, now.Add(30 * time.Second).UnixMilli(), now.UnixMilli()}
	raw, _ := json.Marshal(l)
	_, err = c.TxPipelined(ctx, func(p redis.Pipeliner) error {
		p.HSet(ctx, "leases", j.ID, raw)
		p.ZAdd(ctx, "inflight_leases", redis.Z{Member: j.ID, Score: float64(l.Expires)})
		p.Set(ctx, "job:"+j.ID, `{"status":"processing"}`, 24*time.Hour)
		return nil
	})
	return err == nil, err
}

type output struct {
	ID     string          `json:"job_id"`
	Lease  string          `json:"lease"`
	Failed bool            `json:"failed"`
	Result json.RawMessage `json:"result"`
}

// Bound renewals so a wedged inference thread cannot hold jobs forever.
func (l *leased) renew(now int64, worker string, o output) bool {
	if worker != l.Worker || o.Lease != l.Job.Lease || o.ID != l.Job.ID || now >= l.Expires {
		return false
	}
	l.Expires = min(now+30000, l.Started+900000)
	return l.Expires > now
}

// Reject malformed batches before any individual lease can be changed.
func readBatch(w http.ResponseWriter, r *http.Request, limit int64) []output {
	var batch []output
	d := json.NewDecoder(http.MaxBytesReader(w, r.Body, limit))
	if d.Decode(&batch) != nil || d.Decode(new(any)) != io.EOF || len(batch) < 1 || len(batch) > 8 {
		http.Error(w, "bad batch", 400)
		return nil
	}
	seen := make(map[string]bool, len(batch))
	for _, o := range batch {
		if len(o.ID) != 32 || o.Lease == "" || seen[o.ID] {
			http.Error(w, "invalid or repeated lease", 400)
			return nil
		}
		seen[o.ID] = true
	}
	return batch
}

func (b *Bridge) Renew(w http.ResponseWriter, r *http.Request) {
	batch := readBatch(w, r, 8192)
	if batch == nil {
		return
	}
	b.mu.Lock()
	defer b.mu.Unlock()
	ctx := r.Context()
	c := b.B.Cache
	pipe := c.TxPipeline()
	for _, o := range batch {
		raw, err := c.HGet(ctx, "leases", o.ID).Bytes()
		var l leased
		if err != nil && err != redis.Nil {
			http.Error(w, "unavailable", 503)
			return
		}
		if json.Unmarshal(raw, &l) != nil || !l.renew(time.Now().UnixMilli(), r.Header.Get("X-Worker-ID"), o) {
			http.Error(w, "stale lease", 409)
			return
		}
		data, _ := json.Marshal(l)
		pipe.HSet(ctx, "leases", o.ID, data)
		pipe.ZAdd(ctx, "inflight_leases", redis.Z{Member: o.ID, Score: float64(l.Expires)})
	}
	if _, err := pipe.Exec(ctx); err != nil {
		http.Error(w, "unavailable", 503)
		return
	}
	w.WriteHeader(204)
}

func (b *Bridge) Complete(w http.ResponseWriter, r *http.Request) {
	batch := readBatch(w, r, 4<<20)
	if batch == nil {
		return
	}
	for _, o := range batch {
		if !o.Failed && (len(o.Result) == 0 || string(o.Result) == "null") {
			http.Error(w, "invalid result", 400)
			return
		}
	}
	for _, o := range batch {
		if err := b.finish(r.Context(), o, r.Header.Get("X-Worker-ID")); err != nil {
			http.Error(w, "stale or unavailable lease", 409)
			return
		}
	}
	w.WriteHeader(204)
}

func (b *Bridge) finish(ctx context.Context, o output, worker string) error {
	b.mu.Lock()
	defer b.mu.Unlock()
	c := b.B.Cache
	raw, err := c.HGet(ctx, "leases", o.ID).Bytes()
	if err != nil {
		return err
	}
	var l leased
	if err = json.Unmarshal(raw, &l); err != nil {
		return err
	}
	expired := time.Now().UnixMilli() >= l.Expires
	if worker == "" {
		if !expired {
			return nil
		}
	} else if expired || l.Worker != worker || l.Job.Lease != o.Lease {
		return fmt.Errorf("stale lease")
	}
	j := l.Job
	j.Lease = ""
	status := "completed"
	if expired || o.Failed {
		dead := j.Attempt >= 3
		if !dead {
			j.Attempt++
		}
		// Preserve the old lease until RabbitMQ confirms the new delivery.
		if err = b.B.Retry(ctx, j, dead); err != nil {
			return err
		}
		status = "queued"
		if dead {
			status = "failed"
		}
	}
	_, err = c.TxPipelined(ctx, func(p redis.Pipeliner) error {
		p.HDel(ctx, "leases", j.ID)
		p.ZRem(ctx, "inflight_leases", j.ID)
		if status == "queued" {
			p.Set(ctx, "job:"+j.ID, `{"status":"queued"}`, 24*time.Hour)
			return nil
		}
		value := map[string]any{"status": status}
		if status == "completed" {
			value["result"] = o.Result
		}
		data, _ := json.Marshal(value)
		p.Set(ctx, "job:"+j.ID, data, 300*time.Second)
		p.Set(ctx, "result:"+j.ID, data, 300*time.Second)
		p.Publish(ctx, "result:"+j.ID, data)
		if j.Version == "" {
			return nil
		}
		metric, _ := json.Marshal(map[string]any{"id": j.ID, "version": j.Version, "user_id": j.User, "worker": l.Worker, "created": j.Created, "finished": time.Now().UnixMilli(), "status": status})
		p.RPush(ctx, "metrics", metric)
		return nil
	})
	return err
}
func (b *Bridge) Sweep(ctx context.Context) error {
	ids, err := b.B.Cache.ZRangeByScore(ctx, "inflight_leases", &redis.ZRangeBy{Min: "-inf", Max: strconv.FormatInt(time.Now().UnixMilli(), 10), Count: 100}).Result()
	if err != nil {
		return err
	}
	for _, id := range ids {
		if err = b.finish(ctx, output{ID: id}, ""); err != nil && err != redis.Nil {
			return err
		}
	}
	return nil
}
