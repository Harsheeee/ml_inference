package account

import (
	"bufio"
	"crypto/tls"
	"crypto/x509"
	"fmt"
	"net"
	"net/http/httptest"
	"strings"
	"testing"
	"time"
)

// Exercise SMTP with a loopback-only receiver and a test certificate.
func TestSMTP(t *testing.T) {
	server := httptest.NewTLSServer(nil)
	defer server.Close()
	roots := x509.NewCertPool()
	roots.AddCert(server.Certificate())
	cfg := &tls.Config{RootCAs: roots, ServerName: "127.0.0.1", MinVersion: tls.VersionTLS12}
	for _, implicit := range []bool{true, false} {
		t.Run(fmt.Sprint("implicit=", implicit), func(t *testing.T) {
			listener, err := net.Listen("tcp", "127.0.0.1:0")
			if err != nil {
				t.Fatal(err)
			}
			defer listener.Close()
			message := make(chan string, 1)
			go func() {
				c, err := listener.Accept()
				if err != nil {
					return
				}
				defer c.Close()
				c.SetDeadline(time.Now().Add(5 * time.Second))
				if implicit {
					c = tls.Server(c, server.TLS)
				}
				fmt.Fprint(c, "220 localhost\r\n")
				reader := bufio.NewReader(c)
				for {
					line, err := reader.ReadString('\n')
					if err != nil {
						return
					}
					switch strings.Fields(line)[0] {
					case "EHLO":
						fmt.Fprint(c, "250-localhost\r\n250-STARTTLS\r\n250 AUTH PLAIN\r\n")
					case "STARTTLS":
						fmt.Fprint(c, "220 ready\r\n")
						c = tls.Server(c, server.TLS)
						reader = bufio.NewReader(c)
					case "AUTH":
						if _, ok := c.(*tls.Conn); !ok {
							return
						}
						fmt.Fprint(c, "235 authenticated\r\n")
					case "MAIL", "RCPT":
						fmt.Fprint(c, "250 ok\r\n")
					case "DATA":
						fmt.Fprint(c, "354 begin\r\n")
						var msg strings.Builder
						for {
							line, err := reader.ReadString('\n')
							if err != nil {
								return
							}
							if line == ".\r\n" {
								break
							}
							msg.WriteString(line)
						}
						message <- msg.String()
						fmt.Fprint(c, "250 accepted\r\n")
						return
					default:
						return
					}
				}
			}()
			send := sender(listener.Addr().String(), implicit, cfg, "tester", "dummy", "from@example.org")
			if err := send("alice@example.org", "email verification", "01234567"); err != nil {
				t.Fatal(err)
			}
			msg := <-message
			if !strings.Contains(msg, "To: alice@example.org") || !strings.Contains(msg, "01234567") || !strings.Contains(msg, "10 minutes") {
				t.Fatal("unexpected email")
			}
		})
	}
}
