package tests

import (
	"github.com/contribute-sh/system-template/pkg/smoke"
)

// G3 Rule: Design/Shape stub smoke tests verify exported signatures at
// compile time only and never assert runtime ErrNotImplemented behavior.
// Blank-identifier assignments keep compilation green before and after
// Build PRs implement each clause.
var (
	_ func() string                = smoke.Version
	_ func(string) (string, error) = smoke.HealthCheck
	_ smoke.Checker                = (*smoke.Service)(nil)
)
