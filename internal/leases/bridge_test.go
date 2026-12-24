package leases

import (
	"net/http"
	"net/http/httptest"
	"strings"
	"testing"
)

func TestAuth(t *testing.T) {
	handler := Auth("correct", http.HandlerFunc(func(w http.ResponseWriter, _ *http.Request) { w.WriteHeader(204) }))
	for _, tc := range []struct {
		secret, worker string
		code           int
	}{
		{"", "", 401}, {"incorrect", "gpu", 401}, {"correct", "", 400}, {"correct", "gpu", 204},
	} {
		req := httptest.NewRequest(http.MethodPost, "/internal/jobs/pull", nil)
		req.Header.Set("X-Worker-ID", tc.worker)
		req.Header.Set("X-Worker-Secret", tc.secret)
		w := httptest.NewRecorder()
		handler.ServeHTTP(w, req)
		if w.Code != tc.code {
			t.Errorf("got %d, want %d", w.Code, tc.code)
		}
	}
}
func TestInvalidPull(t *testing.T) {
	for _, query := range []string{"queue=gpu.small&max_batch=8", "queue=gpu.t4&max_batch=0", "queue=gpu.t4&max_batch=9", "queue=inference.dlq&max_batch=1"} {
		w := httptest.NewRecorder()
		new(Bridge).Pull(w, httptest.NewRequest("POST", "/internal/jobs/pull?"+query, nil))
		if w.Code != 400 {
			t.Error(query)
		}
	}
}

func TestRenew(t *testing.T) {
	var l leased
	l.Job.ID = "job"
	l.Job.Lease = "token"
	l.Worker = "w"
	l.Started = 100
	l.Expires = 30100
	o := output{ID: "job", Lease: "token"}
	if l.renew(200, "wrong", o) || l.renew(200, "w", output{ID: "job", Lease: "old"}) || l.renew(30100, "w", o) {
		t.Fatal("invalid renewal")
	}
	if !l.renew(25000, "w", o) || l.Expires != 55000 {
		t.Fatal("failed to extend")
	}
	l.Expires = 900000
	if !l.renew(899999, "w", o) || l.Expires != 900100 || l.renew(900100, "w", o) {
		t.Fatal("renewal cap failed")
	}
}

func TestInvalidBatch(t *testing.T) {
	one := `{"job_id":"aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa","lease":"a","result":[3]}`
	for _, body := range []string{"", "[]", "null", "[{}]", "[" + one + "," + one + "]", "[" + one + "]{}", "[" + strings.Repeat(one+",", 8) + one + "]"} {
		for _, handler := range []http.HandlerFunc{new(Bridge).Complete, new(Bridge).Renew} {
			w := httptest.NewRecorder()
			handler(w, httptest.NewRequest("POST", "/", strings.NewReader(body)))
			if w.Code != 400 {
				t.Errorf("expected 400 for %s, got %d", body, w.Code)
			}
		}
	}
}
