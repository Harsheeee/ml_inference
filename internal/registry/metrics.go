package registry

import (
	"context"
	"strings"
)

// One flusher per control plane. Trim only rows committed by Postgres.
func (s *Store) Flush(ctx context.Context, force bool) error {
	for {
		rows, err := s.cache.LRange(ctx, "metrics", 0, 49).Result()
		if err != nil || len(rows) == 0 || (!force && len(rows) < 50) {
			return err
		}
		_, err = s.DB.Exec(ctx, `INSERT INTO inference_jobs(id,model_version_id,user_id,status,latency_ms,worker_id,created_at,completed_at)
 SELECT id,version,user_id,status,finished-created,worker,to_timestamp(created/1000.0),to_timestamp(finished/1000.0)
 FROM jsonb_to_recordset($1::jsonb) AS m(id uuid, version uuid,user_id uuid,status text,created bigint,finished bigint,worker text)
 ON CONFLICT(id) DO NOTHING`, "["+strings.Join(rows, ",")+"]")
		if err != nil {
			return err
		}
		if err = s.cache.LTrim(ctx, "metrics", int64(len(rows)), -1).Err(); err != nil {
			return err
		}
	}
}
