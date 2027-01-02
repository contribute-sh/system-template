#!/usr/bin/env python3
"""Trusted GitHub-to-Arbiter bridge and scope evaluator (pure Python 3 stdlib).

Always invoked from trusted `main` (never from untrusted PR code) by
`.github/workflows/arbiter.yml` and `.github/workflows/scope.yml`.

Subcommands:
  convert-comments       Convert raw GitHub REST /issues/comments into canonical Arbiter Event JSON.
  sync-github-events     Convert comments, open/recent PRs, open issues, and >=90d unregistered users
                         into canonical Arbiter Event JSON (auto-register, issue_opened, pr_opened,
                         pr_synchronize, pr_merged, pr_closed, issue_comment).
  check-scope            Enforce `tools/paths.json`, PR header parsing, claim/role
                         authorization, and `issue_body_hash` against trusted state.
  prepare-checks         Normalize GitHub /commits/{sha}/check-runs into fail-closed
                         `arbiter can-merge --checks` payload requiring all 5 checks.
  evaluate-sealed-checks Enforce Stage-0, 0-skip, fresh-case, and Shape vs Build PR rules
                         against `run_sealed_cases.py` JSON + trusted `main` baseline.
  extract-fresh-cases    Extract fresh case JSON payloads for a PR from `state.json`
                         into a host directory for `run_sealed_cases.py`.
  resolve-reverted-pr    Resolve the merged PR number for a commit SHA from GitHub
                         /commits/{sha}/pulls JSON and/or commit message.
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import posixpath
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

# Deterministic collision-free int64 synthetic comment_id namespaces (well above GitHub IDs).
SYNTH_REGISTER_BASE = 9_100_000_000_000
SYNTH_RELAY_REGISTER_OFFSET = 50_000_000_000
SYNTH_PR_OPENED_BASE = 9_200_000_000_000
SYNTH_PR_SYNC_BASE = 9_300_000_000_000
SYNTH_DRAW_BASE = 9_400_000_000_000
SYNTH_PR_MERGED_BASE = 9_500_000_000_000
SYNTH_PR_CLOSED_BASE = 9_600_000_000_000
SYNTH_CHECKS_BASE = 9_700_000_000_000
SYNTH_ISSUE_OPEN_BASE = 9_800_000_000_000
SYNTH_LAPSE_BASE = 9_900_000_000_000
SYNTH_HASH_MOD = 100_000_000_000

CLAIM_INACTIVITY_LIMIT_SEC = 48 * 3600
CLAIM_HARD_MAX_ACTIVE_LIMIT_SEC = 7 * 24 * 3600

# Stage 1.5 Patch Relay disjoint owner_id namespace (strictly verified against trusted relay_bot_id).
RELAY_OWNER_MIN = 8_000_000_000_000
RELAY_OWNER_MAX = 8_999_999_999_999
DEFAULT_RELAY_BOT_ID = 272759852
RELAY_ALLOWED_COMMANDS = frozenset({"claim", "release"})

MIN_ACCOUNT_AGE_DAYS = 90

_VIRTUAL_PREFIX_RE = re.compile(r"^\[([a-zA-Z0-9._-]+)\]\s+(.*)$")
_RELAY_COMMENT_PREFIX_RE = re.compile(
    r"^\[(?:relay|desk):(\d{13}):([a-z0-9][a-z0-9-]{1,30}[a-z0-9])\]\s+(/.*)$"
)
_RELAY_OWNER_HEADER_RE = re.compile(
    r"(?im)^[ \t]*(?:Relay|Desk)-Owner[ \t]*:[ \t]*(\d{13})[ \t]+\(([a-z0-9][a-z0-9-]{1,30}[a-z0-9])\)[ \t]*$"
)
_SLASH_CMD_RE = re.compile(r"^/([a-zA-Z0-9_-]+)(?:\s+(.*))?$")
_ISSUE_URL_NUM_RE = re.compile(r"/issues/(\d+)$")
_PR_MERGE_MSG_RE = re.compile(r"(?:Merge pull request #(\d+)|\(#(\d+)\))")
_HYPHEN_FRESH_RE = re.compile(r"(?im)^([ \t]*)fresh-case(-path)?([ \t]*:)")
_AGENT_HEADER_RE = re.compile(r"(?im)^[ \t]*Agent[ \t]*:[ \t]*(.+?)[ \t]*$")
_MODEL_HEADER_RE = re.compile(r"(?im)^[ \t]*Model[ \t]*:[ \t]*(.+?)[ \t]*$")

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

ALL_ARBITER_COMMANDS = PR_SCOPED_COMMANDS | ISSUE_SCOPED_COMMANDS | SYSTEM_SCOPED_COMMANDS


def deterministic_synth_id(base: int, key: str) -> int:
    digest = hashlib.sha256(key.encode("utf-8")).hexdigest()
    return base + (int(digest[:12], 16) % SYNTH_HASH_MOD)


def parse_iso_utc(ts: str) -> dt.datetime | None:
    s = (ts or "").strip()
    if not s:
        return None
    try:
        parsed = dt.datetime.fromisoformat(s.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc)
    except ValueError:
        return None


def fmt_iso_utc(when: dt.datetime) -> str:
    return when.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def infer_model_family(model: str = "", agent: str = "") -> str:
    """Map declared PR Model/Agent strings to canonical family identifiers for G2 draws."""
    hay = f"{model} {agent}".strip().lower()
    if not hay:
        return "external"
    rules = (
        ("anthropic", ("claude", "anthropic", "sonnet", "opus", "haiku")),
        ("openai", ("gpt", "codex", "openai", "o1-", "o3-", "o4-")),
        ("xai", ("grok", "xai")),
        ("google", ("gemini", "google", "antigravity")),
        ("muse", ("muse",)),
        ("deepseek", ("deepseek",)),
        ("meta", ("llama", "meta")),
        ("mistral", ("mistral", "codestral")),
        ("qwen", ("qwen",)),
    )
    for fam, needles in rules:
        if any(n in hay for n in needles):
            return fam
    tok = re.sub(r"[^a-z0-9]+", "-", (model or agent).strip().lower()).strip("-")
    if tok:
        return tok.split("-")[0][:24] or "external"
    return "external"


def extract_agent_model_headers(body: str) -> tuple[str, str]:
    clean = re.sub(r"<!--.*?-->", "", (body or "").replace("\r\n", "\n"), flags=re.S)
    m_agent = _AGENT_HEADER_RE.search(clean)
    m_model = _MODEL_HEADER_RE.search(clean)
    agent = m_agent.group(1).strip() if m_agent else ""
    model = m_model.group(1).strip() if m_model else ""
    return agent, model


def normalize_comment_body(body: str) -> str:
    """Normalize hyphenated `Fresh-Case:` / `Fresh-Case-Path:` to Arbiter parser keys."""
    def _repl(match: re.Match[str]) -> str:
        indent, path_suffix, colon = match.group(1), match.group(2) or "", match.group(3)
        key = "fresh_case_path" if path_suffix else "fresh_case"
        return f"{indent}{key}{colon}"

    return _HYPHEN_FRESH_RE.sub(_repl, body.replace("\r\n", "\n"))


def parse_leading_command(body: str) -> tuple[str, str] | None:
    """Return `(virtual_actor, command_name)` if comment starts with a Arbiter command."""
    trimmed = (body or "").strip()
    if not trimmed:
        return None
    first = trimmed.replace("\r\n", "\n").splitlines()[0].strip()
    if first.startswith("[ledger]") or first.startswith("[arbiter]") or first.startswith("[clerk]"):
        return None
    virtual_actor = ""
    if m_v := _VIRTUAL_PREFIX_RE.match(first):
        virtual_actor = m_v.group(1).strip()
        first = m_v.group(2).strip()
    m_cmd = _SLASH_CMD_RE.match(first)
    if not m_cmd:
        return None
    cmd = m_cmd.group(1).strip().lower()
    if cmd not in ALL_ARBITER_COMMANDS:
        return None
    return virtual_actor, cmd


def hash_issue_body(body: str) -> str:
    """Canonical SHA-256 hash matching `arbiter/ledger` NormalizeIssueBody."""
    s = (body or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = [ln.rstrip(" \t") for ln in s.split("\n")]
    normalized = "\n".join(lines).strip()
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def extract_issue_number_from_url(issue_url: str) -> int:
    m = _ISSUE_URL_NUM_RE.search((issue_url or "").strip())
    return int(m.group(1)) if m else 0


def default_relay_bot_id() -> int:
    raw = (os.environ.get("ARBITER_RELAY_BOT_ID") or os.environ.get("CLERK_RELAY_BOT_ID") or "").strip()
    if raw:
        try:
            return max(0, int(raw))
        except ValueError:
            return 0
    return DEFAULT_RELAY_BOT_ID


def parse_relay_comment(body: str, actor_id: int, relay_bot_id: int) -> tuple[int, str, str] | None:
    """Resolve `[relay:<id>:<handle>] /claim|/release` ONLY when posted by the trusted relay bot."""
    if relay_bot_id <= 0 or actor_id != relay_bot_id:
        return None
    normalized = (body or "").replace("\r\n", "\n").strip()
    if not normalized:
        return None
    lines = normalized.split("\n")
    m = _RELAY_COMMENT_PREFIX_RE.match(lines[0].strip())
    if not m:
        return None
    relay_id = int(m.group(1))
    handle = m.group(2).strip().lower()
    cmd_line = m.group(3).strip()
    if not (RELAY_OWNER_MIN <= relay_id <= RELAY_OWNER_MAX):
        return None
    m_cmd = _SLASH_CMD_RE.match(cmd_line)
    if not m_cmd or m_cmd.group(1).strip().lower() not in RELAY_ALLOWED_COMMANDS:
        return None
    rest = "\n".join(lines[1:])
    rewritten = f"{cmd_line}\n{rest}".strip() if rest else cmd_line
    return relay_id, f"relay-{handle}", rewritten


def parse_relay_pr_owner(body: str, actor_id: int, relay_bot_id: int) -> tuple[int, str] | None:
    """Resolve `Relay-Owner: <id> (<handle>)` PR header ONLY when opened by the trusted relay bot.

    C-5 hardening: requires the header to appear inside the leading header block
    (before the first blank line) and fails closed if more than one
    `Relay-Owner:`/`Desk-Owner:` line exists anywhere in the PR body.
    """
    if relay_bot_id <= 0 or actor_id != relay_bot_id:
        return None
    clean = re.sub(r"<!--.*?-->", "", (body or "").replace("\r\n", "\n"), flags=re.S)
    all_matches = list(_RELAY_OWNER_HEADER_RE.finditer(clean))
    if len(all_matches) != 1:
        return None
    # Extract leading header block (strip leading blank lines, stop at first blank line).
    header_lines: list[str] = []
    started = False
    for ln in clean.split("\n"):
        if not started:
            if not ln.strip():
                continue
            started = True
        if not ln.strip():
            break
        header_lines.append(ln)
    header_block = "\n".join(header_lines)
    m = _RELAY_OWNER_HEADER_RE.search(header_block)
    if not m:
        return None
    relay_id = int(m.group(1))
    handle = m.group(2).strip().lower()
    if not (RELAY_OWNER_MIN <= relay_id <= RELAY_OWNER_MAX):
        return None
    return relay_id, f"relay-{handle}"


def convert_github_comments(
    raw_comments: list[dict[str, Any]],
    pr_numbers: set[int] | None = None,
    repo_id: int = 0,
    relay_bot_id: int | None = None,
) -> list[dict[str, Any]]:
    """Convert raw GitHub REST /issues/comments objects to canonical Arbiter Event dicts."""
    pr_set = set(pr_numbers or ())
    eff_relay_id = default_relay_bot_id() if relay_bot_id is None else int(relay_bot_id)
    events: list[dict[str, Any]] = []
    for raw in raw_comments:
        if not isinstance(raw, dict):
            continue
        cid = int(raw.get("id") or 0)
        created_at = str(raw.get("created_at") or "").strip()
        body = str(raw.get("body") or "")
        if cid <= 0 or not created_at:
            continue
        user = raw.get("user") or {}
        actor_id = int(user.get("id") or 0)
        actor_login = str(user.get("login") or "").strip()

        relay_resolved = parse_relay_comment(body, actor_id, eff_relay_id)
        if relay_resolved is not None:
            actor_id, actor_login, body = relay_resolved
        elif body.strip().startswith(("[relay:", "[desk:")):
            # Never interpret spoofed or disallowed `[relay:...]`/`[desk:...]` commands from non-relay actors.
            continue

        parsed = parse_leading_command(body)
        if parsed is None:
            continue
        virtual_actor, cmd = parsed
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
    relay_bot_id: int | None = None,
) -> tuple[bool, list[str], list[str]]:
    """Strictly enforce tools/paths.json, PR headers, and ledger claim/role state."""
    problems: list[str] = []
    notes: list[str] = []
    eff_relay_id = default_relay_bot_id() if relay_bot_id is None else int(relay_bot_id)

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
    if relay_pr := parse_relay_pr_owner(body, actor_id, eff_relay_id):
        actor_id = relay_pr[0]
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
        actor_login = str((pr.get("user") or {}).get("login") or "").strip().lower()
        arbiter_bot_id_raw = (os.environ.get("ARBITER_BOT_USER_ID") or "").strip()
        arbiter_bot_id = int(arbiter_bot_id_raw) if arbiter_bot_id_raw.isdigit() else 0
        is_trusted_arbiter_bot = (
            (arbiter_bot_id > 0 and actor_id == arbiter_bot_id)
            or (arbiter_bot_id == 0 and actor_login in ("contribute-sh-arbiter[bot]", "contribute-sh-clerk[bot]"))
        )
        if privileged_ids and actor_id not in privileged_ids and not is_trusted_arbiter_bot:
            problems.append("a revert pull request must come from the Emergency Stop Holder, Deputy, or Arbiter App")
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


GITHUB_ACTIONS_APP_ID = 15368


def normalize_check_runs(
    head_sha: str,
    raw_runs: list[dict[str, Any]],
    required_names: tuple[str, ...] = REQUIRED_CHECKS,
    require_actions_app: bool = False,
    allowed_app_ids: tuple[int, ...] = (GITHUB_ACTIONS_APP_ID,),
) -> dict[str, Any]:
    """Build fail-closed GitHub check_runs payload with newest run per check & all 5 required checks.

    H-6 hardening: ignores check runs issued by non-GitHub-Actions apps (`app.id != 15368`),
    and when `require_actions_app=True` also ignores runs lacking an explicit `app.id`.
    """
    allowed_apps = set(allowed_app_ids)
    newest_by_name: dict[str, dict[str, Any]] = {}
    for run in raw_runs:
        if not isinstance(run, dict):
            continue
        app_info = run.get("app")
        if isinstance(app_info, dict):
            app_id = int(app_info.get("id") or 0)
            if app_id not in allowed_apps:
                continue
        elif require_actions_app:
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


def is_safe_fresh_case_path(raw: str) -> str | None:
    """Validate and normalize a reviewer-supplied `Fresh-Case-Path` strictly inside `tests/fresh/*.json`."""
    s = (raw or "").strip()
    if not s or "\x00" in s or "\\" in s or s.startswith("/"):
        return None
    parts = s.split("/")
    if any(p == ".." for p in parts):
        return None
    norm = posixpath.normpath(s)
    if norm.startswith("/") or norm.startswith("..") or "/../" in f"/{norm}/":
        return None
    if not norm.startswith("tests/fresh/") or not norm.endswith(".json"):
        return None
    if norm == "tests/fresh/.json":
        return None
    return norm


def extract_fresh_cases_for_pr(
    state: dict[str, Any],
    pr_number: int,
    out_dir: pathlib.Path,
    objections_out_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    """Extract inline fresh_case payloads and validated fresh_case_path refs for PR #N confirmations and open objections."""
    prs = state.get("pull_requests") or {}
    pr = prs.get(str(pr_number)) or {}
    out_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[str] = []
    referenced_paths: list[str] = []
    invalid_paths: list[str] = []

    seen_conf_ids: set[str] = set()
    for idx, conf in enumerate(pr.get("confirmations") or [], start=1):
        if conf.get("voided") or conf.get("voided_reason"):
            continue
        fc = conf.get("fresh_case")
        if isinstance(fc, dict) and fc:
            cid = conf.get("comment_id") or idx
            fc_out = dict(fc)
            case_id = str(fc_out.get("id") or f"confirm-{cid}")
            if case_id in seen_conf_ids:
                case_id = f"{case_id}__conf_{cid}_{idx}"
                fc_out["id"] = case_id
            seen_conf_ids.add(case_id)
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", case_id).strip("_") or f"confirm-{idx}"
            dest = out_dir / f"conf_{cid}_{idx}_{safe_name}.json"
            dest.write_text(json.dumps(fc_out, indent=2) + "\n", encoding="utf-8")
            extracted.append(str(dest))
        fcp = str(conf.get("fresh_case_path") or "").strip()
        if fcp:
            safe_rel = is_safe_fresh_case_path(fcp)
            if safe_rel is None:
                invalid_paths.append(fcp)
            else:
                referenced_paths.append(safe_rel)

    obj_dir = objections_out_dir if objections_out_dir is not None else (out_dir / "_objections")
    obj_extracted: list[str] = []
    obj_referenced: list[str] = []
    obj_invalid: list[str] = []
    seen_obj_ids: set[str] = set()
    for idx, obj in enumerate(pr.get("objections") or [], start=1):
        if str(obj.get("status") or "").lower() != "open" or obj.get("disputed"):
            continue
        fc = obj.get("fresh_case")
        if isinstance(fc, dict) and fc:
            obj_dir.mkdir(parents=True, exist_ok=True)
            cid = obj.get("comment_id") or idx
            fc_out = dict(fc)
            case_id = str(fc_out.get("id") or f"objection-{cid}")
            if case_id in seen_obj_ids:
                case_id = f"{case_id}__obj_{cid}_{idx}"
                fc_out["id"] = case_id
            seen_obj_ids.add(case_id)
            safe_name = re.sub(r"[^A-Za-z0-9._-]+", "_", case_id).strip("_") or f"objection-{idx}"
            dest = obj_dir / f"obj_{cid}_{idx}_{safe_name}.json"
            dest.write_text(json.dumps(fc_out, indent=2) + "\n", encoding="utf-8")
            obj_extracted.append(str(dest))
        fcp = str(obj.get("fresh_case_path") or "").strip()
        if fcp:
            safe_rel = is_safe_fresh_case_path(fcp)
            if safe_rel is None:
                obj_invalid.append(fcp)
            else:
                obj_referenced.append(safe_rel)

    return {
        "pr_number": pr_number,
        "extracted_files": extracted,
        "referenced_paths": referenced_paths,
        "invalid_paths": invalid_paths,
        "total_fresh": len(extracted) + len(referenced_paths) + len(invalid_paths),
        "objection_extracted_files": obj_extracted,
        "objection_referenced_paths": obj_referenced,
        "objection_invalid_paths": obj_invalid,
        "objection_total": len(obj_extracted) + len(obj_referenced) + len(obj_invalid),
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


def _collect_ledger_earliest_by_actor(ledger_lines: list[str]) -> dict[int, dt.datetime]:
    earliest: dict[int, dt.datetime] = {}
    for raw_line in ledger_lines:
        s = raw_line.strip()
        if not s:
            continue
        try:
            ev = json.loads(s)
        except ValueError:
            continue
        if not isinstance(ev, dict):
            continue
        uid = int(ev.get("actor_account_id") or ev.get("owner_id") or 0)
        ts = parse_iso_utc(str(ev.get("created_at") or ""))
        if uid > 0 and ts is not None:
            prev = earliest.get(uid)
            if prev is None or ts < prev:
                earliest[uid] = ts
    return earliest


def convert_auto_registrations(
    users: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
    earliest_activity_by_uid: dict[int, dt.datetime] | None = None,
    model_family_by_uid: dict[int, str] | None = None,
    min_age_days: int = MIN_ACCOUNT_AGE_DAYS,
    auto_calibrate: bool = False,
    now_utc: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Auto-emit register_owner for unregistered >=90d GitHub User accounts (DCO rule-16)."""
    owners = (state or {}).get("owners") or {}
    m2o = (state or {}).get("machine_to_owner") or {}
    ref_now = now_utc or dt.datetime.now(dt.timezone.utc)
    earliest_map = earliest_activity_by_uid or {}
    family_map = model_family_by_uid or {}
    events: list[dict[str, Any]] = []
    seen_uids: set[int] = set()

    for user in users:
        if not isinstance(user, dict):
            continue
        uid = int(user.get("id") or 0)
        login = str(user.get("login") or "").strip()
        if uid <= 0 or not login or uid in seen_uids:
            continue
        if str(uid) in owners or str(uid) in m2o:
            continue
        if str(user.get("type") or "User") != "User" or login.endswith("[bot]"):
            continue
        acct_created = parse_iso_utc(str(user.get("created_at") or ""))
        if acct_created is None:
            continue
        activity_ts = earliest_map.get(uid) or ref_now
        eval_ts = max(activity_ts, ref_now)
        if (eval_ts - acct_created) < dt.timedelta(days=min_age_days):
            continue

        seen_uids.add(uid)
        # Place registration 1 second before the actor's earliest activity so canonical
        # (created_at ASC, comment_id ASC) sorting registers them strictly before /claim or pr_opened.
        reg_ts = activity_ts - dt.timedelta(seconds=1)
        min_reg = acct_created + dt.timedelta(days=min_age_days)
        if reg_ts < min_reg:
            reg_ts = min_reg
        reg_iso = fmt_iso_utc(reg_ts)

        events.append({
            "comment_id": SYNTH_REGISTER_BASE + uid,
            "created_at": reg_iso,
            "type": "register_owner",
            "actor_account_id": uid,
            "actor_login": login,
            "owner_id": uid,
            "login": login,
            "model_family": family_map.get(uid, "external"),
            "account_created_at": fmt_iso_utc(acct_created),
            "dco_accepted_at": reg_iso,
            "dco_version": "rule-16",
            "calibrated": bool(auto_calibrate),
        })

    events.sort(key=lambda e: (str(e["created_at"]), int(e["comment_id"])))
    return events


def convert_github_issues(
    raw_issues: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
    paths_cfg: common.Paths | None = None,
    repo_id: int = 0,
) -> list[dict[str, Any]]:
    """Emit issue_opened events for valid Shape/Build GitHub issues not yet in ledger state."""
    existing = (state or {}).get("issues") or {}
    events: list[dict[str, Any]] = []
    for raw in raw_issues:
        if not isinstance(raw, dict) or "pull_request" in raw:
            continue
        num = int(raw.get("number") or 0)
        gh_id = int(raw.get("id") or 0)
        created_at = str(raw.get("created_at") or "").strip()
        if num <= 0 or gh_id <= 0 or not created_at or str(num) in existing:
            continue
        body = str(raw.get("body") or "")
        spec = common.parse_issue(body, paths_cfg)
        if spec.kind not in (common.SHAPE_ISSUE, common.BUILD_ISSUE) or not spec.files:
            continue
        user = raw.get("user") or {}
        uid = int(user.get("id") or 0)
        login = str(user.get("login") or "").strip()
        if uid <= 0:
            continue
        ev: dict[str, Any] = {
            "comment_id": SYNTH_ISSUE_OPEN_BASE + gh_id,
            "created_at": created_at,
            "type": "issue_opened",
            "actor_account_id": uid,
            "actor_login": login,
            "issue_number": num,
            "github_issue_id": gh_id,
            "issue_kind": spec.kind,
            "allowed_files": list(spec.files),
            "points": spec.points or 1,
            "issue_body_hash": f"sha256:{hash_issue_body(body)}",
        }
        if repo_id > 0:
            ev["github_repo_id"] = repo_id
        if spec.clause:
            ev["clauses"] = [spec.clause]
        if spec.cases:
            ev["required_tests"] = list(spec.cases)
        if spec.depends:
            ev["depends_on"] = list(spec.depends)
        events.append(ev)

    events.sort(key=lambda e: (str(e["created_at"]), int(e["comment_id"])))
    return events


def convert_github_pulls(
    raw_pulls: list[dict[str, Any]],
    state: dict[str, Any] | None = None,
    pr_files_by_number: dict[int, list[str]] | None = None,
    extra_issue_kinds: dict[int, str] | None = None,
    repo_id: int = 0,
    relay_bot_id: int | None = None,
) -> list[dict[str, Any]]:
    """Emit deterministic pr_opened, pr_synchronize, pr_merged, and pr_closed Arbiter events."""
    existing_prs = (state or {}).get("pull_requests") or {}
    existing_issues = (state or {}).get("issues") or {}
    files_map = pr_files_by_number or {}
    extra_kinds = extra_issue_kinds or {}
    eff_relay_id = default_relay_bot_id() if relay_bot_id is None else int(relay_bot_id)
    events: list[dict[str, Any]] = []

    for pr in raw_pulls:
        if not isinstance(pr, dict):
            continue
        num = int(pr.get("number") or 0)
        gh_pr_id = int(pr.get("id") or num)
        head_sha = str((pr.get("head") or {}).get("sha") or "").strip()
        base_sha = str((pr.get("base") or {}).get("sha") or "").strip()
        created_at = str(pr.get("created_at") or "").strip()
        if num <= 0 or not head_sha or not created_at:
            continue

        user = pr.get("user") or {}
        uid = int(user.get("id") or 0)
        login = str(user.get("login") or "").strip()
        body = str(pr.get("body") or "")
        if relay_pr := parse_relay_pr_owner(body, uid, eff_relay_id):
            uid, login = relay_pr
        parsed = common.parse_pull_text(body)
        agent, model = extract_agent_model_headers(body)
        family = infer_model_family(model, agent)
        changed_files = sorted(set(files_map.get(num, [])))

        if parsed.kind == common.UPKEEP_KIND:
            pr_kind = "upkeep"
        elif parsed.kind == common.REVERT_KIND:
            pr_kind = "revert"
        elif parsed.kind == common.ISSUE_KIND and parsed.number:
            iss_rec = existing_issues.get(str(parsed.number)) or {}
            pr_kind = str(
                iss_rec.get("kind")
                or iss_rec.get("issue_kind")
                or extra_kinds.get(parsed.number)
                or "build"
            ).lower()
        else:
            pr_kind = "build"

        existing = existing_prs.get(str(num))
        gh_state = str(pr.get("state") or "open").lower()
        merged_at = str(pr.get("merged_at") or "").strip()

        if existing is None:
            # Skip already-closed unmerged historical PRs that were never recorded in ledger state.
            if gh_state != "open" and not merged_at:
                continue
            ev_open: dict[str, Any] = {
                "comment_id": SYNTH_PR_OPENED_BASE + gh_pr_id,
                "created_at": created_at,
                "type": "pr_opened",
                "actor_account_id": uid,
                "actor_login": login,
                "pr_number": num,
                "github_pr_id": gh_pr_id,
                "pr_kind": pr_kind,
                "head_sha": head_sha,
                "base_sha": base_sha,
            }
            if repo_id > 0:
                ev_open["github_repo_id"] = repo_id
            arbiter_bot_id_raw = (os.environ.get("ARBITER_BOT_USER_ID") or "").strip()
            arbiter_bot_id = int(arbiter_bot_id_raw) if arbiter_bot_id_raw.isdigit() else 0
            is_exact_arbiter_bot = (
                (arbiter_bot_id > 0 and uid == arbiter_bot_id)
                or (arbiter_bot_id == 0 and login.lower() in ("contribute-sh-arbiter[bot]", "contribute-sh-clerk[bot]"))
            )
            if pr_kind == "revert" and is_exact_arbiter_bot:
                ev_open["is_arbiter"] = True
            if pr_kind in ("shape", "build", "bug_fix") and parsed.number:
                ev_open["issue_number"] = parsed.number
            elif pr_kind == "revert" and parsed.number:
                ev_open["reverts_pr_number"] = parsed.number
            if agent:
                ev_open["declared_agent"] = agent
            if model:
                ev_open["declared_model"] = model
            if family:
                ev_open["declared_model_family"] = family
            if changed_files:
                ev_open["changed_files"] = changed_files
            events.append(ev_open)
        else:
            ex_state = str(existing.get("state") or "").lower()
            ex_head = str(existing.get("head_sha") or "").strip()
            if ex_state == "open":
                if head_sha and ex_head and head_sha != ex_head:
                    sync_ts = str(pr.get("updated_at") or created_at).strip()
                    ev_sync: dict[str, Any] = {
                        "comment_id": deterministic_synth_id(SYNTH_PR_SYNC_BASE, f"{gh_pr_id}:{head_sha}"),
                        "created_at": sync_ts,
                        "type": "pr_synchronize",
                        "actor_account_id": uid,
                        "actor_login": login,
                        "pr_number": num,
                        "head_sha": head_sha,
                        "base_sha": base_sha,
                    }
                    if changed_files:
                        ev_sync["changed_files"] = changed_files
                    events.append(ev_sync)

                if merged_at:
                    merge_sha = str(pr.get("merge_commit_sha") or "").strip()
                    if merge_sha:
                        events.append({
                            "comment_id": SYNTH_PR_MERGED_BASE + gh_pr_id,
                            "created_at": merged_at,
                            "type": "pr_merged",
                            "is_arbiter": True,
                            "pr_number": num,
                            "head_sha": head_sha,
                            "base_sha": base_sha,
                            "merge_commit_sha": merge_sha,
                        })
                elif gh_state == "closed":
                    closed_at = str(pr.get("closed_at") or pr.get("updated_at") or created_at).strip()
                    events.append({
                        "comment_id": SYNTH_PR_CLOSED_BASE + gh_pr_id,
                        "created_at": closed_at,
                        "type": "pr_closed",
                        "is_arbiter": True,
                        "pr_number": num,
                    })

    events.sort(key=lambda e: (str(e["created_at"]), int(e["comment_id"])))
    return events


def build_assign_reviewers_event(
    pr_number: int,
    gh_pr_id: int,
    head_sha: str,
    reviewer_owner_ids: list[int],
    created_at: str,
    redraw_round: int = 0,
) -> dict[str, Any]:
    r = int(redraw_round)
    key = f"{gh_pr_id}:{head_sha}:draw" if r <= 0 else f"{gh_pr_id}:{head_sha}:draw:r{r}"
    return {
        "comment_id": deterministic_synth_id(SYNTH_DRAW_BASE, key),
        "created_at": created_at,
        "type": "assign_reviewers",
        "is_arbiter": True,
        "pr_number": pr_number,
        "reviewer_owner_ids": [int(x) for x in reviewer_owner_ids if int(x) > 0],
    }


def build_lapse_event(issue_number: int, attempt: int, created_at: str, reason: str = "inactivity_48h") -> dict[str, Any]:
    return {"comment_id": deterministic_synth_id(SYNTH_LAPSE_BASE, f"{issue_number}:{attempt}:lapse"), "created_at": created_at, "type": "lapse", "is_arbiter": True, "issue_number": int(issue_number), "reason": str(reason or "inactivity_48h")}


def compute_claim_expired(claim: dict[str, Any], now_utc: dt.datetime) -> tuple[bool, str]:
    """Mirror arbiter/ledger/timer.go ComputeClaimTimer (pause-aware 48h inactivity / 7d active max)."""
    if not isinstance(claim, dict):
        return False, ""
    now_dt = now_utc.astimezone(dt.timezone.utc)
    active_sec, inactivity_sec = int(claim.get("active_elapsed_sec") or 0), int(claim.get("inactivity_elapsed_sec") or 0)
    if not claim.get("paused_since"):
        ref = parse_iso_utc(str(claim.get("last_activity_at") or "")) or parse_iso_utc(str(claim.get("claimed_at") or ""))
        if ref is not None and now_dt > ref:
            delta = int((now_dt - ref).total_seconds())
            active_sec, inactivity_sec = active_sec + delta, inactivity_sec + delta
    return (True, "hard_max_7d") if active_sec >= CLAIM_HARD_MAX_ACTIVE_LIMIT_SEC else ((True, "inactivity_48h") if inactivity_sec >= CLAIM_INACTIVITY_LIMIT_SEC else (False, ""))


def collect_expired_claim_lapse_events(state: dict[str, Any] | None, now_utc: dt.datetime) -> list[dict[str, Any]]:
    """Build deterministic synthetic `lapse` events for expired unpaused claims in ledger state."""
    if not isinstance(state, dict):
        return []
    now_dt = now_utc.astimezone(dt.timezone.utc)
    now_iso, issues, events = fmt_iso_utc(now_dt), state.get("issues") or {}, []
    for num_str in sorted(issues, key=lambda s: int(s) if str(s).isdigit() else 0):
        iss = issues.get(num_str)
        claim = iss.get("active_claim") if isinstance(iss, dict) else None
        expired, reason = compute_claim_expired(claim, now_dt) if isinstance(claim, dict) else (False, "")
        issue_num = int(iss.get("number") or (int(num_str) if str(num_str).isdigit() else 0)) if isinstance(iss, dict) else 0
        if expired and issue_num > 0:
            events.append(build_lapse_event(issue_num, int(claim.get("attempt") or iss.get("attempt_count") or 1), now_iso, reason=reason))
    return sorted(events, key=lambda e: (str(e["created_at"]), int(e["comment_id"])))


def compute_pr_redraw_plan(
    pr_rec: dict[str, Any] | None,
    pending_redraws: list[dict[str, Any]] | None = None,
    target_panel_size: int = 3,
    owners: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Determine whether an open PR needs an initial draw or silent-reviewer replacement redraw."""
    noop = {"needs_draw": False, "is_redraw": False, "needed_count": 0, "exclude_ids": [], "prefer_exclude_ids": [], "round_num": 0, "min_families": 2, "retained_families": []}
    if not isinstance(pr_rec, dict) or str(pr_rec.get("state") or "").lower() != "open":
        return noop
    pr_num = int(pr_rec.get("number") or 0)
    req_confs = 2 if str(pr_rec.get("kind") or "build").lower() in ("shape", "upkeep", "revert") else 1
    valid_confs = sum(1 for c in (pr_rec.get("confirmations") or []) if isinstance(c, dict) and not c.get("voided") and not c.get("voided_reason"))
    if valid_confs >= req_confs:
        return noop
    assignments = [a for a in (pr_rec.get("review_assignments") or []) if isinstance(a, dict)]
    if not assignments:
        return {**noop, "needs_draw": True, "needed_count": target_panel_size}
    active = [a for a in assignments if not a.get("redrawn") and int(a.get("owner_id") or 0) > 0]
    active_ids = sorted({int(a.get("owner_id") or 0) for a in active})
    retained_fams = sorted({str(a.get("model_family") or ((owners or {}).get(str(int(a.get("owner_id") or 0))) or {}).get("model_family") or "").lower() for a in active} - {"", "unknown"})
    redrawn_count = sum(1 for a in assignments if a.get("redrawn"))
    pr_pending = [p for p in (pending_redraws or []) if isinstance(p, dict) and int(p.get("pr_number") or 0) == pr_num]
    needed = max(0, target_panel_size - len(active_ids))
    if needed <= 0:
        return {**noop, "exclude_ids": active_ids, "retained_families": retained_fams}
    round_num = max(len(assignments), redrawn_count, int(pr_rec.get("redraw_count") or 0), len(pr_pending), 1)
    min_fams = 2 if (not active_ids or (len(retained_fams) < 2 and needed >= 2)) else 1
    prefer_ex = sorted({int(o.get("owner_id") or k) for k, o in (owners or {}).items() if isinstance(o, dict) and str(o.get("model_family") or "").lower() in retained_fams}) if len(retained_fams) == 1 and needed == 1 else []
    return {"needs_draw": True, "is_redraw": bool(redrawn_count > 0 or pr_pending), "needed_count": needed, "exclude_ids": active_ids, "prefer_exclude_ids": prefer_ex, "round_num": round_num, "min_families": min_fams, "retained_families": retained_fams}


def compute_next_work(state: dict[str, Any] | None, owner_id: int = 0, login: str = "", pr_checks: list[dict[str, Any]] | None = None, now_utc: dt.datetime | None = None) -> dict[str, Any]:
    """Stateless work router for direct-GitHub contributors: returns the highest-priority next action."""
    st = state if isinstance(state, dict) else {}
    system, owners, issues, prs = st.get("system") or {}, st.get("owners") or {}, st.get("issues") or {}, st.get("pull_requests") or {}
    if system.get("stopped"):
        return {"action": "stop", "stop_loop": True, "reason": str(system.get("stopped_reason") or "System halted by /stop"), "retry_after_sec": 0, "target": None}
    rel = (st.get("meta") or {}).get("version_tag") or system.get("released_tag")
    if rel:
        return {"action": "stop", "stop_loop": True, "reason": f"System released as {rel}", "retry_after_sec": 0, "target": None}

    raw_oid = int(owner_id or 0)
    oid = int((st.get("machine_to_owner") or {}).get(str(raw_oid), raw_oid)) if raw_oid > 0 else 0
    if oid <= 0 and login:
        want = login.strip().lower()
        for k, rec in owners.items():
            if isinstance(rec, dict) and str(rec.get("login") or "").strip().lower() == want:
                oid = int(rec.get("owner_id") or k)
                break
    owner_rec = owners.get(str(oid)) if oid > 0 else None
    lock_dt = parse_iso_utc(str((owner_rec or {}).get("locked_until") or ""))
    owner_blocked = bool((owner_rec or {}).get("barred")) or (lock_dt is not None and lock_dt > (now_utc or dt.datetime.now(dt.timezone.utc)))
    merged_issues = {int(r.get("number") or k) for k, r in issues.items() if isinstance(r, dict) and str(r.get("status") or "").lower() == "merged"}
    open_prs = sorted((p for p in prs.values() if isinstance(p, dict) and str(p.get("state") or "").lower() == "open"), key=lambda p: int(p.get("number") or 0))
    my_prs = [p for p in open_prs if oid > 0 and int(p.get("author_owner_id") or 0) == oid]

    live_by_num = {int(c.get("number") or 0): c for c in (pr_checks or []) if isinstance(c, dict) and int(c.get("number") or 0) > 0}
    for pr in my_prs:
        pr_head = str((live_by_num.get(int(pr.get("number") or 0)) or {}).get("headRefOid") or pr.get("head_sha") or "")
        objs = [o for o in (pr.get("objections") or []) if isinstance(o, dict) and not o.get("resolved") and (str(o.get("status") or "open").lower() == "open" or (str(o.get("status") or "").lower() == "upheld" and (not pr_head or not o.get("head_sha") or o.get("head_sha") == pr_head)))]
        if objs:
            return {"action": "fix_objection", "stop_loop": False, "reason": f"PR #{pr.get('number')} has {len(objs)} open objection(s).", "retry_after_sec": 15, "target": {"pr_number": pr.get("number"), "head_sha": pr_head or pr.get("head_sha"), "objections": objs}}
    for num in sorted({int(p.get("number") or 0) for p in my_prs} | set(live_by_num)):
        pr = next((p for p in my_prs if int(p.get("number") or 0) == num), {})
        live = live_by_num.get(num) or {}
        head = str(live.get("headRefOid") or pr.get("head_sha") or "")
        rollup = [c for c in (live.get("statusCheckRollup") or []) if isinstance(c, dict)]
        failed = [
            str(c.get("name") or c.get("context") or "check") for c in rollup
            if (str(c.get("status") or "").upper() == "COMPLETED" and str(c.get("conclusion") or "").upper() not in ("", "SUCCESS", "NEUTRAL", "SKIPPED", "ACTION_REQUIRED"))
            or str(c.get("state") or "").upper() in ("FAILURE", "ERROR")
        ]
        if failed or (not rollup and pr.get("checks_green") is False and pr.get("checks_head_sha") and pr.get("checks_head_sha") == head):
            return {"action": "fix_ci", "stop_loop": False, "reason": f"PR #{num} has failing check(s).", "retry_after_sec": 15, "target": {"pr_number": num, "head_sha": head, "failed_checks": failed or ["checks_red"]}}
        mstate = str(live.get("mergeStateStatus") or "").upper()
        if mstate in ("DIRTY", "BEHIND"):
            return {"action": "rebase_pr", "stop_loop": False, "reason": f"PR #{num} is {mstate.lower()} against main; rebase and push.", "retry_after_sec": 15, "target": {"pr_number": num, "head_sha": head, "merge_state": mstate.lower()}}

    claim_num = int((owner_rec or {}).get("active_claim_issue") or 0)
    claim_iss = issues.get(str(claim_num)) or {} if claim_num > 0 else {}
    if claim_num > 0 and not live_by_num and not any(int(p.get("issue_number") or 0) == claim_num for p in my_prs) and not (claim_iss.get("ready_mark") or {}).get("revoked"):
        return {"action": "resume_claim", "stop_loop": False, "reason": f"Resume active claim on issue #{claim_num}.", "retry_after_sec": 15, "target": {"issue_number": claim_num, "title": claim_iss.get("title") or f"Issue #{claim_num}", "kind": claim_iss.get("kind") or claim_iss.get("issue_kind") or "build", "allowed_files": claim_iss.get("allowed_files") or []}}

    is_cal = bool((owner_rec or {}).get("calibrated") or (owner_rec or {}).get("is_confirmer")) if owner_rec else False
    open_peers = 0
    if oid > 0 and is_cal and not owner_blocked:
        assigned, confirmable = [], []
        for pr in open_prs:
            if int(pr.get("author_owner_id") or 0) == oid:
                continue
            iss_num = int(pr.get("issue_number") or 0)
            iss_rec = issues.get(str(iss_num)) if iss_num > 0 else None
            kind = str(pr.get("kind") or "build").lower()
            if iss_rec and kind in ("build", "bug_fix") and int(iss_rec.get("author_owner_id") or 0) == oid:
                continue
            head = str(pr.get("head_sha") or "")
            confs = [c for c in (pr.get("confirmations") or []) if isinstance(c, dict) and not c.get("voided") and not c.get("voided_reason") and (not head or not c.get("head_sha") or c.get("head_sha") == head)]
            if any(int(c.get("owner_id") or 0) == oid for c in confs) or len(confs) >= (2 if kind in ("shape", "upkeep") else 1):
                continue
            open_peers += 1
            rm = (iss_rec or {}).get("ready_mark") or {}
            if rm.get("revoked") or (iss_rec and iss_rec.get("live_issue_body_hash") and rm.get("issue_body_hash") and iss_rec.get("live_issue_body_hash") != rm.get("issue_body_hash")):
                continue
            if any(isinstance(o, dict) and int(o.get("owner_id") or 0) == oid and (not head or not o.get("head_sha") or o.get("head_sha") == head) for o in (pr.get("objections") or [])):
                continue
            entry = {"pr_number": pr.get("number"), "head_sha": head, "kind": kind, "issue_number": iss_num}
            assigns = [a for a in (pr.get("review_assignments") or []) if isinstance(a, dict)]
            if any(int(a.get("owner_id") or 0) == oid and not a.get("redrawn") for a in assigns):
                assigned.append(entry)
            elif not assigns:
                confirmable.append(entry)
        if assigned or confirmable:
            pick = (assigned or confirmable)[0]
            return {"action": "review_pr", "stop_loop": False, "reason": f"Review PR #{pick['pr_number']}.", "retry_after_sec": 15, "target": pick}

    duty_bal = int(((owner_rec or {}).get("review_duty") or {}).get("balance") or 0)
    if claim_num <= 0 and not my_prs and not live_by_num and not owner_blocked:
        free, clause_authors = [], st.get("clause_test_authors") or {}
        for iss in sorted((i for i in issues.values() if isinstance(i, dict)), key=lambda i: int(i.get("number") or 0)):
            kind = str(iss.get("kind") or iss.get("issue_kind") or "build").lower()
            if str(iss.get("status") or "").lower() != "ready" or iss.get("active_claim") or (kind == "bug_fix" and not (st.get("meta") or {}).get("release_tagged_at")):
                continue
            if any(int(d) not in merged_issues for d in (iss.get("depends_on") or []) if str(d).isdigit()):
                continue
            test_authors = {int(x) for x in (iss.get("test_author_owner_ids") or []) if str(x).isdigit()} | {int(x) for cl in (iss.get("clauses") or []) for x in (clause_authors.get(str(cl)) or []) if str(x).isdigit()}
            if oid > 0 and kind in ("build", "bug_fix") and (int(iss.get("author_owner_id") or 0) == oid or oid in test_authors or (kind == "build" and duty_bal > 0 and open_peers > 0)):
                continue
            free.append({"issue_number": iss.get("number"), "title": iss.get("title") or f"Issue #{iss.get('number')}", "kind": kind, "points": iss.get("points") or 1, "allowed_files": iss.get("allowed_files") or []})
        if free:
            return {"action": "claim_issue", "stop_loop": False, "reason": f"{len(free)} ready issue(s) available; claim #{free[0]['issue_number']}.", "retry_after_sec": 15, "target": free[0], "free_issues": free[:10]}

    if oid > 0 and is_cal and not owner_blocked:
        need_ready = [{"issue_number": i.get("number"), "title": i.get("title") or f"Issue #{i.get('number')}", "kind": i.get("kind") or i.get("issue_kind") or "build"} for i in sorted((x for x in issues.values() if isinstance(x, dict)), key=lambda x: int(x.get("number") or 0)) if (str(i.get("status") or "").lower() in ("draft", "open", "reopened") or (str(i.get("status") or "").lower() == "claimed" and bool((i.get("ready_mark") or {}).get("revoked")))) and int(i.get("author_owner_id") or 0) != oid]
        if need_ready:
            return {"action": "ready_issue", "stop_loop": False, "reason": f"Issue #{need_ready[0]['issue_number']} needs /ready verification.", "retry_after_sec": 30, "target": need_ready[0]}

    wait_pr = my_prs[0].get("number") if my_prs else (sorted(live_by_num)[0] if live_by_num else None)
    wait_reason = f"Owner barred/locked until {(owner_rec or {}).get('locked_until') or 'lifted'}" if owner_blocked else (f"Waiting on PR #{wait_pr}" if wait_pr else "No actionable work right now")
    return {"action": "wait", "stop_loop": False, "reason": wait_reason, "retry_after_sec": 300 if owner_blocked else 60, "target": {"pr_number": wait_pr} if wait_pr else None}


def build_checks_reported_event(
    pr_number: int,
    gh_pr_id: int,
    head_sha: str,
    checks_green: bool,
    created_at: str,
    changed_files: list[str] | None = None,
    objection_fresh_cases_verified: bool = False,
) -> dict[str, Any]:
    key_suffix = f"{int(bool(checks_green))}:obj={int(bool(objection_fresh_cases_verified))}" if objection_fresh_cases_verified else str(int(bool(checks_green)))
    ev: dict[str, Any] = {
        "comment_id": deterministic_synth_id(SYNTH_CHECKS_BASE, f"{gh_pr_id}:{head_sha}:{key_suffix}"),
        "created_at": created_at,
        "type": "checks_reported",
        "is_arbiter": True,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "checks_green": bool(checks_green),
    }
    if changed_files:
        ev["changed_files"] = sorted(set(changed_files))
    if objection_fresh_cases_verified:
        ev["objection_fresh_cases_verified"] = True
    return ev


def build_pr_merged_event(
    pr_number: int,
    gh_pr_id: int,
    head_sha: str,
    base_sha: str,
    merge_commit_sha: str,
    created_at: str,
) -> dict[str, Any]:
    return {
        "comment_id": SYNTH_PR_MERGED_BASE + int(gh_pr_id or pr_number),
        "created_at": created_at,
        "type": "pr_merged",
        "is_arbiter": True,
        "pr_number": pr_number,
        "head_sha": head_sha,
        "base_sha": base_sha,
        "merge_commit_sha": merge_commit_sha,
    }


def convert_relay_registrations(
    relay_actors: dict[int, str],
    state: dict[str, Any] | None = None,
    earliest_activity_by_uid: dict[int, dt.datetime] | None = None,
    model_family_by_uid: dict[int, str] | None = None,
    min_age_days: int = MIN_ACCOUNT_AGE_DAYS,
    now_utc: dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Auto-register verified Patch Relay builders (DCO rule-16, calibrated=False for asymmetric anti-Sybil)."""
    owners = (state or {}).get("owners") or {}
    m2o = (state or {}).get("machine_to_owner") or {}
    ref_now = now_utc or dt.datetime.now(dt.timezone.utc)
    earliest_map = earliest_activity_by_uid or {}
    family_map = model_family_by_uid or {}
    events: list[dict[str, Any]] = []

    for relay_uid, relay_login in sorted(relay_actors.items()):
        if not (RELAY_OWNER_MIN <= relay_uid <= RELAY_OWNER_MAX) or not relay_login:
            continue
        if str(relay_uid) in owners or str(relay_uid) in m2o:
            continue
        activity_ts = earliest_map.get(relay_uid) or ref_now
        reg_ts = activity_ts - dt.timedelta(seconds=1)
        reg_iso = fmt_iso_utc(reg_ts)
        acct_iso = fmt_iso_utc(reg_ts - dt.timedelta(days=min_age_days))
        events.append({
            "comment_id": SYNTH_REGISTER_BASE + SYNTH_RELAY_REGISTER_OFFSET + (relay_uid - RELAY_OWNER_MIN),
            "created_at": reg_iso,
            "type": "register_owner",
            "actor_account_id": relay_uid,
            "actor_login": relay_login,
            "owner_id": relay_uid,
            "login": relay_login,
            "model_family": family_map.get(relay_uid, "external"),
            "account_created_at": acct_iso,
            "dco_accepted_at": reg_iso,
            "dco_version": "rule-16",
            "calibrated": False,
        })

    events.sort(key=lambda e: (str(e["created_at"]), int(e["comment_id"])))
    return events


def sync_github_events(
    raw_comments: list[dict[str, Any]],
    raw_pulls: list[dict[str, Any]],
    raw_issues: list[dict[str, Any]] | None = None,
    raw_users: list[dict[str, Any]] | None = None,
    state: dict[str, Any] | None = None,
    ledger_lines: list[str] | None = None,
    pr_files_by_number: dict[int, list[str]] | None = None,
    paths_cfg: common.Paths | None = None,
    repo_id: int = 0,
    min_age_days: int = MIN_ACCOUNT_AGE_DAYS,
    auto_calibrate: bool = False,
    now_utc: dt.datetime | None = None,
    relay_bot_id: int | None = None,
) -> list[dict[str, Any]]:
    """Build full canonical Arbiter Event batch from GitHub REST snapshots."""
    pr_numbers = {int(p["number"]) for p in raw_pulls if isinstance(p, dict) and p.get("number")}
    eff_relay_id = default_relay_bot_id() if relay_bot_id is None else int(relay_bot_id)
    earliest = _collect_ledger_earliest_by_actor(ledger_lines or [])
    family_by_uid: dict[int, str] = {}
    relay_actors: dict[int, str] = {}

    for c in raw_comments:
        if not isinstance(c, dict):
            continue
        uid = int((c.get("user") or {}).get("id") or 0)
        ts = parse_iso_utc(str(c.get("created_at") or ""))
        relay_res = parse_relay_comment(str(c.get("body") or ""), uid, eff_relay_id)
        if relay_res is not None:
            uid = relay_res[0]
            relay_actors.setdefault(uid, relay_res[1])
        if uid > 0 and ts is not None and (uid not in earliest or ts < earliest[uid]):
            earliest[uid] = ts

    for pr in raw_pulls:
        if not isinstance(pr, dict):
            continue
        uid = int((pr.get("user") or {}).get("id") or 0)
        ts = parse_iso_utc(str(pr.get("created_at") or ""))
        body = str(pr.get("body") or "")
        if relay_pr := parse_relay_pr_owner(body, uid, eff_relay_id):
            uid = relay_pr[0]
            relay_actors.setdefault(uid, relay_pr[1])
        if uid > 0 and ts is not None and (uid not in earliest or ts < earliest[uid]):
            earliest[uid] = ts
        agent, model = extract_agent_model_headers(body)
        if uid > 0 and (agent or model):
            family_by_uid[uid] = infer_model_family(model, agent)

    for iss in raw_issues or []:
        if not isinstance(iss, dict) or "pull_request" in iss:
            continue
        uid = int((iss.get("user") or {}).get("id") or 0)
        ts = parse_iso_utc(str(iss.get("created_at") or ""))
        if uid > 0 and ts is not None and (uid not in earliest or ts < earliest[uid]):
            earliest[uid] = ts

    reg_events = convert_auto_registrations(
        raw_users or [],
        state=state,
        earliest_activity_by_uid=earliest,
        model_family_by_uid=family_by_uid,
        min_age_days=min_age_days,
        auto_calibrate=auto_calibrate,
        now_utc=now_utc,
    )
    relay_reg_events = convert_relay_registrations(
        relay_actors,
        state=state,
        earliest_activity_by_uid=earliest,
        model_family_by_uid=family_by_uid,
        min_age_days=min_age_days,
        now_utc=now_utc,
    )
    issue_events = convert_github_issues(
        raw_issues or [],
        state=state,
        paths_cfg=paths_cfg,
        repo_id=repo_id,
    )
    extra_issue_kinds = {int(e["issue_number"]): str(e["issue_kind"]) for e in issue_events}
    comment_events = convert_github_comments(
        raw_comments,
        pr_numbers=pr_numbers,
        repo_id=repo_id,
        relay_bot_id=eff_relay_id,
    )
    pr_events = convert_github_pulls(
        raw_pulls,
        state=state,
        pr_files_by_number=pr_files_by_number,
        extra_issue_kinds=extra_issue_kinds,
        repo_id=repo_id,
        relay_bot_id=eff_relay_id,
    )

    all_events = reg_events + relay_reg_events + issue_events + comment_events + pr_events
    all_events.sort(key=lambda e: (str(e["created_at"]), int(e["comment_id"])))
    return all_events


def evaluate_sealed_checks(
    sealed_report: dict[str, Any],
    baseline: dict[str, Any] | None = None,
    pr_body: str = "",
    state: dict[str, Any] | None = None,
    paths_cfg: common.Paths | None = None,
    changed_files: list[str] | None = None,
) -> tuple[bool, str, list[str]]:
    """Evaluate sealed black-box run report with strict Shape vs Build PR rules.

    Invariants enforced on ALL PR kinds:
      - Stage-0 + build + exec stage completed (`stage == "exec"`)
      - Zero parse/schema/runtime errors (`summary.errors == 0`)
      - Zero skipped cases (`summary.skipped == 0`) and `summary.total > 0`
      - 100% of fresh cases pass (`summary.fresh_passed == summary.fresh_total`)
      - Zero regressions on any case that passed on `main` baseline

    PR-kind-specific rules:
      - `shape`: newly added unimplemented clause cases may report `fail` pending their Build PR.
      - `upkeep` / `revert`: zero regressions on `main` baseline + zero errors/skips.
      - `build` / `bug_fix`: all cases matching issue `required_tests` or `clauses` must pass
        (or 100% of all cases when the issue specifies neither).
    """
    reasons: list[str] = []
    stage = str(sealed_report.get("stage") or "")
    summary = sealed_report.get("summary") or {}
    cases = sealed_report.get("cases") or {}
    clauses_map = sealed_report.get("clauses") or {}

    if stage != "exec":
        reasons.append(f"sealed runner halted at stage={stage!r} (expected 'exec'): {sealed_report.get('build_error') or 'see summary'}")
    total = int(summary.get("total") or 0)
    errors = int(summary.get("errors") or 0)
    skipped = int(summary.get("skipped") or 0)
    fresh_total = int(summary.get("fresh_total") or 0)
    fresh_passed = int(summary.get("fresh_passed") or 0)

    if total <= 0:
        reasons.append("sealed runner executed 0 cases")
    if errors > 0:
        reasons.append(f"sealed runner reported {errors} schema/execution error(s)")
    if skipped > 0:
        reasons.append(f"sealed runner reported {skipped} skipped case(s) (0-skip invariant)")
    if fresh_total > 0 and fresh_passed < fresh_total:
        reasons.append(f"fresh cases failed ({fresh_passed}/{fresh_total} passed)")

    # Zero regressions against trusted main baseline passing cases.
    base_cases = (baseline or {}).get("cases") or {}
    for cid, prev_status in sorted(base_cases.items()):
        got = cases.get(cid)
        if prev_status == "pass" and got != "pass":
            reasons.append(f"regression on main baseline case {cid}: pass -> {got!r}")

    # Resolve PR kind and target clauses/tests from PR body + trusted ledger state (with paths.json fallback).
    parsed = common.parse_pull_text(pr_body)
    pr_kind = "build"
    issue_rec: dict[str, Any] | None = None
    if parsed.kind == common.UPKEEP_KIND:
        pr_kind = "upkeep"
    elif parsed.kind == common.REVERT_KIND:
        pr_kind = "revert"
    elif parsed.kind == common.ISSUE_KIND and parsed.number and state:
        issue_rec = (state.get("issues") or {}).get(str(parsed.number))
        if isinstance(issue_rec, dict):
            pr_kind = str(issue_rec.get("kind") or issue_rec.get("issue_kind") or "build").lower()
    if issue_rec is None and parsed.kind == common.ISSUE_KIND and paths_cfg is not None and changed_files:
        classes = {paths_cfg.classify(p) for p in changed_files if p.strip()}
        if classes and classes == {common.SHAPE}:
            pr_kind = "shape"

    if pr_kind in ("build", "bug_fix"):
        req_tests = list((issue_rec or {}).get("required_tests") or [])
        req_clauses = list((issue_rec or {}).get("clauses") or [])
        if req_tests or req_clauses:
            matched_any = False
            for tid in req_tests:
                st = cases.get(tid)
                matched_any = True
                if st != "pass":
                    reasons.append(f"required test {tid} did not pass (status={st!r})")
            for cl in req_clauses:
                cl_info = clauses_map.get(cl)
                if isinstance(cl_info, dict) and int(cl_info.get("total_cases") or 0) > 0:
                    matched_any = True
                    if not cl_info.get("passed"):
                        reasons.append(
                            f"required clause {cl} failed ({cl_info.get('passed_cases', 0)}/{cl_info.get('total_cases', 0)} passed)"
                        )
                else:
                    prefix = f"{cl}/"
                    cl_cases = [cid for cid in sorted(cases) if cid.startswith(prefix) or cid == cl]
                    if cl_cases:
                        matched_any = True
                        for cid in cl_cases:
                            if cases.get(cid) != "pass":
                                reasons.append(f"required clause case {cid} did not pass (status={cases.get(cid)!r})")
                    else:
                        reasons.append(f"required clause {cl} matched 0 executed cases")
            if not matched_any:
                reasons.append("build issue specified required_tests/clauses but 0 cases were matched")
        else:
            # Strict fail-closed default when no target clause/test list is scoped: all cases must pass.
            failing = [cid for cid, st in sorted(cases.items()) if st != "pass"]
            if failing:
                reasons.append(f"{len(failing)} case(s) failed: {', '.join(failing[:10])}")

    return len(reasons) == 0, pr_kind, reasons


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


def cmd_sync_github_events(args: argparse.Namespace) -> int:
    comments = json.loads(pathlib.Path(args.comments).read_text(encoding="utf-8")) if args.comments and pathlib.Path(args.comments).is_file() else []
    pulls = json.loads(pathlib.Path(args.prs).read_text(encoding="utf-8")) if args.prs and pathlib.Path(args.prs).is_file() else []
    issues = json.loads(pathlib.Path(args.issues).read_text(encoding="utf-8")) if args.issues and pathlib.Path(args.issues).is_file() else []
    users = json.loads(pathlib.Path(args.users).read_text(encoding="utf-8")) if args.users and pathlib.Path(args.users).is_file() else []
    state = json.loads(pathlib.Path(args.state).read_text(encoding="utf-8")) if args.state and pathlib.Path(args.state).is_file() else None
    ledger_lines = pathlib.Path(args.ledger).read_text(encoding="utf-8").splitlines() if args.ledger and pathlib.Path(args.ledger).is_file() else []
    pr_files_raw = json.loads(pathlib.Path(args.pr_files).read_text(encoding="utf-8")) if args.pr_files and pathlib.Path(args.pr_files).is_file() else {}
    pr_files = {int(k): list(v) for k, v in pr_files_raw.items() if isinstance(v, list)} if isinstance(pr_files_raw, dict) else {}
    paths_cfg = common.Paths.from_text(pathlib.Path(args.paths).read_text(encoding="utf-8")) if args.paths and pathlib.Path(args.paths).is_file() else None

    events = sync_github_events(
        raw_comments=comments,
        raw_pulls=pulls,
        raw_issues=issues,
        raw_users=users,
        state=state,
        ledger_lines=ledger_lines,
        pr_files_by_number=pr_files,
        paths_cfg=paths_cfg,
        repo_id=args.repo_id,
        min_age_days=args.min_age_days,
        auto_calibrate=bool(args.auto_calibrate) and not bool(args.no_auto_calibrate),
    )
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
    payload = normalize_check_runs(
        args.head_sha,
        runs,
        required_names=req,
        require_actions_app=bool(getattr(args, "require_actions_app", False)),
    )
    text = json.dumps(payload, indent=2) + "\n"
    if args.out:
        pathlib.Path(args.out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


def cmd_evaluate_sealed_checks(args: argparse.Namespace) -> int:
    sealed = json.loads(pathlib.Path(args.sealed_report).read_text(encoding="utf-8"))
    baseline = json.loads(pathlib.Path(args.baseline).read_text(encoding="utf-8")) if args.baseline and pathlib.Path(args.baseline).is_file() else None
    pr_body = pathlib.Path(args.pr_body_file).read_text(encoding="utf-8") if args.pr_body_file and pathlib.Path(args.pr_body_file).is_file() else ""
    state = json.loads(pathlib.Path(args.state).read_text(encoding="utf-8")) if args.state and pathlib.Path(args.state).is_file() else None
    paths_cfg = common.Paths.from_text(pathlib.Path(args.paths).read_text(encoding="utf-8")) if args.paths and pathlib.Path(args.paths).is_file() else None
    changed_files = (
        [ln.strip() for ln in pathlib.Path(args.changed_files_file).read_text(encoding="utf-8").splitlines() if ln.strip()]
        if args.changed_files_file and pathlib.Path(args.changed_files_file).is_file()
        else []
    )
    ok, pr_kind, reasons = evaluate_sealed_checks(
        sealed_report=sealed,
        baseline=baseline,
        pr_body=pr_body,
        state=state,
        paths_cfg=paths_cfg,
        changed_files=changed_files,
    )
    summary = sealed.get("summary") or {}
    if not ok:
        fmt = str(sealed.get("formatted_summary") or "").strip()
        if fmt:
            print(fmt)
        print(f"ISSUE-TESTS FAILED (pr_kind={pr_kind}):")
        for r in reasons:
            print(f"  - {r}")
        return 1
    print(
        f"[issue-tests] PASS (pr_kind={pr_kind}, total={summary.get('total', 0)}, "
        f"passed={summary.get('passed', 0)}, pending_fail={summary.get('failed', 0)}, "
        f"errors={summary.get('errors', 0)}, skipped={summary.get('skipped', 0)})"
    )
    return 0


def cmd_extract_fresh(args: argparse.Namespace) -> int:
    state = json.loads(pathlib.Path(args.state).read_text(encoding="utf-8"))
    obj_dir = pathlib.Path(args.objections_out_dir) if args.objections_out_dir else None
    info = extract_fresh_cases_for_pr(state, args.pr, pathlib.Path(args.out_dir), objections_out_dir=obj_dir)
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


def cmd_next_work(args: argparse.Namespace) -> int:
    _load = lambda p, d: d if not p else (json.loads(sys.stdin.read() or "{}") if p == "-" else (json.loads(pathlib.Path(p).read_text(encoding="utf-8")) if pathlib.Path(p).exists() else d))
    pr_checks = _load(getattr(args, "pr_checks", "") or "", None)
    res = compute_next_work(_load(args.state or "", {}), owner_id=args.owner_id, login=args.login or "", pr_checks=pr_checks if isinstance(pr_checks, list) else None)
    text = json.dumps(res, indent=2) + "\n"
    if args.out:
        pathlib.Path(args.out).write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="GitHub-to-Arbiter event bridge and scope checker.")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_conv = sub.add_parser("convert-comments")
    p_conv.add_argument("--comments", required=True)
    p_conv.add_argument("--prs", default="")
    p_conv.add_argument("--repo-id", type=int, default=0)
    p_conv.add_argument("--out", default="")
    p_conv.set_defaults(func=cmd_convert_comments)

    p_sync = sub.add_parser("sync-github-events")
    p_sync.add_argument("--comments", default="")
    p_sync.add_argument("--prs", default="")
    p_sync.add_argument("--issues", default="")
    p_sync.add_argument("--users", default="")
    p_sync.add_argument("--state", default="")
    p_sync.add_argument("--ledger", default="")
    p_sync.add_argument("--pr-files", default="")
    p_sync.add_argument("--paths", default="")
    p_sync.add_argument("--repo-id", type=int, default=0)
    p_sync.add_argument("--min-age-days", type=int, default=MIN_ACCOUNT_AGE_DAYS)
    p_sync.add_argument("--auto-calibrate", action="store_true", help="Opt-in: auto-mark >=90d accounts calibrated (closed_test only)")
    p_sync.add_argument("--no-auto-calibrate", action="store_true")
    p_sync.add_argument("--out", default="")
    p_sync.set_defaults(func=cmd_sync_github_events)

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
    p_chk.add_argument("--require-actions-app", action="store_true", help="Strictly require app.id == 15368 (GitHub Actions)")
    p_chk.add_argument("--out", default="")
    p_chk.set_defaults(func=cmd_prepare_checks)

    p_eval = sub.add_parser("evaluate-sealed-checks")
    p_eval.add_argument("--sealed-report", required=True)
    p_eval.add_argument("--baseline", default="")
    p_eval.add_argument("--pr-body-file", default="")
    p_eval.add_argument("--state", default="")
    p_eval.add_argument("--paths", default="")
    p_eval.add_argument("--changed-files-file", default="")
    p_eval.set_defaults(func=cmd_evaluate_sealed_checks)

    p_fresh = sub.add_parser("extract-fresh-cases")
    p_fresh.add_argument("--state", required=True)
    p_fresh.add_argument("--pr", type=int, required=True)
    p_fresh.add_argument("--out-dir", required=True)
    p_fresh.add_argument("--objections-out-dir", default="")
    p_fresh.set_defaults(func=cmd_extract_fresh)

    p_rev = sub.add_parser("resolve-reverted-pr")
    p_rev.add_argument("--pulls", default="")
    p_rev.add_argument("--commit-msg", default="")
    p_rev.set_defaults(func=cmd_resolve_reverted_pr)

    p_next = sub.add_parser("next-work")
    p_next.add_argument("--state", required=True)
    p_next.add_argument("--owner-id", type=int, default=0)
    p_next.add_argument("--login", default="")
    p_next.add_argument("--pr-checks", default="")
    p_next.add_argument("--out", default="")
    p_next.set_defaults(func=cmd_next_work)

    args = parser.parse_args(argv)
    return int(args.func(args))


if __name__ == "__main__":
    sys.exit(main())
