package account

import (
	"crypto/tls"
	"fmt"
	"net"
	"net/smtp"
	"os"
	"time"
)

// Require encrypted transport before authenticating or transmitting a token.
func mailer() func(string, string, string) error {
	host, port := os.Getenv("SMTP_HOST"), os.Getenv("SMTP_PORT")
	user, password := os.Getenv("SMTP_USERNAME"), os.Getenv("SMTP_PASSWORD")
	from := address(os.Getenv("SMTP_FROM"))
	if port == "" {
		port = "587"
	}
	if host == "" || user == "" || password == "" || from == "" {
		return nil
	}
	cfg := &tls.Config{ServerName: host, MinVersion: tls.VersionTLS12}
	return sender(net.JoinHostPort(host, port), port == "465", cfg, user, password, from)
}

func sender(endpoint string, implicit bool, cfg *tls.Config, user, password, from string) func(string, string, string) error {
	return func(to, purpose, code string) error {
		host := cfg.ServerName
		conn, err := net.DialTimeout("tcp", endpoint, 5*time.Second)
		if err != nil {
			return err
		}
		defer conn.Close()
		conn.SetDeadline(time.Now().Add(12 * time.Second))
		if implicit {
			conn = tls.Client(conn, cfg)
		}
		client, err := smtp.NewClient(conn, host)
		if err != nil {
			return err
		}
		defer client.Close()
		if !implicit {
			if err = client.StartTLS(cfg); err != nil {
				return err
			}
		}
		if err = client.Auth(smtp.PlainAuth("", user, password, host)); err != nil {
			return err
		}
		if err = client.Mail(from); err != nil {
			return err
		}
		if err = client.Rcpt(to); err != nil {
			return err
		}
		body, err := client.Data()
		if err != nil {
			return err
		}
		if _, err = fmt.Fprintf(body, "From: %s\r\nTo: %s\r\nSubject: ML Inference %s\r\nDate: %s\r\nContent-Type: text/plain; charset=utf-8\r\n\r\nUse this one-time %s code within 10 minutes.\r\n\r\n%s\r\n\r\nIf you did not request this, ignore this email. Never share this code.\r\n", from, to, purpose, time.Now().Format(time.RFC1123Z), purpose, code); err != nil {
			return err
		}
		return body.Close()
	}
}
