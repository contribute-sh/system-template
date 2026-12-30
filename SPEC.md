# Specification

This file summarizes the legacy single-file spec. New clauses live in sharded per-clause files under `spec/clauses/` (one file per clause, paired with `tests/manifest.d/<ID>.json` and `tests/cases/<ID>/`) so parallel shape pull requests never conflict.

A clause is a heading that starts with its ID: `C`, then a number. The manifest names the clause that each case proves. A clause is satisfied when every one of its cases passes.

Only a shape pull request changes the spec, the cases, and the manifest.

## Clauses

### C1: The version

`hello --version` prints `hello`, a space, and the version from `VERSION`, then a newline. It exits with code 0.
