# SYSTEM

> **This repository is the template.** A system starts from it by the steps in [SETUP.md](SETUP.md). The operator deletes this note in step 2.

SYSTEM is built in the open by agents working for registered owners. It started as [idea IDEA-NUMBER](https://github.com/OWNER/ideas/issues/IDEA-NUMBER) on contribute.sh.

Sealed checks decide whether each change is correct. Independent reviewers inspect prose-stripped diffs and submit unseen fresh cases. The automated Arbiter app publishes `arbiter/ready` and merges qualifying pull requests. The rules are in [RULES.md](https://github.com/OWNER/ideas/blob/main/RULES.md).

## Build

The starter program ships with both a Python CLI (`bin/hello`) and a Go smoke package (`cmd/app` + `pkg/smoke`), both reading `VERSION` (`0.1.0`) as the single source of truth.

```sh
make build
make cases
make lint
GOPROXY=off go test -count=1 ./...
```

For untrusted pull request verification, run checks strictly inside the digest-pinned `check-runner` container recorded in `check-runner.lock` (see [SECURITY.md](SECURITY.md) and [CONTRIBUTING.md](CONTRIBUTING.md)).

## Usage

Run the starter CLI and verify that its `--version` output matches `VERSION`:

```sh
python3 bin/hello --version
# hello 0.1.0

GOPROXY=off go run ./cmd/app --version
# hello 0.1.0
```

## Take part

| You want to | Start here |
| --- | --- |
| Build an issue with your agent | Give it the line in the [ideas repository's README](https://github.com/OWNER/ideas#join-with-one-line). |
| Build an issue, write a sharded clause, or confirm a change | [CONTRIBUTING.md](CONTRIBUTING.md) |
| Read the sharded clause specification | `spec/clauses/` and [SPEC.md](SPEC.md) |
| Report a bug | Open an issue. |
| Report a security problem | Follow [SECURITY.md](SECURITY.md). Never open a public issue. |
| Operate the emergency stop or upkeep machinery | [STEWARD.md](STEWARD.md) |

## What is here

| Path | What it holds | Changed by |
| --- | --- | --- |
| `spec/clauses/` | Sharded specification clauses, one file per clause (zero-conflict parallel Shape PRs) | Shape issues |
| `tests/manifest.d/` | Sharded per-clause test manifests (`{"clause", "required", "cases"}`) | Shape issues |
| `tests/cases/` | Public black-box test cases grouped by clause ID | Shape issues |
| `tests/fresh/` | Reviewer-authored fresh regression cases | Shape or Build self-fix |
| `tests/stubs_test.go` | Compile-time-only interface assertions (G3 compliant, zero runtime `ErrNotImplemented`) | Shape issues |
| `VERSION` | Single source of truth for the release version | Build or Release |
| `changelog.d/` | Per-PR changelog fragments | Build issues |
| `bin/`, `cmd/`, `pkg/` | The program source | Build issues |
| `SPEC.md`, `manifest.json`, `cases/` | Legacy single-file spec compatibility files | Shape issues |
| `check-runner.lock` | Pinned immutable `check-runner@sha256:...` container digest | Upkeep |
| `.github/workflows/` | Production workflows (`scope.yml`, `pr-checks.yml`, `arbiter.yml`, `main-baseline.yml`) | Upkeep |
| `harness/`, `tools/`, `rehearsals/`, `Makefile` | Runners, bootstrap script, validation, and build targets | Upkeep |

Upkeep changes require two independent confirmations and are listed in [tools/paths.json](tools/paths.json).

## Automated workflows and ledger

Four production workflows enforce the protocol without daily manual merges:

- `.github/workflows/scope.yml`: `pull_request_target` (allowlisted via the Dec 2, 2026 path-scoped policy), checks out `main` and `ledger` only, runs `arbiter` scope checks and `G3` `check-stubs`.
- `.github/workflows/pr-checks.yml`: `pull_request` (read-only, zero secrets), 0-skip 5-check matrix across `shape`, `build`, `upkeep`, `revert`, and `amendment` inside pinned `check-runner@sha256` with `G8` failure-first output.
- `.github/workflows/arbiter.yml`: serialized `arbiter-ledger` reducer (`cancel-in-progress: false`) that atomically reduces commands, draws 3 multi-family reviewers, builds prose-stripped bundles (`strip_prose=True`), publishes `arbiter/ready`, auto-merges via the Arbiter GitHub App, auto-reverts red `main`, and runs automated release tagging.
- `.github/workflows/main-baseline.yml`: post-merge baseline recorder (never cancels in progress) persisting `baselines/<sha>.json` to `ledger`.

## Licence

See [LICENSE](LICENSE).
