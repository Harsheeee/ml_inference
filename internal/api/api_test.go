package api

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"
)

type fake struct {
	job Job
	err error
}

func (f *fake) Submit(_ context.Context, j Job) error { f.job = j; return f.err }
func (f *fake) Lookup(_ context.Context, id string) (json.RawMessage, error) {
	if f.job.ID == id {
		return json.RawMessage(`{"status":"completed","result":2}`), nil
	}
	return nil, nil
}
func (f *fake) Wait(ctx context.Context, id string) (json.RawMessage, error) {
	return f.Lookup(ctx, id)
}
func TestFlow(t *testing.T) {
	f := &fake{}
	h := Handler(f)
	path := "/v1/models/demo/mean/predict"
	call := func(method, url, key, body string, code int) string {
		t.Helper()
		r := httptest.NewRequest(method, url, strings.NewReader(body))
		r.Header.Set("Authorization", "Bearer "+key)
		w := httptest.NewRecorder()
		h.ServeHTTP(w, r)
		if code == 429 && w.Header().Get("Retry-After") == "" {
			t.Fatal("missing Retry-After")
		}
		if w.Code != code {
			t.Fatalf("got %d, expected %d: %s", w.Code, code, w.Body)
		}
		return w.Body.String()
	}
	body := `{"inputs":[1,3]}`

	for _, bad := range []string{`{}`, `{"inputs":[null]}`, `{"inputs":[]}`, body + body, `{"inputs":["bad"]}`} {
		call("POST", path, "test", bad, 400)
	}
	if f.job.ID != "" {
		t.Fatal("invalid job queued")
	}
	out := call("POST", path, "test", body, 202)
	if len(f.job.ID) != 32 || !strings.Contains(out, f.job.ID) || f.job.Model != "demo/mean" {
		t.Fatal(out)
	}
	call("GET", "/v1/jobs/"+f.job.ID, "test", "", 200)
	call("GET", "/v1/jobs/"+strings.Repeat("0", 32), "test", "", 404)
	call("POST", path+"?sync=true", "test", body, 200)
	f.err = ErrInput
	call("POST", path, "test", body, 400)
	f.err = ErrBusy
	call("POST", path, "test", body, 429)
}

func TestDigitsWidth(t *testing.T) {
	f := &fake{}
	for _, width := range []int{63, 65, 64} {
		body := `{"inputs":[` + strings.Repeat("0,", width-1) + "0]}"
		w := httptest.NewRecorder()
		Handler(f).ServeHTTP(w, httptest.NewRequest("POST", "/v1/models/demo/digits/predict", strings.NewReader(body)))
		if width == 64 {
			if w.Code != 202 || len(f.job.Inputs) != 64 {
				t.Fatal("valid image rejected")
			}
		} else if w.Code != 400 || f.job.ID != "" {
			t.Fatal("invalid image admitted")
		}
	}
}
