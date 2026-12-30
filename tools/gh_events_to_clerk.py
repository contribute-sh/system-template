#!/usr/bin/env python3
"""Trusted GitHub-to-Clerk bridge and scope evaluator (pure Python 3 stdlib).

Always invoked from trusted `main` (never from untrusted PR code) by
`.github/workflows/clerk.yml` and `.github/workflows/scope.yml`.

Subcommands:
  convert-comments     Convert raw GitHub REST /issues/comments (and optional
                       issues/pulls lists) into canonical `clerk reduce` Event JSON.
  check-scope          Enforce `tools/paths.json`, PR header parsing, claim/role
                       authorization, and `issue_body_hash` against trusted state.
  prepare-checks       Normalize GitHub /commits/{sha}/check-runs into fail-closed
                       `clerk can-merge --checks` payload requiring all 5 checks.
  extract-fresh-cases  Extract fresh case JSON payloads for a PR from `state.json`
                       into a host directory for `run_sealed_cases.py`.
  resolve-reverted-pr  Resolve the merged PR number for a commit SHA from GitHub
                       /commits/{sha}/pulls JSON and/or commit message.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import pathlib
import re
import sys
from typing import Any

# Ensure sibling `tools/common.py` is importable when invoked as a script.
TOOLS_DIR = pathlib.Path(__file__).resolve().parent
if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import common  # noqa: E402

REQUIRED_CHECKS = (
    "scope",
    "build",
    "issue-tests",
    "no-regressions",
    "size-and-format",
)

_VIRTUAL_PREFIX_RE = re.compile(r"^\[([a-zA-Z0-9._-]+)\]\s+(.*)$")
_SLASH_CMD_RE = re.compile(r"^/([a-zA-Z0-9_-]+)(?:\s+(.*))?$")
_ISSUE_URL_NUM_RE = re.compile(r"/issues/(\d+)$")
_PR_MERGE_MSG_RE = re.compile(r"(?:Merge pull request #(\d+)|\(#(\d+)\))")
_HYPHEN_FRESH_RE = re.compile(r"(?im)^([ \t]*)fresh-case(-path)?([ \t]*:)")

PR_SCOPED_COMMANDS = frozenset({
    "confirm",
    "object",
    "dispute",
    "ruling",
    "uphold",
    "dismiss",
    "merge",
    "revert",
    "signoff",
})

ISSUE_SCOPED_COMMANDS = frozenset({
    "ready",
    "claim",
    "release",
    "lapse",
    "amend",
})

SYSTEM_SCOPED_COMMANDS = frozenset({
    "stop",
    "resume",
    "release-tag",
    "release_tag",
})

ALL_CLERK_COMMANDS = PR_SCOPED_COMMANDS | ISSUE_SCOPED_COMMANDS | SYSTEM_SCOPED_COMMANDS


def normalize_comment_body(body: str) -> str:
    """Normalize hyphenated `Fresh-Case:` / `Fresh-Case-Path:` to Clerk parser keys."""
    def _repl(match: re.Match[str]) -> str:
        indent, path_suffix, colon = match.group(1), match.group(2) or "", match.group(3)
        key = "fresh_case_path" if path_suffix else "fresh_case"
        return f"{indent}{key}{colon}"

    return _HYPHEN_FRESH_RE.sub(_repl, body.replace("\r\n", "\n"))


def parse_leading_command(body: str) -> tuple[str, str] | None:
    """Return `(virtual_actor, command_name)` if comment starts with a Clerk command."""
    trimmed = (body or "").strip()
    if not trimmed:
        return None
    first = trimmed.replace("\r\n", "\n").splitlines()[0].strip()
    if first.startswith("[ledger]") or first.startswith("[clerk]"):
        return None
    virtual_actor = ""
    if m_v := _VIRTUAL_PREFIX_RE.match(first):
        virtual_actor = m_v.group(1).strip()
        first = m_v.group(2).strip()
    m_cmd = _SLASH_CMD_RE.match(first)
    if not m_cmd:
        return None
    cmd = m_cmd.group(1).strip().lower()
    if cmd not in ALL_CLERK_COMMANDS:
        return None
    return virtual_actor, cmd


def hash_issue_body(body: str) -> str:
    """Canonical SHA-256 hash matching `clerk/ledger` issue body normalization."""
    normalized = (body or "").replace("\r\n", "\n").strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def extract_issue_number_from_url(issue_url: str) -> int:
    m = _ISSUE_URL_NUM_RE.search((issue_url or "").strip())
    return int(m.group(1)) if m else 0


def convert_github_comments(
    raw_comments: list[dict[str, Any]],
    pr_numbers: set[int] | None = None,
    repo_id: int = 0,
) -> list[dict[str, Any]]:
    """Convert raw GitHub REST /issues/comments objects to canonical Clerk Event dicts."""
    pr_set = set(pr_numbers or ())
    events: list[dict[str, Any]] = []
    for raw in raw_comments:
        if not isinstance(raw, dict):
            continue
        cid = int(raw.get("id") or 0)
        created_at = str(raw.get("created_at") or "").strip()
        body = str(raw.get("body") or "")
        if cid <= 0 or not created_at:
            continue
        parsed = parse_leading_command(body)
        if parsed is None:
            continue
        virtual_actor, cmd = parsed
        user = raw.get("user") or {}
        actor_id = int(user.get("id") or 0)
        actor_login = str(user.get("login") or "").strip()
        target_num = extract_issue_number_from_url(str(raw.get("issue_url") or ""))
        if target_num == 0:
            target_num = int(raw.get("issue_number") or raw.get("pr_number") or 0)

        ev: dict[str, Any] = {
            "comment_id": cid,
            "created_at": created_at,
            "type": "issue_comment",
            "actor_account_id": actor_id,
            "actor_login": actor_login,
            "comment_body": normalize_comment_body(body),
        }
        if repo_id > 0:
            ev["github_repo_id"] = repo_id
        if virtual_actor:
            ev["virtual_actor"] = virtual_actor
        if target_num > 0:
            if target_num in pr_set or cmd in PR_SCOPED_COMMANDS:
                ev["pr_number"] = target_num
            elif cmd in ISSUE_SCOPED_COMMANDS:
                ev["issue_number"] = target_num
            else:
                ev["issue_number"] = target_num
        events.append(ev)

    events.sort(key=lambda e: (str(e["created_at"]), int(e["comment_id"])))
    return events


def check_scope_against_paths(
    paths_cfg: common.Paths,
    pr: dict[str, Any],
    pr_files: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
    live_issue: dict[str, Any] | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Strictly enforce tools/paths.json, PR headers, and ledger claim/role state."""
    problems: list[str] = []
    notes: list[str] = []

    body = str(pr.get("body") or "")
    parsed = common.parse_pull_text(body)
    problems.extend(parsed.problems)

    declared_changed = pr.get("changed_files")
    if isinstance(declared_changed, int) and declared_changed != len(pr_files):
        problems.append(
            f"GitHub listed {len(pr_files)} of {declared_changed} changed files; refusing partial scope check"
        )

    files: list[str] = []
    for entry in pr_files:
        fname = str(entry.get("filename") or "").strip()
        prev = str(entry.get("previous_filename") or "").strip()
        for candidate in (fname, prev):
            if not candidate:
                continue
            if candidate.startswith("/") or ".." in candidate.split("/") or "\\" in candidate:
                problems.append(f"unsafe file path in PR diff: {candidate!r}")
                continue
            files.append(candidate)
    files = sorted(set(files))
    if not files:
        problems.append("the change touches no file")
        return False, problems, notes

    if parsed.kind is None:
        return False, problems, notes

    actor_id = int((pr.get("user") or {}).get("id") or 0)
    meta = (state or {}).get("meta") or {}
    stop_holder_id = int(meta.get("stop_holder_owner_id") or meta.get("steward_owner_id") or 0)
    deputy_id = int(meta.get("deputy_owner_id") or 0)
    privileged_ids = {x for x in (stop_holder_id, deputy_id) if x > 0}

    if parsed.kind == common.UPKEEP_KIND:
        if privileged_ids and actor_id not in privileged_ids:
            problems.append("an upkeep pull request must come from the Emergency Stop Holder or Deputy")
        notes.append(f"upkeep PR touches {len(files)} file(s)")
        return not problems, problems, notes

    if parsed.kind == common.REVERT_KIND:
        if state and parsed.number:
            prs_map = state.get("pull_requests") or {}
            target = prs_map.get(str(parsed.number))
            if target is None:
                problems.append(f"PR #{parsed.number} is not recorded in ledger state")
            else:
                target_files = set(target.get("changed_files") or [])
                if target_files:
                    for path in files:
                        if path not in target_files:
                            problems.append(f"{path} was not changed by #{parsed.number}, so a revert cannot touch it")
        notes.append(f"revert PR #{parsed.number} touches {len(files)} file(s)")
        return not problems, problems, notes

    # Issue PR (shape or build): NEVER allowed to touch any upkeep/protected file!
    issue_kind: str | None = None
    allowed_globs: list[str] = []
    issue_record: dict[str, Any] | None = None
    if state and parsed.number:
        issue_record = (state.get("issues") or {}).get(str(parsed.number))
        if issue_record is None:
            problems.append(f"issue #{parsed.number} is not recorded in ledger state")
        else:
            status = str(issue_record.get("status") or "")
            if status not in ("claimed", "ready", "merged"):
                problems.append(f"issue #{parsed.number} status is {status!r}, not ready/claimed")
            issue_kind = str(issue_record.get("kind") or issue_record.get("issue_kind") or "").lower() or None
            allowed_globs = list(issue_record.get("allowed_files") or [])
            claim = issue_record.get("active_claim") or {}
            claimed_by = int(claim.get("owner_id") or 0)
            if claimed_by > 0 and actor_id > 0:
                m2o = (state.get("machine_to_owner") or {})
                resolved_actor = int(m2o.get(str(actor_id), actor_id))
                if resolved_actor != claimed_by and actor_id != claimed_by:
                    problems.append(f"issue #{parsed.number} is claimed by owner {claimed_by}, not actor {actor_id}")
            ready_mark = issue_record.get("ready_mark") or {}
            pinned_hash = str(
                ready_mark.get("issue_body_hash")
                or issue_record.get("ready_body_hash")
                or issue_record.get("issue_body_hash")
                or ""
            )
            if pinned_hash and live_issue is not None:
                live_hash = hash_issue_body(str(live_issue.get("body") or ""))
                norm_pinned = pinned_hash.removeprefix("sha256:")
                norm_live = live_hash.removeprefix("sha256:")
                if norm_live != norm_pinned:
                    problems.append(f"ISSUE_BODY_MUTATED: issue #{parsed.number} changed after /ready")

    if live_issue is not None:
        live_spec = common.parse_issue(str(live_issue.get("body") or ""), paths_cfg)
        if issue_kind is None and live_spec.kind:
            issue_kind = live_spec.kind
        if not allowed_globs and live_spec.files:
            allowed_globs = list(live_spec.files)

    # Strictly enforce paths.json classes for every changed file regardless of state availability!
    for path in files:
        actual = paths_cfg.classify(path)
        if actual == common.UPKEEP:
            problems.append(common.file_class_problem(issue_kind or common.BUILD_ISSUE, path, actual))
            continue
        if issue_kind == common.BUILD_ISSUE and actual != common.BUILD:
            problems.append(common.file_class_problem(common.BUILD_ISSUE, path, actual))
        elif issue_kind == common.SHAPE_ISSUE and actual != common.SHAPE:
            problems.append(common.file_class_problem(common.SHAPE_ISSUE, path, actual))
        if allowed_globs and not any(common.matches(pat, path) for pat in allowed_globs):
            problems.append(f"{path} is outside the files that issue #{parsed.number} lists")

    notes.append(f"issue #{parsed.number} ({issue_kind or 'unspecified'}) touches {len(files)} file(s)")
    return not problems, problems, notes


def normalize_check_runs(
    head_sha: str,
    raw_runs: list[dict[str, Any]],
    required_names: tuple[str, ...] = REQUIRED_CHECKS,
) -> dict[str, Any]:
    """Build fail-closed GitHub check_runs payload with newest run per check & all 5 required checks."""
    newest_by_name: dict[str, dict[str, Any]] = {}
    for run in raw_runs:
        if not isinstance(run, dict):
            continue
        run_sha = str(run.get("head_sha") or head_sha).strip()
        if head_sha and run_sha and run_sha != head_sha:
            continue
        name = str(run.get("name") or "").strip()
        if not name:
            continue
        prev = newest_by_name.get(name)
        if prev is None or int(run.get("id") or 0) >= int(prev.get("id") or 0):
            newest_by_name[name] = {
                "id": int(run.get("id") or 0),
                "name": name,
                "status": str(run.get("status") or ""),
                "conclusion": str(run.get("conclusion") or ""),
                "head_sha": run_sha,
            }

    out_runs: list[dict[str, Any]] = [
        entry for _, entry in sorted(newest_by_name.items())
    ]

    return {
        "head_sha": head_sha,
        "required_checks": list(required_names),
        "check_runs": out_runs,
    }


def extract_fresh_cases_for_pr(state: dict[str, Any], pr_number: int, out_dir: pathlib.Path) -> dict[str, Any]:
    """Extract inline fresh_case payloads for PR #N into out_dir for sealed execution."""
    prs = state.get("pull_requests") or {}
    pr = prs.get(str(pr_number)) or {}
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    referenced_paths: list[str] = []

    for idx, conf in enumerate(pr.get("confirmations") or [], start=1):
        if conf.get("voided") or conf.get("voided_reason"):
            continue
        fc = conf.get("fresh_case")
        if isinstance(fc, dict) and fc:
            case_id = str(fc.get("id") or f"confirm-{conf.get('comment_id', idx)}")
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", case_id).strip("_") or f"confirm-{idx}"
            dest = out_dir / f"{safe_name}.json"
            dest.write_text(json.dumps(fc, indent=2) + "\n", encoding="utf-8")
            extracted.append(str(dest))
        fcp = str(conf.get("fresh_case_path") or "").strip()
        if fcp:
            referenced_paths.append(fcp)

    return {
        "pr_number": pr_number,
        "extracted_files": extracted,
        "referenced_paths": referenced_paths,
        "total_fresh": len(extracted) + len(referenced_paths),
    }


def resolve_reverted_pr_number(pulls_for_commit: list[dict[str, Any]], commit_message: str = "") -> int:
    """Resolve the merged PR number from GitHub /commits/{sha}/pulls or commit message."""
    for pr in pulls_for_commit:
        if not isinstance(pr, dict):
            continue
        num = int(pr.get("number") or 0)
        if num > 0 and (pr.get("merged_at") or pr.get("state") == "closed"):
            return num
    for pr in pulls_for_commit:
        if isinstance(pr, dict) and int(pr.get("number") or 0) > 0:
            return int(pr["number"])
    if m := _PR_MERGE_MSG_RE.search(commit_message or ""):
        return int(m.group(1) or m.group(2))
    return 0


def cmd_convert_comments(args: argparse.Namespace) -> int:
    raw = json.loads(pathlib.Path(args.comments).read_text(encoding="utf-8"))
    if not isinstance(raw, list):
        sys.exit("ERROR: --comments file must contain a JSON array")
    pr_numbers: set[int] = set()
    if args.prs and pathlib.Path(args.prs).is_file():
        prs = json.loads(pathlib.Path(args.prs).read_text(encoding="utf-8"))
        if isinstance(prs, list):
            pr_numbers = {int(p["number"]) for p in prs if isinstance(p, dict) and p.get("number")}
    events = convert_github_comments(raw, pr_numbers=pr_numbers, repo_id=args.repo_id)
    text = json.dumps(events, indent=2) + "\n"
    if args.out:
        pathlib.Path(args.out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


def cmd_check_scope(args: argparse.Namespace) -> int:
    paths_cfg = common.Paths.from_text(pathlib.Path(args.paths).read_text(encoding="utf-8"))
    pr = json.loads(pathlib.Path(args.pr).read_text(encoding="utf-8"))
    pr_files = json.loads(pathlib.Path(args.files).read_text(encoding="utf-8"))
    state = None
    if args.state and pathlib.Path(args.state).is_file():
        state = json.loads(pathlib.Path(args.state).read_text(encoding="utf-8"))
    live_issue = None
    if args.issue and pathlib.Path(args.issue).is_file():
        live_issue = json.loads(pathlib.Path(args.issue).read_text(encoding="utf-8"))

    passed, problems, notes = check_scope_against_paths(paths_cfg, pr, pr_files, state=state, live_issue=live_issue)
    report = {"passed": passed, "problems": problems, "notes": notes}
    print(json.dumps(report, indent=2))
    return 0 if passed else 1


def cmd_prepare_checks(args: argparse.Namespace) -> int:
    raw = json.loads(pathlib.Path(args.check_runs).read_text(encoding="utf-8"))
    runs = raw.get("check_runs", raw) if isinstance(raw, dict) else raw
    if not isinstance(runs, list):
        sys.exit("ERROR: --check-runs must be a JSON list or object containing check_runs")
    req = tuple(r.strip() for r in args.required.split(",") if r.strip()) if args.required else REQUIRED_CHECKS
    payload = normalize_check_runs(args.head_sha, runs, required_names=req)
    text = json.dumps(payload, indent=2) + "\n"
    if args.out:
        pathlib.Path(args.out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


def cmd_extract_fresh(args: argparse.Namespace) -> int:
    state = json.loads(pathlib.Path(args.state).read_text(encoding="utf-8"))
    info = extract_fresh_cases_for_pr(state, args.pr, pathlib.Path(args.out_dir))
    print(json.dumps(info, indent=2))
    return 0


def cmd_resolve_reverted_pr(args: argparse.Namespace) -> int:
    pulls: list[dict[str, Any]] = []
    if args.pulls and pathlib.Path(args.pulls).is_file():
        raw = json.loads(pathlib.Path(args.pulls).read_text(encoding="utf-8"))
        if isinstance(raw, list):
            pulls = raw
    num = resolve_reverted_pr_number(pulls, commit_message=args.commit_msg or "")
    print(num)
    return 0 if num > 0 else 1


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GitHub-to-Clerk event bridge and scope checker.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_conv = sub.add_parser("convert-comments")
    p_conv.add_argument("--comments", required=True)
    p_conv.add_argument("--prs", default="")
    p_conv.add_argument("--repo-id", type=int, default=0)
    p_conv.add_argument("--out", default="")
    p_conv.set_defaults(func=cmd_convert_comments)

    p_scope = sub.add_parser("check-scope")
    p_scope.add_argument("--paths", required=True)
    p_scope.add_argument("--pr", required=True)
    p_scope.add_argument("--files", required=True)
    p_scope.add_argument("--state", default="")
    p_scope.add_argument("--issue", default="")
    p_scope.set_defaults(func=cmd_check_scope)

    p_chk = sub.add_parser("prepare-checks")
    p_chk.add_argument("--head-sha", required=True)
    p_chk.add_argument("--check-runs", required=True)
    p_chk.add_argument("--required", default=",".join(REQUIRED_CHECKS))
    p_chk.add_argument("--out", default="")
    p_chk.set_defaults(func=cmd_prepare_checks)

    p_fresh = sub.add_parser("extract-fresh-cases")
    p_fresh.add_argument("--state", required=True)
    p_fresh.add_argument("--pr", type=int, required=True)
    p_fresh.add_argument("--out-dir", required=True)
    p_fresh.set_defaults(func=cmd_extract_fresh)

    p_rev = sub.add_parser("resolve-reverted-pr")
    p_rev.add_argument("--pulls", default="")
    p_rev.add_argument("--commit-msg", default="")
    p_rev.set_defaults(func=cmd_resolve_reverted_pr)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
