BEGIN;
ALTER TABLE users ADD COLUMN IF NOT EXISTS display_name text NOT NULL DEFAULT '',
    ADD COLUMN IF NOT EXISTS verified_at timestamptz,
    ADD COLUMN IF NOT EXISTS account_rpm integer CHECK (account_rpm > 0);
ALTER TABLE api_keys ADD COLUMN IF NOT EXISTS name text NOT NULL DEFAULT 'Provisioned',
    ADD COLUMN IF NOT EXISTS created_at timestamptz NOT NULL DEFAULT now();
CREATE INDEX IF NOT EXISTS api_keys_by_user ON api_keys(user_id);
CREATE UNIQUE INDEX IF NOT EXISTS verified_email ON users(lower(email)) WHERE verified_at IS NOT NULL;

CREATE TABLE IF NOT EXISTS account_sessions (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES users ON DELETE CASCADE,
    refresh_hash bytea UNIQUE NOT NULL,
    expires_at timestamptz NOT NULL DEFAULT now() + interval '7 days'
);
CREATE INDEX IF NOT EXISTS sessions_user ON account_sessions(user_id);
CREATE INDEX IF NOT EXISTS sessions_expiry ON account_sessions(expires_at);

-- Only create a user once the recipient confirms the registration.
CREATE TABLE IF NOT EXISTS email_challenges (
    token_hash bytea PRIMARY KEY,
    email text NOT NULL,
    password_hash text,
    reset_user uuid REFERENCES users ON DELETE CASCADE,
    expires_at timestamptz NOT NULL DEFAULT now() + interval '15 minutes',
    CHECK ((password_hash IS NULL) <> (reset_user IS NULL))
);
CREATE INDEX IF NOT EXISTS challenge_expiry ON email_challenges(expires_at);
CREATE INDEX IF NOT EXISTS challenge_user ON email_challenges(reset_user);
COMMIT;
