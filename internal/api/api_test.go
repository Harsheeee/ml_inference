package api

import (
	"context"
	"encoding/json"
	"net/http/httptest"
	"strings"
	"testing"

	"github.com/jackc/pgx/v5"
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

type unavailable struct{ fake }

func (f *unavailable) Lookup(context.Context, string) (json.RawMessage, error) {
	return nil, context.Canceled
}
func (f *unavailable) Wait(context.Context, string) (json.RawMessage, error) {
	return nil, context.DeadlineExceeded
}

func TestPublicFailuresAndLimits(t *testing.T) {
	const predict = "/v1/models/user/fixture/predict"
	const body = `{"inputs":[1]}`
	backend := new(unavailable)
	handler := Handler(backend)
	for _, tc := range []struct {
		name, method, path, body string
		err                      error
		code                     int
	}{
		{"duplicate inputs", "POST", predict, `{"inputs":[1],"inputs":[2]}`, nil, 400},
		{"duplicate names", "POST", predict, `{"inputs":{"a":1,"\u0061":2}}`, nil, 400},
		{"oversized", "POST", predict, strings.Repeat(" ", 65536) + body, nil, 400},
		{"float overflow", "POST", predict, `{"inputs":[1e100]}`, nil, 400},
		{"unknown field", "POST", predict, `{"inputs":[1],"user_id":"other"}`, nil, 400},
		{"max width", "POST", predict, `{"inputs":[` + strings.Repeat("0,", 4095) + "0]}", nil, 202},
		{"width overflow", "POST", predict, `{"inputs":[` + strings.Repeat("0,", 4096) + "0]}", nil, 400},
		{"malformed id", "GET", "/v1/jobs/" + strings.Repeat("x", 32), "", nil, 404},
		{"missing model", "POST", predict, body, pgx.ErrNoRows, 404},
		{"publish failure", "POST", predict, body, context.Canceled, 503},
		{"store failure", "GET", "/v1/jobs/" + strings.Repeat("0", 32), "", nil, 503},
		{"sync timeout", "POST", predict + "?sync=true", body, nil, 202},
	} {
		t.Run(tc.name, func(t *testing.T) {
			backend.err = tc.err
			backend.job = Job{}
			w := httptest.NewRecorder()
			handler.ServeHTTP(w, httptest.NewRequest(tc.method, tc.path, strings.NewReader(tc.body)))
			if w.Code != tc.code {
				t.Fatalf("%d: %s", w.Code, w.Body)
			}
			if tc.code == 400 && backend.job.ID != "" {
				t.Fatal("rejected input reached queue")
			}
			if tc.code == 202 && (len(backend.job.ID) != 32 || !strings.Contains(w.Body.String(), backend.job.ID)) {
				t.Fatal("missing pollable id")
			}
		})
	}
}
