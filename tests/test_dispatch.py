from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS = os.path.join(_ROOT, "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import employee_dispatch as ed  # noqa: E402
import pr_comments as pc  # noqa: E402
import workbench as wb  # noqa: E402


def _sample_pr(
    *,
    repo: str = "owner/repo",
    number: int = 42,
    branch: str = "feat/auth",
    mergeable: str = "MERGEABLE",
    merge_state: str = "CLEAN",
    required_checks: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    return {
        "repository": repo,
        "number": number,
        "title": f"PR #{number} title",
        "url": f"https://github.com/{repo}/pull/{number}",
        "author": "alice",
        "headRefName": branch,
        "baseRefName": "main",
        "headRefOid": "abc1234",
        "isDraft": False,
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
        "requiredChecks": required_checks,
        "reviewThreads": [
            {
                "id": "PRRT_1",
                "isResolved": False,
                "path": "src/app.py",
                "line": 12,
                "comments": [
                    {
                        "id": "PRRC_1",
                        "body": "Please handle None here.",
                        "author": {"login": "bob"},
                        "updatedAt": "2026-01-02T00:00:00Z",
                    }
                ],
            }
        ],
        "issueComments": [],
    }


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
        agy_prompt = ed.format_employee_prompt("Do task X", agent="antigravity", route_mode="agent_launch")
        self.assertIn("native_swarm/SKILL.md", agy_prompt)
        self.assertIn("swarm", agy_prompt)
        self.assertIn("Do task X", agy_prompt)

        codex_prompt = ed.format_employee_prompt("Do task X", agent="codex", route_mode="agent_launch")
        self.assertNotIn("native_swarm/SKILL.md", codex_prompt)
        self.assertEqual(codex_prompt, "Do task X")

        claude_prompt = ed.format_employee_prompt("Do task X", agent="claude", route_mode="agent_launch")
        self.assertNotIn("native_swarm/SKILL.md", claude_prompt)
        self.assertEqual(claude_prompt, "Do task X")


class TestDispatchAndReport(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = self.tmp.name
        wb.init_workbench(self.root)
        self.ctx = wb.resolve_workbench(self.root)
        self.orca_state = {
            "ok": True,
            "repos": [{"id": "owner/repo", "nameWithOwner": "owner/repo", "defaultBranch": "main"}],
            "worktrees": [
                {
                    "id": "wt-1",
                    "name": "feat-auth",
                    "path": "/tmp/wt-1",
                    "branchShort": "feat/auth",
                    "repoId": "owner/repo",
                    "isMainWorktree": False,
                    "isArchived": False,
                    "linkedPR": {"number": 42, "repository": "owner/repo"},
                    "agents": [],
                },
                {
                    "id": "wt-unlinked",
                    "name": "feat-local",
                    "path": "/tmp/wt-local",
                    "branchShort": "feat/local",
                    "repoId": "owner/repo",
                    "isMainWorktree": False,
                    "isArchived": False,
                    "agents": [],
                },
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
            self.ctx,
            task="custom",
            title="Fix auth",
            instruction="Fix login bug",
            agent="antigravity",
            worktree="id:wt-1",
            dry_run=True,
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

    def test_execute_default_writes_ledger_and_dispatches(self) -> None:
        calls: list[list[str]] = []

        def fake_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            calls.append(cmd)
            return 0, json.dumps({"ok": True, "launched": True}), ""

        res = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Fix auth",
            instruction="Fix login bug",
            agent="codex",
            worktree="id:wt-1",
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
        res1 = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Fix Auth",
            instruction="Fix login",
            repo="id:repo-123",
            branch="feat/auth-fix",
            worktree_name="custom-wt",
            new_worktree=True,
            dry_run=True,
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

        res2 = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Fix Auth",
            instruction="Fix login",
            repo="owner/repo",
            branch="Feat/Auth_Fix 1",
            new_worktree=True,
            dry_run=True,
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
                self.ctx,
                task="custom",
                title="Held Task",
                instruction="Do held work",
                agent="antigravity",
                worktree="id:wt-busy",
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
                self.ctx,
                task="custom",
                title="New Held Task",
                instruction="New held brief",
                agent="antigravity",
                worktree="id:wt-busy",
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

    def test_default_collector_does_not_pass_incompatible_runner_and_supports_cwd(self) -> None:
        rc, out, _ = ed.default_runner([sys.executable, "-c", "import os; print(os.getcwd())"], cwd=self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(os.path.realpath(out.strip()), os.path.realpath(self.root))

        with (
            mock.patch.object(ed, "collect_orca_state", return_value=self.orca_state) as m_orca,
            mock.patch.object(ed, "collect_agy_state", return_value=self.agy_state) as m_agy,
            mock.patch.object(ed, "collect_github_prs") as m_gh,
        ):
            res = ed.dispatch_employee(
                self.ctx,
                task="custom",
                title="Default collector check",
                instruction="Ensure collect_orca_state uses its own runner",
                worktree="id:wt-1",
                dry_run=True,
            )
            self.assertTrue(res["ok"])
            m_orca.assert_called_once_with()
            m_agy.assert_called_once_with()
            m_gh.assert_not_called()

    def test_execute_timeout_marks_needs_human_without_retry(self) -> None:
        calls: list[list[str]] = []

        def timeout_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            calls.append(cmd)
            return -1, "", "timeout after 30s"

        res = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Fix auth",
            instruction="Fix login bug",
            agent="antigravity",
            worktree="id:wt-1",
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
                self.ctx,
                task="custom",
                title="Orch Task",
                instruction="Continue swarm task",
                agent="antigravity",
                worktree="id:wt-orch",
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
        self.assertEqual(len(calls), 2)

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
        self.assertEqual(len(calls), 1)

    def test_report_employee_status_callbacks_do_not_render_views(self) -> None:
        emp = wb.upsert_employee(self.root, title="Task A", agent="antigravity", status="dispatched")
        blocked = ed.report_employee_status(self.ctx, emp["id"], "blocked", summary="waiting on API key")
        self.assertEqual(blocked["status"], "needs_human")
        self.assertIn("[blocked]", blocked["lastProgress"])

        done = ed.report_employee_status(self.root, emp["id"], "done", summary="all tests pass")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["lastProgress"], "all tests pass")

        for view in wb.RENDERED_VIEWS:
            self.assertFalse(os.path.exists(os.path.join(self.root, view)))

        with self.assertRaises(KeyError):
            ed.report_employee_status(self.ctx, "E-999", "done", summary="nope")


class TestScenarioDispatchEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.wb_dir = os.path.join(self.tmp.name, "workbench")
        wb.init_workbench(self.wb_dir)
        self.wb_ctx = wb.resolve_workbench(self.wb_dir)

        self.light_dir = os.path.join(self.tmp.name, "lightweight")
        os.makedirs(self.light_dir, exist_ok=True)
        self.light_state_dir = os.path.join(self.tmp.name, "light_state")
        os.makedirs(self.light_state_dir, exist_ok=True)
        self.light_ctx = wb.WorkbenchContext(
            root=None,
            has_workbench=False,
            state_dir=self.light_state_dir,
            cwd=self.light_dir,
        )

        self.orca_state = {
            "ok": True,
            "repos": [{"id": "owner/repo", "nameWithOwner": "owner/repo", "defaultBranch": "main"}],
            "worktrees": [
                {
                    "id": "wt-main",
                    "name": "main-wt",
                    "path": "/tmp/wt-main",
                    "branchShort": "main",
                    "repoId": "owner/repo",
                    "isMainWorktree": True,
                    "isArchived": False,
                    "agents": [],
                },
                {
                    "id": "wt-42",
                    "name": "feat-auth",
                    "path": "/tmp/wt-42",
                    "branchShort": "feat/auth",
                    "repoId": "owner/repo",
                    "isMainWorktree": False,
                    "isArchived": False,
                    "linkedPR": {"number": 42, "repository": "owner/repo"},
                    "agents": [],
                },
                {
                    "id": "wt-unlinked",
                    "name": "feat-new",
                    "path": "/tmp/wt-new",
                    "branchShort": "feat/new",
                    "repoId": "owner/repo",
                    "isMainWorktree": False,
                    "isArchived": False,
                    "agents": [],
                },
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

    def test_pr_all_six_tasks_and_fetch_required_checks_flag(self) -> None:
        pr = _sample_pr(
            mergeable="CONFLICTING",
            merge_state="DIRTY",
            required_checks=[{"name": "ci/test", "bucket": "fail", "state": "FAILURE", "link": "https://ci/1"}],
        )
        seen_checks_flags: list[tuple[str, bool]] = []

        def fake_gh(*, scope: str = "involves", repo: str | None = None, fetch_required_checks: bool = True) -> dict[str, object]:
            return {"ok": True, "prs": [pr], "viewerLogin": "alice", "warnings": []}

        def ok_runner(cmd: list[str], input_text: str | None = None, timeout: int = 30) -> tuple[int, str, str]:
            return 0, json.dumps({"ok": True}), ""

        for task in ("check-comments", "review-pr", "fix-ci", "fix-conflict", "custom"):
            calls: list[bool] = []

            def _gh_spy(scope: str = "involves", repo: str | None = None, fetch_required_checks: bool = True) -> dict[str, object]:
                calls.append(fetch_required_checks)
                return fake_gh(scope=scope, repo=repo, fetch_required_checks=fetch_required_checks)

            res = ed.dispatch_employee(
                self.wb_ctx,
                task=task,
                pr_spec="owner/repo#42",
                instruction="Extra note" if task == "custom" else "",
                dry_run=True,
                orca_collector=lambda: self.orca_state,
                agy_collector=lambda: self.agy_state,
                gh_collector=_gh_spy,
            )
            self.assertTrue(res["ok"], msg=f"task={task} failed: {res}")
            self.assertEqual(res["exitCode"], ed.EXIT_OK)
            self.assertEqual(calls, [task == "fix-ci"])
            seen_checks_flags.append((task, calls[0]))

        self.assertEqual(
            dict(seen_checks_flags),
            {
                "check-comments": False,
                "review-pr": False,
                "fix-ci": True,
                "fix-conflict": False,
                "custom": False,
            },
        )

        # 6th task: create-pr works with --worktree (and skips GitHub fetch), forbids --pr
        gh_spy_create = mock.Mock()
        res_create = ed.dispatch_employee(
            self.wb_ctx,
            task="create-pr",
            worktree="id:wt-unlinked",
            runner=ok_runner,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
            gh_collector=gh_spy_create,
        )
        self.assertTrue(res_create["ok"])
        self.assertEqual(res_create["exitCode"], ed.EXIT_OK)
        gh_spy_create.assert_not_called()

        res_create_pr_bad = ed.dispatch_employee(
            self.wb_ctx,
            task="create-pr",
            pr_spec="owner/repo#42",
        )
        self.assertFalse(res_create_pr_bad["ok"])
        self.assertEqual(res_create_pr_bad["exitCode"], ed.EXIT_BAD_ARGS)

    def test_link_mismatch_ambiguous_pr_and_no_linked_pr(self) -> None:
        # 1. linkMismatch: PR branch matches wt-unlinked, but wt-unlinked has no linkedPR
        pr_mismatch = _sample_pr(number=99, branch="feat/new")
        res_mismatch = ed.dispatch_employee(
            self.wb_ctx,
            task="review-pr",
            pr_spec="owner/repo#99",
            dry_run=True,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
            gh_collector=lambda **_: {"ok": True, "prs": [pr_mismatch], "viewerLogin": "alice", "warnings": []},
        )
        self.assertFalse(res_mismatch["ok"])
        self.assertEqual(res_mismatch["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res_mismatch["reason"], "link_mismatch")

        # 2. ambiguous_pr: two repos both have #42 when pr_spec="#42"
        pr_a = _sample_pr(repo="org1/repo", number=42, branch="feat/a")
        pr_b = _sample_pr(repo="org2/repo", number=42, branch="feat/b")
        res_ambig = ed.dispatch_employee(
            self.wb_ctx,
            task="review-pr",
            pr_spec="#42",
            dry_run=True,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
            gh_collector=lambda **_: {"ok": True, "prs": [pr_a, pr_b], "viewerLogin": "alice", "warnings": []},
        )
        self.assertFalse(res_ambig["ok"])
        self.assertEqual(res_ambig["exitCode"], ed.EXIT_BAD_ARGS)
        self.assertEqual(res_ambig["reason"], "ambiguous_pr")

        # 3. no_linked_pr: --worktree id:wt-unlinked with --task review-pr and no matching PR
        res_no_pr = ed.dispatch_employee(
            self.wb_ctx,
            task="review-pr",
            worktree="id:wt-unlinked",
            dry_run=True,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
            gh_collector=lambda **_: {"ok": True, "prs": [], "viewerLogin": "alice", "warnings": []},
        )
        self.assertFalse(res_no_pr["ok"])
        self.assertEqual(res_no_pr["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res_no_pr["reason"], "no_linked_pr")

    def test_create_pr_gates(self) -> None:
        # Main worktree rejected
        res_main = ed.dispatch_employee(
            self.wb_ctx,
            task="create-pr",
            worktree="id:wt-main",
            dry_run=True,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertFalse(res_main["ok"])
        self.assertEqual(res_main["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res_main["reason"], "main_worktree_not_allowed")

        # Worktree with existing linkedPR rejected
        res_linked = ed.dispatch_employee(
            self.wb_ctx,
            task="create-pr",
            worktree="id:wt-42",
            dry_run=True,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertFalse(res_linked["ok"])
        self.assertEqual(res_linked["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res_linked["reason"], "worktree_already_has_pr")

    def test_check_comments_syncs_state_dir_only_when_not_dry_run(self) -> None:
        pr = _sample_pr()
        # Dry run must not write pr_comments.json
        res_dry = ed.dispatch_employee(
            self.wb_ctx,
            task="check-comments",
            pr_spec="owner/repo#42",
            dry_run=True,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
            gh_collector=lambda **_: {"ok": True, "prs": [pr], "viewerLogin": "alice", "warnings": []},
        )
        self.assertTrue(res_dry["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.wb_ctx.state_dir, pc.PR_COMMENTS_FILE)))

        # Real execution syncs pr_comments.json so mark-comment key exists
        res_exec = ed.dispatch_employee(
            self.wb_ctx,
            task="check-comments",
            pr_spec="owner/repo#42",
            agent="codex",
            runner=lambda cmd, **_: (0, json.dumps({"ok": True}), ""),
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
            gh_collector=lambda **_: {"ok": True, "prs": [pr], "viewerLogin": "alice", "warnings": []},
        )
        self.assertTrue(res_exec["ok"])
        self.assertEqual(res_exec["exitCode"], ed.EXIT_OK)
        items = pc.list_pr_comments(self.wb_ctx.state_dir)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["key"], "owner/repo#42:thread:PRRT_1")

    def test_lightweight_mode_zero_ledger_write_and_markdown_format(self) -> None:
        pr = _sample_pr()
        res = ed.dispatch_employee(
            self.light_ctx,
            task="check-comments",
            pr_spec="owner/repo#42",
            agent="codex",
            runner=lambda cmd, **_: (0, json.dumps({"ok": True}), ""),
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
            gh_collector=lambda **_: {"ok": True, "prs": [pr], "viewerLogin": "alice", "warnings": []},
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["exitCode"], ed.EXIT_OK)
        self.assertIsNone(res["employee"])
        self.assertFalse(os.path.exists(os.path.join(self.light_dir, wb.SECRETARY_DIR)))
        self.assertFalse(os.path.exists(os.path.join(self.light_state_dir, wb.LEDGER_FILE)))
        # check-comments still synced to light_state_dir
        self.assertTrue(os.path.exists(os.path.join(self.light_state_dir, pc.PR_COMMENTS_FILE)))

        md = ed.format_dispatch_markdown(res)
        self.assertIn("## Dispatch:", md)
        self.assertIn("`dispatched`", md)
        self.assertIn("`check-comments`", md)

    def test_instruction_file_and_stdin(self) -> None:
        inst_path = os.path.join(self.tmp.name, "inst.txt")
        with open(inst_path, "w", encoding="utf-8") as fh:
            fh.write("Run full regression suite")

        res_file = ed.dispatch_employee(
            self.wb_ctx,
            task="custom",
            worktree="id:wt-42",
            instruction_file=inst_path,
            dry_run=True,
            orca_collector=lambda: self.orca_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertTrue(res_file["ok"])
        self.assertIn("Run full regression suite", res_file["brief"])

        with mock.patch.object(sys, "stdin", io.StringIO("From stdin instruction")):
            res_stdin = ed.dispatch_employee(
                self.wb_ctx,
                task="custom",
                worktree="id:wt-42",
                instruction_file="-",
                dry_run=True,
                orca_collector=lambda: self.orca_state,
                agy_collector=lambda: self.agy_state,
            )
        self.assertTrue(res_stdin["ok"])
        self.assertIn("From stdin instruction", res_stdin["brief"])

    def test_new_worktree_rejects_pr_required_tasks_and_pr_worktree_conflict(self) -> None:
        runner = mock.Mock()
        for task in sorted(ed._PR_REQUIRED_TASKS):
            with self.subTest(task=task):
                res = ed.dispatch_employee(
                    self.wb_ctx,
                    task=task,
                    new_worktree=True,
                    repo="owner/repo",
                    branch="feat/orphan",
                    runner=runner,
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["exitCode"], ed.EXIT_BAD_ARGS)
                self.assertEqual(res["reason"], "new_worktree_forbids_pr_task")
        runner.assert_not_called()

        orca_spy = mock.Mock()
        res_both = ed.dispatch_employee(
            self.wb_ctx,
            task="review-pr",
            pr_spec="owner/repo#42",
            worktree="id:wt-unlinked",
            dry_run=True,
            orca_collector=orca_spy,
        )
        self.assertFalse(res_both["ok"])
        self.assertEqual(res_both["exitCode"], ed.EXIT_BAD_ARGS)
        self.assertEqual(res_both["reason"], "conflicting_target")
        orca_spy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
