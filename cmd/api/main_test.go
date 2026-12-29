package main

import (
	"context"
	"encoding/json"
	"fmt"
	"net/http"
	"net/http/httptest"
	"net/url"
	"os"
	"os/exec"
	"strings"
	"testing"
	"time"

	"github.com/redis/go-redis/v9"
	"ml-inference/internal/api"
	"ml-inference/internal/broker"
	"ml-inference/internal/leases"
	"ml-inference/internal/registry"
)

// This test creates jobs, accounts and dead letters only in tests/run.py's stack.
func TestIsolatedPlatform(t *testing.T) {
	if os.Getenv("ISOLATED_STACK") != "1" {
		t.Skip("run tests/run.py")
	}
	ctx := context.Background()
	cache := redis.NewClient(&redis.Options{Addr: os.Getenv("REDIS_ADDR")})
	defer cache.Close()
	objects := httptest.NewServer(http.HandlerFunc(func(w http.ResponseWriter, r *http.Request) {
		if r.Header.Get("Authorization") == "" {
			t.Error("unsigned storage operation")
		}
		switch r.Method {
		case "HEAD":
			w.Header().Set("Content-Length", "96")
			w.Header().Set("ETag", `"fixture"`)
		case "PUT":
			if r.Header.Get("X-Amz-Copy-Source-If-Match") != `"fixture"` || !strings.Contains(r.Header.Get("X-Amz-Copy-Source"), "uploads/") {
				t.Error("unsafe object copy")
			}
			fmt.Fprint(w, "<CopyObjectResult><ETag>fixture</ETag></CopyObjectResult>")
		case "DELETE":
			w.WriteHeader(204)
		default:
			t.Errorf("unexpected storage operation %s", r.Method)
			w.WriteHeader(400)
		}
	}))
	defer objects.Close()
	t.Setenv("R2_ENABLED", "true")
	t.Setenv("R2_ENDPOINT", objects.URL)
	t.Setenv("R2_MONTHLY_A", "2")
	t.Setenv("R2_MONTHLY_B", "2")
	s, err := registry.Open(ctx, cache)
	if err != nil {
		t.Fatal(err)
	}
	defer s.DB.Close()
	b, err := broker.Open(cache, s)
	if err != nil {
		t.Fatal(err)
	}
	defer b.Close()
	bridge := &leases.Bridge{B: b}
	public, metrics := routes(b, bridge)
	owner, other := os.Getenv("API_KEY"), "other"
	_, err = s.DB.Exec(ctx, `WITH u AS (INSERT INTO users(email,password_hash) VALUES ('other@example.org','!') RETURNING id)
 INSERT INTO api_keys(user_id,key_hash,rate_limit_rpm) SELECT id,sha256('other'::bytea),1 FROM u`)
	if err != nil {
		t.Fatal(err)
	}
	call := func(t *testing.T, who, method, path, body string, code int) string {
		t.Helper()
		req := httptest.NewRequest(method, path, strings.NewReader(body))
		if strings.HasPrefix(path, "/internal/") {
			req.Header.Set("X-Worker-ID", who)
			if who != "" {
				req.Header.Set("X-Worker-Secret", os.Getenv("WORKER_SECRET"))
			}
		} else if who != "" {
			req.Header.Set("Authorization", "Bearer "+who)
		}
		rec := httptest.NewRecorder()
		public.ServeHTTP(rec, req)
		if rec.Code != code {
			t.Fatalf("%s got %d want %d: %s", path, rec.Code, code, rec.Body)
		}
		if code == 429 && strings.HasSuffix(path, "/predict") && rec.Header().Get("Retry-After") == "" {
			t.Fatal("missing retry interval")
		}
		return rec.Body.String()
	}
	const predict = "/v1/models/alice/math/predict"
	const body = `{"inputs":[2,4]}`
	const create = `{"slug":"alice/math","framework":"onnx","hardware_tier":"gpu.t4","filenames":["model.onnx"],"input_width":2}`
	const pull = "/internal/jobs/pull?queue=gpu.t4&max_batch=8"
	const complete = "/internal/jobs/complete"
	const renew = "/internal/jobs/renew"
	var model struct {
		ID      string
		Uploads map[string]string
	}
	signed := func(t *testing.T, raw string) {
		u, err := url.Parse(raw)
		if err != nil || !strings.HasPrefix(raw, objects.URL+"/fixture/") || u.Query().Get("X-Amz-Signature") == "" || u.Query().Get("X-Amz-Expires") != "600" {
			t.Fatal("expected local signed URL with 10 minute TTL")
		}
	}
	t.Run("RegistryAndVisibility", func(t *testing.T) {
		call(t, "", "GET", "/v1/models", "", 401)
		call(t, "invalid", "GET", "/v1/models", "", 401)
		if err := json.Unmarshal([]byte(call(t, owner, "POST", "/v1/models", create, 201)), &model); err != nil {
			t.Fatal(err)
		}
		signed(t, model.Uploads["model.onnx"])
		call(t, owner, "POST", predict, body, 404)
		path := "/v1/models/" + model.ID + "/finalize"
		call(t, other, "POST", path, "", 404)
		call(t, other, "POST", "/v1/models", create, 409)
		call(t, owner, "POST", path, "", 200)
		call(t, owner, "POST", path, "", 404)
		call(t, owner, "POST", "/v1/models", create, 429)
		if !strings.Contains(call(t, owner, "GET", "/v1/models", "", 200), model.ID) {
			t.Error("owner missing model")
		}
		if strings.Contains(call(t, other, "GET", "/v1/models", "", 200), model.ID) {
			t.Error("private model exposed")
		}
		call(t, other, "POST", predict, body, 404)
		call(t, other, "POST", predict, body, 429)
		call(t, owner, "POST", predict, `{"inputs":[1]}`, 400)
		download := "/internal/models/" + model.ID
		call(t, "", "GET", download, "", 401)
		var urls map[string]string
		if err := json.Unmarshal([]byte(call(t, "worker", "GET", download, "", 200)), &urls); err != nil {
			t.Fatal(err)
		}
		signed(t, urls["model.onnx"])
		call(t, "worker", "GET", download, "", 429)
	})
	t.Setenv("REQUIRE_ONLINE_WORKER", "true")
	call(t, owner, "POST", predict, body, 429)
	call(t, owner, "POST", "/v1/models/demo/mean/predict", body, 429)
	call(t, "local", "POST", "/internal/workers/heartbeat", "{}", 400)
	call(t, "worker", "POST", "/internal/workers/heartbeat", `{"compute":42,"memory":10}`, 204)
	enqueue := func(t *testing.T) string {
		var j api.Job
		if json.Unmarshal([]byte(call(t, owner, "POST", predict, body, 202)), &j) != nil || len(j.ID) != 32 {
			t.Fatal("missing job id")
		}
		return j.ID
	}
	take := func(t *testing.T, id string, attempt int) api.Job {
		var jobs []api.Job
		if err := json.Unmarshal([]byte(call(t, "worker", "POST", pull, "", 200)), &jobs); err != nil || len(jobs) != 1 {
			t.Fatal("expected one delivery", err)
		}
		j := jobs[0]
		if j.ID != id || j.Lease == "" || j.Version != model.ID || j.Attempt != attempt {
			t.Fatal("unexpected lease", j)
		}
		return j
	}
	output := func(j api.Job, failed bool) string {
		return fmt.Sprintf(`[{"job_id":%q,"lease":%q,"result":[4,8],"failed":%t}]`, j.ID, j.Lease, failed)
	}
	t.Run("Completion", func(t *testing.T) {
		id := enqueue(t)
		j := take(t, id, 0)
		result := output(j, false)
		call(t, other, "GET", "/v1/jobs/"+id, "", 404)
		call(t, "other", "POST", renew, result, 409)
		call(t, "worker", "POST", renew, result, 204)
		call(t, "other", "POST", complete, result, 409)
		call(t, "worker", "POST", complete, result, 204)
		call(t, "worker", "POST", complete, result, 409)
		if !strings.Contains(call(t, owner, "GET", "/v1/jobs/"+id, "", 200), "[4,8]") {
			t.Fatal("wrong result")
		}
		if ttl := cache.TTL(ctx, "result:"+id).Val(); ttl < 295*time.Second || ttl > 300*time.Second {
			t.Fatal(ttl)
		}
	})
	t.Run("ExpiryRetryAndDeadLetter", func(t *testing.T) {
		id := enqueue(t)
		j := take(t, id, 0)
		raw, err := cache.HGet(ctx, "leases", id).Bytes()
		if err != nil {
			t.Fatal(err)
		}
		var lease map[string]json.RawMessage
		if err = json.Unmarshal(raw, &lease); err != nil {
			t.Fatal(err)
		}
		lease["Expires"] = json.RawMessage("1")
		raw, _ = json.Marshal(lease)
		cache.HSet(ctx, "leases", id, raw)
		cache.ZAdd(ctx, "inflight_leases", redis.Z{Member: id, Score: 1})
		if err = bridge.Sweep(ctx); err != nil {
			t.Fatal(err)
		}
		for attempt := 1; attempt <= 3; attempt++ {
			next := take(t, id, attempt)
			call(t, "worker", "POST", complete, output(j, false), 409)
			call(t, "worker", "POST", complete, output(next, true), 204)
			j = next
		}
		if !strings.Contains(call(t, owner, "GET", "/v1/jobs/"+id, "", 200), "failed") {
			t.Fatal("missing failure")
		}
		ch, err := b.Channel()
		if err != nil {
			t.Fatal(err)
		}
		defer ch.Close()
		d, ok, err := ch.Get("inference.dlq", true)
		if err != nil || !ok || d.MessageId != id {
			t.Fatal("missing dead letter", err)
		}
		if cache.ZCard(ctx, "inflight_leases").Val() != 0 {
			t.Fatal("leaked lease")
		}
	})
	t.Run("MetricsAndAnalytics", func(t *testing.T) {
		if err := s.Flush(ctx, false); err != nil || cache.LLen(ctx, "metrics").Val() != 2 {
			t.Fatal("premature flush", err)
		}
		first, err := cache.LIndex(ctx, "metrics", 0).Result()
		if err != nil {
			t.Fatal(err)
		}
		if err := s.Flush(ctx, true); err != nil || cache.LLen(ctx, "metrics").Val() != 0 {
			t.Fatal("flush failed", err)
		}
		// A process can die after SQL commit but before trimming Redis.
		// Replaying a full buffer must not duplicate persisted records.
		for i := 0; i < 50; i++ {
			if err := cache.RPush(ctx, "metrics", first).Err(); err != nil {
				t.Fatal(err)
			}
		}
		if err := s.Flush(ctx, false); err != nil || cache.LLen(ctx, "metrics").Val() != 0 {
			t.Fatal("automatic flush failed", err)
		}
		if err := cache.RPush(ctx, "metrics", "invalid-json").Err(); err != nil {
			t.Fatal(err)
		}
		if err := s.Flush(ctx, true); err == nil || cache.LLen(ctx, "metrics").Val() != 1 {
			t.Fatal("discarded uncommitted metric")
		}
		cache.Del(ctx, "metrics")
		var n int
		if err := s.DB.QueryRow(ctx, "SELECT count(*) FROM inference_jobs WHERE model_version_id=$1", model.ID).Scan(&n); err != nil || n != 2 {
			t.Fatal(n, err)
		}
		call(t, other, "GET", "/v1/models/alice/math/analytics", "", 404)
		call(t, owner, "GET", "/v1/models/alice/math/analytics", "", 200)
		call(t, "", "GET", "/metrics", "", 404)
		w := httptest.NewRecorder()
		metrics.ServeHTTP(w, httptest.NewRequest("GET", "/metrics", nil))
		for _, sample := range []string{`inference_workers{tier="gpu.t4"} 1`, `inference_gpu_percent{resource="compute",worker="worker"} 42`, `inference_r2_reserved{class="A"} 2`, "inference_leases 0", "inference_prediction_seconds_count"} {
			if !strings.Contains(w.Body.String(), sample) {
				t.Errorf("missing metric %s", sample)
			}
		}
	})

	t.Run("RemoteCPU", func(t *testing.T) {
		const path = "/v1/models/demo/cpu-double/predict"
		const cpuPull = "/internal/jobs/pull?queue=cpu.remote&max_batch=8"
		call(t, "worker", "POST", cpuPull, "", 400)
		t.Setenv("REQUIRE_ONLINE_WORKER", "true")
		// A GPU heartbeat must not make cpu.remote available.
		call(t, owner, "POST", path, body, 429)
		t.Setenv("REQUIRE_ONLINE_WORKER", "false")
		server := httptest.NewServer(public)
		defer server.Close()
		cmd := exec.Command(os.Getenv("TEST_PYTHON"), "-c",
			"import runpy;runpy.run_path('tests/cpu_relay.py',run_name='__main__')", server.URL)
		cmd.Dir = "../.."
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("CPU inference: %v %s", err, out)
		}
		w := httptest.NewRecorder()
		metrics.ServeHTTP(w, httptest.NewRequest("GET", "/metrics", nil))
		for _, sample := range []string{`inference_workers{tier="cpu.remote"} 1`, `inference_queue_ready{queue="cpu.remote"} 0`, "inference_leases 0"} {
			if !strings.Contains(w.Body.String(), sample) {
				t.Errorf("missing metric %s", sample)
			}
		}
		// Verify a registered CPU model uses the same registry and queue contract.
		t.Setenv("R2_MONTHLY_A", "4")
		t.Setenv("R2_MONTHLY_B", "4")
		registration := strings.NewReplacer("gpu.t4", "cpu.remote", "alice/math", "alice/cpu").Replace(create)
		registration = strings.Replace(registration, `"input_width":2`, `"input_width":2,"input_schema":{"fields":[{"name":"price","type":"number","minimum":0,"example":2},{"name":"count","type":"integer","default":4,"example":4}]}`, 1)
		var cpu struct{ ID string }
		if err := json.Unmarshal([]byte(call(t, owner, "POST", "/v1/models", registration, 201)), &cpu); err != nil {
			t.Fatal(err)
		}
		call(t, owner, "POST", "/v1/models/"+cpu.ID+"/finalize", "", 200)
		t.Setenv("REQUIRE_ONLINE_WORKER", "true")
		const schema = "/v1/models/alice/cpu/schema"
		call(t, other, "GET", schema, "", 404)
		if got := call(t, owner, "GET", schema, "", 200); !strings.Contains(got, `"required":["price"]`) || !strings.Contains(got, cpu.ID) {
			t.Fatal(got)
		}
		const prediction = "/v1/models/alice/cpu/predict"
		call(t, owner, "POST", prediction, body, 400)
		if got := call(t, owner, "POST", prediction, `{"inputs":{"price":-1}}`, 400); !strings.Contains(got, "inputs.price") {
			t.Fatal(got)
		}
		call(t, owner, "POST", prediction, `{"inputs":{"price":2}}`, 202)
		if strings.TrimSpace(call(t, "worker", "POST", pull, "", 200)) != "[]" {
			t.Fatal("T4 received CPU job")
		}
		req := httptest.NewRequest("POST", cpuPull, nil)
		req.Header.Set("X-Worker-Tier", "cpu.remote")
		req.Header.Set("X-Worker-ID", "cpu")
		req.Header.Set("X-Worker-Secret", os.Getenv("WORKER_SECRET"))
		w = httptest.NewRecorder()
		public.ServeHTTP(w, req)
		var jobs []api.Job
		if json.Unmarshal(w.Body.Bytes(), &jobs) != nil || len(jobs) != 1 || jobs[0].Tier != "cpu.remote" || jobs[0].Version != cpu.ID || jobs[0].Framework != "onnx" || len(jobs[0].Inputs) != 2 || jobs[0].Inputs[0] != 2 || jobs[0].Inputs[1] != 4 {
			t.Fatal("wrong CPU delivery")
		}
		call(t, "cpu", "POST", complete, output(jobs[0], false), 204)
	})

	t.Run("LocalRuntimeRoutingAndVersionSchema", func(t *testing.T) {
		t.Setenv("R2_MONTHLY_A", "30")
		t.Setenv("R2_MONTHLY_B", "30")
		const createLocal = `{"slug":"alice/sentiment","framework":"transformers","hardware_tier":"cpu.local","is_public":true,"filenames":["config.json","model.safetensors","tokenizer.json"],"input_schema":{"fields":[{"name":"sentence","type":"text","max_length":10,"example":"hello"}]}}`
		const schema = "/v1/models/alice/sentiment/schema"
		const predict = "/v1/models/alice/sentiment/predict"
		publish := func(body string) string {
			var registered struct{ ID string }
			if err := json.Unmarshal([]byte(call(t, owner, "POST", "/v1/models", body, 201)), &registered); err != nil {
				t.Fatal(err)
			}
			call(t, owner, "POST", "/v1/models/"+registered.ID+"/finalize", "", 200)
			return registered.ID
		}
		first := publish(createLocal)
		if data := call(t, other, "GET", schema, "", 200); !strings.Contains(data, first) {
			t.Fatal(data)
		}
		const input = `{"inputs":{"sentence":"hello"}}`
		t.Setenv("REQUIRE_ONLINE_WORKER", "true")
		call(t, owner, "POST", predict, input, 429)
		t.Setenv("REQUIRE_ONLINE_WORKER", "false")
		call(t, owner, "POST", predict, input, 202)
		next := publish(strings.Replace(createLocal, "sentence", "message", 1))
		if data := call(t, other, "GET", schema, "", 200); !strings.Contains(data, next) || !strings.Contains(data, "message") {
			t.Fatal(data)
		}
		call(t, owner, "POST", predict, input, 400)
		ch, err := b.Channel()
		if err != nil {
			t.Fatal(err)
		}
		defer ch.Close()
		delivery, ok, err := ch.Get("cpu.local.transformers", true)
		var job api.Job
		if err != nil || !ok || json.Unmarshal(delivery.Body, &job) != nil || job.Version != first || job.Payload != "hello" || job.InputKind != "text" || job.Framework != "transformers" {
			t.Fatal("invalid local delivery", err)
		}
	})
}
