package account

import (
	"context"
	"errors"
	"log"
	"net/http"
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

// Send only to eligible addresses. Do not disclose membership in the HTTP response.
func (s *Service) issue(w http.ResponseWriter, r *http.Request, email, hash string) {
	ctx := r.Context()
	purpose, code := "email verification", token("verify_")
	query := `INSERT INTO email_challenges(token_hash,email,password_hash)
 SELECT $1,$2,$3 WHERE NOT EXISTS(SELECT 1 FROM users WHERE lower(email)=$2)`
	args := []any{digest(code), email, hash}
	if hash == "" {
		purpose, code = "password reset", token("reset_")
		query = `INSERT INTO email_challenges(token_hash,email,reset_user)
 SELECT $1,email,id FROM users WHERE email=$2 AND verified_at IS NOT NULL`
		args = []any{digest(code), email}
	}
	if _, err := s.db.Exec(ctx, "DELETE FROM email_challenges WHERE expires_at<=now()"); err != nil {
		unavailable(w)
		return
	}
	tag, err := s.db.Exec(ctx, query, args...)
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
				s.db.Exec(ctx, "DELETE FROM email_challenges WHERE token_hash=$1", digest(code))
			}
		}()
	}
	respond(w, 202, map[string]string{"status": "accepted"})
}

type confirmation struct {
	Token    string `json:"token"`
	Password string `json:"password"`
}

func (s *Service) verify(w http.ResponseWriter, r *http.Request) {
	var c confirmation
	if !read(w, r, &c) || c.Token == "" || !validPassword(c.Password) {
		invalid(w)
		return
	}
	ctx := r.Context()
	err := pgx.BeginFunc(ctx, s.db, func(tx pgx.Tx) error {
		var hash, email string
		err := tx.QueryRow(ctx, `DELETE FROM email_challenges WHERE token_hash=$1 AND expires_at>now()
 AND reset_user IS NULL RETURNING email,password_hash`, digest(c.Token)).Scan(&email, &hash)
		if err != nil {
			return err
		}
		if !matches(c.Password, hash) {
			return errInvalid
		}
		tag, err := tx.Exec(ctx, `INSERT INTO users(email,password_hash,verified_at,account_rpm)
 VALUES($1,$2,now(),60) ON CONFLICT DO NOTHING`, email, hash)
		if err == nil && tag.RowsAffected() != 1 {
			return errInvalid
		}
		return err
	})
	finish(w, err)
}

func (s *Service) reset(w http.ResponseWriter, r *http.Request) {
	var c confirmation
	if !read(w, r, &c) || c.Token == "" || !validPassword(c.Password) {
		invalid(w)
		return
	}
	ctx := r.Context()
	err := pgx.BeginFunc(ctx, s.db, func(tx pgx.Tx) error {
		var user string
		// Serialize password changes and session creation on the account row.
		err := tx.QueryRow(ctx, `SELECT u.id::text FROM users u JOIN email_challenges c ON c.reset_user=u.id
 WHERE c.token_hash=$1 AND c.expires_at>now() FOR UPDATE OF u`, digest(c.Token)).Scan(&user)
		if err != nil {
			return err
		}
		tag, err := tx.Exec(ctx, "DELETE FROM email_challenges WHERE reset_user=$1 AND token_hash=$2 AND expires_at>now()", user, digest(c.Token))
		if err != nil {
			return err
		}
		if tag.RowsAffected() == 0 {
			return errInvalid
		}
		if _, err = tx.Exec(ctx, "DELETE FROM email_challenges WHERE reset_user=$1", user); err != nil {
			return err
		}
		if _, err = tx.Exec(ctx, "UPDATE users SET password_hash=$1 WHERE id=$2", hashPassword(c.Password, nil), user); err != nil {
			return err
		}
		_, err = tx.Exec(ctx, "DELETE FROM account_sessions WHERE user_id=$1", user)
		return err
	})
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
