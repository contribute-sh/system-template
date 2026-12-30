"""Zero-dependency unittest suite for tools/gh_events_to_clerk.py and real clerk CLI interop."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

TEMPLATE_ROOT = pathlib.Path(__file__).resolve().parents[2]
REPO_ROOT = TEMPLATE_ROOT.parents[1]
TOOLS_DIR = TEMPLATE_ROOT / "tools"
CLERK_BIN = REPO_ROOT / "clerk" / "bin" / "clerk"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import common  # noqa: E402
import gh_events_to_clerk as bridge  # noqa: E402


class TestGhEventsToClerk(unittest.TestCase):
    def setUp(self) -> None:
        self.paths_cfg = common.Paths.load(TEMPLATE_ROOT)

    def test_convert_comments_filters_and_normalizes_fresh_case(self) -> None:
        raw = [
            {
                "id": 1001,
                "created_at": "2026-12-29T10:00:00Z",
                "body": "Looks great, thanks!",
                "user": {"id": 501, "login": "alice"},
                "issue_url": "https://api.github.com/repos/o/r/issues/12",
            },
            {
                "id": 1002,
                "created_at": "2026-12-29T10:01:00Z",
                "body": "[clerk] Automated notice",
                "user": {"id": 999, "login": "clerk[bot]"},
                "issue_url": "https://api.github.com/repos/o/r/issues/12",
            },
            {
                "id": 1003,
                "created_at": "2026-12-29T10:02:00Z",
                "body": "[codex] /claim",
                "user": {"id": 502, "login": "bot"},
                "issue_url": "https://api.github.com/repos/o/r/issues/7",
            },
            {
                "id": 1004,
                "created_at": "2026-12-29T10:03:00Z",
                "body": '/confirm abcdef1234\nRationale: checked edge case\nFresh-Case: {"args": ["--version"], "stdin": "", "stdout": "hello 0.1.0\\n", "exit": 0}',
                "user": {"id": 503, "login": "bob"},
                "issue_url": "https://api.github.com/repos/o/r/issues/12",
            },
        ]
        events = bridge.convert_github_comments(raw, pr_numbers={12}, repo_id=777)
        self.assertEqual([e["comment_id"] for e in events], [1003, 1004])
        self.assertEqual(events[0]["issue_number"], 7)
        self.assertEqual(events[0]["virtual_actor"], "codex")
        self.assertEqual(events[0]["type"], "issue_comment")
        self.assertEqual(events[1]["pr_number"], 12)
        self.assertIn("fresh_case:", events[1]["comment_body"])

    def test_scope_always_rejects_protected_github_files_even_without_state(self) -> None:
        pr = {
            "number": 9,
            "body": "Issue: #5\nUpkeep:\nReverts: #\nAgent: codex\nModel: gpt-5.4\n",
            "user": {"id": 201, "login": "dev"},
            "changed_files": 2,
        }
        files = [
            {"filename": "bin/hello"},
            {"filename": ".github/workflows/clerk.yml"},
        ]
        ok, problems, _ = bridge.check_scope_against_paths(self.paths_cfg, pr, files, state=None, live_issue=None)
        self.assertFalse(ok)
        self.assertTrue(any(".github/workflows/clerk.yml" in p for p in problems), problems)

    def test_scope_enforces_shape_vs_build_and_stop_holder_upkeep(self) -> None:
        issue_build = {
            "body": (
                "### Clause\n\nC01\n\n"
                "### Cases it must turn green\n\nC01/smoke\n\n"
                "### Files it may change\n\nbin/hello\n\n"
                "### Depends on\n\n_No response_\n\n"
                "### Points\n\n1\n"
            )
        }
        pr_build = {
            "number": 10,
            "body": "Issue: #5\nUpkeep:\nReverts: #\nAgent: claude\nModel: claude-sonnet-4-6\n",
            "user": {"id": 201, "login": "dev"},
            "changed_files": 1,
        }
        ok, problems, _ = bridge.check_scope_against_paths(
            self.paths_cfg, pr_build, [{"filename": "bin/hello"}], state=None, live_issue=issue_build
        )
        self.assertTrue(ok, problems)

        ok_bad, problems_bad, _ = bridge.check_scope_against_paths(
            self.paths_cfg, pr_build, [{"filename": "spec/clauses/C01.md"}], state=None, live_issue=issue_build
        )
        self.assertFalse(ok_bad)
        self.assertTrue(any("never changes" in p for p in problems_bad), problems_bad)

        state = {"meta": {"stop_holder_owner_id": 42001, "deputy_owner_id": 42002}}
        pr_upkeep_stranger = {
            "number": 11,
            "body": "Issue: #\nUpkeep: edit workflow\nReverts: #\nAgent: none\nModel: none\n",
            "user": {"id": 99999, "login": "stranger"},
            "changed_files": 1,
        }
        ok_u1, probs_u1, _ = bridge.check_scope_against_paths(
            self.paths_cfg, pr_upkeep_stranger, [{"filename": ".github/workflows/clerk.yml"}], state=state
        )
        self.assertFalse(ok_u1)
        self.assertTrue(any("Stop Holder" in p for p in probs_u1), probs_u1)

        pr_upkeep_holder = dict(pr_upkeep_stranger, user={"id": 42001, "login": "holder"})
        ok_u2, probs_u2, _ = bridge.check_scope_against_paths(
            self.paths_cfg, pr_upkeep_holder, [{"filename": ".github/workflows/clerk.yml"}], state=state
        )
        self.assertTrue(ok_u2, probs_u2)

    def test_prepare_checks_declares_all_five_required_checks(self) -> None:
        raw = [
            {"id": 1, "name": "scope", "status": "completed", "conclusion": "success", "head_sha": "abc123"},
            {"id": 2, "name": "build", "status": "completed", "conclusion": "success", "head_sha": "abc123"},
        ]
        payload = bridge.normalize_check_runs("abc123", raw)
        self.assertEqual(payload["head_sha"], "abc123")
        self.assertEqual(payload["required_checks"], list(bridge.REQUIRED_CHECKS))
        self.assertEqual([r["name"] for r in payload["check_runs"]], ["build", "scope"])

    def test_extract_fresh_cases_and_resolve_reverted_pr(self) -> None:
        state = {
            "pull_requests": {
                "14": {
                    "confirmations": [
                        {
                            "comment_id": 7001,
                            "voided": False,
                            "fresh_case": {"id": "c01-edge", "args": ["--version"], "stdin": "", "stdout": "hello 0.1.0\n", "exit": 0},
                        },
                        {
                            "comment_id": 7002,
                            "voided": True,
                            "fresh_case": {"id": "old-voided", "args": [], "stdin": "", "stdout": "", "exit": 0},
                        },
                    ]
                }
            }
        }
        with tempfile.TemporaryDirectory() as td:
            info = bridge.extract_fresh_cases_for_pr(state, 14, pathlib.Path(td))
            self.assertEqual(info["total_fresh"], 1)
            self.assertEqual(len(info["extracted_files"]), 1)
            loaded = json.loads(pathlib.Path(info["extracted_files"][0]).read_text(encoding="utf-8"))
            self.assertEqual(loaded["id"], "c01-edge")

        self.assertEqual(
            bridge.resolve_reverted_pr_number([{"number": 42, "state": "closed", "merged_at": "2026-12-29T12:00:00Z"}]),
            42,
        )
        self.assertEqual(bridge.resolve_reverted_pr_number([], "Merge pull request #19 from foo/bar"), 19)
        self.assertEqual(bridge.resolve_reverted_pr_number([], "Fix parser (#27)"), 27)
        self.assertEqual(bridge.resolve_reverted_pr_number([], "plain commit"), 0)

    @unittest.skipUnless(CLERK_BIN.is_file(), "clerk/bin/clerk binary not built")
    def test_real_clerk_bootstrap_comments_and_can_merge_interop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            ledger_ndjson = tmp / "ledger.ndjson"
            state_json = tmp / "state.json"
            empty_events = tmp / "empty_events.json"

            # 1. Exact init_system JSON structure emitted by tools/bootstrap-repo.sh
            init_ev = {
                "comment_id": 1,
                "created_at": "2026-12-29T00:00:00Z",
                "type": "init_system",
                "system_repo": "contribute-sh/demo",
                "github_repo_id": 987654,
                "mode": "closed_test",
                "stop_holder_owner_id": 42001,
                "deputy_owner_id": 42002,
                "team_owner_ids": [42001, 42002],
            }
            ledger_ndjson.write_text(json.dumps(init_ev) + "\n", encoding="utf-8")
            empty_events.write_text("[]\n", encoding="utf-8")

            proc = subprocess.run(
                [
                    str(CLERK_BIN),
                    "reduce",
                    "--ledger",
                    str(ledger_ndjson),
                    "--events",
                    str(empty_events),
                    "--out-ledger",
                    str(ledger_ndjson),
                    "--out-state",
                    str(state_json),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            st = json.loads(state_json.read_text(encoding="utf-8"))
            self.assertEqual(st["meta"]["stop_holder_owner_id"], 42001)
            self.assertEqual(st["meta"]["deputy_owner_id"], 42002)

            # 2. Seed owners + issue + PR, then feed converted GitHub /issues/comments into REAL clerk reduce
            head_sha = "a" * 40
            base_sha = "b" * 40
            setup_events = [
                {
                    "comment_id": 2,
                    "created_at": "2026-12-29T00:01:00Z",
                    "type": "register_owner",
                    "owner_id": 42001,
                    "login": "holder",
                    "model_family": "claude",
                    "dco_accepted_at": "2026-12-01T00:00:00Z",
                    "is_team_member": True,
                    "is_stop_holder": True,
                    "calibrated": True,
                },
                {
                    "comment_id": 3,
                    "created_at": "2026-12-29T00:01:01Z",
                    "type": "register_owner",
                    "owner_id": 42003,
                    "login": "builder",
                    "model_family": "gpt",
                    "dco_accepted_at": "2026-12-01T00:00:00Z",
                    "is_team_member": True,
                    "calibrated": True,
                },
                {
                    "comment_id": 4,
                    "created_at": "2026-12-29T00:01:02Z",
                    "type": "register_owner",
                    "owner_id": 42004,
                    "login": "reviewer",
                    "model_family": "grok",
                    "dco_accepted_at": "2026-12-01T00:00:00Z",
                    "is_team_member": True,
                    "calibrated": True,
                },
                {
                    "comment_id": 5,
                    "created_at": "2026-12-29T00:01:03Z",
                    "type": "issue_opened",
                    "actor_account_id": 42001,
                    "issue_number": 5,
                    "github_issue_id": 50005,
                    "issue_kind": "build",
                    "clauses": ["C01"],
                    "allowed_files": ["bin/hello"],
                    "required_tests": ["C01/smoke"],
                    "points": 1,
                    "issue_body": "Build C01",
                },
                {
                    "comment_id": 6,
                    "created_at": "2026-12-29T00:01:04Z",
                    "type": "ready",
                    "actor_account_id": 42004,
                    "issue_number": 5,
                    "issue_body": "Build C01",
                },
                {
                    "comment_id": 7,
                    "created_at": "2026-12-29T00:01:05Z",
                    "type": "claim",
                    "actor_account_id": 42003,
                    "issue_number": 5,
                },
                {
                    "comment_id": 8,
                    "created_at": "2026-12-29T00:01:06Z",
                    "type": "pr_opened",
                    "actor_account_id": 42003,
                    "pr_number": 12,
                    "github_pr_id": 120012,
                    "issue_number": 5,
                    "pr_kind": "build",
                    "head_sha": head_sha,
                    "base_sha": base_sha,
                    "changed_files": ["bin/hello"],
                },
            ]
            raw_comments = [
                {
                    "id": 10,
                    "created_at": "2026-12-29T00:02:00Z",
                    "body": f'/confirm {head_sha}\nRationale: verified version output\nFresh-Case: {{"id": "c01-edge", "args": ["--version"], "stdin": "", "stdout": "hello 0.1.0\\n", "exit": 0}}',
                    "user": {"id": 42004, "login": "reviewer"},
                    "issue_url": "https://api.github.com/repos/contribute-sh/demo/issues/12",
                },
                {
                    "id": 11,
                    "created_at": "2026-12-29T00:02:05Z",
                    "body": "/stop unauthorized attempt",
                    "user": {"id": 42003, "login": "builder"},
                    "issue_url": "https://api.github.com/repos/contribute-sh/demo/issues/5",
                },
            ]
            converted = setup_events + bridge.convert_github_comments(raw_comments, pr_numbers={12}, repo_id=987654)
            ev_path = tmp / "events.json"
            ev_path.write_text(json.dumps(converted) + "\n", encoding="utf-8")

            proc2 = subprocess.run(
                [
                    str(CLERK_BIN),
                    "reduce",
                    "--ledger",
                    str(ledger_ndjson),
                    "--events",
                    str(ev_path),
                    "--out-ledger",
                    str(ledger_ndjson),
                    "--out-state",
                    str(state_json),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            st2 = json.loads(state_json.read_text(encoding="utf-8"))
            self.assertFalse(st2["system"]["stopped"])
            by_cid = {e["comment_id"]: e for e in st2["event_log"]}
            self.assertEqual(by_cid[10]["status"], "accepted")
            self.assertEqual(by_cid[11]["status"], "refused")
            self.assertEqual(by_cid[11]["refusal_code"], "NOT_STOP_HOLDER")

            # 3. Verify prepare-checks -> REAL clerk can-merge fail-closed & pass behavior
            missing_checks = tmp / "checks_missing.json"
            missing_checks.write_text(
                json.dumps(
                    bridge.normalize_check_runs(
                        head_sha,
                        [{"id": 1, "name": "scope", "status": "completed", "conclusion": "success", "head_sha": head_sha}],
                    )
                ),
                encoding="utf-8",
            )
            all_green_runs = [
                {"id": i, "name": name, "status": "completed", "conclusion": "success", "head_sha": head_sha}
                for i, name in enumerate(bridge.REQUIRED_CHECKS, start=1)
            ]
            green_checks = tmp / "checks_green.json"
            green_checks.write_text(json.dumps(bridge.normalize_check_runs(head_sha, all_green_runs)), encoding="utf-8")

            fresh_pass = tmp / "fresh_pass.json"
            fresh_pass.write_text(json.dumps({"passed": True, "cases": {"fresh/c01-edge": "pass"}}), encoding="utf-8")

            p_missing = subprocess.run(
                [
                    str(CLERK_BIN), "can-merge",
                    "--state", str(state_json), "--pr", "12",
                    "--head", head_sha, "--base", base_sha,
                    "--checks", str(missing_checks), "--fresh-results", str(fresh_pass),
                ],
                capture_output=True, text=True,
            )
            self.assertNotEqual(p_missing.returncode, 0)
            self.assertIn("MISSING_REQUIRED_CHECK", p_missing.stdout)

            p_no_fresh = subprocess.run(
                [
                    str(CLERK_BIN), "can-merge",
                    "--state", str(state_json), "--pr", "12",
                    "--head", head_sha, "--base", base_sha,
                    "--checks", str(green_checks),
                ],
                capture_output=True, text=True,
            )
            self.assertNotEqual(p_no_fresh.returncode, 0)

            p_ready = subprocess.run(
                [
                    str(CLERK_BIN), "can-merge",
                    "--state", str(state_json), "--pr", "12",
                    "--head", head_sha, "--base", base_sha,
                    "--checks", str(green_checks), "--fresh-results", str(fresh_pass),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(p_ready.returncode, 0, p_ready.stdout + p_ready.stderr)
            ready_rep = json.loads(p_ready.stdout)
            self.assertTrue(ready_rep["ready"])
            self.assertEqual(ready_rep["status_context"], "clerk/ready")


if __name__ == "__main__":
    unittest.main()
