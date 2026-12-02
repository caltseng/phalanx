package postgres

import (
	"context"
	"crypto/ecdsa"
	"crypto/elliptic"
	"crypto/rand"
	"crypto/x509"
	"crypto/x509/pkix"
	"encoding/pem"
	"fmt"
	"math/big"
	"net"
	"net/url"
	"os"
	osExec "os/exec"
	"path/filepath"
	"runtime"
	"strings"
	"testing"
	"time"
)

func TestPostgresVerifiedTLSAndUnixSocket(t *testing.T) {
	bin := os.Getenv("PHALANX_PG_BIN")
	if bin == "" || (os.Getenv("PHALANX_TEST_POSTGRES_DSN") == "" &&
		os.Getenv("PHALANX_REQUIRE_POSTGRES_TESTS") != "1") {
		if os.Getenv("PHALANX_REQUIRE_POSTGRES_TESTS") == "1" {
			t.Fatal("explicit disposable PostgreSQL tools required")
		}
		t.Skip("owned PostgreSQL acceptance cluster not selected")
	}
	root := t.TempDir()
	data, logPath := filepath.Join(root, "data"), filepath.Join(root, "control.log")
	password := make([]byte, 32)
	if _, err := rand.Read(password); err != nil {
		t.Fatal(err)
	}
	pw := filepath.Join(root, "password")
	if err := os.WriteFile(pw, []byte(fmt.Sprintf("%x", password)), 0600); err != nil {
		t.Fatal(err)
	}
	suffix := ""
	if runtime.GOOS == "windows" {
		suffix = ".exe"
	}
	command := func(name string, args ...string) error {
		t.Helper()
		ctx, cancel := context.WithTimeout(context.Background(), 120*time.Second)
		defer cancel()
		cmd := osExec.CommandContext(ctx, filepath.Join(bin, name+suffix), args...)
		file, err := os.OpenFile(logPath, os.O_CREATE|os.O_APPEND|os.O_WRONLY, 0600)
		if err != nil {
			return err
		}
		defer file.Close()
		cmd.Stdout, cmd.Stderr = file, file
		if err := cmd.Run(); err != nil {
			diagnostic, readErr := os.ReadFile(logPath)
			if readErr != nil {
				t.Log("transport command log unavailable", readErr)
			} else {
				t.Log(strings.ReplaceAll(string(diagnostic), fmt.Sprintf("%x", password), "[redacted]"))
			}
			return err
		}
		return nil
	}
	if err := command("initdb", "-D", data, "-U", "pg07", "--pwfile", pw,
		"--auth-host=scram-sha-256", "--auth-local=scram-sha-256",
		"--encoding=UTF8", "--locale=C"); err != nil {
		t.Fatal("owned transport cluster initialization failed", err)
	}
	key, err := ecdsa.GenerateKey(elliptic.P256(), rand.Reader)
	if err != nil {
		t.Fatal(err)
	}
	template := &x509.Certificate{
		SerialNumber: big.NewInt(1), Subject: pkix.Name{CommonName: "synthetic-pg07"},
		NotBefore: time.Now().Add(-time.Minute), NotAfter: time.Now().Add(time.Hour),
		KeyUsage:    x509.KeyUsageDigitalSignature | x509.KeyUsageCertSign,
		ExtKeyUsage: []x509.ExtKeyUsage{x509.ExtKeyUsageServerAuth},
		IsCA:        true, BasicConstraintsValid: true, IPAddresses: []net.IP{net.ParseIP("127.0.0.1")},
	}
	cert, err := x509.CreateCertificate(rand.Reader, template, template, &key.PublicKey, key)
	if err != nil {
		t.Fatal(err)
	}
	encodedKey, err := x509.MarshalECPrivateKey(key)
	if err != nil {
		t.Fatal(err)
	}
	for name, block := range map[string]*pem.Block{
		"server.crt": {Type: "CERTIFICATE", Bytes: cert},
		"server.key": {Type: "EC PRIVATE KEY", Bytes: encodedKey},
	} {
		if err := os.WriteFile(filepath.Join(data, name), pem.EncodeToMemory(block), 0600); err != nil {
			t.Fatal(err)
		}
	}
	listener, err := net.Listen("tcp4", "127.0.0.1:0")
	if err != nil {
		t.Fatal(err)
	}
	port := listener.Addr().(*net.TCPAddr).Port
	listener.Close()
	socket := ""
	if runtime.GOOS != "windows" {
		socket = filepath.Join(root, "socket")
		if err := os.Mkdir(socket, 0700); err != nil {
			t.Fatal(err)
		}
	}
	config := fmt.Sprintf("\nlisten_addresses='127.0.0.1'\nport=%d\nmax_connections=24\n"+
		"unix_socket_directories='%s'\nssl=on\nssl_cert_file='server.crt'\nssl_key_file='server.key'\n",
		port, strings.ReplaceAll(socket, "'", "''"))
	file, err := os.OpenFile(filepath.Join(data, "postgresql.conf"), os.O_APPEND|os.O_WRONLY, 0600)
	if err != nil {
		t.Fatal(err)
	}
	_, writeErr := file.WriteString(config)
	closeErr := file.Close()
	if writeErr != nil || closeErr != nil {
		t.Fatal("transport configuration write failed", writeErr, closeErr)
	}
	t.Cleanup(func() {
		if err := command("pg_ctl", "-D", data, "-m", "immediate", "-w", "stop"); err != nil {
			t.Error("owned transport cluster stop failed", err)
		}
	})
	if err := command("pg_ctl", "-D", data, "-l", filepath.Join(root, "postgres.log"), "-w", "start"); err != nil {
		t.Fatal("owned TLS PostgreSQL startup failed", err)
	}
	uri := &url.URL{
		Scheme: "postgres", User: url.UserPassword("pg07", fmt.Sprintf("%x", password)),
		Host: fmt.Sprintf("127.0.0.1:%d", port), Path: "/postgres",
	}
	query := url.Values{"sslmode": {"verify-full"}, "sslrootcert": {filepath.Join(data, "server.crt")}}
	uri.RawQuery = query.Encode()
	ctx := context.Background()
	db, err := OpenAdmin(ctx, uri.String())
	if err != nil {
		t.Fatal("verified TLS admin connection failed", err)
	}
	defer db.Close()
	var encrypted bool
	if err := db.QueryRow("SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()").Scan(&encrypted); err != nil || !encrypted {
		t.Fatal("verified transport was not encrypted", err)
	}
	initialize(t, db)
	store, err := Open(ctx, uri.String(), 2)
	if err != nil {
		t.Fatal("verified TLS runtime connection failed", err)
	}
	store.Close()
	t.Run("reject_untrusted_certificate", func(t *testing.T) {
		untrusted := *uri
		q := untrusted.Query()
		q.Del("sslrootcert")
		untrusted.RawQuery = q.Encode()
		if rejected, err := OpenAdmin(ctx, untrusted.String()); err == nil {
			rejected.Close()
			t.Fatal("untrusted certificate accepted")
		}
	})
	t.Run("reject_hostname_mismatch", func(t *testing.T) {
		wrongName := *uri
		wrongName.Host = fmt.Sprintf("localhost:%d", port)
		if rejected, err := OpenAdmin(ctx, wrongName.String()); err == nil {
			rejected.Close()
			t.Fatal("certificate hostname mismatch accepted")
		}
	})
	if socket != "" {
		t.Run("unix_socket_runtime", func(t *testing.T) {
			local := *uri
			local.Host = ""
			local.RawQuery = url.Values{"host": {socket}, "port": {fmt.Sprint(port)}, "sslmode": {"disable"}}.Encode()
			store, err := Open(ctx, local.String(), 2)
			if err != nil {
				t.Fatal("explicit Unix socket runtime connection failed", err)
			}
			store.Close()
		})
	}
}
