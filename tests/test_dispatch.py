from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import types
import unittest
from contextlib import redirect_stdout
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS = os.path.join(_ROOT, "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import employee_dispatch as ed  # noqa: E402
import secretaryctl  # noqa: E402
import workbench as wb  # noqa: E402


class TestRoutingAndSwarmOpener(unittest.TestCase):
    def test_needs_human_branches(self) -> None:
        self.assertEqual(
            ed.select_worktree_dispatch_target({"id": "w1", "path": "/tmp/w1", "isArchived": True}, {}),
            ("needs_human", "worktree_archived"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target({"id": "w1", "path": "/tmp/w1"}, {}, link_mismatch=True),
            ("needs_human", "link_mismatch"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target(
                {"id": "w1", "path": "/tmp/w1"},
                {"unaddressableLiveAgy": True, "agentStatus": "waiting"},
            ),
            ("needs_human", "unaddressable_live_agy"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target({"id": "w1", "path": "/tmp/w1", "isMainWorktree": True}, {}),
            ("needs_human", "main_worktree_not_allowed"),
        )

    def test_skip_busy_branches(self) -> None:
        self.assertEqual(
            ed.select_worktree_dispatch_target({"id": "w1", "path": "/tmp/w1"}, {"agentStatus": "working"}),
            ("skip_busy", "agent_working"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target({"id": "w1", "path": "/tmp/w1"}, {"agentStatus": "unknown"}),
            ("skip_busy", "agent_unknown"),
        )

    def test_orchestration_send_picks_latest_non_working_swarm_term(self) -> None:
        wt = {
            "id": "w1",
            "path": "/tmp/w1",
            "agents": [
                {"address": "term_old", "updatedAt": "2026-01-01T00:00:00Z"},
                {"address": "term_new", "updatedAt": "2026-01-02T00:00:00Z"},
                {"address": "term_busy", "updatedAt": "2026-01-03T00:00:00Z"},
            ],
        }
        resolved = {
            "agentStatus": "waiting",
            "addressableTerminals": [
                {"address": "term_old", "hasLivePty": True, "isSwarmPrompt": True, "state": "idle", "agentType": "antigravity"},
                {"address": "term_new", "hasLivePty": True, "isSwarmPrompt": True, "state": "waiting", "agentType": "antigravity"},
                {"address": "term_busy", "hasLivePty": True, "isSwarmPrompt": True, "state": "running", "agentType": "antigravity"},
            ],
        }
        self.assertEqual(
            ed.select_worktree_dispatch_target(wt, resolved, agent="antigravity"),
            ("orchestration_send", "term_new"),
        )
        # Non-antigravity agent falls back to agent_launch
        self.assertEqual(
            ed.select_worktree_dispatch_target(wt, resolved, agent="codex"),
            ("agent_launch", "id:w1"),
        )

    def test_agent_launch_fallback(self) -> None:
        wt = {"id": "w2", "path": "/tmp/w2"}
        resolved = {"agentStatus": "none", "addressableTerminals": []}
        self.assertEqual(
            ed.select_worktree_dispatch_target(wt, resolved, agent="antigravity"),
            ("agent_launch", "id:w2"),
        )

    def test_swarm_opener_only_for_antigravity(self) -> None:
        agy_prompt = ed._format_employee_prompt("Do task X", agent="antigravity", route_mode="agent_launch")
        self.assertIn("native_swarm/SKILL.md", agy_prompt)
        self.assertIn("swarm", agy_prompt)
        self.assertIn("Do task X", agy_prompt)

        codex_prompt = ed._format_employee_prompt("Do task X", agent="codex", route_mode="agent_launch")
        self.assertNotIn("native_swarm/SKILL.md", codex_prompt)
        self.assertEqual(codex_prompt, "Do task X")

        claude_prompt = ed._format_employee_prompt("Do task X", agent="claude", route_mode="agent_launch")
        self.assertNotIn("native_swarm/SKILL.md", claude_prompt)
        self.assertEqual(claude_prompt, "Do task X")


class TestDispatchAndReport(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        wb.init_workbench(self.root)
        self.orca_state = {
            "ok": True,
            "worktrees": [
                {
                    "id": "wt-1",
                    "name": "feat-auth",
                    "path": "/tmp/wt-1",
                    "branchShort": "feat/auth",
                    "repoId": "owner/repo",
                    "isMainWorktree": False,
                    "isArchived": False,
                    "agents": [],
                }
            ],
            "warnings": [],
        }
        self.agy_state = {
            "liveProcessesByCwd": {},
            "conversations": [],
            "swarmsByRootId": {},
            "warnings": [],
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_dry_run_has_zero_side_effects(self) -> None:
        runner = mock.Mock()
        res = ed.dispatch_employee(
            self.root,
            title="Fix auth",
            task_brief="Fix login bug",
            agent="antigravity",
            worktree="id:wt-1",
            execute=False,
            runner=runner,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["exitCode"], ed.EXIT_OK)
        self.assertEqual(res["route"], {"mode": "agent_launch", "target": "id:wt-1"})
        runner.assert_not_called()
        self.assertEqual(wb.list_employees(self.root), [])

    def test_execute_success_writes_ledger_and_dispatches(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            calls.append(cmd)
            return 0, json.dumps({"ok": True, "launched": True}), ""

        res = ed.dispatch_employee(
            self.root,
            title="Fix auth",
            task_brief="Fix login bug",
            agent="codex",
            worktree="id:wt-1",
            execute=True,
            runner=fake_runner,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "dispatched")
        self.assertEqual(res["exitCode"], ed.EXIT_OK)
        self.assertEqual(len(calls), 1)
        self.assertIn("--agent", calls[0])
        self.assertIn("codex", calls[0])

        emps = wb.list_employees(self.root)
        self.assertEqual(len(emps), 1)
        self.assertEqual(emps[0]["status"], "dispatched")
        prompt_text = res["cmd"][res["cmd"].index("--prompt") + 1]
        self.assertIn("secretaryctl.py employee report", prompt_text)
        self.assertIn("--status done --summary", prompt_text)
        self.assertNotIn("done|blocked", prompt_text)

    def test_new_worktree_includes_name_and_repo_mapping(self) -> None:
        # 1. Explicit worktree_name + selector repo
        res1 = ed.dispatch_employee(
            self.root,
            title="Fix Auth",
            task_brief="Fix login",
            repo="id:repo-123",
            branch="feat/auth-fix",
            worktree_name="custom-wt",
            new_worktree=True,
            execute=False,
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["status"], "dry_run")
        self.assertEqual(
            res1["createCmd"],
            [
                "orca", "worktree", "create",
                "--name", "custom-wt",
                "--repo", "id:repo-123",
                "--branch", "feat/auth-fix",
                "--json",
            ],
        )

        # 2. Auto slug from branch + owner/repo -> --project github:owner/repo
        res2 = ed.dispatch_employee(
            self.root,
            title="Fix Auth",
            task_brief="Fix login",
            repo="owner/repo",
            branch="Feat/Auth_Fix 1",
            new_worktree=True,
            execute=False,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(
            res2["createCmd"],
            [
                "orca", "worktree", "create",
                "--name", "feat-auth-fix-1",
                "--project", "github:owner/repo",
                "--branch", "Feat/Auth_Fix 1",
                "--json",
            ],
        )

    def test_delivery_held_cancels_planned_employee(self) -> None:
        wt_with_term = {
            "id": "wt-busy",
            "name": "busy-wt",
            "path": "/tmp/wt-busy",
            "branchShort": "feat/busy",
            "repoId": "owner/repo",
            "isMainWorktree": False,
            "isArchived": False,
            "agents": [
                {
                    "address": "term_1",
                    "hasLivePty": True,
                    "isSwarmPrompt": True,
                    "state": "waiting",
                    "agentType": "antigravity",
                    "updatedAt": "2026-01-02T00:00:00Z",
                }
            ],
        }
        orca_state = {"ok": True, "worktrees": [wt_with_term], "warnings": []}

        def held_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            return 1, "", "error: recipient_delivery_held"

        with mock.patch.object(
            ed,
            "resolve_worktree_agent_state",
            return_value={
                "agentStatus": "waiting",
                "addressableTerminals": [
                    {
                        "address": "term_1",
                        "hasLivePty": True,
                        "isSwarmPrompt": True,
                        "state": "waiting",
                        "agentType": "antigravity",
                    }
                ],
            },
        ):
            res = ed.dispatch_employee(
                self.root,
                title="Held Task",
                task_brief="Do held work",
                agent="antigravity",
                worktree="id:wt-busy",
                execute=True,
                runner=held_runner,
                orca_collector=lambda: orca_state,
                agy_collector=lambda: self.agy_state,
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "skip_busy")
        self.assertEqual(res["exitCode"], ed.EXIT_SKIP_BUSY)
        self.assertEqual(res["reason"], "delivery_held")
        self.assertEqual(res["employee"]["status"], "canceled")
        self.assertIn("delivery_held", res["employee"]["lastProgress"])
        # No active employee left behind
        self.assertEqual(wb.list_employees(self.root, include_closed=False), [])

    def test_delivery_held_preserves_existing_waiting_review_employee(self) -> None:
        existing = wb.upsert_employee(
            self.root,
            title="Existing Review Task",
            agent="antigravity",
            repo="owner/repo",
            worktree_id="wt-busy",
            worktree_path="/tmp/wt-busy",
            branch="feat/busy",
            orca_address="term_1",
            status="waiting_review",
            brief_summary="Keep original brief",
        )
        self.assertEqual(existing["id"], "E-001")

        wt_with_term = {
            "id": "wt-busy",
            "name": "busy-wt",
            "path": "/tmp/wt-busy",
            "branchShort": "feat/busy",
            "repoId": "owner/repo",
            "isMainWorktree": False,
            "isArchived": False,
            "agents": [
                {
                    "address": "term_1",
                    "hasLivePty": True,
                    "isSwarmPrompt": True,
                    "state": "waiting",
                    "agentType": "antigravity",
                    "updatedAt": "2026-01-02T00:00:00Z",
                }
            ],
        }
        orca_state = {"ok": True, "worktrees": [wt_with_term], "warnings": []}

        def held_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            return 1, "", "error: recipient_delivery_held"

        with mock.patch.object(
            ed,
            "resolve_worktree_agent_state",
            return_value={
                "agentStatus": "waiting",
                "addressableTerminals": [
                    {
                        "address": "term_1",
                        "hasLivePty": True,
                        "isSwarmPrompt": True,
                        "state": "waiting",
                        "agentType": "antigravity",
                    }
                ],
            },
        ):
            res = ed.dispatch_employee(
                self.root,
                title="New Held Task",
                task_brief="New held brief",
                agent="antigravity",
                worktree="id:wt-busy",
                execute=True,
                runner=held_runner,
                orca_collector=lambda: orca_state,
                agy_collector=lambda: self.agy_state,
            )

        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "skip_busy")
        self.assertEqual(res["exitCode"], ed.EXIT_SKIP_BUSY)
        self.assertEqual(res["reason"], "delivery_held")
        self.assertEqual(res["employee"]["id"], "E-002")
        self.assertEqual(res["employee"]["status"], "canceled")

        by_id = {e["id"]: e for e in wb.list_employees(self.root)}
        self.assertEqual(set(by_id.keys()), {"E-001", "E-002"})
        self.assertEqual(by_id["E-001"]["status"], "waiting_review")
        self.assertEqual(by_id["E-001"]["title"], "Existing Review Task")
        self.assertEqual(by_id["E-001"]["briefSummary"], "Keep original brief")
        self.assertEqual(by_id["E-002"]["status"], "canceled")
        self.assertEqual(by_id["E-002"]["title"], "New Held Task")
        self.assertEqual(by_id["E-002"]["briefSummary"], "New held brief")

    def test_default_collector_does_not_pass_incompatible_runner_and_supports_cwd(self) -> None:
        rc, out, _ = ed.default_runner([sys.executable, "-c", "import os; print(os.getcwd())"], cwd=self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(os.path.realpath(out.strip()), os.path.realpath(self.root))

        with (
            mock.patch.object(ed, "collect_orca_state", return_value=self.orca_state) as m_orca,
            mock.patch.object(ed, "collect_agy_state", return_value=self.agy_state) as m_agy,
        ):
            res = ed.dispatch_employee(
                self.root,
                title="Default collector check",
                task_brief="Ensure collect_orca_state uses its own runner",
                worktree="id:wt-1",
                execute=False,
            )
            self.assertTrue(res["ok"])
            m_orca.assert_called_once_with()
            m_agy.assert_called_once_with()

    def test_execute_timeout_marks_needs_human_without_retry(self) -> None:
        calls: list[list[str]] = []

        def timeout_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            calls.append(cmd)
            return -1, "", "timeout after 30s"

        res = ed.dispatch_employee(
            self.root,
            title="Fix auth",
            task_brief="Fix login bug",
            agent="antigravity",
            worktree="id:wt-1",
            execute=True,
            runner=timeout_runner,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "needs_human")
        self.assertEqual(res["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(len(calls), 1)

        emps = wb.list_employees(self.root)
        self.assertEqual(len(emps), 1)
        self.assertEqual(emps[0]["status"], "needs_human")

    def _dispatch_via_orchestration_send(self, runner) -> dict[str, object]:
        wt_with_term = {
            "id": "wt-orch",
            "name": "orch-wt",
            "path": "/tmp/wt-orch",
            "branchShort": "feat/orch",
            "repoId": "owner/repo",
            "isMainWorktree": False,
            "isArchived": False,
            "agents": [
                {
                    "address": "term_1",
                    "hasLivePty": True,
                    "isSwarmPrompt": True,
                    "state": "waiting",
                    "agentType": "antigravity",
                    "updatedAt": "2026-01-02T00:00:00Z",
                }
            ],
        }
        orca_state = {"ok": True, "worktrees": [wt_with_term], "warnings": []}
        with mock.patch.object(
            ed,
            "resolve_worktree_agent_state",
            return_value={
                "agentStatus": "waiting",
                "addressableTerminals": [
                    {
                        "address": "term_1",
                        "hasLivePty": True,
                        "isSwarmPrompt": True,
                        "state": "waiting",
                        "agentType": "antigravity",
                    }
                ],
            },
        ):
            return ed.dispatch_employee(
                self.root,
                title="Orch Task",
                task_brief="Continue swarm task",
                agent="antigravity",
                worktree="id:wt-orch",
                execute=True,
                runner=runner,
                orca_collector=lambda: orca_state,
                agy_collector=lambda: self.agy_state,
            )

    def test_orchestration_send_no_sender_terminal_falls_back_to_terminal_send_success(self) -> None:
        calls: list[tuple[list[str], str | None]] = []

        def fallback_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            calls.append((cmd, input_text))
            if len(calls) == 1:
                return 3, "", "error: no_active_sender_terminal"
            return 0, json.dumps({"ok": True, "sent": True}), ""

        res = self._dispatch_via_orchestration_send(fallback_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "dispatched")
        self.assertEqual(res["exitCode"], ed.EXIT_OK)
        self.assertEqual(
            res["route"],
            {"mode": "terminal_send", "target": "term_1", "fallbackFrom": "orchestration_send"},
        )
        self.assertEqual(len(calls), 2)
        fb_cmd, fb_input = calls[1]
        self.assertIsNone(fb_input)
        self.assertEqual(fb_cmd[:4], ["orca", "terminal", "send", "--terminal"])
        self.assertEqual(fb_cmd[4], "term_1")
        self.assertEqual(fb_cmd[5], "--text")
        self.assertIn("--enter", fb_cmd)
        self.assertEqual(fb_cmd[fb_cmd.index("--wait-submit") + 1], "10")
        self.assertEqual(fb_cmd[-1], "--json")
        self.assertEqual(res["cmd"], fb_cmd)
        self.assertEqual(res["response"], {"ok": True, "sent": True})
        self.assertTrue(any("no_active_sender_terminal" in w for w in res["warnings"]))

        emps = wb.list_employees(self.root)
        self.assertEqual(len(emps), 1)
        self.assertEqual(emps[0]["status"], "dispatched")
        self.assertEqual(emps[0]["lastProgress"], "dispatched via terminal_send (term_1)")

    def test_orchestration_send_no_sender_terminal_fallback_failure_marks_needs_human(self) -> None:
        calls: list[list[str]] = []

        def failing_fallback_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            calls.append(cmd)
            if len(calls) == 1:
                return 3, "", "error: no_active_sender_terminal"
            return 1, "", "terminal_send_failed: pty closed"

        res = self._dispatch_via_orchestration_send(failing_fallback_runner)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "needs_human")
        self.assertEqual(res["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res["reason"], "dispatch_failed")
        self.assertIn("terminal_send_failed: pty closed", res["error"])
        self.assertEqual(
            res["route"],
            {"mode": "terminal_send", "target": "term_1", "fallbackFrom": "orchestration_send"},
        )
        self.assertEqual(len(calls), 2)
        self.assertEqual(res["cmd"], calls[1])

        emps = wb.list_employees(self.root)
        self.assertEqual(len(emps), 1)
        self.assertEqual(emps[0]["status"], "needs_human")
        self.assertIn("terminal_send_failed: pty closed", emps[0]["lastProgress"])

    def test_orchestration_send_delivery_held_does_not_fallback_and_calls_runner_once(self) -> None:
        calls: list[list[str]] = []

        def held_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            calls.append(cmd)
            return 1, "", "error: recipient_delivery_held"

        res = self._dispatch_via_orchestration_send(held_runner)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "skip_busy")
        self.assertEqual(res["exitCode"], ed.EXIT_SKIP_BUSY)
        self.assertEqual(res["reason"], "delivery_held")
        self.assertEqual(len(calls), 1)

    def test_orchestration_send_other_error_does_not_fallback_and_marks_needs_human(self) -> None:
        calls: list[list[str]] = []

        def other_err_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            calls.append(cmd)
            return 1, "", "error: terminal_not_found"

        res = self._dispatch_via_orchestration_send(other_err_runner)
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "needs_human")
        self.assertEqual(res["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res["reason"], "dispatch_failed")
        self.assertIn("terminal_not_found", res["error"])
        self.assertEqual(res["route"], {"mode": "orchestration_send", "target": "term_1"})
        self.assertEqual(len(calls), 1)

    def test_report_employee_status_callbacks(self) -> None:
        emp = wb.upsert_employee(self.root, title="Task A", agent="antigravity", status="dispatched")
        blocked = ed.report_employee_status(self.root, emp["id"], "blocked", summary="waiting on API key")
        self.assertEqual(blocked["status"], "needs_human")
        self.assertIn("[blocked]", blocked["lastProgress"])

        done = ed.report_employee_status(self.root, emp["id"], "done", summary="all tests pass")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["lastProgress"], "all tests pass")

        with self.assertRaises(KeyError):
            ed.report_employee_status(self.root, "E-999", "done", summary="nope")


class TestSecretaryCtlCLI(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "wb")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def _run_cli(self, argv: list[str]) -> tuple[int, dict[str, object]]:
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = secretaryctl.main(argv)
        payload = json.loads(buf.getvalue())
        return rc, payload

    def test_session_config_item_tidy_flow(self) -> None:
        rc, out = self._run_cli(["session", "enter", "--workbench", self.root])
        self.assertEqual(rc, 0)
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "entered")

        rc, out = self._run_cli([
            "config", "set", "--workbench", self.root,
            "--linear", "off", "--archive-days", "7", "--linear-team", "ENG",
        ])
        self.assertEqual(rc, 0)
        self.assertFalse(out["data"]["capabilities"]["linear"])
        self.assertEqual(out["data"]["archiveAfterDays"], 7)

        rc, out = self._run_cli([
            "item", "add", "--workbench", self.root,
            "--kind", "todo", "--title", "Review PR", "--priority", "urgent", "--tags", "pr,ci",
        ])
        self.assertEqual(rc, 0)
        item_id = out["data"]["id"]

        rc, out = self._run_cli([
            "item", "update", "--workbench", self.root, "--id", item_id, "--status", "done",
        ])
        self.assertEqual(rc, 0)
        self.assertEqual(out["data"]["status"], "done")

        rc, out = self._run_cli(["item", "list", "--workbench", self.root, "--kind", "todo"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["data"]["count"], 1)

        rc, out = self._run_cli(["session", "exit", "--workbench", self.root])
        self.assertEqual(rc, ed.EXIT_NEEDS_HUMAN)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "needs_tidy")

        # Periodic tidy still does not satisfy exit tidy
        rc, out = self._run_cli(["tidy", "--workbench", self.root, "--mode", "periodic"])
        self.assertEqual(rc, 0)
        rc, out = self._run_cli(["session", "exit", "--workbench", self.root])
        self.assertEqual(rc, ed.EXIT_NEEDS_HUMAN)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "needs_tidy")

        rc, out = self._run_cli(["tidy", "--workbench", self.root, "--mode", "exit"])
        self.assertEqual(rc, 0)
        self.assertEqual(out["status"], "tidied")

        rc, out = self._run_cli(["session", "exit", "--workbench", self.root])
        self.assertEqual(rc, 0)
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "exited")

    def test_bad_args_and_lazy_radar_mock(self) -> None:
        rc, out = self._run_cli(["session", "enter"])
        self.assertEqual(rc, 2)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "bad_args")

        fake_radar = types.SimpleNamespace(
            refresh_radar=mock.Mock(return_value={"ok": True, "prs": [], "warnings": []}),
            summarize_radar=mock.Mock(return_value={"ok": True, "summary": "quiet", "warnings": []}),
        )
        with mock.patch.dict(sys.modules, {"radar": fake_radar}):
            self._run_cli(["session", "enter", "--workbench", self.root])
            rc, out = self._run_cli(["radar", "refresh", "--workbench", self.root, "--scope", "author"])
            self.assertEqual(rc, 0)
            self.assertEqual(out["status"], "refreshed")
            fake_radar.refresh_radar.assert_called_once_with(
                os.path.abspath(self.root), scope="author", include_screens=False
            )

            rc, out = self._run_cli(["radar", "summary", "--workbench", self.root, "--mode", "brief", "--max-chars", "1200"])
            self.assertEqual(rc, 0)
            fake_radar.summarize_radar.assert_called_once_with(
                os.path.abspath(self.root), mode="brief", max_chars=1200
            )

    def test_cli_radar_busy_ingest_file_pr_reason_and_dispatch_name(self) -> None:
        self._run_cli(["session", "enter", "--workbench", self.root])

        # 1. radar refresh busy -> ok=False, status=busy, exit=4
        busy_radar = types.SimpleNamespace(
            refresh_radar=mock.Mock(return_value={"ok": False, "status": "busy", "reason": "lock_held", "warnings": []}),
            ingest_linear_items=mock.Mock(return_value={"ok": True, "count": 1, "warnings": []}),
        )
        with mock.patch.dict(sys.modules, {"radar": busy_radar}):
            rc, out = self._run_cli(["radar", "refresh", "--workbench", self.root])
            self.assertEqual(rc, ed.EXIT_SKIP_BUSY)
            self.assertFalse(out["ok"])
            self.assertEqual(out["status"], "busy")

            # 2. radar ingest-linear --file + --replace
            lin_file = os.path.join(self.root, "inbox", "linear.json")
            sample = [{"identifier": "ENG-1", "title": "Item"}]
            with open(lin_file, "w", encoding="utf-8") as fh:
                json.dump(sample, fh)
            rc, out = self._run_cli([
                "radar", "ingest-linear", "--workbench", self.root, "--file", lin_file, "--replace"
            ])
            self.assertEqual(rc, 0)
            self.assertTrue(out["ok"])
            busy_radar.ingest_linear_items.assert_called_once_with(
                os.path.abspath(self.root), sample, replace=True
            )

        # 3. pr mark-comment failure forwards reason -> error
        fake_pr = types.SimpleNamespace(
            mark_comment_state=mock.Mock(
                return_value={"ok": False, "staleIgnored": True, "reason": "stale_fingerprint"}
            )
        )
        with mock.patch.dict(sys.modules, {"pr_comments": fake_pr}):
            rc, out = self._run_cli([
                "pr", "mark-comment", "--workbench", self.root,
                "--id", "owner/repo#1:thread:PRRT_1", "--status", "ignored",
                "--expected-fingerprint", "fp1:old",
            ])
            self.assertEqual(rc, ed.EXIT_ERROR)
            self.assertFalse(out["ok"])
            self.assertEqual(out["error"], "stale_fingerprint")

        # 4. employee dispatch --name forwarded to createCmd
        rc, out = self._run_cli([
            "employee", "dispatch", "--workbench", self.root,
            "--title", "New WT", "--brief", "Do work",
            "--new-worktree", "--name", "wt-alpha", "--repo", "id:r1", "--branch", "feat/alpha",
        ])
        self.assertEqual(rc, 0)
        self.assertEqual(out["status"], "dry_run")
        self.assertIn("--name", out["data"]["createCmd"])
        self.assertIn("wt-alpha", out["data"]["createCmd"])

    def test_cli_radar_ingest_linear_replace_snapshot_and_invalid_shape_exit_2(self) -> None:
        self._run_cli(["session", "enter", "--workbench", self.root])
        lin_file = os.path.join(self.root, "inbox", "linear.json")
        cache_path = os.path.join(self.root, wb.SECRETARY_DIR, wb.RADAR_CACHE_FILE)

        # 1. Initial active snapshot
        with open(lin_file, "w", encoding="utf-8") as fh:
            json.dump(
                [
                    {"identifier": "ENG-10", "title": "Will finish", "state": "In Progress"},
                    {"identifier": "ENG-11", "title": "Still active", "state": "Todo"},
                ],
                fh,
            )
        rc, out = self._run_cli([
            "radar", "ingest-linear", "--workbench", self.root, "--file", lin_file, "--replace"
        ])
        self.assertEqual(rc, ed.EXIT_OK)
        self.assertTrue(out["ok"])
        self.assertEqual([it["identifier"] for it in out["data"]["items"]], ["ENG-10", "ENG-11"])

        # 2. Next active snapshot via {"items": [...]} removes ENG-10 (moved to Done)
        with open(lin_file, "w", encoding="utf-8") as fh:
            json.dump(
                {"items": [{"identifier": "ENG-11", "title": "Still active", "state": "In Progress"}]},
                fh,
            )
        rc, out = self._run_cli([
            "radar", "ingest-linear", "--workbench", self.root, "--file", lin_file, "--replace"
        ])
        self.assertEqual(rc, ed.EXIT_OK)
        self.assertTrue(out["ok"])
        self.assertEqual([it["identifier"] for it in out["data"]["items"]], ["ENG-11"])

        # 3. Invalid dict without "items" returns exit 2 (bad_args) and preserves cache
        with open(lin_file, "w", encoding="utf-8") as fh:
            json.dump({"issues": [{"identifier": "ENG-99", "title": "Wrong key"}]}, fh)
        rc, out = self._run_cli([
            "radar", "ingest-linear", "--workbench", self.root, "--file", lin_file, "--replace"
        ])
        self.assertEqual(rc, ed.EXIT_BAD_ARGS)
        self.assertFalse(out["ok"])
        self.assertEqual(out["status"], "bad_args")
        self.assertTrue(out["error"])

        with open(cache_path, "r", encoding="utf-8") as fh:
            cache = json.load(fh)
        self.assertEqual([it["identifier"] for it in cache["sources"]["linear"]["items"]], ["ENG-11"])
        self.assertEqual([it["identifier"] for it in cache["linearIssues"]], ["ENG-11"])


if __name__ == "__main__":
    unittest.main()
