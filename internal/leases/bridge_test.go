package leases

import (
	"net/http"
	"net/http/httptest"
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
