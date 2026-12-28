BEGIN;
-- Existing long-token challenges expire naturally and cannot be used as OTPs.
ALTER TABLE email_challenges ADD COLUMN IF NOT EXISTS attempts_left smallint
    CHECK (attempts_left BETWEEN 0 AND 5);
CREATE UNIQUE INDEX IF NOT EXISTS active_email_otp
    ON email_challenges(email, (reset_user IS NULL)) WHERE attempts_left IS NOT NULL;
COMMIT;
