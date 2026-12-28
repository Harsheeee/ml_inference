package account

import (
	"context"
	"crypto/hmac"
	"crypto/rand"
	"crypto/sha256"
	"errors"
	"fmt"
	"log"
	"math/big"
	"net/http"
	"regexp"
	"time"

	"github.com/jackc/pgx/v5"
)

func (s *Service) register(w http.ResponseWriter, r *http.Request) {
	if s.deliver == nil {
		unavailable(w)
		return
	}
	c, ok := s.credentials(w, r)
	if !ok {
		return
	}
	s.issue(w, r, c.Email, hashPassword(c.Password, nil))
}

func (s *Service) forgot(w http.ResponseWriter, r *http.Request) {
	if s.deliver == nil {
		unavailable(w)
		return
	}
	var body struct {
		Email string `json:"email"`
	}
	if !read(w, r, &body) || address(body.Email) == "" {
		invalid(w)
		return
	}
	email := address(body.Email)
	if !s.allow(w, r, "forgot:"+email, 3) {
		return
	}
	s.issue(w, r, email, "")
}

const verifyPurpose = "email verification"
const resetPurpose = "password reset"

var otpFormat = regexp.MustCompile(`^[0-9]{8}$`)

// Bind short numeric codes to their destination and purpose. A database
// snapshot alone must not allow an offline search of the code space.
func (s *Service) otpHash(email, purpose, code string) []byte {
	mac := hmac.New(sha256.New, s.key)
	fmt.Fprintf(mac, "email-otp-v1\x00%s\x00%s\x00%s", email, purpose, code)
	return mac.Sum(nil)
}

func (s *Service) issue(w http.ResponseWriter, r *http.Request, email, hash string) {
	ctx := r.Context()
	number, err := rand.Int(rand.Reader, big.NewInt(100000000))
	if err != nil {
		unavailable(w)
		return
	}
	code := fmt.Sprintf("%08d", number.Int64())
	purpose := verifyPurpose
	if hash == "" {
		purpose = resetPurpose
	}
	fingerprint := s.otpHash(email, purpose, code)
	if _, err := s.db.Exec(ctx, "DELETE FROM email_challenges WHERE expires_at<=now()"); err != nil {
		unavailable(w)
		return
	}
	tag, err := s.db.Exec(ctx, `INSERT INTO email_challenges(token_hash,email,password_hash,reset_user,expires_at,attempts_left)
 SELECT $1,$2,NULLIF($3,''),u.id,now()+interval '10 minutes',5
 FROM (SELECT 1) AS seed LEFT JOIN users u ON lower(u.email)=$2
 WHERE ($3<>'' AND u.id IS NULL) OR ($3='' AND u.verified_at IS NOT NULL)
 ON CONFLICT (email,(reset_user IS NULL)) WHERE attempts_left IS NOT NULL
 DO UPDATE SET token_hash=excluded.token_hash,password_hash=excluded.password_hash,
 reset_user=excluded.reset_user,expires_at=excluded.expires_at,attempts_left=5`, fingerprint, email, hash)
	if err != nil {
		unavailable(w)
		return
	}
	if tag.RowsAffected() == 1 {
		go func() {
			if err := s.deliver(email, purpose, code); err != nil {
				log.Print("Account email delivery failed. Check SMTP configuration.")
				ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
				defer cancel()
				s.db.Exec(ctx, "DELETE FROM email_challenges WHERE token_hash=$1", fingerprint)
			}
		}()
	}
	respond(w, 202, map[string]string{"status": "accepted"})
}

type confirmation struct {
	Email    string `json:"email"`
	OTP      string `json:"otp"`
	Password string `json:"password"`
}

func (s *Service) verify(w http.ResponseWriter, r *http.Request) { s.confirm(w, r, verifyPurpose) }
func (s *Service) reset(w http.ResponseWriter, r *http.Request)  { s.confirm(w, r, resetPurpose) }

func (s *Service) confirm(w http.ResponseWriter, r *http.Request, purpose string) {
	var c confirmation
	if !read(w, r, &c) || address(c.Email) == "" || !otpFormat.MatchString(c.OTP) || !validPassword(c.Password) {
		invalid(w)
		return
	}
	email := address(c.Email)
	ctx := r.Context()
	accepted := false
	err := pgx.BeginFunc(ctx, s.db, func(tx pgx.Tx) error {
		// Hold the challenge row until both the attempt and its outcome commit.
		var stored []byte
		var hash, user string
		err := tx.QueryRow(ctx, `SELECT token_hash,coalesce(password_hash,''),coalesce(reset_user::text,'')
 FROM email_challenges WHERE email=$1 AND (reset_user IS NULL)=$2
 AND attempts_left>0 AND expires_at>clock_timestamp() FOR UPDATE`, email, purpose == verifyPurpose).Scan(&stored, &hash, &user)
		if err != nil {
			return err
		}
		if !hmac.Equal(stored, s.otpHash(email, purpose, c.OTP)) || (purpose == verifyPurpose && !matches(c.Password, hash)) {
			// Commit the decrement even though the HTTP response is an error.
			_, err = tx.Exec(ctx, "UPDATE email_challenges SET attempts_left=attempts_left-1 WHERE token_hash=$1", stored)
			return err
		}
		if purpose == verifyPurpose {
			tag, err := tx.Exec(ctx, `INSERT INTO users(email,password_hash,verified_at,account_rpm)
 VALUES($1,$2,now(),60) ON CONFLICT DO NOTHING`, email, hash)
			if err != nil {
				return err
			}
			if tag.RowsAffected() != 1 {
				return errInvalid
			}
		} else {
			if _, err = tx.Exec(ctx, "UPDATE users SET password_hash=$1 WHERE id=$2", hashPassword(c.Password, nil), user); err != nil {
				return err
			}
			if _, err = tx.Exec(ctx, "DELETE FROM account_sessions WHERE user_id=$1", user); err != nil {
				return err
			}
		}
		_, err = tx.Exec(ctx, "DELETE FROM email_challenges WHERE token_hash=$1", stored)
		accepted = true
		return err
	})
	if err == nil && !accepted {
		err = errInvalid
	}
	finish(w, err)
}

func finish(w http.ResponseWriter, err error) {
	switch {
	case errors.Is(err, pgx.ErrNoRows), errors.Is(err, errInvalid):
		invalid(w)
	case err != nil:
		unavailable(w)
	default:
		w.WriteHeader(204)
	}
}
