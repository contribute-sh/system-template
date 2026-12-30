package tests

import (
	"errors"
	"os"
	"path/filepath"
	"strings"
	"testing"

	"github.com/contribute-sh/system-template/pkg/smoke"
)

// TestSmoke verifies the commit-0 skeleton builds, matches VERSION, and passes smoke checks.
func TestSmoke(t *testing.T) {
	raw, err := os.ReadFile(filepath.Join("..", "VERSION"))
	if err != nil {
		t.Fatalf("read ../VERSION: %v", err)
	}
	wantVersion := strings.TrimSpace(string(raw))
	if got := smoke.Version(); got != wantVersion {
		t.Fatalf("smoke.Version(): got %q, want %q", got, wantVersion)
	}

	got, err := smoke.HealthCheck("ping")
	if err != nil {
		t.Fatalf("smoke.HealthCheck(\"ping\") unexpected error: %v", err)
	}
	if want := "ok:ping"; got != want {
		t.Fatalf("smoke.HealthCheck(\"ping\"): got %q, want %q", got, want)
	}

	if _, err := smoke.HealthCheck("   "); !errors.Is(err, smoke.ErrEmptyInput) {
		t.Fatalf("smoke.HealthCheck(\"   \"): got err=%v, want %v", err, smoke.ErrEmptyInput)
	}
}
