#!/usr/bin/env python3
"""Contract tests for the streamlined secretaryctl.py CLI surface."""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
CTL_PATH = os.path.join(SCRIPTS_DIR, "secretaryctl.py")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import secretaryctl  # noqa: E402
import workbench  # noqa: E402


class TestSecretaryCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base_dir = os.path.realpath(self._tmp.name)
        self.state_dir = os.path.join(self.base_dir, "global_state")
        self.light_dir = os.path.join(self.base_dir, "light_cwd")
        self.wb_dir = os.path.join(self.base_dir, "wb_dir")
        os.makedirs(self.light_dir, exist_ok=True)
        os.makedirs(self.wb_dir, exist_ok=True)
        self._env_patch = mock.patch.dict(
            os.environ,
            {
                "AGY_SECRETARY_STATE_DIR": self.state_dir,
                "HOME": self.base_dir,
            },
        )
        self._env_patch.start()

    def tearDown(self) -> None:
        self._env_patch.stop()
        self._tmp.cleanup()

    def _run_main(self, argv: list[str], cwd: str | None = None, stdin_text: str = "") -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        prev_cwd = os.getcwd()
        try:
            if cwd is not None:
                os.chdir(cwd)
            with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
                with mock.patch("sys.stdin", io.StringIO(stdin_text)):
                    rc = secretaryctl.main(argv)
        finally:
            os.chdir(prev_cwd)
        return rc, out_buf.getvalue(), err_buf.getvalue()

    def _run_json(self, argv: list[str], cwd: str | None = None, stdin_text: str = "") -> tuple[int, dict]:
        rc, out, err = self._run_main(argv, cwd=cwd, stdin_text=stdin_text)
        self.assertTrue(out.strip(), f"Expected JSON stdout, got empty. stderr={err!r}")
        return rc, json.loads(out)

    def _run_subproc(self, argv: list[str], cwd: str) -> tuple[int, str, str]:
        env = os.environ.copy()
        env["AGY_SECRETARY_STATE_DIR"] = self.state_dir
        env["HOME"] = self.base_dir
        proc = subprocess.run(
            [sys.executable, CTL_PATH, *argv],
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
        )
        return proc.returncode, proc.stdout, proc.stderr

    # ------------------------------------------------------------------
    # Removed commands must fail with exit code 2
    # ------------------------------------------------------------------

    def test_removed_commands_exit_2(self) -> None:
        for argv in (
            ["session", "enter"],
            ["session", "exit"],
            ["session", "status"],
            ["employee", "dispatch", "--title", "t", "--brief", "b"],
            ["tidy", "--mode", "enter"],
        ):
            with self.subTest(argv=argv):
                rc, data = self._run_json(argv, cwd=self.light_dir)
                self.assertEqual(rc, 2)
                self.assertFalse(data["ok"])
                self.assertEqual(data["status"], "bad_args")

    # ------------------------------------------------------------------
    # Workbench init & D1 validation
    # ------------------------------------------------------------------

    def test_workbench_init_d1_blocked_and_success(self) -> None:
        git_dir = os.path.join(self.base_dir, "git_repo")
        os.makedirs(os.path.join(git_dir, ".git"), exist_ok=True)
        rc, data = self._run_json(["workbench", "init", "--workbench", git_dir])
        self.assertEqual(rc, 3)
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "needs_human")
        self.assertIn("code", data["data"])
        self.assertFalse(os.path.exists(os.path.join(git_dir, ".secretary")))

        # Valid directory via cwd (omitting --workbench)
        rc, data = self._run_json(["workbench", "init"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["status"], "initialized")
        self.assertTrue(os.path.isfile(os.path.join(self.wb_dir, ".secretary", "workbench.json")))

    # ------------------------------------------------------------------
    # Uninitialized workbench gating (exit 3 + workbench_not_initialized)
    # ------------------------------------------------------------------

    def test_uninitialized_workbench_gated_commands_exit_3(self) -> None:
        gated_cmds = [
            ["item", "add", "--kind", "todo", "--title", "t"],
            ["item", "update", "--id", "T-001", "--status", "done"],
            ["item", "list"],
            ["inbox", "archive", "--file", "note.md"],
            ["tidy"],
            ["config", "set", "--orca", "off"],
            ["employee", "list"],
            ["employee", "report", "--id", "E-001", "--status", "done"],
        ]
        for argv in gated_cmds:
            with self.subTest(argv=argv):
                rc, data = self._run_json(argv, cwd=self.light_dir)
                self.assertEqual(rc, 3)
                self.assertFalse(data["ok"])
                self.assertEqual(data["status"], "needs_human")
                self.assertEqual(data["data"]["code"], "workbench_not_initialized")
                self.assertFalse(os.path.exists(os.path.join(self.light_dir, ".secretary")))

    # ------------------------------------------------------------------
    # brief (Markdown & JSON, lightweight & workbench)
    # ------------------------------------------------------------------

    def test_brief_markdown_default_and_json_and_busy(self) -> None:
        fake_payload = {
            "ok": True,
            "status": "ok",
            "generatedAt": "2026-12-12T00:00:00Z",
            "hasWorkbench": False,
            "stateDir": self.state_dir,
            "prs": [],
            "unlinkedWorktrees": [],
            "needsHuman": [],
            "warnings": [],
        }
        with mock.patch("radar.build_brief", return_value=fake_payload) as m_brief:
            rc, out, _ = self._run_main(
                ["brief", "--scope", "author", "--repo", "acme/app", "--with-screens", "--no-required-checks"],
                cwd=self.light_dir,
            )
        self.assertEqual(rc, 0)
        self.assertIn("# Secretary Brief", out)
        self.assertIn("Mode: `lightweight`", out)
        self.assertFalse(os.path.exists(os.path.join(self.light_dir, ".secretary")))
        m_brief.assert_called_once()
        ctx_arg = m_brief.call_args.args[0]
        self.assertFalse(ctx_arg.has_workbench)
        self.assertEqual(ctx_arg.state_dir, self.state_dir)
        self.assertEqual(m_brief.call_args.kwargs["scope"], "author")
        self.assertEqual(m_brief.call_args.kwargs["repo"], "acme/app")
        self.assertTrue(m_brief.call_args.kwargs["include_screens"])
        self.assertFalse(m_brief.call_args.kwargs["fetch_required_checks"])

        with mock.patch("radar.build_brief", return_value=fake_payload):
            rc, data = self._run_json(["brief", "--format", "json"], cwd=self.light_dir)
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        self.assertEqual(data["data"]["stateDir"], self.state_dir)

        busy_payload = {**fake_payload, "ok": False, "status": "busy", "reason": "radar_refresh_in_progress"}
        with mock.patch("radar.build_brief", return_value=busy_payload):
            rc, data = self._run_json(["brief", "--format", "json"], cwd=self.light_dir)
        self.assertEqual(rc, 4)
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "busy")

    # ------------------------------------------------------------------
    # Top-level dispatch (exit codes 0/1/2/3/4, flags, markdown format)
    # ------------------------------------------------------------------

    def test_dispatch_exit_codes_and_markdown_output(self) -> None:
        for code, status in ((0, "dispatched"), (1, "error"), (2, "bad_args"), (3, "needs_human"), (4, "skip_busy")):
            res = {
                "ok": code == 0,
                "status": status,
                "exitCode": code,
                "task": "check-comments",
                "title": "Check PR #42",
                "warnings": [],
                "error": None if code == 0 else f"err-{code}",
            }
            with self.subTest(code=code):
                with mock.patch("employee_dispatch.dispatch_employee", return_value=res):
                    rc, data = self._run_json(
                        ["dispatch", "--pr", "acme/app#42", "--task", "check-comments"],
                        cwd=self.light_dir,
                    )
                self.assertEqual(rc, code)
                self.assertEqual(data["status"], status)

        md_res = {
            "ok": True,
            "status": "dry_run",
            "exitCode": 0,
            "task": "fix-ci",
            "title": "Fix CI",
            "route": {"mode": "agent_launch", "target": "wt-1"},
            "warnings": [],
        }
        with mock.patch("employee_dispatch.dispatch_employee", return_value=md_res) as m_disp:
            rc, out, _ = self._run_main(
                [
                    "dispatch",
                    "--pr",
                    "acme/app#42",
                    "--task",
                    "fix-ci",
                    "--thread-id",
                    "PRRT_1",
                    "--thread-id",
                    "PRRT_2",
                    "--comment-id",
                    "IC_1",
                    "--base-branch",
                    "main",
                    "--scope",
                    "author",
                    "--agent",
                    "codex",
                    "--dry-run",
                    "--format",
                    "markdown",
                ],
                cwd=self.light_dir,
            )
        self.assertEqual(rc, 0)
        self.assertIn("## Dispatch: Fix CI", out)
        self.assertIn("`agent_launch` -> `wt-1`", out)
        self.assertEqual(m_disp.call_args.kwargs["thread_ids"], ["PRRT_1", "PRRT_2"])
        self.assertEqual(m_disp.call_args.kwargs["comment_ids"], ["IC_1"])
        self.assertEqual(m_disp.call_args.kwargs["base_branch"], "main")
        self.assertEqual(m_disp.call_args.kwargs["agent"], "codex")
        self.assertTrue(m_disp.call_args.kwargs["dry_run"])
        self.assertFalse(os.path.exists(os.path.join(self.light_dir, ".secretary")))

    def test_dispatch_rejects_invalid_scope(self) -> None:
        rc, data = self._run_json(
            ["dispatch", "--pr", "acme/app#42", "--scope", "bad"],
            cwd=self.light_dir,
        )
        self.assertEqual(rc, 2)
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "bad_args")

    # ------------------------------------------------------------------
    # Lightweight mode: config show, radar, pr, employee screen
    # ------------------------------------------------------------------

    def test_lightweight_config_show_radar_pr_and_screen(self) -> None:
        # config show without workbench
        rc, data = self._run_json(["config", "show"], cwd=self.light_dir)
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        self.assertFalse(data["data"]["hasWorkbench"])
        self.assertEqual(data["data"]["stateDir"], self.state_dir)
        self.assertIn("capabilities", data["data"])

        # radar refresh / ingest-linear / summary in lightweight mode
        with mock.patch(
            "radar.refresh_radar",
            return_value={"ok": True, "status": "refreshed", "warnings": []},
        ) as m_ref:
            rc, data = self._run_json(
                ["radar", "refresh", "--scope", "review-requested", "--repo", "acme/app", "--no-required-checks"],
                cwd=self.light_dir,
            )
        self.assertEqual(rc, 0)
        self.assertFalse(m_ref.call_args.args[0].has_workbench)
        self.assertFalse(m_ref.call_args.kwargs["fetch_required_checks"])

        rc, data = self._run_json(
            ["radar", "ingest-linear", "--stdin"],
            cwd=self.light_dir,
            stdin_text=json.dumps([{"identifier": "LIN-1", "title": "Fix bug", "state": {"name": "In Progress"}}]),
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "ingested")
        self.assertTrue(os.path.isfile(os.path.join(self.state_dir, "radar_cache.json")))

        rc, data = self._run_json(["radar", "summary", "--mode", "delta"], cwd=self.light_dir)
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])

        # pr list-comments / mark-comment / reply-thread / reply-comment in lightweight mode
        with mock.patch("pr_comments.list_pr_comments", return_value=[{"key": "k1"}]) as m_lc:
            rc, data = self._run_json(["pr", "list-comments"], cwd=self.light_dir)
        self.assertEqual(rc, 0)
        self.assertEqual(m_lc.call_args.args[0], self.state_dir)
        self.assertEqual(data["data"]["count"], 1)

        with mock.patch("pr_comments.mark_comment_state", return_value={"ok": True, "comment": {"key": "k1"}}) as m_mc:
            rc, data = self._run_json(
                ["pr", "mark-comment", "--id", "k1", "--status", "resolved", "--note", "fixed"],
                cwd=self.light_dir,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(m_mc.call_args.args[0], self.state_dir)

        with mock.patch("secretaryctl.reply_review_thread", return_value={"ok": True, "threadId": "PRRT_1"}):
            rc, data = self._run_json(
                ["pr", "reply-thread", "--thread-id", "PRRT_1", "--body", "done", "--resolve"],
                cwd=self.light_dir,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "replied")

        with mock.patch("secretaryctl.reply_issue_comment", return_value={"ok": True, "pr": 42}):
            rc, data = self._run_json(
                ["pr", "reply-comment", "--repo", "acme/app", "--pr", "42", "--body", "lgtm"],
                cwd=self.light_dir,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "replied")

        # employee screen in lightweight mode
        with mock.patch(
            "secretaryctl.read_terminal_screen_tail",
            return_value={"ok": True, "terminal": "term-1", "tail": "ready"},
        ):
            rc, data = self._run_json(["employee", "screen", "--terminal", "term-1"], cwd=self.light_dir)
        self.assertEqual(rc, 0)
        self.assertEqual(data["data"]["tail"], "ready")

        # Zero .secretary/ pollution in light_dir
        self.assertFalse(os.path.exists(os.path.join(self.light_dir, ".secretary")))

    # ------------------------------------------------------------------
    # Initialized workbench: auto-detect, config set, item/inbox without render_views, tidy, employee list/report
    # ------------------------------------------------------------------

    def test_workbench_auto_detect_and_crud_without_render_views(self) -> None:
        workbench.init_workbench(self.wb_dir)

        # Subprocess auto-detects workbench from cwd without --workbench
        rc, out, err = self._run_subproc(["config", "show"], cwd=self.wb_dir)
        self.assertEqual(rc, 0, f"stderr={err}")
        cfg_data = json.loads(out)
        self.assertTrue(cfg_data["data"]["hasWorkbench"])
        self.assertEqual(cfg_data["data"]["root"], self.wb_dir)

        # config set
        rc, data = self._run_json(["config", "set", "--orca", "off", "--archive-days", "7"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertFalse(data["data"]["capabilities"]["orca"])
        self.assertEqual(data["data"]["archiveAfterDays"], 7)

        # item add/update/list should NOT call render_views (DASHBOARD.md not created yet)
        dash_path = os.path.join(self.wb_dir, "DASHBOARD.md")
        self.assertFalse(os.path.exists(dash_path))

        rc, data = self._run_json(
            ["item", "add", "--kind", "todo", "--title", "Review PR", "--priority", "urgent"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        item_id = data["data"]["id"]
        self.assertFalse(os.path.exists(dash_path))

        rc, data = self._run_json(["item", "update", "--id", item_id, "--status", "done"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertFalse(os.path.exists(dash_path))

        rc, data = self._run_json(["item", "list"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertEqual(data["data"]["count"], 1)

        # inbox archive should NOT call render_views
        inbox_file = os.path.join(self.wb_dir, "inbox", "note.md")
        with open(inbox_file, "w", encoding="utf-8") as fh:
            fh.write("hello\n")
        rc, data = self._run_json(["inbox", "archive", "--file", "note.md"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "archived")
        self.assertFalse(os.path.exists(dash_path))

        # tidy renders views (without --mode)
        rc, data = self._run_json(["tidy"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "tidied")
        self.assertTrue(os.path.isfile(dash_path))

        # employee list & report
        workbench.upsert_employee(self.wb_dir, emp_id="E-001", title="Fix bug", status="working")
        rc, data = self._run_json(["employee", "list"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertEqual(data["data"]["count"], 1)

        rc, data = self._run_json(
            ["employee", "report", "--id", "E-001", "--status", "done", "--summary", "all green"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "reported")
        self.assertEqual(data["data"]["status"], "done")


if __name__ == "__main__":
    unittest.main()
