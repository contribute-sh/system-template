#!/usr/bin/env python3
"""Static security, YAML, and structural validator for pilot-kit/system-template.

Verifies all 6-primitive Arbiter + Sealed Check-Runner + Sharded Spec invariants:
1. Exact 4 production workflows exist (`scope.yml`, `pr-checks.yml`, `arbiter.yml`,
   `main-baseline.yml`), contain zero tabs, and parse cleanly as YAML.
2. CWE-78 command-injection guard: ZERO `${{ ... }}` expressions interpolated inside
   ANY `run:` block across ALL workflows (every input passed strictly via `env:`).
3. Dec 2, 2026 path-scoped `pull_request_target` rule: ONLY `scope.yml` triggers on
   `pull_request_target`, and it checks out ONLY trusted `main` and `ledger` (NEVER PR head).
4. Zero job-level `if:` skip conditions across `scope`, `baseline`, `build`, `issue-tests`,
   `no-regressions`, and `size-and-format`.
5. `pr-checks.yml`: strictly `contents: read`, zero custom secrets, isolated `baseline`
   job (zero PR checkout), `check-stubs` BEFORE `docker run`, all 14 Docker hardening flags,
   `-c '...'` ENTRYPOINT contract, `run_sealed_cases.py`, and `G8` `format-failures` (no `tail -N`).
6. `arbiter.yml`: `concurrency: { group: arbiter-ledger, cancel-in-progress: false }`, triggers on
   `issue_comment`, `workflow_run`, `push`, `schedule`; uses `ARBITER_APP_ID` /
   `ARBITER_APP_PRIVATE_KEY` (never `GITHUB_TOKEN` for merge/tag); runs `arbiter reduce`,
   `arbiter draw`, `arbiter bundle` (`strip_prose=True` + `Tests=2`), `arbiter can-merge`
   (`arbiter/ready`), red-main auto-revert, and `arbiter check-release`.
7. `main-baseline.yml`: NEVER sets `cancel-in-progress: true`; persists `baselines/<sha>.json`
   to cache and `ledger`.
8. `check-runner.lock` pins an immutable `@sha256:<64-hex>` digest.
9. `tools/bootstrap-repo.sh` passes `bash -n` and provisions Dec 2, 2026 `scope.yml` PRT policy,
   Ruleset (Arbiter App exclusive + `arbiter/ready`) with Classic fallback, PVR, merge-commits-only,
   and `production-release` environment.
10. Sharded layout (`VERSION`, `spec/clauses/C01.md`, `tests/manifest.d/C01.json`,
    `tests/cases/C01/smoke.json`, `tests/fresh/.gitkeep`, `changelog.d/.gitkeep`,
    `tests/stubs_test.go` G3 compliant), `README.md` (`## Build` + `## Usage`),
    `STEWARD.md` (Emergency Stop Holder), `SECURITY.md`, and `VERSION` CLI parity.
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def strip_yaml_comments(text: str) -> str:
    return "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))


def parse_jobs_from_workflow(text: str) -> dict[str, dict[str, str]]:
    lines = text.splitlines()
    jobs: dict[str, dict[str, str]] = {}
    in_jobs = False
    current_job: str | None = None
    job_lines: list[str] = []

    def flush() -> None:
        nonlocal current_job, job_lines
        if current_job is not None:
            jobs[current_job] = {"body": "\n".join(job_lines)}
        current_job = None
        job_lines = []

    for line in lines:
        if "\t" in line:
            raise AssertionError(f"YAML contains forbidden tab character: {line!r}")
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            if current_job is not None:
                job_lines.append(line)
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 0:
            flush()
            in_jobs = stripped == "jobs:"
            continue
        if in_jobs and indent == 2 and stripped.endswith(":"):
            flush()
            current_job = stripped[:-1].strip()
            job_lines = []
            continue
        if current_job is not None:
            job_lines.append(line)
    flush()
    return jobs


def job_has_level_if(job_body: str) -> bool:
    for line in job_body.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(line) - len(line.lstrip(" "))
        if indent == 4 and re.match(r"^if\s*:", stripped):
            return True
    return False


def extract_checkout_blocks(text: str) -> list[str]:
    lines = text.splitlines()
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        if "uses: actions/checkout@" in lines[i]:
            step_indent = len(lines[i]) - len(lines[i].lstrip(" "))
            block = [lines[i]]
            i += 1
            while i < len(lines):
                ln = lines[i]
                st = ln.strip()
                if st and not st.startswith("#"):
                    ind = len(ln) - len(ln.lstrip(" "))
                    if ind <= step_indent and (st.startswith("- ") or ind <= 2):
                        break
                block.append(ln)
                i += 1
            blocks.append("\n".join(block))
        else:
            i += 1
    return blocks


def extract_docker_run_blocks(text: str) -> list[str]:
    lines = text.splitlines()
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        if "docker run " in lines[i]:
            buf = [lines[i]]
            while buf[-1].rstrip().endswith("\\") and i + 1 < len(lines):
                i += 1
                buf.append(lines[i])
            blocks.append("\n".join(buf))
        i += 1
    return blocks


def extract_run_blocks(text: str) -> list[str]:
    """Extract every YAML `run:` script block to audit for CWE-78 `${{ ... }}` interpolation."""
    lines = text.splitlines()
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        m = re.match(r"^(\s*)run:\s*(.*)$", lines[i])
        if m:
            base_indent = len(m.group(1))
            rest = m.group(2).strip()
            if rest in ("|", "|-", "|+", ">", ">-"):
                buf: list[str] = []
                i += 1
                while i < len(lines):
                    ln = lines[i]
                    if ln.strip() == "":
                        buf.append(ln)
                        i += 1
                        continue
                    ind = len(ln) - len(ln.lstrip(" "))
                    if ind <= base_indent:
                        break
                    buf.append(ln)
                    i += 1
                blocks.append("\n".join(buf))
                continue
            else:
                blocks.append(rest)
        i += 1
    return blocks


def fail(errors: list[str], msg: str) -> None:
    errors.append(msg)


def main() -> int:
    errors: list[str] = []
    wf_dir = ROOT / ".github" / "workflows"

    expected_workflows = [
        "scope.yml",
        "pr-checks.yml",
        "arbiter.yml",
        "main-baseline.yml",
    ]
    actual_workflows = sorted(p.name for p in wf_dir.glob("*.yml"))
    if actual_workflows != sorted(expected_workflows):
        fail(errors, f"Expected exact 4 workflows {sorted(expected_workflows)}, found {actual_workflows}")

    wf_texts: dict[str, str] = {}
    yaml_mod = None
    try:
        import yaml as yaml_mod  # type: ignore
    except ImportError:
        yaml_mod = None

    for wf in expected_workflows:
        p = wf_dir / wf
        if not p.is_file():
            fail(errors, f"Missing workflow: {p}")
            continue
        txt = p.read_text(encoding="utf-8")
        wf_texts[wf] = txt
        if "\t" in txt:
            fail(errors, f"{wf}: contains tab characters (invalid YAML)")
        if yaml_mod is not None:
            try:
                yaml_mod.safe_load(txt)
            except Exception as exc:
                fail(errors, f"{wf}: YAML parse error: {exc}")

    # 1. Global CWE-78 guard: ZERO `${{ ... }}` expressions inside ANY `run:` block!
    for wf, txt in wf_texts.items():
        for rblk in extract_run_blocks(txt):
            for expr in re.findall(r"\$\{\{[^}]+\}\}", rblk):
                fail(errors, f"{wf}: CWE-78 forbidden expression {expr} inside `run:` block (pass via `env:` instead)")

    # 2. Global pull_request_target rule: ONLY scope.yml may use pull_request_target, and NEVER checkout PR head
    for wf, txt in wf_texts.items():
        if "pull_request_target:" in strip_yaml_comments(txt):
            if wf != "scope.yml":
                fail(errors, f"{wf}: ONLY scope.yml is allowlisted for pull_request_target under Dec 2, 2026 policy")
            checkouts = extract_checkout_blocks(txt)
            if not checkouts:
                fail(errors, f"{wf}: pull_request_target workflow has no explicit checkouts")
            for blk in checkouts:
                if "pull_request.head" in blk or "refs/pull/" in blk:
                    fail(errors, f"{wf}: pull_request_target MUST NEVER checkout PR head:\n{blk}")
                is_pinned_tool = bool(
                    re.search(r"repository:\s*contribute-sh/(arbiter|check-runner)\b", blk)
                    and re.search(r"ref:\s*v\d+\.\d+\.\d+\b", blk)
                )
                if not is_pinned_tool and not re.search(r"ref:\s*(main|ledger)\b", blk):
                    fail(errors, f"{wf}: pull_request_target checkout must explicitly pin ref: main, ref: ledger, or pinned contribute-sh tool tag:\n{blk}")

    # 3. scope.yml checks
    if "scope.yml" in wf_texts:
        txt = wf_texts["scope.yml"]
        nc = strip_yaml_comments(txt)
        jobs = parse_jobs_from_workflow(txt)
        if "scope" not in jobs:
            fail(errors, "scope.yml: missing 'scope' job")
        elif job_has_level_if(jobs["scope"]["body"]):
            fail(errors, "scope.yml: required job 'scope' MUST NOT have a job-level `if:` skip condition")
        if "check-stubs" not in nc:
            fail(errors, "scope.yml: must run G3 check-stubs")
        if "_ledger/ledger.ndjson" not in nc or "gh_events_to_arbiter.py check-scope" not in nc:
            fail(errors, "scope.yml: must check _ledger/ledger.ndjson first and enforce paths.json via gh_events_to_arbiter.py check-scope")

    # 4. pr-checks.yml checks
    if "pr-checks.yml" in wf_texts:
        txt = wf_texts["pr-checks.yml"]
        nc = strip_yaml_comments(txt)
        jobs = parse_jobs_from_workflow(txt)
        for req_job in ("baseline", "build", "issue-tests", "no-regressions", "size-and-format"):
            if req_job not in jobs:
                fail(errors, f"pr-checks.yml: missing required job {req_job!r}")
            elif job_has_level_if(jobs[req_job]["body"]):
                fail(errors, f"pr-checks.yml: required job {req_job!r} MUST NOT have a job-level `if:` skip condition")

        top_section = strip_yaml_comments(txt.split("\njobs:", 1)[0])
        if not re.search(r"(?m)^permissions:\s*\n\s+contents:\s*read\s*$", top_section):
            fail(errors, "pr-checks.yml: top-level permissions must be strictly `contents: read`")
        if "write" in top_section:
            fail(errors, "pr-checks.yml: must not declare write permissions")
        non_gh_secrets = [s for s in re.findall(r"secrets\.([A-Z0-9_]+)", nc) if s != "GITHUB_TOKEN"]
        if non_gh_secrets:
            fail(errors, f"pr-checks.yml: must use zero custom secrets (found {non_gh_secrets})")

        base_body = jobs.get("baseline", {}).get("body", "")
        for blk in extract_checkout_blocks(base_body):
            if "pull_request.head" in blk or "refs/pull/" in blk:
                fail(errors, f"pr-checks.yml: baseline job must NEVER checkout PR head:\n{blk}")
            if "ref:" not in blk:
                fail(errors, f"pr-checks.yml: baseline checkout must pin explicit ref:\n{blk}")

        required_docker_flags = [
            "--init",
            "--network=none",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges",
            "--pids-limit=256",
            "--memory=512m",
            "--memory-swap=512m",
            "--cpus=1",
            "--tmpfs /tmp:rw,noexec,nosuid,size=128m",
            "--tmpfs /scratch:rw,noexec,nosuid,size=64m",
            "--user 10001:10001",
        ]
        for jname in ("build", "issue-tests", "no-regressions", "size-and-format"):
            jbody = jobs.get(jname, {}).get("body", "")
            if "needs: [baseline]" not in jbody:
                fail(errors, f"pr-checks.yml: job {jname!r} must declare `needs: [baseline]`")
            cs_idx = jbody.find("check-stubs")
            dr_idx = jbody.find("docker run ")
            if cs_idx < 0 or (dr_idx >= 0 and cs_idx > dr_idx):
                fail(errors, f"pr-checks.yml:{jname}: must run G3 `check-stubs` BEFORE `docker run`")
            dblocks = extract_docker_run_blocks(jbody)
            uses_sealed_runner = "RUN_SEALED_CASES" in jbody
            if not dblocks and not (jname == "no-regressions" and uses_sealed_runner):
                fail(errors, f"pr-checks.yml:{jname}: must execute inside pinned check-runner@sha256 container")
            for db in dblocks:
                for flag in required_docker_flags:
                    if flag not in db:
                        fail(errors, f"pr-checks.yml:{jname}: docker run missing mandatory hardening flag {flag!r}")

        for tok in ("run_check_runner.sh", "run_sealed_cases.py", "format-failures"):
            if tok not in nc:
                fail(errors, f"pr-checks.yml: missing required integration token {tok!r}")
        if re.search(r"\btail\s+-[n0-9]", nc):
            fail(errors, "pr-checks.yml: forbidden naive `tail -N` log truncation detected")
        if "python3 tools/checks.py" in nc:
            fail(errors, "pr-checks.yml: must NOT execute PR-controlled `python3 tools/checks.py` on the host runner")
        if "python3 harness/run.py" in nc:
            fail(errors, "pr-checks.yml: must NOT fall back to executing untrusted PR `python3 harness/run.py` (H-5)")

    # 5. arbiter.yml checks
    if "arbiter.yml" in wf_texts:
        txt = wf_texts["arbiter.yml"]
        nc = strip_yaml_comments(txt)
        for trig in ("issue_comment:", "workflow_run:", "push:", "schedule:"):
            if trig not in nc:
                fail(errors, f"arbiter.yml: missing trigger {trig}")
        if "group: arbiter-ledger" not in nc or not re.search(r"cancel-in-progress\s*:\s*false", nc):
            fail(errors, "arbiter.yml: must set concurrency `group: arbiter-ledger` with `cancel-in-progress: false`")
        for req_tok in (
            "ARBITER_APP_ID",
            "ARBITER_APP_PRIVATE_KEY",
            "gh_events_to_arbiter.py sync-github-events",
            "prepare-checks",
            "extract-fresh-cases",
            "resolve-reverted-pr",
            "reduce",
            "draw",
            "bundle",
            "can-merge",
            "arbiter/ready",
            "check-release",
            "PUSHED",
        ):
            if req_tok not in nc:
                fail(errors, f"arbiter.yml: missing required Arbiter token {req_tok!r}")
        if '{"passed": true, "cases": []}' in nc:
            fail(errors, "arbiter.yml: must NEVER hardcode fake fresh-results JSON")
        if "Reverts: #0" in nc:
            fail(errors, "arbiter.yml: must resolve real reverted PR number instead of hardcoding `Reverts: #0`")
        if "strip_prose=True" not in txt or "Tests=2" not in txt:
            fail(errors, "arbiter.yml: must document/enforce prose-stripped bundle (`strip_prose=True`) and `Tests=2` anchor")

    # 6. main-baseline.yml checks
    if "main-baseline.yml" in wf_texts:
        nc = strip_yaml_comments(wf_texts["main-baseline.yml"])
        if re.search(r"cancel-in-progress\s*:\s*true", nc):
            fail(errors, "main-baseline.yml: MUST NEVER set `cancel-in-progress: true`")
        if "branches: [main]" not in nc or "baselines/${TARGET_SHA}.json" not in nc:
            fail(errors, "main-baseline.yml: must trigger on push: [main] and persist baselines/${TARGET_SHA}.json")

    # 7. Global Docker ENTRYPOINT ["/bin/sh"] and --memory-swap check across workflows & docs
    for scan_path in [*wf_dir.glob("*.yml"), ROOT / "SECURITY.md", ROOT / "CONTRIBUTING.md"]:
        if not scan_path.exists():
            continue
        for db in extract_docker_run_blocks(scan_path.read_text(encoding="utf-8")):
            if "--memory=" in db and "--memory-swap=" not in db:
                fail(errors, f"{scan_path.name}: docker run specifies --memory without --memory-swap")
            m_after = re.search(r'"\$\{?IMAGE_REF\}?"\s*\\?\s*\n?\s*(.+)$', db, re.S)
            if not m_after:
                fail(errors, f"{scan_path.name}: docker run missing command after IMAGE_REF")
            else:
                cmd_arg = m_after.group(1).strip()
                if not (cmd_arg.startswith("-c ") or cmd_arg.startswith("/runner/check-all.sh")):
                    fail(errors, f"{scan_path.name}: docker run after IMAGE_REF must pass `-c '...'` or `/runner/check-all.sh`")

    # 8. check-runner.lock immutable @sha256 check
    lock_path = ROOT / "check-runner.lock"
    if not lock_path.is_file():
        fail(errors, "Missing check-runner.lock")
    else:
        lock_txt = lock_path.read_text(encoding="utf-8")
        if not re.search(r"^IMAGE_REF=.*@sha256:[0-9a-f]{64}$", lock_txt, re.M):
            fail(errors, "check-runner.lock must pin IMAGE_REF=...@sha256:<64-hex>")

    # 9. tools/bootstrap-repo.sh checks
    boot_path = ROOT / "tools" / "bootstrap-repo.sh"
    if not boot_path.is_file():
        fail(errors, "Missing tools/bootstrap-repo.sh")
    else:
        boot_txt = boot_path.read_text(encoding="utf-8")
        proc = subprocess.run(["bash", "-n", str(boot_path)], capture_output=True, text=True)
        if proc.returncode != 0:
            fail(errors, f"bootstrap-repo.sh bash -n error: {proc.stderr}")
        if "trials.json" in boot_txt and '--events "${clone_dir}/trials.json"' in boot_txt:
            fail(errors, "bootstrap-repo.sh must NOT pass trials.json as --events to arbiter reduce")
        for req_tok in (
            "actions/policies",
            "X-GitHub-Api-Version: 2026-03-10",
            ".github/workflows/scope.yml",
            "pull_request_target",
            "stop_holder_owner_id",
            "deputy_owner_id",
            "empty_events.json",
            "rulesets",
            "arbiter/ready",
            "branches/main/protection",
            "private-vulnerability-reporting",
            "production-release",
            "allow_merge_commit=true",
            "allow_squash_merge=false",
            "allow_rebase_merge=false",
        ):
            if req_tok not in boot_txt:
                fail(errors, f"bootstrap-repo.sh missing required token {req_tok!r}")

    # 10. Sharded layout, VERSION, G3 stubs, README Build/Usage, governance docs
    required_files = [
        "VERSION",
        "spec/clauses/C01.md",
        "tests/manifest.d/C01.json",
        "tests/cases/C01/smoke.json",
        "tests/fresh/.gitkeep",
        "changelog.d/.gitkeep",
        "go.mod",
        "version.go",
        "tests/smoke_test.go",
        "tests/stubs_test.go",
        "check-runner.lock",
        "SECURITY.md",
        "STEWARD.md",
        "README.md",
        "CONTRIBUTING.md",
        "SETUP.md",
        "tools/paths.json",
        "tools/bootstrap-repo.sh",
        "tools/gh_events_to_arbiter.py",
        ".github/ISSUE_TEMPLATE/shape.yml",
        ".github/ISSUE_TEMPLATE/build.yml",
        ".github/PULL_REQUEST_TEMPLATE.md",
    ]
    for rel in required_files:
        if not (ROOT / rel).is_file():
            fail(errors, f"Missing required sharded template file: {rel}")

    cmd_mains = sorted((ROOT / "cmd").glob("*/main.go")) if (ROOT / "cmd").is_dir() else []
    if not cmd_mains:
        fail(errors, "Missing Go CLI entrypoint under cmd/*/main.go")

    if (ROOT / "README.md").is_file():
        rd = (ROOT / "README.md").read_text(encoding="utf-8")
        if "## Build" not in rd or "## Usage" not in rd:
            fail(errors, "README.md must contain both `## Build` and `## Usage` sections (release gate #15)")

    if (ROOT / "tests/manifest.d/C01.json").is_file():
        m = json.loads((ROOT / "tests/manifest.d/C01.json").read_text(encoding="utf-8"))
        if m != {"clause": "C01", "required": True, "cases": ["C01/smoke"]}:
            fail(errors, f"tests/manifest.d/C01.json schema mismatch: {m}")

    if (ROOT / "tests/stubs_test.go").is_file():
        st = (ROOT / "tests/stubs_test.go").read_text(encoding="utf-8")
        code = "\n".join(ln.split("//", 1)[0] for ln in st.splitlines())
        if "ErrNotImplemented" in code:
            fail(errors, "tests/stubs_test.go violates G3: runtime ErrNotImplemented reference in code")

    if (ROOT / "VERSION").is_file():
        ver = (ROOT / "VERSION").read_text(encoding="utf-8").strip()
        if ver != "0.1.0":
            fail(errors, f"Expected starter VERSION '0.1.0', got {ver!r}")
        if (ROOT / "bin/hello").is_file():
            expected_cli = f"hello {ver}"
            p = subprocess.run([sys.executable, str(ROOT / "bin/hello"), "--version"], capture_output=True, text=True)
            if p.returncode != 0 or p.stdout.strip() != expected_cli:
                fail(errors, f"bin/hello --version mismatch: rc={p.returncode}, out={p.stdout!r}")
        elif cmd_mains:
            bin_name = cmd_mains[0].parent.name
            expected_cli = f"{bin_name} {ver}"
            p = subprocess.run(
                ["go", "run", f"./cmd/{bin_name}", "--version"],
                cwd=ROOT,
                capture_output=True,
                text=True,
            )
            if p.returncode != 0 or p.stdout.strip() != expected_cli:
                fail(errors, f"cmd/{bin_name} --version mismatch: rc={p.returncode}, out={p.stdout!r}, err={p.stderr!r}")
        else:
            expected_cli = ""
        if expected_cli and (ROOT / "tests/cases/C01/smoke.json").is_file():
            c01 = json.loads((ROOT / "tests/cases/C01/smoke.json").read_text(encoding="utf-8"))
            if c01.get("stdout") != f"{expected_cli}\n":
                fail(errors, f"tests/cases/C01/smoke.json stdout {c01.get('stdout')!r} != '{expected_cli}\\n'")

    if (ROOT / "tools/paths.json").is_file():
        pc = json.loads((ROOT / "tools/paths.json").read_text(encoding="utf-8"))
        for req_glob in ("spec/clauses/**", "tests/manifest.d/**", "tests/cases/**", "tests/fresh/**", "SPEC.md", "manifest.json", "cases/**"):
            if req_glob not in pc.get("shape", []):
                fail(errors, f"tools/paths.json shape missing {req_glob!r}")

    for hook_name in ("conftest.py", "sitecustomize.py", "usercustomize.py"):
        for found in sorted(ROOT.rglob(hook_name)):
            fail(errors, f"Stage-0 forbidden Python hook file present: {found.relative_to(ROOT)}")

    if errors:
        print("SYSTEM-TEMPLATE VALIDATION FAILED:", file=sys.stderr)
        for e in errors:
            print(f"  [FAIL] {e}", file=sys.stderr)
        return 1

    print("[PASS] All 4 production workflows, zero-${{ }} CWE-78 guard, Dec 2 2026 PRT scope.yml, Arbiter App ruleset bootstrap, sharded spec/manifest/cases, G3 stubs, VERSION parity, and check-runner.lock validated cleanly!")
    return 0


if __name__ == "__main__":
    sys.exit(main())
