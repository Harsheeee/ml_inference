package api

import (
	"bytes"
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"io"
	"net/http"
	"time"

	"github.com/jackc/pgx/v5"
)

type Job struct {
	User      string         `json:"user_id"`
	Version   string         `json:"version_id"`
	Tier      string         `json:"tier"`
	VRAM      int            `json:"vram_mb_estimate"`
	Created   int64          `json:"created_ms"`
	Attempt   int            `json:"attempt"`
	Lease     string         `json:"lease,omitempty"`
	ID        string         `json:"job_id"`
	Model     string         `json:"model"`
	Framework string         `json:"framework,omitempty"`
	Named     map[string]any `json:"-"`
	Payload   string         `json:"payload,omitempty"`
	InputKind string         `json:"input_kind,omitempty"`
	Inputs    []float32      `json:"inputs"`
}

var ErrInput = errors.New("invalid inputs")
var ErrBusy = errors.New("queue full or rate limited")

type Backend interface {
	Submit(context.Context, Job) error
	Wait(context.Context, string) (json.RawMessage, error)
	Lookup(context.Context, string) (json.RawMessage, error)
}

func respond(w http.ResponseWriter, code int, value any) {
	w.Header().Set("Content-Type", "application/json")
	w.WriteHeader(code)
	json.NewEncoder(w).Encode(value)
}

// Read exactly one inputs property. Duplicate feature names are ambiguous,
// including names with different JSON escapes that decode to the same key.
func decodeInputs(body io.Reader) ([]float32, map[string]any, error) {
	d := json.NewDecoder(body)
	start, err := d.Token()
	if err != nil || start != json.Delim('{') {
		return nil, nil, ErrInput
	}
	name, err := d.Token()
	var raw json.RawMessage
	if err != nil || name != "inputs" || d.Decode(&raw) != nil || d.More() {
		return nil, nil, ErrInput
	}
	if end, err := d.Token(); err != nil || end != json.Delim('}') || d.Decode(new(any)) != io.EOF {
		return nil, nil, ErrInput
	}
	if raw[0] == '{' {
		named := map[string]any{}
		fields := json.NewDecoder(bytes.NewReader(raw))
		_, _ = fields.Token()
		for fields.More() {
			token, err := fields.Token()
			key, ok := token.(string)
			if err != nil || !ok || len(named) >= 128 {
				return nil, nil, ErrInput
			}
			if _, exists := named[key]; exists {
				return nil, nil, errors.New("duplicate input field")
			}
			var value any
			if fields.Decode(&value) != nil {
				return nil, nil, ErrInput
			}
			named[key] = value
		}
		return nil, named, nil
	}
	var numbers []*float32
	if json.Unmarshal(raw, &numbers) != nil || len(numbers) == 0 || len(numbers) > 4096 {
		return nil, nil, errors.New("expected 1-4096 numeric inputs")
	}
	values := make([]float32, len(numbers))
	for i, n := range numbers {
		if n == nil {
			return nil, nil, errors.New("null input")
		}
		values[i] = *n
	}
	return values, nil, nil
}

func Handler(b Backend) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/models/{owner}/{slug}/predict", func(w http.ResponseWriter, r *http.Request) {
		inputs, named, err := decodeInputs(http.MaxBytesReader(w, r.Body, 65536))
		if err != nil {
			http.Error(w, err.Error(), 400)
			return
		}
		var id [16]byte
		if _, err := rand.Read(id[:]); err != nil {
			http.Error(w, "ID generation failed", 500)
			return
		}
		job := Job{ID: hex.EncodeToString(id[:]), Model: r.PathValue("owner") + "/" + r.PathValue("slug"), Inputs: inputs, Named: named, Created: time.Now().UnixMilli()}
		if job.Model == "demo/digits" && len(inputs) != 64 {
			http.Error(w, "expected 64 normalized pixels", 400)
			return
		}
		err = b.Submit(r.Context(), job)
		if errors.Is(err, pgx.ErrNoRows) {
			http.NotFound(w, r)
			return
		}
		if errors.Is(err, ErrInput) {
			respond(w, 400, map[string]string{"error": err.Error(), "schema": "/v1/models/" + job.Model + "/schema"})
			return
		}
		if errors.Is(err, ErrBusy) {
			w.Header().Set("Retry-After", "5")
			http.Error(w, "retry later", 429)
			return
		}
		if err != nil {
			http.Error(w, "queue unavailable", 503)
			return
		}
		if r.URL.Query().Get("sync") == "true" {
			ctx, cancel := context.WithTimeout(r.Context(), 15*time.Second)
			defer cancel()
			if data, err := b.Wait(ctx, job.ID); err == nil && data != nil {
				respond(w, 200, data)
				return
			}
		}
		respond(w, 202, map[string]string{"job_id": job.ID})
	})
	mux.HandleFunc("GET /v1/jobs/{id}", func(w http.ResponseWriter, r *http.Request) {
		id := r.PathValue("id")
		if _, err := hex.DecodeString(id); err != nil || len(id) != 32 {
			http.NotFound(w, r)
			return
		}
		data, err := b.Lookup(r.Context(), id)
		if err != nil {
			http.Error(w, "store unavailable", 503)
			return
		}
		if data == nil {
			http.NotFound(w, r)
			return
		}
		respond(w, 200, data)
	})
	return mux
}
