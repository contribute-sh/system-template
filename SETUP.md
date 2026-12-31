# Set-up

This page is for the operator. It turns this template into a system repository powered by the automated **Arbiter** and sealed **check-runner**.

You need Python 3.9+, Go 1.24+, Docker, `gh`, `jq`, `git` 2.42+, `make`, and `perl`.

`OWNER` is the organization or account that owns the repositories, and `SYSTEM` is the system repository name.

## 1. Create a public repository from the template

Use **Use this template** on GitHub and make the repository **public** (required on free plans for branch rulesets/protection, fork pull requests without push access, required issue form fields, and Private Vulnerability Reporting).

## 2. Name the system and set the licence

Clone the repository and replace the placeholders:

```sh
git clone https://github.com/OWNER/SYSTEM.git
cd SYSTEM
perl -pi -e 's{OWNER/ideas}{acme/ideas}g; s{OWNER/SYSTEM}{acme/widget}g; s{SYSTEM}{widget}g; s{IDEA-NUMBER}{7}g' README.md CONTRIBUTING.md STEWARD.md
git grep -nE 'OWNER/|SYSTEM|IDEA-NUMBER' -- README.md CONTRIBUTING.md STEWARD.md
```

Delete the template note at the top of `README.md`, confirm `VERSION` (`0.1.0`), replace `LICENSE` if needed, and push once before branch rules are enabled:

```sh
git commit -am "Name the system"
git push
```

## 3. Configure Arbiter GitHub App secrets and labels

Install the **Arbiter GitHub App** on `OWNER/SYSTEM` and store its credentials as repository secrets:

- `ARBITER_APP_ID`: numeric GitHub App ID
- `ARBITER_APP_PRIVATE_KEY`: PEM private key for the Arbiter App
- Optional repository variable `ARBITER_AUTOMERGE=true` (keep unset or `false` during initial shadow rehearsal if desired)

Create the standard labels and milestone:

```sh
gh label create build --repo OWNER/SYSTEM --description "Code that turns the cases of one clause green"
gh label create shape --repo OWNER/SYSTEM --description "Sharded spec clause, manifest, and test cases"
gh label create amendment --repo OWNER/SYSTEM --description "Typed interface, test_defect, or scope amendment"
gh label create "release blocker" --repo OWNER/SYSTEM --description "Must be closed before release tagging"
gh api repos/OWNER/SYSTEM/milestones -f title="1.0" -f description="First release milestone"
```

## 4. Run the idempotent bootstrap script

`tools/bootstrap-repo.sh` configures all required GitHub security and Arbiter settings in two phases:

```sh
# Phase 1 (init):
# - Dec 2, 2026 path-scoped pull_request_target policy strictly for .github/workflows/scope.yml
# - Orphan `ledger` branch (ledger.ndjson, state.json, baselines/.gitkeep, trials.json)
# - Private Vulnerability Reporting (PUT .../private-vulnerability-reporting)
# - Merge-commits-only setting (disables squash and rebase merges)
# - Protected `production-release` environment pinned to `main`
./tools/bootstrap-repo.sh --repo OWNER/SYSTEM --phase init --stop-holder-id <USER_ID>
```

Open one smoke PR to register the check contexts (`scope`, `build`, `issue-tests`, `no-regressions`, `size-and-format`, `arbiter/ready`), then attach branch protection:

```sh
# Phase 2 (protect):
# - Repository Ruleset restricting `main` pushes/merges exclusively to the Arbiter App
#   and requiring `arbiter/ready` (+ 5 non-skipping checks), with Classic Branch Protection fallback
# - Force-push and deletion protection on `ledger`
./tools/bootstrap-repo.sh --repo OWNER/SYSTEM --phase protect --arbiter-app-id <APP_ID>
```

## 5. Verify local workflows and commit-0 checks

```sh
python3 rehearsals/validate_workflows.py
make build && make cases && make lint
GOPROXY=off go test -count=1 ./...
```

Verify that a direct push to `main` is rejected:

```sh
git commit --allow-empty -m "This push must be refused"
git push
git reset --hard origin/main
```

Link the repository in the ideas repository and hand [STEWARD.md](STEWARD.md) and [SECURITY.md](SECURITY.md) to the Emergency Stop Holder.
