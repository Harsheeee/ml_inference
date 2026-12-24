package monitor

import (
	"net/http"
	"net/http/httptest"
	"testing"

	"ml-inference/internal/broker"
)

func TestPrivateScrapeAndUnavailableBroker(t *testing.T) {
	b := &broker.Broker{}
	b.Close()
	public, metrics := Handlers(b, http.NotFoundHandler())
	for _, tc := range []struct {
		handler      http.Handler
		method, path string
		code         int
	}{
		{public, "GET", "/metrics", 404},
		{metrics, "GET", "/v1/models", 404},
		{metrics, "POST", "/metrics", 405},
		{metrics, "GET", "/metrics", 503},
	} {
		w := httptest.NewRecorder()
		tc.handler.ServeHTTP(w, httptest.NewRequest(tc.method, tc.path, nil))
		if w.Code != tc.code {
			t.Errorf("%s %s: %d", tc.method, tc.path, w.Code)
		}
	}
}
