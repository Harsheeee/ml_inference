package api

import (
	"context"
	"crypto/rand"
	"encoding/hex"
	"encoding/json"
	"errors"
	"github.com/jackc/pgx/v5"
	"io"
	"net/http"
	"time"
)

type Job struct {
	User    string    `json:"user_id"`
	Version string    `json:"version_id"`
	Tier    string    `json:"tier"`
	VRAM    int       `json:"vram_mb_estimate"`
	Created int64     `json:"created_ms"`
	Attempt int       `json:"attempt"`
	Lease   string    `json:"lease,omitempty"`
	ID      string    `json:"job_id"`
	Model   string    `json:"model"`
	Inputs  []float32 `json:"inputs"`
}

var ErrInput = errors.New("input width mismatch")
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

func Handler(b Backend) http.Handler {
	mux := http.NewServeMux()
	mux.HandleFunc("POST /v1/models/{owner}/{slug}/predict", func(w http.ResponseWriter, r *http.Request) {
		var body struct {
			Inputs []*float32 `json:"inputs"`
		}
		d := json.NewDecoder(http.MaxBytesReader(w, r.Body, 65536))
		d.DisallowUnknownFields()
		if d.Decode(&body) != nil || d.Decode(new(any)) != io.EOF || len(body.Inputs) == 0 || len(body.Inputs) > 4096 {
			http.Error(w, "expected 1-4096 numeric inputs", 400)
			return
		}
		inputs := make([]float32, len(body.Inputs))
		for i, n := range body.Inputs {
			if n == nil {
				http.Error(w, "null input", 400)
				return
			}
			inputs[i] = *n
		}
		var id [16]byte
		if _, err := rand.Read(id[:]); err != nil {
			http.Error(w, "ID generation failed", 500)
			return
		}
		job := Job{ID: hex.EncodeToString(id[:]), Model: r.PathValue("owner") + "/" + r.PathValue("slug"), Inputs: inputs, Created: time.Now().UnixMilli()}
		if job.Model == "demo/digits" && len(inputs) != 64 {
			http.Error(w, "expected 64 normalized pixels", 400)
			return
		}
		err := b.Submit(r.Context(), job)
		if errors.Is(err, pgx.ErrNoRows) {
			http.NotFound(w, r)
			return
		}
		if errors.Is(err, ErrInput) {
			http.Error(w, ErrInput.Error(), 400)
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
