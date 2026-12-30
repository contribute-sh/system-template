package smoke

import (
	"errors"
	"os"
	"path/filepath"
	"strings"

	template "github.com/contribute-sh/system-template"
)

// ErrEmptyInput is returned when HealthCheck receives blank input.
var ErrEmptyInput = errors.New("smoke: empty input")

// Checker defines the minimal service interface exercised by compile-time stub assertions.
type Checker interface {
	Check(input string) (string, error)
}

// Service is the default commit-0 implementation of Checker.
type Service struct{}

// Version reads VERSION from the current or parent directory, falling back to
// the embedded VERSION value compiled into the binary.
func Version() string {
	dir, err := os.Getwd()
	if err == nil {
		for {
			if raw, readErr := os.ReadFile(filepath.Join(dir, "VERSION")); readErr == nil {
				if v := strings.TrimSpace(string(raw)); v != "" {
					return v
				}
			}
			parent := filepath.Dir(dir)
			if parent == dir {
				break
			}
			dir = parent
		}
	}
	return template.Version()
}

// HealthCheck validates non-empty input and returns a deterministic normalized response.
func HealthCheck(input string) (string, error) {
	trimmed := strings.TrimSpace(input)
	if trimmed == "" {
		return "", ErrEmptyInput
	}
	return "ok:" + trimmed, nil
}

// Check implements Checker using HealthCheck.
func (s *Service) Check(input string) (string, error) {
	return HealthCheck(input)
}
