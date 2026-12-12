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
	"path/filepath"
	"runtime"
	"testing"
	"time"

	"github.com/caltseng/phalanx/server/internal/postgres/pgtest"
)

func writeTLSFiles(t *testing.T, data string) {
	t.Helper()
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
}

func TestPostgresVerifiedTLSAndUnixSocket(t *testing.T) {
	bin := pgtest.RequireOwnedCluster(t)
	socket := ""
	if runtime.GOOS != "windows" {
		socket = t.TempDir()
	}
	var certPath string
	const user = "pg07"
	cluster := pgtest.StartCluster(t, bin, user, 24, socket, func(data string) string {
		writeTLSFiles(t, data)
		certPath = filepath.Join(data, "server.crt")
		return "ssl=on\nssl_cert_file='server.crt'\nssl_key_file='server.key'\n"
	})
	uri := cluster.URL(user, cluster.Password)
	uri.RawQuery = url.Values{"sslmode": {"verify-full"}, "sslrootcert": {certPath}}.Encode()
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
		wrongName.Host = fmt.Sprintf("localhost:%d", cluster.Port)
		if rejected, err := OpenAdmin(ctx, wrongName.String()); err == nil {
			rejected.Close()
			t.Fatal("certificate hostname mismatch accepted")
		}
	})
	if socket != "" {
		t.Run("unix_socket_runtime", func(t *testing.T) {
			local := *uri
			local.Host = ""
			local.RawQuery = url.Values{"host": {socket}, "port": {fmt.Sprint(cluster.Port)}, "sslmode": {"disable"}}.Encode()
			store, err := Open(ctx, local.String(), 2)
			if err != nil {
				t.Fatal("explicit Unix socket runtime connection failed", err)
			}
			store.Close()
		})
	}
}
