# Security Policy and Embargoed Vulnerability Disclosure

## Reporting a Vulnerability Privately

**Do NOT open a public issue or a public `Upkeep` pull request for a security vulnerability.**

Report vulnerabilities privately through GitHub **Private Vulnerability Reporting** on this repository (`Security -> Advisories -> Report a vulnerability`). Reports are visible only to the system's Emergency Stop Holder, Deputy, and Organization Security Managers.

## Embargoed Patch and Verification Flow

Because GitHub does not execute GitHub Actions workflows inside an advisory temporary private fork and GitHub Apps cannot access temporary private forks, this repository uses a strict offline container verification and human disclosure workflow:

1. **Private Triage and Temporary Private Fork:**
   - The Stop Holder and Deputy confirm the report inside the GitHub Repository Security Advisory and open the advisory temporary private fork.
   - Never push exploit code, PoCs, or draft fixes to any public fork or branch before `T=0`.

2. **Offline Container Verification (Never on a Bare Credentialed Host):**
   - Both reviewers clone the temporary private fork into a clean directory and run the PoC and all checks strictly inside the pinned, offline, rootless `check-runner@sha256` image from `check-runner.lock`:
     ```sh
     IMAGE_REF="$(awk -F= '/^IMAGE_REF=/{print $2}' check-runner.lock)"
     docker run --rm --init \
       --network=none --read-only --cap-drop=ALL \
       --security-opt=no-new-privileges --pids-limit=256 \
       --memory=512m --memory-swap=512m --cpus=1 \
       --tmpfs /tmp:rw,noexec,nosuid,size=128m \
       --tmpfs /scratch:rw,noexec,nosuid,size=64m \
       --tmpfs /build:rw,exec,nosuid,nodev,size=128m \
       --user 10001:10001 \
       -v "$PWD:/workspace:ro" \
       -w /workspace \
       "$IMAGE_REF" \
       /runner/check-all.sh
     ```
   - Never run untrusted PoCs or advisory commits directly on a host holding GitHub, SSH, or Arbiter App signing credentials.
   - Save the offline check transcript and compute its SHA-256 digest (`sha256sum transcript.log`) for the ledger audit record.

3. **2-of-2 Human Sign-Off:**
   - Both reviewers independently verify the fix inside `check-runner@sha256` and post approval on the private advisory thread with `container_digest` and `check_transcript_sha256`.

4. **`T=0` Coordinated Merge and Advisory Publication:**
   - At `T=0`, a human Organization Admin merges the advisory temporary private fork into `main` through the GitHub Advisory UI (never via force-push or a premature public PR).
   - Publish the GitHub Security Advisory (GHSA) immediately and confirm `main-baseline.yml` records the new `main` commit baseline.

5. **Immutable `embargo_merge` Ledger Record:**
   - Immediately after `T=0`, append an `embargo_merge` event to `ledger.ndjson` on the orphan `ledger` branch and run `arbiter reduce`:
     ```json
     {
       "comment_id": 990001,
       "created_at": "2027-03-01T16:00:00Z",
       "type": "embargo_merge",
       "actor_account_id": 100001,
       "advisory_id": "GHSA-xxxx-xxxx-xxxx",
       "merge_commit_sha": "<40-hex-sha>",
       "container_digest": "sha256:...",
       "check_transcript_sha256": "sha256:...",
       "approver_owner_ids": [100, 200]
     }
     ```
   - The ledger requires at least 2 distinct active registered human approvers (`approver_owner_ids`) plus `advisory_id`, `merge_commit_sha`, `container_digest`, and `check_transcript_sha256`.

## Pre-Release Rehearsal

Rehearse this advisory path end-to-end with a synthetic private report before tagging `v1.0.0`.
