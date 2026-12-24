package registry

import (
	"context"
	"encoding/json"
	"errors"
	"net/http"
	"strings"
	"time"

	"github.com/jackc/pgx/v5"
)

type window struct{ span, step time.Duration }

var windows = map[string]window{
	"1h":  {time.Hour, time.Minute},
	"24h": {24 * time.Hour, time.Hour},
	"7d":  {7 * 24 * time.Hour, 6 * time.Hour},
	"30d": {30 * 24 * time.Hour, 24 * time.Hour},
}

type stats struct {
	Total      int64      `json:"total"`
	Successful int64      `json:"successful"`
	Failed     int64      `json:"failed"`
	Rate       float64    `json:"requests_per_second"`
	Success    *float64   `json:"success_percent"`
	Average    *float64   `json:"avg_ms"`
	P50        *float64   `json:"p50_ms"`
	P95        *float64   `json:"p95_ms"`
	P99        *float64   `json:"p99_ms"`
	Last       *time.Time `json:"last_completed_at"`
}
type point struct {
	Start time.Time `json:"start"`
	stats
}
type versionStats struct {
	Version int `json:"version"`
	stats
}
type report struct {
	Summary  stats          `json:"summary"`
	Series   []point        `json:"series"`
	Versions []versionStats `json:"versions"`
	End      time.Time      `json:"end"`
}

// Group by model ID even for the summary. An unauthorized query must yield
// no rows, while an owned model without jobs still yields a zero summary.
const analyticsSQL = `
SELECT v.version, date_bin($5::int * interval '1 second',j.completed_at,$3::timestamptz) AS bucket,
 grouping(v.version), grouping(date_bin($5::int * interval '1 second',j.completed_at,$3::timestamptz)),
 count(j.status), count(*) FILTER (WHERE j.status='completed'),
 avg(j.latency_ms)::float8,
 percentile_cont(0.5) WITHIN GROUP (ORDER BY j.latency_ms),
 percentile_cont(0.95) WITHIN GROUP (ORDER BY j.latency_ms),
 percentile_cont(0.99) WITHIN GROUP (ORDER BY j.latency_ms),
 max(j.completed_at)
FROM models m
LEFT JOIN model_versions v ON v.model_id=m.id
LEFT JOIN inference_jobs j ON j.model_version_id=v.id
 AND j.status IN ('completed','failed') AND j.completed_at >= $3 AND j.completed_at < $4
WHERE m.owner_id=$1 AND m.slug=$2
GROUP BY GROUPING SETS ((m.id),(m.id,v.version),(m.id,bucket))
ORDER BY v.version`

func (s *Store) analytics(ctx context.Context, slug, name string) (report, error) {
	user := Current(ctx).User
	key := "analytics:v1:" + user + ":" + slug + ":" + name
	var out report
	if data, err := s.cache.Get(ctx, key).Bytes(); err == nil && json.Unmarshal(data, &out) == nil {
		return out, nil
	}
	w := windows[name]
	end := time.Now().UTC().Truncate(time.Second)
	start := end.Add(-w.span)
	rows, err := s.DB.Query(ctx, analyticsSQL, user, slug, start, end, int(w.step.Seconds()))
	if err != nil {
		return report{}, err
	}
	defer rows.Close()
	out = report{End: end, Versions: []versionStats{}, Series: make([]point, w.span/w.step)}
	for i := range out.Series {
		out.Series[i].Start = start.Add(time.Duration(i) * w.step)
	}
	found := false
	for rows.Next() {
		var v *int
		var bucket *time.Time
		var allVersions, allTimes int
		var st stats
		if err := rows.Scan(&v, &bucket, &allVersions, &allTimes, &st.Total, &st.Successful, &st.Average, &st.P50, &st.P95, &st.P99, &st.Last); err != nil {
			return report{}, err
		}
		st.Failed = st.Total - st.Successful
		if st.Total > 0 {
			pct := 100 * float64(st.Successful) / float64(st.Total)
			st.Success = &pct
		}
		if st.Last != nil {
			utc := st.Last.UTC()
			st.Last = &utc
		}
		st.Rate = float64(st.Total) / w.span.Seconds()
		switch {
		case allTimes == 1 && allVersions == 1:
			found = true
			out.Summary = st
		case v != nil:
			out.Versions = append(out.Versions, versionStats{*v, st})
		case bucket != nil:
			st.Rate = float64(st.Total) / w.step.Seconds()
			out.Series[bucket.Sub(start)/w.step].stats = st
		}
	}
	if err := rows.Err(); err != nil {
		return report{}, err
	}
	if !found {
		return report{}, pgx.ErrNoRows
	}
	if data, err := json.Marshal(out); err == nil {
		s.cache.Set(ctx, key, data, 30*time.Second)
	}
	return out, nil
}

func (s *Store) RegisterAnalytics(mux *http.ServeMux) {
	const base = "GET /v1/models/{owner}/{slug}/analytics"
	for _, view := range []string{"", "/timeseries", "/versions"} {
		mux.HandleFunc(base+view, func(w http.ResponseWriter, r *http.Request) {
			w.Header().Set("Cache-Control", "private, no-store")
			owner, model := r.PathValue("owner"), r.PathValue("slug")
			slug := owner + "/" + model
			if strings.Contains(owner, "/") || strings.Contains(model, "/") || !slugPattern.MatchString(slug) {
				http.NotFound(w, r)
				return
			}
			name := "24h"
			if r.URL.RawQuery != "" {
				q := r.URL.Query()
				if len(q) != 1 || len(q["window"]) != 1 {
					http.Error(w, "expected window", 400)
					return
				}
				name = q.Get("window")
			}
			win, ok := windows[name]
			if !ok {
				http.Error(w, "window must be 1h, 24h, 7d or 30d", 400)
				return
			}
			ctx, cancel := context.WithTimeout(r.Context(), 5*time.Second)
			defer cancel()
			out, err := s.analytics(ctx, slug, name)
			if errors.Is(err, pgx.ErrNoRows) {
				http.NotFound(w, r)
				return
			}
			if err != nil {
				http.Error(w, "analytics unavailable", 503)
				return
			}
			body := map[string]any{"model": slug, "window": name, "start": out.End.Add(-win.span), "end": out.End}
			switch view {
			case "/timeseries":
				body["bucket_seconds"] = int(win.step.Seconds())
				body["series"] = out.Series
			case "/versions":
				body["versions"] = out.Versions
			default:
				body["summary"] = out.Summary
				body["version_count"] = len(out.Versions)
			}
			reply(w, 200, body)
		})
	}
}
