"""Zero-dependency unittest suite for tools/gh_events_to_arbiter.py and real arbiter CLI interop."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys
import tempfile
import unittest

TEMPLATE_ROOT = pathlib.Path(__file__).resolve().parents[2]
REPO_ROOT = TEMPLATE_ROOT.parents[1]
TOOLS_DIR = TEMPLATE_ROOT / "tools"
ARBITER_BIN = pathlib.Path(os.environ["ARBITER_BIN"]) if os.environ.get("ARBITER_BIN") else REPO_ROOT / "arbiter" / "bin" / "arbiter"

if str(TOOLS_DIR) not in sys.path:
    sys.path.insert(0, str(TOOLS_DIR))

import common  # noqa: E402
import gh_events_to_arbiter as bridge  # noqa: E402


class TestGhEventsToArbiter(unittest.TestCase):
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
                "body": "[arbiter] Automated notice",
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
            {"filename": ".github/workflows/arbiter.yml"},
        ]
        ok, problems, _ = bridge.check_scope_against_paths(self.paths_cfg, pr, files, state=None, live_issue=None)
        self.assertFalse(ok)
        self.assertTrue(any(".github/workflows/arbiter.yml" in p for p in problems), problems)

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
            self.paths_cfg, pr_upkeep_stranger, [{"filename": ".github/workflows/arbiter.yml"}], state=state
        )
        self.assertFalse(ok_u1)
        self.assertTrue(any("Stop Holder" in p for p in probs_u1), probs_u1)

        pr_upkeep_holder = dict(pr_upkeep_stranger, user={"id": 42001, "login": "holder"})
        ok_u2, probs_u2, _ = bridge.check_scope_against_paths(
            self.paths_cfg, pr_upkeep_holder, [{"filename": ".github/workflows/arbiter.yml"}], state=state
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

    @unittest.skipUnless(ARBITER_BIN.is_file(), "arbiter/bin/arbiter binary not built")
    def test_real_arbiter_bootstrap_comments_and_can_merge_interop(self) -> None:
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
                    str(ARBITER_BIN),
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

            # 2. Seed owners + issue + PR, then feed converted GitHub /issues/comments into REAL arbiter reduce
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
                    str(ARBITER_BIN),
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

            # 3. Verify prepare-checks -> REAL arbiter can-merge fail-closed & pass behavior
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
                    str(ARBITER_BIN), "can-merge",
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
                    str(ARBITER_BIN), "can-merge",
                    "--state", str(state_json), "--pr", "12",
                    "--head", head_sha, "--base", base_sha,
                    "--checks", str(green_checks),
                ],
                capture_output=True, text=True,
            )
            self.assertNotEqual(p_no_fresh.returncode, 0)

            p_ready = subprocess.run(
                [
                    str(ARBITER_BIN), "can-merge",
                    "--state", str(state_json), "--pr", "12",
                    "--head", head_sha, "--base", base_sha,
                    "--checks", str(green_checks), "--fresh-results", str(fresh_pass),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(p_ready.returncode, 0, p_ready.stdout + p_ready.stderr)
            ready_rep = json.loads(p_ready.stdout)
            self.assertTrue(ready_rep["ready"])
            self.assertEqual(ready_rep["status_context"], "arbiter/ready")

    def test_auto_register_retroactive_claim_and_pr_opened_with_real_arbiter(self) -> None:
        if not ARBITER_BIN.is_file():
            self.skipTest(f"real arbiter binary not built at {ARBITER_BIN}")

        with tempfile.TemporaryDirectory(prefix="arbiter-autoreg-") as tmpdir:
            tmp = pathlib.Path(tmpdir)
            ledger_ndjson = tmp / "ledger.ndjson"
            state_json = tmp / "state.json"

            # Reproduce exact live httpsig scenario: seeded issue #3 + refused UNKNOWN_OWNER /claim from contribute-sh-bot
            seed_events = [
                {
                    "comment_id": 1,
                    "created_at": "2026-12-30T04:17:46Z",
                    "type": "init_system",
                    "github_repo_id": 1517529731,
                    "system_repo": "contribute-sh/httpsig",
                    "mode": "closed_test",
                    "stop_holder_owner_id": 129975483,
                    "team_owner_ids": [129975483],
                },
                {
                    "comment_id": 1001,
                    "created_at": "2026-12-30T07:09:43Z",
                    "type": "register_owner",
                    "owner_id": 101,
                    "login": "claude-a",
                    "model_family": "anthropic",
                    "account_created_at": "2024-01-01T00:00:00Z",
                    "dco_accepted_at": "2026-12-30T07:09:43Z",
                    "calibrated": True,
                },
                {
                    "comment_id": 1002,
                    "created_at": "2026-12-30T07:09:43Z",
                    "type": "register_owner",
                    "owner_id": 102,
                    "login": "codex-a",
                    "model_family": "openai",
                    "account_created_at": "2024-01-01T00:00:00Z",
                    "dco_accepted_at": "2026-12-30T07:09:43Z",
                    "calibrated": True,
                },
                {
                    "comment_id": 1003,
                    "created_at": "2026-12-30T07:09:43Z",
                    "type": "register_owner",
                    "owner_id": 103,
                    "login": "grok-a",
                    "model_family": "xai",
                    "account_created_at": "2024-01-01T00:00:00Z",
                    "dco_accepted_at": "2026-12-30T07:09:43Z",
                    "calibrated": True,
                },
                {
                    "comment_id": 2001,
                    "created_at": "2026-12-30T07:09:43Z",
                    "type": "issue_opened",
                    "actor_account_id": 101,
                    "issue_number": 3,
                    "github_issue_id": 7379292531,
                    "issue_kind": "shape",
                    "allowed_files": ["spec/clauses/C02.md", "tests/manifest.d/C02.json", "tests/cases/C02/*", "tests/sfv_items_test.go"],
                    "issue_body_hash": "sha256:94819a99a085af312cd7a975876c4c2442eba4454cf8213a0bcfee6b7ce890ce",
                },
                {
                    "comment_id": 2002,
                    "created_at": "2026-12-30T07:09:43Z",
                    "type": "ready",
                    "actor_account_id": 102,
                    "issue_number": 3,
                    "issue_body_hash": "sha256:94819a99a085af312cd7a975876c4c2442eba4454cf8213a0bcfee6b7ce890ce",
                },
                {
                    "comment_id": 8242706020,
                    "created_at": "2026-12-31T03:12:05Z",
                    "type": "claim",
                    "actor_account_id": 272759852,
                    "actor_login": "contribute-sh-bot",
                    "comment_body": "/claim",
                    "issue_number": 3,
                },
            ]
            ledger_ndjson.write_text("\n".join(json.dumps(e) for e in seed_events) + "\n", encoding="utf-8")

            p1 = subprocess.run(
                [str(ARBITER_BIN), "reduce", "--ledger", str(ledger_ndjson), "--out-ledger", str(ledger_ndjson), "--out-state", str(state_json)],
                capture_output=True, text=True,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            st1 = json.loads(state_json.read_text(encoding="utf-8"))
            self.assertEqual(st1["issues"]["3"]["status"], "ready")  # claim refused as UNKNOWN_OWNER

            # Now sync GitHub PR #9 + users (>=90d bot accepted; <90d newbie & [bot] app rejected)
            raw_pulls = [
                {
                    "id": 9990009,
                    "number": 9,
                    "state": "open",
                    "created_at": "2026-12-31T03:18:45Z",
                    "updated_at": "2026-12-31T03:18:45Z",
                    "body": "Issue: #3\nUpkeep:\nReverts: #\nAgent: Muse Code\nModel: muse-wonder-full-1.0\n",
                    "user": {"id": 272759852, "login": "contribute-sh-bot", "type": "User"},
                    "head": {"sha": "6a6e65369f3eb0abf0353849f62505c4c2e23af0"},
                    "base": {"sha": "b05812a800000000000000000000000000000000"},
                }
            ]
            raw_users = [
                {"id": 272759852, "login": "contribute-sh-bot", "type": "User", "created_at": "2026-04-01T08:36:25Z"},
                {"id": 888888, "login": "too-new-acct", "type": "User", "created_at": "2026-12-20T00:00:00Z"},
                {"id": 777777, "login": "some-app[bot]", "type": "Bot", "created_at": "2020-01-01T00:00:00Z"},
            ]
            synced = bridge.sync_github_events(
                raw_comments=[],
                raw_pulls=raw_pulls,
                raw_issues=[],
                raw_users=raw_users,
                state=st1,
                ledger_lines=ledger_ndjson.read_text(encoding="utf-8").splitlines(),
                pr_files_by_number={9: ["spec/clauses/C02.md", "tests/manifest.d/C02.json"]},
                paths_cfg=self.paths_cfg,
                repo_id=1517529731,
            )
            types = [e["type"] for e in synced]
            self.assertEqual(types, ["register_owner", "pr_opened"])
            self.assertEqual(synced[0]["owner_id"], 272759852)
            self.assertEqual(synced[0]["model_family"], "muse")
            self.assertEqual(synced[0]["created_at"], "2026-12-31T03:12:04Z")  # 1s before /claim
            self.assertEqual(synced[1]["pr_kind"], "shape")
            self.assertEqual(synced[1]["issue_number"], 3)

            ev_path = tmp / "synced.json"
            ev_path.write_text(json.dumps(synced), encoding="utf-8")
            p2 = subprocess.run(
                [
                    str(ARBITER_BIN), "reduce",
                    "--ledger", str(ledger_ndjson),
                    "--events", str(ev_path),
                    "--out-ledger", str(ledger_ndjson),
                    "--out-state", str(state_json),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            st2 = json.loads(state_json.read_text(encoding="utf-8"))
            self.assertIn("272759852", st2["owners"])
            self.assertNotIn("888888", st2["owners"])
            self.assertEqual(st2["issues"]["3"]["status"], "claimed")
            self.assertEqual(st2["issues"]["3"]["active_claim"]["owner_id"], 272759852)
            self.assertIn("9", st2["pull_requests"])
            self.assertEqual(st2["pull_requests"]["9"]["kind"], "shape")
            self.assertEqual(st2["pull_requests"]["9"]["head_sha"], "6a6e65369f3eb0abf0353849f62505c4c2e23af0")

            # Verify real `arbiter draw` draws multi-family reviewers for PR #9 cleanly
            draw_path = tmp / "draw-9.json"
            p_draw = subprocess.run(
                [
                    str(ARBITER_BIN), "draw",
                    "--state", str(state_json), "--pr", "9",
                    "--seed", "deadbeef", "--count", "3", "--min-families", "2",
                    "--out", str(draw_path),
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(p_draw.returncode, 0, p_draw.stderr)
            draw_res = json.loads(draw_path.read_text(encoding="utf-8"))
            self.assertEqual(len(draw_res["reviewers"]), 2)  # 101 is issue author -> excluded; 102 + 103 drawn
            self.assertTrue(draw_res["multi_family_satisfied"])

    def test_evaluate_sealed_checks_shape_vs_build(self) -> None:
        baseline = {"cases": {"C01/version": "pass"}}
        state = {
            "issues": {
                "3": {"number": 3, "kind": "shape", "clauses": [], "required_tests": []},
                "10": {"number": 10, "kind": "build", "clauses": ["C02"], "required_tests": []},
                "11": {"number": 11, "kind": "build", "clauses": [], "required_tests": []},
            }
        }
        shape_report = {
            "stage": "exec",
            "summary": {"total": 3, "passed": 1, "failed": 2, "errors": 0, "skipped": 0, "fresh_total": 0, "fresh_passed": 0},
            "cases": {"C01/version": "pass", "C02/int_positive": "fail", "C02/bool_true": "fail"},
            "clauses": {"C01": {"passed": True, "total_cases": 1, "passed_cases": 1}, "C02": {"passed": False, "total_cases": 2, "passed_cases": 0}},
        }
        # Shape PR passes even though new C02 cases are pending fail
        ok, kind, reasons = bridge.evaluate_sealed_checks(
            shape_report, baseline=baseline, pr_body="Issue: #3\nUpkeep:\nReverts: #\n", state=state, paths_cfg=self.paths_cfg
        )
        self.assertTrue(ok, reasons)
        self.assertEqual(kind, "shape")

        # Shape PR FAILS on schema error or regression
        bad_err = dict(shape_report, summary=dict(shape_report["summary"], errors=1))
        ok_err, _, reasons_err = bridge.evaluate_sealed_checks(
            bad_err, baseline=baseline, pr_body="Issue: #3\nUpkeep:\nReverts: #\n", state=state
        )
        self.assertFalse(ok_err)
        self.assertTrue(any("error" in r for r in reasons_err))

        bad_reg = dict(shape_report, cases={"C01/version": "fail", "C02/int_positive": "fail"})
        ok_reg, _, reasons_reg = bridge.evaluate_sealed_checks(
            bad_reg, baseline=baseline, pr_body="Issue: #3\nUpkeep:\nReverts: #\n", state=state
        )
        self.assertFalse(ok_reg)
        self.assertTrue(any("regression" in r for r in reasons_reg))

        # Build PR scoped to C02 passes even when unrelated C03 shape case is still failing
        build_c02_report = {
            "stage": "exec",
            "summary": {"total": 4, "passed": 3, "failed": 1, "errors": 0, "skipped": 0, "fresh_total": 1, "fresh_passed": 1},
            "cases": {"C01/version": "pass", "C02/int_positive": "pass", "C02/bool_true": "pass", "C03/list": "fail"},
            "clauses": {
                "C01": {"passed": True, "total_cases": 1, "passed_cases": 1},
                "C02": {"passed": True, "total_cases": 2, "passed_cases": 2},
                "C03": {"passed": False, "total_cases": 1, "passed_cases": 0},
            },
        }
        ok_b, kind_b, reasons_b = bridge.evaluate_sealed_checks(
            build_c02_report, baseline=baseline, pr_body="Issue: #10\nUpkeep:\nReverts: #\n", state=state
        )
        self.assertTrue(ok_b, reasons_b)
        self.assertEqual(kind_b, "build")

        # Unscoped Build PR (#11) fails closed if ANY case fails
        ok_u, _, reasons_u = bridge.evaluate_sealed_checks(
            build_c02_report, baseline=baseline, pr_body="Issue: #11\nUpkeep:\nReverts: #\n", state=state
        )
        self.assertFalse(ok_u)
        self.assertTrue(any("C03/list" in r for r in reasons_u))

    def test_patch_relay_attribution_anti_spoof_and_real_arbiter_uncalibrated_policy(self) -> None:
        self.assertTrue(ARBITER_BIN.is_file(), f"arbiter binary not found at {ARBITER_BIN}")
        relay_id = 272759852
        relay_uid = 8_000_000_001_234
        pr_body = (
            "Issue: #3\n"
            "Upkeep:\n"
            "Reverts: #\n"
            "Agent: claude-code\n"
            "Model: claude-sonnet-4-6\n"
            f"Relay-Owner: {relay_uid} (ada-dev)\n"
        )
        raw_comments = [
            # Spoof attempt from untrusted actor -> must be dropped
            {
                "id": 7001,
                "created_at": "2026-12-31T05:00:00Z",
                "body": f"[relay:{relay_uid}:ada-dev] /claim",
                "user": {"id": 999999, "login": "spoofer"},
                "issue_url": "https://api.github.com/repos/o/r/issues/3",
            },
            # Disallowed review command even from relay bot -> must be dropped
            {
                "id": 7002,
                "created_at": "2026-12-31T05:00:10Z",
                "body": f"[relay:{relay_uid}:ada-dev] /confirm deadbeef",
                "user": {"id": relay_id, "login": "contribute-sh-bot"},
                "issue_url": "https://api.github.com/repos/o/r/issues/12",
            },
            # Valid relay /claim -> attributed to relay_uid
            {
                "id": 7003,
                "created_at": "2026-12-31T05:01:00Z",
                "body": f"[relay:{relay_uid}:ada-dev] /claim",
                "user": {"id": relay_id, "login": "contribute-sh-bot"},
                "issue_url": "https://api.github.com/repos/o/r/issues/3",
            },
        ]
        raw_pulls = [
            {
                "id": 90012,
                "number": 12,
                "state": "open",
                "created_at": "2026-12-31T05:05:00Z",
                "updated_at": "2026-12-31T05:05:00Z",
                "body": pr_body,
                "user": {"id": relay_id, "login": "contribute-sh-bot"},
                "head": {"sha": "abc123def4567890abc123def4567890abc123de"},
                "base": {"sha": "1111111111111111111111111111111111111111"},
            }
        ]
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            ledger_ndjson = tmp / "ledger.ndjson"
            state_json = tmp / "state.json"
            seed = [
                {"comment_id": 1, "created_at": "2026-12-01T00:00:00Z", "type": "init_system", "is_arbiter": True, "mode": "public_minimal", "system": "httpsig", "stop_holder_owner_id": 101},
                {"comment_id": 2, "created_at": "2026-12-01T00:00:01Z", "type": "register_owner", "owner_id": 101, "login": "steward", "model_family": "anthropic", "account_created_at": "2025-01-01T00:00:00Z", "dco_accepted_at": "2026-12-01T00:00:01Z", "dco_version": "rule-16", "is_stop_holder": True, "calibrated": True},
                {"comment_id": 3, "created_at": "2026-12-01T00:00:02Z", "type": "register_owner", "owner_id": 102, "login": "gpt-r", "model_family": "openai", "account_created_at": "2025-01-01T00:00:00Z", "dco_accepted_at": "2026-12-01T00:00:02Z", "dco_version": "rule-16", "calibrated": True},
                {"comment_id": 4, "created_at": "2026-12-01T00:00:03Z", "type": "register_owner", "owner_id": 103, "login": "grok-r", "model_family": "xai", "account_created_at": "2025-01-01T00:00:00Z", "dco_accepted_at": "2026-12-01T00:00:03Z", "dco_version": "rule-16", "calibrated": True},
                {"comment_id": 5, "created_at": "2026-12-01T00:00:10Z", "type": "issue_opened", "actor_account_id": 101, "issue_number": 3, "github_issue_id": 300, "issue_kind": "shape", "allowed_files": ["spec/clauses/C02.md"], "points": 2, "issue_body_hash": "sha256:abc"},
                {"comment_id": 6, "created_at": "2026-12-01T00:00:20Z", "type": "issue_comment", "actor_account_id": 102, "issue_number": 3, "comment_body": "/ready"},
            ]
            seed_path = tmp / "seed.json"
            seed_path.write_text(json.dumps(seed), encoding="utf-8")
            p1 = subprocess.run(
                [str(ARBITER_BIN), "reduce", "--events", str(seed_path), "--out-ledger", str(ledger_ndjson), "--out-state", str(state_json)],
                capture_output=True, text=True,
            )
            self.assertEqual(p1.returncode, 0, p1.stderr)
            st1 = json.loads(state_json.read_text(encoding="utf-8"))

            synced = bridge.sync_github_events(
                raw_comments=raw_comments,
                raw_pulls=raw_pulls,
                state=st1,
                pr_files_by_number={12: ["spec/clauses/C02.md"]},
                relay_bot_id=relay_id,
            )
            self.assertEqual([e["type"] for e in synced], ["register_owner", "issue_comment", "pr_opened"])
            self.assertEqual(synced[0]["owner_id"], relay_uid)
            self.assertEqual(synced[0]["login"], "relay-ada-dev")
            self.assertEqual(synced[0]["calibrated"], False)
            self.assertEqual(synced[0]["model_family"], "anthropic")
            self.assertEqual(synced[1]["actor_account_id"], relay_uid)
            self.assertEqual(synced[1]["comment_body"], "/claim")
            self.assertEqual(synced[2]["actor_account_id"], relay_uid)

            ev_path = tmp / "relay.json"
            ev_path.write_text(json.dumps(synced), encoding="utf-8")
            p2 = subprocess.run(
                [str(ARBITER_BIN), "reduce", "--ledger", str(ledger_ndjson), "--events", str(ev_path), "--out-ledger", str(ledger_ndjson), "--out-state", str(state_json)],
                capture_output=True, text=True,
            )
            self.assertEqual(p2.returncode, 0, p2.stderr)
            st2 = json.loads(state_json.read_text(encoding="utf-8"))
            self.assertIn(str(relay_uid), st2["owners"])
            self.assertFalse(st2["owners"][str(relay_uid)]["calibrated"])
            self.assertEqual(st2["issues"]["3"]["active_claim"]["owner_id"], relay_uid)
            self.assertEqual(st2["pull_requests"]["12"]["author_owner_id"], relay_uid)

            # Scope check passes for relay bot PR attributed to relay_uid, fails for spoofer
            ok_relay, probs_relay, _ = bridge.check_scope_against_paths(
                self.paths_cfg, raw_pulls[0], [{"filename": "spec/clauses/C02.md"}], state=st2, relay_bot_id=relay_id
            )
            self.assertTrue(ok_relay, probs_relay)

            spoof_pr = dict(raw_pulls[0], user={"id": 999999, "login": "spoofer"})
            ok_spoof, probs_spoof, _ = bridge.check_scope_against_paths(
                self.paths_cfg, spoof_pr, [{"filename": "spec/clauses/C02.md"}], state=st2, relay_bot_id=relay_id
            )
            self.assertFalse(ok_spoof)
            self.assertTrue(any(str(relay_uid) in p for p in probs_spoof), probs_spoof)

            # Verify real `arbiter draw` excludes uncalibrated Relay owner from review jury on another PR
            p_draw = subprocess.run(
                [
                    str(ARBITER_BIN), "draw",
                    "--state", str(state_json), "--pr", "12",
                    "--seed", "cafe1234", "--count", "3", "--min-families", "2",
                ],
                capture_output=True, text=True,
            )
            self.assertEqual(p_draw.returncode, 0, p_draw.stderr)
            draw_res = json.loads(p_draw.stdout)
            self.assertNotIn(relay_uid, draw_res["reviewers"])
            self.assertTrue(draw_res["multi_family_satisfied"])

    def test_auto_lapse_and_silent_redraw_real_arbiter_interop(self) -> None:
        if not ARBITER_BIN.is_file():
            self.skipTest(f"arbiter binary not built at {ARBITER_BIN}")
        import datetime as dt

        def reg(cid: int, oid: int, login: str, fam: str, stop: bool = False) -> dict:
            d = {"comment_id": cid, "created_at": f"2026-12-01T00:0{cid}:00Z", "type": "register_owner", "owner_id": oid, "login": login, "model_family": fam, "account_created_at": "2024-01-01T00:00:00Z", "dco_accepted_at": f"2026-12-01T00:0{cid}:00Z", "dco_version": "rule-16", "calibrated": True}
            if stop:
                d["is_stop_holder"] = True
            return d

        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            ledger_ndjson, state_json = tmp / "ledger.ndjson", tmp / "state.json"
            seed = [
                {"comment_id": 1, "created_at": "2026-12-01T00:00:00Z", "type": "init_system", "is_arbiter": True, "mode": "public_minimal", "system": "httpsig", "stop_holder_owner_id": 100},
                reg(2, 100, "stop", "anthropic", stop=True), reg(3, 201, "builder", "openai"),
                reg(4, 202, "rev-a", "anthropic"), reg(5, 203, "rev-b", "xai"),
                reg(6, 204, "rev-c", "google"), reg(7, 205, "rev-d", "openai"),
                {"comment_id": 8, "created_at": "2026-12-01T00:07:00Z", "type": "issue_opened", "actor_account_id": 100, "issue_number": 5, "github_issue_id": 500, "issue_kind": "shape", "points": 2, "issue_body_hash": "sha256:c05", "allowed_files": ["spec/clauses/C05.md"]},
                {"comment_id": 9, "created_at": "2026-12-01T00:08:00Z", "type": "ready", "actor_account_id": 202, "issue_number": 5},
                {"comment_id": 10, "created_at": "2026-12-01T01:00:00Z", "type": "claim", "actor_account_id": 201, "issue_number": 5},
                {"comment_id": 11, "created_at": "2026-12-01T01:10:00Z", "type": "pr_opened", "actor_account_id": 201, "pr_number": 15, "github_pr_id": 1500, "pr_kind": "shape", "issue_number": 5, "head_sha": "a" * 40, "base_sha": "b" * 40, "changed_files": ["spec/clauses/C05.md"]},
                {"comment_id": 12, "created_at": "2026-12-01T01:15:00Z", "type": "assign_reviewers", "is_arbiter": True, "pr_number": 15, "reviewer_owner_ids": [202, 203, 204]},
            ]
            (tmp / "seed.json").write_text(json.dumps(seed), encoding="utf-8")

            now_7h = "2026-12-01T08:30:00Z"
            p1 = subprocess.run([str(ARBITER_BIN), "reduce", "--events", str(tmp / "seed.json"), "--out-ledger", str(ledger_ndjson), "--out-state", str(state_json), "--redraw-hours", "6", "--now", now_7h], capture_output=True, text=True)
            self.assertEqual(p1.returncode, 0, p1.stderr)
            st1 = json.loads(state_json.read_text(encoding="utf-8"))
            self.assertEqual(bridge.collect_expired_claim_lapse_events(st1, dt.datetime(2026, 12, 1, 8, 30, tzinfo=dt.timezone.utc)), [])
            plan = bridge.compute_pr_redraw_plan(st1["pull_requests"]["15"], pending_redraws=st1["system"]["pending_redraws"])
            self.assertTrue(plan["needs_draw"] and plan["is_redraw"])

            p_draw = subprocess.run([str(ARBITER_BIN), "draw", "--state", str(state_json), "--pr", "15", "--seed", "deadbeef", "--count", str(plan["needed_count"]), "--min-families", "1", "--now", now_7h], capture_output=True, text=True)
            self.assertEqual(p_draw.returncode, 0, p_draw.stderr)
            drawn_ids = [int(r["owner_id"]) for r in json.loads(p_draw.stdout)["reviewers"]]
            self.assertTrue(205 in drawn_ids and all(x not in drawn_ids for x in (202, 203, 204)))
            (tmp / "redraw.json").write_text(json.dumps([bridge.build_assign_reviewers_event(15, 15, "a" * 40, drawn_ids, now_7h, redraw_round=plan["round_num"])]), encoding="utf-8")
            p2 = subprocess.run([str(ARBITER_BIN), "reduce", "--ledger", str(ledger_ndjson), "--events", str(tmp / "redraw.json"), "--out-ledger", str(ledger_ndjson), "--out-state", str(state_json), "--redraw-hours", "6", "--now", now_7h], capture_output=True, text=True)
            self.assertEqual(p2.returncode, 0, p2.stderr)
            st2 = json.loads(state_json.read_text(encoding="utf-8"))
            self.assertIn(205, [a["owner_id"] for a in st2["pull_requests"]["15"]["review_assignments"]])
            lapse_events = bridge.collect_expired_claim_lapse_events(st2, dt.datetime(2026, 12, 3, 3, 30, tzinfo=dt.timezone.utc))
            self.assertEqual([(e["type"], e["issue_number"]) for e in lapse_events], [("lapse", 5)])
            (tmp / "lapse.json").write_text(json.dumps(lapse_events), encoding="utf-8")
            p3 = subprocess.run([str(ARBITER_BIN), "reduce", "--ledger", str(ledger_ndjson), "--events", str(tmp / "lapse.json"), "--out-ledger", str(ledger_ndjson), "--out-state", str(state_json), "--redraw-hours", "6", "--now", "2026-12-03T03:30:00Z"], capture_output=True, text=True)
            self.assertEqual(p3.returncode, 0, p3.stderr)
            st3 = json.loads(state_json.read_text(encoding="utf-8"))
            self.assertTrue(st3["issues"]["5"].get("active_claim") is None and st3["issues"]["5"]["status"] == "ready" and st3["owners"]["201"].get("active_claim_issue") is None)

    def test_compute_next_work_priority_order(self) -> None:
        base = {
            "system": {"stopped": False},
            "owners": {"201": {"owner_id": 201, "login": "alice", "calibrated": True, "active_claim_issue": 4}, "202": {"owner_id": 202, "login": "bob", "calibrated": True}},
            "issues": {
                "4": {"number": 4, "title": "Build C04", "kind": "build", "status": "claimed", "author_owner_id": 202, "allowed_files": ["pkg/c04.go"]},
                "5": {"number": 5, "title": "Build C05", "kind": "build", "status": "ready", "author_owner_id": 202, "allowed_files": ["pkg/c05.go"]},
                "6": {"number": 6, "title": "Draft C06", "kind": "shape", "status": "draft", "author_owner_id": 202},
            },
            "pull_requests": {
                "10": {"number": 10, "state": "open", "kind": "build", "issue_number": 4, "author_owner_id": 201, "head_sha": "abc", "objections": [{"status": "open", "reason": "edge fail"}]},
                "11": {"number": 11, "state": "open", "kind": "shape", "issue_number": 3, "author_owner_id": 202, "head_sha": "def", "review_assignments": [{"owner_id": 201, "redrawn": False}]},
            },
        }
        self.assertEqual(bridge.compute_next_work(base, owner_id=201)["action"], "fix_objection")
        no_pr = json.loads(json.dumps(base)); no_pr["pull_requests"].pop("10")
        self.assertEqual(bridge.compute_next_work(no_pr, login="alice")["action"], "resume_claim")
        waiting = json.loads(json.dumps(base)); waiting["pull_requests"]["10"]["objections"] = []
        self.assertEqual(bridge.compute_next_work(waiting, owner_id=201)["action"], "review_pr")
        free = json.loads(json.dumps(base)); free["owners"]["201"]["active_claim_issue"] = None; free["pull_requests"] = {}
        self.assertEqual(bridge.compute_next_work(free, owner_id=201)["action"], "claim_issue")
        stopped = json.loads(json.dumps(base)); stopped["system"]["stopped"] = True
        self.assertTrue(bridge.compute_next_work(stopped, owner_id=201)["stop_loop"])
        released = json.loads(json.dumps(base)); released["meta"] = {"version_tag": "v1.0.0"}
        self.assertTrue(bridge.compute_next_work(released, owner_id=201)["stop_loop"])
        red_ci = json.loads(json.dumps(waiting)); red_ci["pull_requests"]["10"].update({"checks_green": False, "checks_head_sha": "abc"})
        self.assertEqual(bridge.compute_next_work(red_ci, owner_id=201)["action"], "fix_ci")
        self.assertEqual(bridge.compute_next_work(waiting, owner_id=201, pr_checks=[{"number": 10, "headRefOid": "abc", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}]}])["action"], "fix_ci")
        self.assertEqual(bridge.compute_next_work(waiting, owner_id=201, pr_checks=[{"number": 10, "headRefOid": "abc", "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}], "mergeStateStatus": "DIRTY"}])["action"], "rebase_pr")
        p1 = bridge.compute_pr_redraw_plan({"number": 15, "state": "open", "kind": "build", "review_assignments": [{"owner_id": 1, "redrawn": True}, {"owner_id": 2, "redrawn": True}, {"owner_id": 3, "redrawn": False}]})
        p2 = bridge.compute_pr_redraw_plan({"number": 15, "state": "open", "kind": "build", "review_assignments": [{"owner_id": 1, "redrawn": True}, {"owner_id": 2, "redrawn": True}, {"owner_id": 3, "redrawn": False}, {"owner_id": 4, "redrawn": False}]})
        self.assertLess(p1["round_num"], p2["round_num"])
        self.assertNotEqual(bridge.build_assign_reviewers_event(15, 15, "h", [4], "2026-12-01T00:00:00Z", p1["round_num"])["comment_id"], bridge.build_assign_reviewers_event(15, 15, "h", [5], "2026-12-01T00:00:00Z", p2["round_num"])["comment_id"])
        linked = json.loads(json.dumps(no_pr)); linked["machine_to_owner"] = {"9001": 201}
        self.assertEqual(bridge.compute_next_work(linked, owner_id=9001)["action"], "resume_claim")
        excl = json.loads(json.dumps(free)); excl["issues"]["5"].update({"clauses": ["C05"], "test_author_owner_ids": []}); excl["clause_test_authors"] = {"C05": [201]}
        self.assertEqual(bridge.compute_next_work(excl, owner_id=201)["action"], "ready_issue")
        p_pipe = subprocess.run(["bash", "-c", f'python3 "{bridge.__file__}" next-work --state <(echo \'{{"system":{{"stopped":true}}}}\')'], capture_output=True, text=True)
        self.assertTrue(p_pipe.returncode == 0 and json.loads(p_pipe.stdout)["stop_loop"], p_pipe.stderr)
        objd = json.loads(json.dumps(waiting)); objd["pull_requests"]["11"]["objections"] = [{"owner_id": 201, "head_sha": "def", "status": "open"}]
        self.assertEqual(bridge.compute_next_work(objd, owner_id=201)["action"], "ready_issue")
        objd["pull_requests"]["11"]["head_sha"] = "def2"
        self.assertEqual(bridge.compute_next_work(objd, owner_id=201)["action"], "review_pr")
        lk = json.loads(json.dumps(free)); lk["owners"]["201"]["locked_until"] = "2027-01-10T00:00:00Z"
        self.assertEqual(bridge.compute_next_work(lk, owner_id=201, now_utc=bridge.dt.datetime(2027, 1, 1, tzinfo=bridge.dt.timezone.utc))["action"], "wait")
        self.assertEqual(bridge.compute_next_work(lk, owner_id=201, now_utc=bridge.dt.datetime(2027, 1, 11, tzinfo=bridge.dt.timezone.utc))["action"], "claim_issue")
        rev = json.loads(json.dumps(no_pr)); rev["pull_requests"] = {}; rev["issues"].pop("6"); rev["issues"]["4"]["ready_mark"] = {"revoked": True}
        self.assertEqual((bridge.compute_next_work(rev, owner_id=201)["action"], bridge.compute_next_work(rev, owner_id=201)["target"]["issue_number"]), ("ready_issue", 4))
        rev_pr = json.loads(json.dumps(waiting)); rev_pr["issues"].pop("6"); rev_pr["issues"]["3"] = {"number": 3, "title": "Shape C03", "kind": "shape", "status": "claimed", "author_owner_id": 202, "ready_mark": {"revoked": True}}
        self.assertEqual((bridge.compute_next_work(rev_pr, owner_id=201)["action"], bridge.compute_next_work(rev_pr, owner_id=201)["target"]["issue_number"]), ("ready_issue", 3))
        full_rd = bridge.compute_pr_redraw_plan({"number": 15, "state": "open", "kind": "build", "review_assignments": [{"owner_id": 1, "redrawn": True}, {"owner_id": 2, "redrawn": True}, {"owner_id": 3, "redrawn": True}]})
        part_rd = bridge.compute_pr_redraw_plan({"number": 15, "state": "open", "kind": "build", "review_assignments": [{"owner_id": 1, "redrawn": False, "model_family": "anthropic"}, {"owner_id": 2, "redrawn": False, "model_family": "anthropic"}, {"owner_id": 3, "redrawn": True}]}, owners={"1": {"owner_id": 1, "model_family": "anthropic"}, "4": {"owner_id": 4, "model_family": "anthropic"}, "5": {"owner_id": 5, "model_family": "openai"}})
        under_rd = bridge.compute_pr_redraw_plan({"number": 15, "state": "open", "kind": "shape", "review_assignments": [{"owner_id": 1, "redrawn": False, "model_family": "anthropic"}]})
        self.assertEqual((full_rd["min_families"], part_rd["min_families"], part_rd["prefer_exclude_ids"], under_rd["needs_draw"], under_rd["needed_count"], under_rd["round_num"], under_rd["is_redraw"]), (2, 1, [1, 4], True, 2, 1, False))
        unass = json.loads(json.dumps(waiting)); unass["pull_requests"]["11"]["review_assignments"] = [{"owner_id": 203, "redrawn": False}, {"owner_id": 201, "redrawn": True}]
        self.assertEqual(bridge.compute_next_work(unass, owner_id=201)["action"], "ready_issue")
        unass["pull_requests"]["11"]["review_assignments"] = []
        self.assertEqual(bridge.compute_next_work(unass, owner_id=201)["action"], "review_pr")
        bf = json.loads(json.dumps(free)); bf["issues"]["2"] = {"number": 2, "title": "Bug", "kind": "bug_fix", "status": "ready", "author_owner_id": 202}
        self.assertEqual((bridge.compute_next_work(bf, owner_id=201)["action"], bridge.compute_next_work(bf, owner_id=201)["target"]["issue_number"]), ("claim_issue", 5))
        lag = json.loads(json.dumps(no_pr)); lag["pull_requests"] = {}; lag["issues"].pop("6"); live_pr = [{"number": 25, "headRefOid": "xyz", "statusCheckRollup": []}]; uph = json.loads(json.dumps(waiting)); uph["pull_requests"]["10"]["objections"] = [{"status": "upheld", "head_sha": "abc"}]
        self.assertEqual((bridge.compute_next_work(lag, owner_id=201, pr_checks=live_pr)["action"], bridge.compute_next_work(lag, owner_id=201, pr_checks=live_pr)["target"]["pr_number"], bridge.compute_next_work(bf, owner_id=201, pr_checks=live_pr)["action"], bridge.compute_next_work(uph, owner_id=201)["action"], bridge.compute_next_work(uph, owner_id=201, pr_checks=[{"number": 10, "headRefOid": "abc2", "statusCheckRollup": []}])["action"]), ("wait", 25, "ready_issue", "fix_objection", "review_pr"))

    def test_security_phase0_relay_owner_header_injection_rejected(self) -> None:
        relay_id = 272759852
        victim_uid = 8_000_000_001_234
        attacker_uid = 8_000_000_009_999

        # Valid single Relay-Owner in leading header block -> accepted
        clean_body = (
            f"Relay-Owner: {attacker_uid} (attacker)\n"
            "Issue: #3\nUpkeep:\nReverts: #\nAgent: codex\nModel: gpt-5\n\n"
            "Summary text here.\n"
        )
        self.assertEqual(bridge.parse_relay_pr_owner(clean_body, relay_id, relay_id), (attacker_uid, "relay-attacker"))

        # Duplicate Relay-Owner injected via newline in Agent/Model/Summary -> fails closed (None)!
        injected_dup = (
            "Issue: #3\nUpkeep:\nReverts: #\n"
            f"Agent: codex\nRelay-Owner: {victim_uid} (victim)\n"
            "Model: gpt-5\n"
            f"Relay-Owner: {attacker_uid} (attacker)\n"
        )
        self.assertIsNone(bridge.parse_relay_pr_owner(injected_dup, relay_id, relay_id))

        # Relay-Owner appearing only after first blank line (in body/summary) -> fails closed (None)!
        body_only = (
            "Issue: #3\nUpkeep:\nReverts: #\nAgent: codex\nModel: gpt-5\n\n"
            f"Relay-Owner: {victim_uid} (victim)\n"
        )
        self.assertIsNone(bridge.parse_relay_pr_owner(body_only, relay_id, relay_id))

    def test_security_phase0_auto_calibrate_disabled_by_default(self) -> None:
        users = [
            {"id": 555001, "login": "new-contrib", "type": "User", "created_at": "2024-01-01T00:00:00Z"},
        ]
        regs = bridge.convert_auto_registrations(users)
        self.assertEqual(len(regs), 1)
        self.assertFalse(regs[0]["calibrated"])

    def test_security_phase0_fresh_case_path_validation_and_objection_extraction(self) -> None:
        self.assertEqual(bridge.is_safe_fresh_case_path("tests/fresh/c01-edge.json"), "tests/fresh/c01-edge.json")
        self.assertIsNone(bridge.is_safe_fresh_case_path("/etc/passwd"))
        self.assertIsNone(bridge.is_safe_fresh_case_path("tests/fresh/../../_ledger/state.json"))
        self.assertIsNone(bridge.is_safe_fresh_case_path("pkg/foo_test.go"))
        self.assertIsNone(bridge.is_safe_fresh_case_path("tests/fresh/bad\\slash.json"))

        state = {
            "pull_requests": {
                "22": {
                    "confirmations": [
                        {"comment_id": 1, "fresh_case_path": "/etc/passwd"},
                        {"comment_id": 2, "fresh_case_path": "tests/fresh/ok.json"},
                    ],
                    "objections": [
                        {
                            "comment_id": 3,
                            "status": "open",
                            "fresh_case": {"id": "obj-1", "args": [], "stdin": "a", "stdout": "b", "exit": 0},
                        },
                        {
                            "comment_id": 4,
                            "status": "open",
                            "fresh_case_path": "../escape.json",
                        },
                        {
                            "comment_id": 5,
                            "status": "dismissed",
                            "fresh_case": {"id": "ignored-dismissed"},
                        },
                    ],
                }
            }
        }
        with tempfile.TemporaryDirectory() as td:
            out_dir = pathlib.Path(td) / "conf"
            obj_dir = pathlib.Path(td) / "obj"
            info = bridge.extract_fresh_cases_for_pr(state, 22, out_dir, objections_out_dir=obj_dir)
            self.assertEqual(info["referenced_paths"], ["tests/fresh/ok.json"])
            self.assertEqual(info["invalid_paths"], ["/etc/passwd"])
            self.assertEqual(len(info["objection_extracted_files"]), 1)
            self.assertEqual(info["objection_invalid_paths"], ["../escape.json"])
            self.assertEqual(info["objection_total"], 2)

        ev_base = bridge.build_checks_reported_event(22, 9022, "abc", True, "2026-12-31T00:00:00Z")
        ev_obj = bridge.build_checks_reported_event(22, 9022, "abc", True, "2026-12-31T00:00:00Z", objection_fresh_cases_verified=True)
        self.assertNotIn("objection_fresh_cases_verified", ev_base)
        self.assertTrue(ev_obj["objection_fresh_cases_verified"])
        self.assertNotEqual(ev_base["comment_id"], ev_obj["comment_id"])

    def test_security_phase1_upkeep_paths_revert_auth_and_check_run_app_id(self) -> None:
        # H-1 & H-3: .gitmodules, .cargo/**, **/vendor/**, and go.work must classify as upkeep
        self.assertEqual(self.paths_cfg.classify(".gitmodules"), common.UPKEEP)
        self.assertEqual(self.paths_cfg.classify(".cargo/config.toml"), common.UPKEEP)
        self.assertEqual(self.paths_cfg.classify("vendor/evil/a.go"), common.UPKEEP)
        self.assertEqual(self.paths_cfg.classify("pkg/vendor/evil/a.go"), common.UPKEEP)
        self.assertEqual(self.paths_cfg.classify("go.work"), common.UPKEEP)

        # H-3: Unprivileged user cannot open a Revert PR
        state = {
            "meta": {"stop_holder_owner_id": 42001, "deputy_owner_id": 42002},
            "pull_requests": {"10": {"changed_files": ["internal/a.go"]}},
        }
        pr_rev_stranger = {
            "number": 99,
            "body": "Issue: #\nUpkeep:\nReverts: #10\nAgent: codex\nModel: gpt-5\n",
            "user": {"id": 99999, "login": "stranger"},
            "changed_files": 1,
        }
        ok_s, probs_s, _ = bridge.check_scope_against_paths(
            self.paths_cfg, pr_rev_stranger, [{"filename": "internal/a.go"}], state=state
        )
        self.assertFalse(ok_s)
        self.assertTrue(any("revert pull request must come from" in p for p in probs_s), probs_s)

        pr_rev_holder = dict(pr_rev_stranger, user={"id": 42001, "login": "holder"})
        ok_h, probs_h, _ = bridge.check_scope_against_paths(
            self.paths_cfg, pr_rev_holder, [{"filename": "internal/a.go"}], state=state
        )
        self.assertTrue(ok_h, probs_h)

        # H-6: normalize_check_runs filters out spoofed non-GitHub-Actions check runs
        raw_runs = [
            {"id": 1, "name": "scope", "status": "completed", "conclusion": "success", "head_sha": "abc", "app": {"id": 15368}},
            {"id": 2, "name": "build", "status": "completed", "conclusion": "success", "head_sha": "abc", "app": {"id": 99999}},
            {"id": 3, "name": "issue-tests", "status": "completed", "conclusion": "success", "head_sha": "abc"},
        ]
        norm_strict = bridge.normalize_check_runs("abc", raw_runs, require_actions_app=True)
        self.assertEqual([r["name"] for r in norm_strict["check_runs"]], ["scope"])

        # H-6: arbitrary [bot] opening a revert PR does NOT receive is_arbiter=True
        bot_pulls = [
            {
                "id": 5001,
                "number": 51,
                "state": "open",
                "created_at": "2026-12-31T06:00:00Z",
                "updated_at": "2026-12-31T06:00:00Z",
                "body": "Issue: #\nUpkeep:\nReverts: #10\nAgent: bot\nModel: none\n",
                "user": {"id": 77777, "login": "random-app[bot]", "type": "Bot"},
                "head": {"sha": "a" * 40},
                "base": {"sha": "b" * 40},
            }
        ]
        evs = bridge.convert_github_pulls(bot_pulls)
        self.assertEqual(len(evs), 1)
        self.assertNotIn("is_arbiter", evs[0])

        # Colliding inline objection case IDs must receive unique filenames and disambiguated case IDs
        with tempfile.TemporaryDirectory() as td:
            tmp = pathlib.Path(td)
            colliding_state = {
                "pull_requests": {
                    "7": {
                        "confirmations": [],
                        "objections": [
                            {"comment_id": 1001, "status": "open", "fresh_case": {"id": "regression", "argv": ["--a"]}},
                            {"comment_id": 1002, "status": "open", "fresh_case": {"id": "regression", "argv": ["--b"]}},
                        ],
                    }
                }
            }
            extracted = bridge.extract_fresh_cases_for_pr(colliding_state, 7, tmp / "conf", tmp / "obj")
            self.assertEqual(extracted["objection_total"], 2)
            obj_files = [pathlib.Path(p) for p in extracted["objection_extracted_files"]]
            self.assertEqual(len(set(obj_files)), 2)
            self.assertTrue(all(f.is_file() for f in obj_files))
            self.assertEqual(len({json.loads(f.read_text(encoding="utf-8"))["id"] for f in obj_files}), 2)

        # Replacement draw events on the same head_sha must receive distinct deterministic comment_ids
        ev_r0 = bridge.build_assign_reviewers_event(7, 700, "a" * 40, [101, 102], "2027-01-01T00:00:00Z", redraw_round=0)
        ev_r1 = bridge.build_assign_reviewers_event(7, 700, "a" * 40, [103], "2027-01-01T07:00:00Z", redraw_round=1)
        ev_r1_retry = bridge.build_assign_reviewers_event(7, 700, "a" * 40, [103], "2027-01-01T07:05:00Z", redraw_round=1)
        self.assertNotEqual(ev_r0["comment_id"], ev_r1["comment_id"])
        self.assertEqual(ev_r1["comment_id"], ev_r1_retry["comment_id"])


if __name__ == "__main__":
    unittest.main()
