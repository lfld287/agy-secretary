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

import mailbox  # noqa: E402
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
        for key in ("AGY_SECRETARY_ROOT", "AGY_SECRETARY_ID", "AGY_SECRETARY_GENERATION"):
            os.environ.pop(key, None)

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

    def _run_subproc(
        self,
        argv: list[str],
        cwd: str,
        *,
        extra_env: dict[str, str] | None = None,
        stdin_text: str | None = None,
    ) -> tuple[int, str, str]:
        env = os.environ.copy()
        for key in ("AGY_SECRETARY_ROOT", "AGY_SECRETARY_ID", "AGY_SECRETARY_GENERATION"):
            env.pop(key, None)
        env["AGY_SECRETARY_STATE_DIR"] = self.state_dir
        env["HOME"] = self.base_dir
        if extra_env:
            env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, "-B", CTL_PATH, *argv],
            cwd=cwd,
            env=env,
            input=stdin_text,
            capture_output=True,
            text=True,
        )
        return proc.returncode, proc.stdout, proc.stderr

    def _run_subproc_json(
        self,
        argv: list[str],
        cwd: str,
        *,
        extra_env: dict[str, str] | None = None,
        stdin_text: str | None = None,
    ) -> tuple[int, dict, str]:
        rc, out, err = self._run_subproc(argv, cwd=cwd, extra_env=extra_env, stdin_text=stdin_text)
        self.assertTrue(out.strip(), f"Expected JSON stdout, got empty. rc={rc} stderr={err!r}")
        return rc, json.loads(out), out

    def _init_git_repo_with_worktree(self, name: str = "demo-repo") -> tuple[str, str]:
        repo_dir = os.path.join(self.base_dir, name)
        wt_dir = os.path.join(self.base_dir, f"{name}-wt")
        os.makedirs(repo_dir, exist_ok=True)
        git_env = os.environ.copy()
        git_env.update(
            {
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
        )
        for cmd in (
            ["git", "init", "-b", "main"],
            ["git", "remote", "add", "origin", "https://github.com/acme/demo-repo.git"],
        ):
            subprocess.run(cmd, cwd=repo_dir, env=git_env, check=True, capture_output=True, text=True)
        with open(os.path.join(repo_dir, "README.md"), "w", encoding="utf-8") as fh:
            fh.write("# demo\n")
        for cmd in (
            ["git", "add", "README.md"],
            ["git", "commit", "-m", "init"],
            ["git", "worktree", "add", "-b", "feat/test", wt_dir],
        ):
            subprocess.run(cmd, cwd=repo_dir, env=git_env, check=True, capture_output=True, text=True)
        return os.path.realpath(repo_dir), os.path.realpath(wt_dir)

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

        # config set (--orca deprecated alias maps to capabilities.rex with warning)
        rc, data = self._run_json(["config", "set", "--orca", "off", "--archive-days", "7"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertFalse(data["data"]["capabilities"]["rex"])
        self.assertNotIn("orca", data["data"]["capabilities"])
        self.assertTrue(any("orca" in w.lower() for w in data["warnings"]))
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

    # ------------------------------------------------------------------
    # Wave 3A: config set (rex/mailbox/orca conflict/git/agy-args)
    # ------------------------------------------------------------------

    def test_config_set_rex_mailbox_git_and_orca_conflict_subprocess(self) -> None:
        workbench.init_workbench(self.wb_dir)
        roots_dir = os.path.join(self.base_dir, "code_roots")
        repo_dir = os.path.join(self.base_dir, "single_repo")
        wt_base = os.path.join(self.base_dir, "custom_worktrees")
        os.makedirs(roots_dir, exist_ok=True)
        os.makedirs(repo_dir, exist_ok=True)
        os.makedirs(wt_base, exist_ok=True)

        rc, data, _ = self._run_subproc_json(
            [
                "config",
                "set",
                "--rex",
                "on",
                "--mailbox",
                "off",
                "--rex-session",
                "dev-session",
                "--rex-fallback-wake",
                "on",
                "--agy-args=--model gemini --verbose",
                "--agy-args=--foo,--bar",
                "--add-repo-root",
                roots_dir,
                "--add-repo",
                repo_dir,
                "--worktree-base",
                wt_base,
            ],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        cfg = data["data"]
        self.assertTrue(cfg["capabilities"]["rex"])
        self.assertFalse(cfg["capabilities"]["mailbox"])
        self.assertEqual(cfg["rex"]["defaultSession"], "dev-session")
        self.assertTrue(cfg["rex"]["fallbackWakeOnIdle"])
        self.assertEqual(cfg["rex"]["agyArgs"], ["--model", "gemini", "--verbose", "--foo", "--bar"])
        self.assertIn(os.path.realpath(roots_dir), cfg["git"]["repoRoots"])
        self.assertIn(os.path.realpath(repo_dir), cfg["git"]["repos"])
        self.assertEqual(cfg["git"]["worktreeBaseDir"], os.path.realpath(wt_base))

        # Clear rex-session and worktree-base with empty string, remove repo root/repo
        rc, data, _ = self._run_subproc_json(
            [
                "config",
                "set",
                "--rex-session",
                "",
                "--worktree-base",
                "",
                "--remove-repo-root",
                roots_dir,
                "--remove-repo",
                repo_dir,
            ],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        cfg = data["data"]
        self.assertIsNone(cfg["rex"]["defaultSession"])
        self.assertIsNone(cfg["git"]["worktreeBaseDir"])
        self.assertEqual(cfg["git"]["repoRoots"], [])
        self.assertEqual(cfg["git"]["repos"], [])

        # Deprecated --orca alias maps to rex with warning
        rc, data, _ = self._run_subproc_json(["config", "set", "--orca", "off"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertFalse(data["data"]["capabilities"]["rex"])
        self.assertTrue(any("orca" in w.lower() for w in data["warnings"]))

        # Conflicting --rex and --orca must fail with exit code 2
        rc, data, _ = self._run_subproc_json(
            ["config", "set", "--rex", "on", "--orca", "off"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 2)
        self.assertFalse(data["ok"])
        self.assertEqual(data["status"], "bad_args")

    # ------------------------------------------------------------------
    # Wave 3A: worktree list & worktree link
    # ------------------------------------------------------------------

    def test_worktree_list_and_link_subprocess(self) -> None:
        workbench.init_workbench(self.wb_dir)
        repo_dir, wt_dir = self._init_git_repo_with_worktree("wt-cli-repo")

        rc, _, _ = self._run_subproc_json(["config", "set", "--add-repo", repo_dir], cwd=self.wb_dir)
        self.assertEqual(rc, 0)

        # worktree list discovers repo and worktree
        rc, data, _ = self._run_subproc_json(["worktree", "list"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        wt_paths = {w["path"] for w in data["data"]["worktrees"]}
        self.assertIn(repo_dir, wt_paths)
        self.assertIn(wt_dir, wt_paths)

        # link via owner/repo#num
        rc, data, _ = self._run_subproc_json(
            ["worktree", "link", "--worktree", wt_dir, "--pr", "acme/demo-repo#123"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "linked")
        self.assertEqual(data["data"]["entry"]["pr"]["repo"], "acme/demo-repo")
        self.assertEqual(data["data"]["entry"]["pr"]["number"], 123)
        self.assertEqual(data["data"]["entry"]["pr"]["url"], "https://github.com/acme/demo-repo/pull/123")

        # Verify worktree list reflects linkedPR
        rc, list_data, _ = self._run_subproc_json(["worktree", "list"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        wt_rec = next(w for w in list_data["data"]["worktrees"] if w["path"] == wt_dir)
        self.assertEqual(wt_rec["linkedPR"]["number"], 123)

        # link via full PR URL
        rc, data, _ = self._run_subproc_json(
            ["worktree", "link", "--worktree", wt_dir, "--pr", "https://github.com/acme/demo-repo/pull/456"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["data"]["entry"]["pr"]["number"], 456)

        # link --no-pr
        rc, data, _ = self._run_subproc_json(
            ["worktree", "link", "--worktree", wt_dir, "--no-pr"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(data["data"]["entry"]["noPr"])

        # link --clear
        rc, data, _ = self._run_subproc_json(
            ["worktree", "link", "--worktree", wt_dir, "--clear"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "cleared")
        self.assertIsNone(data["data"]["entry"])

        # link via wt_xxx selector (and id:wt_xxx) resolves to real path
        wt_id = wt_rec["id"]
        rc, data, _ = self._run_subproc_json(
            ["worktree", "link", "--worktree", wt_id, "--pr", "acme/demo-repo#789"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "linked")
        self.assertEqual(data["data"]["path"], wt_dir)
        self.assertEqual(data["data"]["entry"]["pr"]["number"], 789)

        # link via id:<wt_id> while omitting --workbench and using AGY_SECRETARY_ROOT fallback
        wb_state_dir = os.path.join(self.wb_dir, ".secretary")
        rc, data, _ = self._run_subproc_json(
            ["worktree", "link", "--worktree", f"id:{wt_id}", "--pr", "acme/demo-repo#790"],
            cwd=wt_dir,
            extra_env={"AGY_SECRETARY_ROOT": wb_state_dir},
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["data"]["path"], wt_dir)
        self.assertEqual(data["data"]["entry"]["pr"]["number"], 790)

        # Nonexistent selector returns exit code 2 and does NOT pollute worktree_links.json
        links_file = os.path.join(wb_state_dir, "worktree_links.json")
        with open(links_file, "r", encoding="utf-8") as fh:
            before_links = json.load(fh)
        rc, bad_data, _ = self._run_subproc_json(
            ["worktree", "link", "--worktree", "wt_does_not_exist_999", "--pr", "acme/demo-repo#999"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 2)
        self.assertFalse(bad_data["ok"])
        self.assertEqual(bad_data["status"], "bad_args")
        with open(links_file, "r", encoding="utf-8") as fh:
            after_links = json.load(fh)
        self.assertEqual(after_links, before_links)
        self.assertNotIn("wt_does_not_exist_999", json.dumps(after_links))

    # ------------------------------------------------------------------
    # Wave 3A: mail send / claim / inbox / watch / endpoints
    # ------------------------------------------------------------------

    def test_mail_bidirectional_subprocess_and_watch_no_leak(self) -> None:
        workbench.init_workbench(self.wb_dir)
        wb_state_dir = os.path.join(self.wb_dir, ".secretary")
        emp_wt = os.path.join(self.base_dir, "emp_worktree")
        os.makedirs(emp_wt, exist_ok=True)

        workbench.upsert_employee(
            self.wb_dir,
            emp_id="E-001",
            title="Fix tests",
            status="working",
            worktree_path=emp_wt,
        )
        reg = mailbox.register_endpoint(
            wb_state_dir,
            worktree_path=emp_wt,
            agent="antigravity",
            employee_id="E-001",
            rex_block_id="block:emp-1",
        )
        emp_env = dict(reg["env"])
        secret_body = "TOP_SECRET_TASK_BODY_DO_NOT_LEAK_98765"

        secret_gen = reg["endpoint"]["generation"]

        # Secretary sends mail with --edit only (other grants remain False) and redacts generation
        rc, send_data, send_raw = self._run_subproc_json(
            ["mail", "send", "--to", "E-001", "--text", secret_body, "--edit"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(send_data["status"], "sent")
        self.assertEqual(send_data["data"]["deliveryMode"], "mailbox_pending")
        self.assertFalse(send_data["data"]["watcherActive"])
        self.assertEqual(send_data["data"]["message"]["generation"], "<redacted>")
        self.assertNotIn(secret_gen, send_raw)
        self.assertEqual(
            send_data["data"]["message"]["grants"],
            {"edit": True, "commit": False, "push": False, "githubWrite": False},
        )

        # Employee runs `mail watch` WITHOUT --workbench (auto-resolves AGY_SECRETARY_ROOT)
        rc, watch_data, watch_raw = self._run_subproc_json(
            ["mail", "watch", "--timeout", "1", "--poll-interval", "0.1"],
            cwd=emp_wt,
            extra_env=emp_env,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(watch_data["status"], "mail_arrived")
        self.assertEqual(watch_data["data"]["pendingCount"], 1)
        self.assertNotIn(secret_body, watch_raw)
        self.assertNotIn(secret_gen, watch_raw)

        # Employee runs `mail claim` WITHOUT --workbench (redacts generation)
        rc, claim_data, claim_raw = self._run_subproc_json(
            ["mail", "claim"],
            cwd=emp_wt,
            extra_env=emp_env,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(claim_data["data"]["count"], 1)
        msg = claim_data["data"]["messages"][0]
        self.assertEqual(msg["text"], secret_body)
        self.assertEqual(msg["generation"], "<redacted>")
        self.assertNotIn(secret_gen, claim_raw)
        self.assertTrue(msg["grants"]["edit"])
        self.assertFalse(msg["grants"]["push"])

        # Employee runs `mail send --to secretary --status done` WITHOUT --workbench (syncs ledger)
        rc, reply_data, reply_raw = self._run_subproc_json(
            ["mail", "send", "--to", "secretary", "--text", "Finished all fixes", "--status", "done"],
            cwd=emp_wt,
            extra_env=emp_env,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(reply_data["status"], "sent")
        self.assertEqual(reply_data["data"]["message"]["generation"], "<redacted>")
        self.assertNotIn(secret_gen, reply_raw)
        self.assertEqual(reply_data["data"]["employeeStatus"]["status"], "done")
        emps = workbench.list_employees(self.wb_dir)
        self.assertEqual(emps[0]["status"], "done")

        # Secretary inspects inbox and endpoints (zero generation plaintext leakage)
        rc, inbox_data, inbox_raw = self._run_subproc_json(
            ["mail", "inbox", "--with", "E-001"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(inbox_data["data"]["count"], 2)
        self.assertTrue(all(m["grants"] is None and m["historicalOnly"] for m in inbox_data["data"]["messages"]))
        self.assertTrue(all(m["generation"] == "<redacted>" for m in inbox_data["data"]["messages"]))
        self.assertNotIn(secret_gen, inbox_raw)

        rc, eps_data, eps_raw = self._run_subproc_json(["mail", "endpoints"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertEqual(eps_data["data"]["count"], 1)
        self.assertEqual(eps_data["data"]["endpoints"][0]["generation"], "<redacted>")
        self.assertNotIn(secret_gen, eps_raw)

        # Secretary claims employee's reply (redacts generation)
        rc, sec_claim, sec_claim_raw = self._run_subproc_json(["mail", "claim"], cwd=self.wb_dir)
        self.assertEqual(rc, 0)
        self.assertEqual(sec_claim["data"]["count"], 1)
        self.assertEqual(sec_claim["data"]["messages"][0]["text"], "Finished all fixes")
        self.assertEqual(sec_claim["data"]["messages"][0]["generation"], "<redacted>")
        self.assertNotIn(secret_gen, sec_claim_raw)

    def test_mail_send_wake_rex_and_watcher_active(self) -> None:
        workbench.init_workbench(self.wb_dir)
        wb_state_dir = os.path.join(self.wb_dir, ".secretary")
        emp_wt = os.path.join(self.base_dir, "emp_wake_wt")
        os.makedirs(emp_wt, exist_ok=True)
        mailbox.register_endpoint(
            wb_state_dir,
            worktree_path=emp_wt,
            agent="antigravity",
            employee_id="E-010",
            rex_block_id="block:idle-1",
            rex_session="sess-wake",
        )

        # Watcher inactive + --wake-rex => calls wake_idle_rex_block with FIXED_REX_WAKE_MESSAGE & session
        with (
            mock.patch("secretaryctl.is_watcher_active", return_value={"active": False}),
            mock.patch("secretaryctl.collect_agy_state", return_value={"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}, "warnings": []}),
            mock.patch(
                "secretaryctl.wake_idle_rex_block",
                return_value={"ok": True, "status": "woken", "blockId": "block:idle-1", "sent": True, "enterSent": True},
            ) as m_wake,
        ):
            rc, data = self._run_json(
                ["mail", "send", "--to", "E-010", "--text", "ping 1", "--wake-rex"],
                cwd=self.wb_dir,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(data["data"]["deliveryMode"], "mailbox_rex_fallback_wake")
        m_wake.assert_called_once()
        self.assertEqual(m_wake.call_args.args[0], "block:idle-1")
        self.assertEqual(m_wake.call_args.args[1], secretaryctl.FIXED_REX_WAKE_MESSAGE)
        self.assertEqual(m_wake.call_args.kwargs.get("session"), "sess-wake")

        # Watcher active => deliveryMode=mailbox_watcher, wake_idle_rex_block not called
        with (
            mock.patch("secretaryctl.is_watcher_active", return_value={"active": True}),
            mock.patch("secretaryctl.wake_idle_rex_block") as m_wake_skip,
        ):
            rc, data = self._run_json(
                ["mail", "send", "--to", "E-010", "--text", "ping 2", "--wake-rex"],
                cwd=self.wb_dir,
            )
        self.assertEqual(rc, 0)
        self.assertEqual(data["data"]["deliveryMode"], "mailbox_watcher")
        m_wake_skip.assert_not_called()

    # ------------------------------------------------------------------
    # Wave 3A: employee screen (--block / --terminal / term_ migration) & retire
    # ------------------------------------------------------------------

    def test_employee_screen_block_terminal_and_legacy_term_migration(self) -> None:
        with mock.patch(
            "secretaryctl.read_terminal_screen_tail",
            return_value={"ok": True, "blockId": "block:abc", "lines": ["ok"], "lineCount": 1, "error": None},
        ) as m_read:
            rc, data = self._run_json(["employee", "screen", "--block", "block:abc", "--lines", "25"], cwd=self.light_dir)
        self.assertEqual(rc, 0)
        self.assertEqual(data["warnings"], [])
        m_read.assert_called_once_with("block:abc", lines=25, session=None)

        # --session forwards cross-session -s argument
        with mock.patch(
            "secretaryctl.read_terminal_screen_tail",
            return_value={"ok": True, "blockId": "block:abc", "lines": ["ok"], "lineCount": 1, "error": None},
        ) as m_read_sess:
            rc, data = self._run_json(
                ["employee", "screen", "--block", "block:abc", "--lines", "15", "--session", "sess-remote"],
                cwd=self.light_dir,
            )
        self.assertEqual(rc, 0)
        m_read_sess.assert_called_once_with("block:abc", lines=15, session="sess-remote")

        # --terminal alias works with deprecation warning
        with mock.patch(
            "secretaryctl.read_terminal_screen_tail",
            return_value={"ok": True, "blockId": "block:abc", "lines": ["ok"], "lineCount": 1, "error": None},
        ):
            rc, data = self._run_json(["employee", "screen", "--terminal", "block:abc"], cwd=self.light_dir)
        self.assertEqual(rc, 0)
        self.assertTrue(any("--terminal" in w for w in data["warnings"]))

        # Legacy Orca term_ handle returns exit 2 with migration diagnostic to Rex block:
        for flag in ("--block", "--terminal"):
            with self.subTest(flag=flag):
                rc, data, _ = self._run_subproc_json(
                    ["employee", "screen", flag, "term_legacy123"],
                    cwd=self.light_dir,
                )
                self.assertEqual(rc, 2)
                self.assertFalse(data["ok"])
                self.assertIn("block:", data["error"])
                self.assertTrue(any("block:" in w for w in data["warnings"]))

    def test_employee_retire_subprocess_and_terminal_protection(self) -> None:
        workbench.init_workbench(self.wb_dir)
        wb_state_dir = os.path.join(self.wb_dir, ".secretary")
        wt1 = os.path.join(self.base_dir, "retire_wt_1")
        wt2 = os.path.join(self.base_dir, "retire_wt_2")
        os.makedirs(wt1, exist_ok=True)
        os.makedirs(wt2, exist_ok=True)

        reg1 = mailbox.register_endpoint(wb_state_dir, worktree_path=wt1, employee_id="E-001")
        reg2 = mailbox.register_endpoint(wb_state_dir, worktree_path=wt2, employee_id="E-002")
        workbench.upsert_employee(
            self.wb_dir, emp_id="E-001", title="Active worker", status="working", mail_address=reg1["endpoint"]["address"]
        )
        workbench.upsert_employee(
            self.wb_dir, emp_id="E-002", title="Done worker", status="done", mail_address=reg2["endpoint"]["address"]
        )
        mailbox.send_message(wb_state_dir, to="E-001", text="Unclaimed work")

        # Retiring active E-001 returns unclaimed mail and marks ledger employee canceled
        rc, data, raw = self._run_subproc_json(
            ["employee", "retire", "--target", "E-001", "--reason", "cleanup"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["status"], "retired")
        self.assertEqual(data["data"]["returnedCount"], 1)
        self.assertEqual(data["data"]["endpoint"]["status"], "retired")
        self.assertEqual(data["data"]["endpoint"]["generation"], "<redacted>")
        self.assertEqual(data["data"]["employee"]["status"], "canceled")
        self.assertNotIn(reg1["endpoint"]["generation"], raw)

        # Retiring E-002 (already done) preserves terminal 'done' status
        rc, data, _ = self._run_subproc_json(
            ["employee", "retire", "--target", "E-002"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(data["data"]["endpoint"]["status"], "retired")
        self.assertEqual(data["data"]["employee"]["status"], "done")

    def test_employee_privilege_isolation_and_bound_conv_id_and_redispatch_retire(self) -> None:
        workbench.init_workbench(self.wb_dir)
        wb_state_dir = os.path.join(self.wb_dir, ".secretary")
        wt_dir = os.path.join(self.base_dir, "emp_iso_wt")
        os.makedirs(wt_dir, exist_ok=True)

        reg = mailbox.register_endpoint(
            wb_state_dir,
            worktree_path=wt_dir,
            agent="antigravity",
            employee_id="E-001",
            rex_block_id="block:iso-1",
            rex_session="sess-iso",
        )
        addr = reg["endpoint"]["address"]
        secret_gen = reg["endpoint"]["generation"]
        emp_env = dict(reg["env"])

        # Ledger has completed E-001 and active E-002 sharing the same mailAddress
        workbench.upsert_employee(
            self.wb_dir,
            emp_id="E-001",
            title="Order 1",
            status="done",
            mail_address=addr,
            mail_generation=secret_gen,
            worktree_path=wt_dir,
        )
        workbench.upsert_employee(
            self.wb_dir,
            emp_id="E-002",
            title="Order 2",
            status="working",
            mail_address=addr,
            mail_generation=secret_gen,
            worktree_path=wt_dir,
        )
        mailbox.update_endpoint_runtime(wb_state_dir, addr, employee_id="E-002")

        # 1. Employee calling secretary-only commands (dispatch / employee retire / mail endpoints) -> auth_error (exit 1)
        for forbidden_argv in (
            ["dispatch", "--workbench", self.wb_dir, "--worktree", wt_dir, "--task", "custom", "--instruction", "hi", "--dry-run"],
            ["employee", "retire", "--workbench", self.wb_dir, "--target", addr],
            ["mail", "endpoints", "--workbench", self.wb_dir],
        ):
            with self.subTest(forbidden_argv=forbidden_argv):
                rc, data, _ = self._run_subproc_json(forbidden_argv, cwd=wt_dir, extra_env=emp_env)
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])
                self.assertEqual(data["status"], "auth_error")

        # 2. Bound coordinatorConversationId rejects employee mail commands when ANTIGRAVITY_CONVERSATION_ID is missing
        mailbox.bind_coordinator_conversation(wb_state_dir, addr, secret_gen, "coord-conv-locked")
        for mail_argv in (
            ["mail", "claim"],
            ["mail", "inbox"],
            ["mail", "send", "--to", "secretary", "--text", "bypass attempt"],
            ["mail", "watch", "--timeout", "0.2"],
        ):
            with self.subTest(mail_argv=mail_argv):
                rc, data, _ = self._run_subproc_json(mail_argv, cwd=wt_dir, extra_env=emp_env)
                self.assertEqual(rc, 1)
                self.assertFalse(data["ok"])
                self.assertEqual(data["status"], "auth_error")

        # 3. With matching ANTIGRAVITY_CONVERSATION_ID: secretary sends to E-002 -> employee claims -> replies done -> updates E-002
        rc, s_data, s_raw = self._run_subproc_json(
            ["mail", "send", "--to", "E-002", "--text", "Second order details"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertNotIn(secret_gen, s_raw)

        emp_bound_env = {**emp_env, "ANTIGRAVITY_CONVERSATION_ID": "coord-conv-locked"}
        rc, c_data, c_raw = self._run_subproc_json(["mail", "claim"], cwd=wt_dir, extra_env=emp_bound_env)
        self.assertEqual(rc, 0)
        self.assertEqual(c_data["data"]["count"], 1)
        self.assertNotIn(secret_gen, c_raw)

        rc, r_data, r_raw = self._run_subproc_json(
            ["mail", "send", "--to", "secretary", "--status", "done", "--text", "Order 2 done"],
            cwd=wt_dir,
            extra_env=emp_bound_env,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(r_data["data"]["employeeStatus"]["id"], "E-002")
        self.assertEqual(r_data["data"]["employeeStatus"]["status"], "done")
        self.assertNotIn(secret_gen, r_raw)

        # 4. Now simulate a 3rd active order E-003 on same addr while E-001 and E-002 are done, then retire by addr:
        # Must cancel E-003 without stopping at older done E-001!
        workbench.upsert_employee(
            self.wb_dir,
            emp_id="E-003",
            title="Order 3",
            status="dispatched",
            mail_address=addr,
            mail_generation=secret_gen,
            worktree_path=wt_dir,
        )
        mailbox.update_endpoint_runtime(wb_state_dir, addr, employee_id="E-003")

        rc, ret_data, ret_raw = self._run_subproc_json(
            ["employee", "retire", "--target", addr, "--reason", "stop_order_3"],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(ret_data["data"]["employee"]["id"], "E-003")
        self.assertEqual(ret_data["data"]["employee"]["status"], "canceled")
        self.assertNotIn(secret_gen, ret_raw)

        by_id = {e["id"]: e for e in workbench.list_employees(self.wb_dir)}
        self.assertEqual(by_id["E-001"]["status"], "done")
        self.assertEqual(by_id["E-002"]["status"], "done")
        self.assertEqual(by_id["E-003"]["status"], "canceled")

    # ------------------------------------------------------------------
    # Wave 3A: dispatch extended flags (--read-only / --queue / --wake-rex / --dry-run)
    # ------------------------------------------------------------------

    def test_dispatch_extended_flags_and_dry_run_subprocess(self) -> None:
        fake_res = {
            "ok": True,
            "status": "dry_run",
            "exitCode": 0,
            "task": "fix-ci",
            "title": "Fix CI",
            "grants": {"edit": False, "commit": False, "push": False, "githubWrite": False},
            "warnings": [],
        }
        with mock.patch("employee_dispatch.dispatch_employee", return_value=fake_res) as m_disp:
            rc, data = self._run_json(
                [
                    "dispatch",
                    "--pr",
                    "acme/app#42",
                    "--task",
                    "fix-ci",
                    "--agent",
                    "agy",
                    "--read-only",
                    "--no-push",
                    "--edit",
                    "--queue",
                    "--wake-rex",
                    "--rex-session",
                    "main-sess",
                    "--dry-run",
                ],
                cwd=self.light_dir,
            )
        self.assertEqual(rc, 0)
        self.assertTrue(data["ok"])
        kwargs = m_disp.call_args.kwargs
        self.assertEqual(kwargs["agent"], "agy")
        self.assertTrue(kwargs["read_only"])
        self.assertEqual(kwargs["grants"], {"edit": True, "push": False, "read_only": True})
        self.assertTrue(kwargs["queue_if_busy"])
        self.assertTrue(kwargs["wake_rex"])
        self.assertEqual(kwargs["rex_session"], "main-sess")
        self.assertTrue(kwargs["dry_run"])

        # Real subprocess dry-run against a real git worktree with registered endpoint (--queue + --read-only)
        workbench.init_workbench(self.wb_dir)
        wb_state_dir = os.path.join(self.wb_dir, ".secretary")
        repo_dir, wt_dir = self._init_git_repo_with_worktree("disp-dry-repo")
        mailbox.register_endpoint(wb_state_dir, worktree_path=wt_dir, agent="antigravity", employee_id="E-099")
        rc, _, _ = self._run_subproc_json(["config", "set", "--add-repo", repo_dir], cwd=self.wb_dir)
        self.assertEqual(rc, 0)

        rc, dry_data, _ = self._run_subproc_json(
            [
                "dispatch",
                "--worktree",
                wt_dir,
                "--task",
                "custom",
                "--instruction",
                "Inspect repository health",
                "--agent",
                "agy",
                "--read-only",
                "--queue",
                "--wake-rex",
                "--dry-run",
            ],
            cwd=self.wb_dir,
        )
        self.assertEqual(rc, 0)
        self.assertTrue(dry_data["ok"])
        self.assertEqual(dry_data["status"], "dry_run")
        self.assertEqual(
            dry_data["data"]["grants"],
            {"edit": False, "commit": False, "push": False, "githubWrite": False},
        )


if __name__ == "__main__":
    unittest.main()
