package main

import (
	"bytes"
	"context"
	"strings"
	"testing"
)

func TestRefusesAmbiguousAdminSelection(t *testing.T) {
	for _, entry := range []struct {
		args []string
		env  map[string]string
	}{
		{[]string{}, nil},
		{[]string{"initialize", "secret"}, nil},
		{[]string{"version"}, map[string]string{"PHALANX_DB": "sqlite.db"}},
		{[]string{"version"}, map[string]string{"PHALANX_STORAGE": "sqlite"}},
		{[]string{"version"}, nil},
		{[]string{"version"}, map[string]string{"PHALANX_POSTGRES_DSN": "invalid secret"}},
	} {
		var out bytes.Buffer
		err := run(context.Background(), entry.args, func(key string) string { return entry.env[key] }, &out)
		if err == nil || out.Len() != 0 || strings.Contains(err.Error(), "secret") {
			t.Fatalf("ambiguous admin selection accepted or disclosed: %v", err)
		}
	}
}
