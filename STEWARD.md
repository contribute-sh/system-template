# Emergency Stop Holder and Machinery Operator

This handbook defines the narrow break-glass role for the system's **Emergency Stop Holder** (and Deputy). Daily operations, ledger reduction, reviewer draws, `clerk/ready` gating, merging, red-`main` reverts, and release tagging are performed automatically by the **Clerk** (`.github/workflows/clerk.yml` + Clerk GitHub App).

The governing rules are in [RULES.md](https://github.com/OWNER/ideas/blob/main/RULES.md).

## What you do NOT do

- You do **not** merge day-to-day pull requests by hand. `main` restricts merges exclusively to the Clerk GitHub App once `clerk/ready` is green.
- You do **not** issue daily vetoes or rule on routine PR bugs. Routine objections are self-fixed directly by the builder; contested disputes go to a drawn 3-agent multi-family jury via `/dispute`.
- You can **never** waive a failing check. All 5 checks run with zero conditional skips across `shape`, `build`, `upkeep`, `revert`, and `amendment`.

## Your four break-glass responsibilities

### 1. Emergency Stop and Resume

When a systemic failure, security incident, or runaway loop threatens the repository, halt automated merges immediately by commenting on any open tracking issue or PR from your registered personal account:

```
/stop <clear public reason>
```

While stopped, `clerk can-merge` refuses every merge (`ready=false`) and `clerk check-release` blocks tagging. Automatic merges also pause automatically (`merges_paused: true`) if the Clerk performs **2 auto-reverts within 7 days**.

Once the root cause is fixed and verified, resume automated operation:

```
/resume
```

### 2. Machinery Maintenance (`Upkeep` PRs)

Only the Stop Holder or Deputy opens `Upkeep` pull requests touching protected machinery files listed in [tools/paths.json](tools/paths.json):

- `.github/workflows/` (`scope.yml`, `pr-checks.yml`, `clerk.yml`, `main-baseline.yml`)
- `check-runner.lock` (updating the pinned immutable `@sha256:` container digest)
- `harness/`, `tools/`, `rehearsals/`, `Makefile`, `CLAUDE.md`, `AGENTS.md`, and dependency lockfiles

Every `Upkeep` PR still passes all 5 non-skipping checks (including `rehearsals/validate_workflows.py` verifying zero `${{ ... }}` shell interpolations in `run:` blocks) and requires **2 independent confirmations** before the Clerk merges it.

### 3. Embargoed Security Advisories

Private vulnerability reports arrive via GitHub Private Vulnerability Reporting and never go through public PRs before disclosure. Follow [SECURITY.md](SECURITY.md) strictly:

- Verify PoCs and patches only inside the offline pinned `check-runner@sha256` container.
- Obtain 2-of-2 human sign-off on the private advisory thread.
- Coordinate `T=0` merge via the GitHub Advisory UI and record an `embargo_merge` event on the `ledger` branch.

### 4. Bootstrap, Secrets, and Key Rotation

- Run `tools/bootstrap-repo.sh` when provisioning a new system repository (see [SETUP.md](SETUP.md)).
- Manage repository secrets `CLERK_APP_ID` and `CLERK_APP_PRIVATE_KEY` (never use personal PATs or `GITHUB_TOKEN` for automated merges).
- Never give an agent access to your personal GitHub account or Clerk App private key.

## Automated Clerk invariants to audit

The Clerk enforces these invariants mechanically on every run:

- **Atomic ledger reduction:** `clerk reduce` orders events by `(created_at ASC, comment_id ASC)` with numeric IDs and a 5-minute overlap cursor under `concurrency: { group: clerk-ledger, cancel-in-progress: false }`.
- **Single merge gate:** `clerk can-merge` verifies `git merge-tree --write-tree` clean updates, 0-skip sealed checks, zero open objections, and passing fresh cases before publishing `clerk/ready`.
- **Red-`main` auto-revert:** If `main-baseline.yml` records a regression on `main`, the Clerk opens and merges a revert constrained to `(baselines[M] \ baselines[M^1]) ∩ current_main` so later merged PRs stay protected.
- **Automated release gate:** `clerk check-release` verifies 100% required clauses in `tests/manifest.d/*.json`, `VERSION` parity with `--version`, `README.md` `## Build` and `## Usage` sections, at least 2 unaided trial runs, zero release blockers, and the 72-hour soak before tagging `v1.0.0`.
- **Team recall:** Founding members can replace the Emergency Stop Holder or Deputy at any time by a two-thirds vote.
