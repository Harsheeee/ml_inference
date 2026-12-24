BEGIN;

CREATE TABLE users (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    email text NOT NULL UNIQUE,
    password_hash text NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE api_keys (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES users,
    key_hash bytea NOT NULL UNIQUE CHECK (octet_length(key_hash) = 32),
    rate_limit_rpm integer NOT NULL DEFAULT 60 CHECK (rate_limit_rpm > 0),
    is_active boolean NOT NULL DEFAULT true
);

CREATE TABLE models (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    owner_id uuid NOT NULL REFERENCES users,
    slug text NOT NULL UNIQUE,
    task_type text NOT NULL,
    hardware_tier text NOT NULL CHECK (hardware_tier IN ('gpu.small', 'gpu.t4')),
    is_public boolean NOT NULL DEFAULT false,
    input_schema_json jsonb NOT NULL DEFAULT '{}'
);

CREATE TABLE model_versions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    model_id uuid NOT NULL REFERENCES models,
    version integer NOT NULL CHECK (version > 0),
    r2_prefix text NOT NULL UNIQUE,
    framework text NOT NULL,
    purge_requested_at timestamptz,
    files text[] NOT NULL DEFAULT ARRAY['model.onnx'],
    vram_mb_estimate integer CHECK (vram_mb_estimate >= 0),
    status text NOT NULL DEFAULT 'uploading' CHECK (status IN ('uploading', 'ready', 'archived')),
    UNIQUE (model_id, version)
);

CREATE TABLE inference_jobs (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    model_version_id uuid NOT NULL REFERENCES model_versions,
    user_id uuid NOT NULL REFERENCES users,
    status text NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'processing', 'completed', 'failed')),
    latency_ms integer CHECK (latency_ms >= 0),
    worker_id text,
    created_at timestamptz NOT NULL DEFAULT now(),
    completed_at timestamptz
);

CREATE INDEX jobs_by_user ON inference_jobs (user_id, created_at DESC);

CREATE INDEX jobs_by_version_completion ON inference_jobs (model_version_id, completed_at DESC)
WHERE status IN ('completed', 'failed');

COMMIT;
