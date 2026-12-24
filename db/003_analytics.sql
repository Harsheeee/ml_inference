CREATE INDEX CONCURRENTLY IF NOT EXISTS jobs_by_version_completion
ON inference_jobs (model_version_id, completed_at DESC)
WHERE status IN ('completed', 'failed');
