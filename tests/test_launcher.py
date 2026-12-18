"""Tests for scripts/launcher.py."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))

import employees
import launcher
import layout
import letters
import workbench as wb


class TestLauncher(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.desk = self.base / "desk"
        self.desk.mkdir()
        self.root = str(self.desk)

        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        self.agy = self.bin_dir / "agy"
        self.agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        self.agy.chmod(0o700)

        self.rex_log = self.base / "rex.log"
        self.rex = self.bin_dir / "rex"
        self.rex.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "log = os.environ.get('TEST_REX_LOG')\n"
            "if log:\n"
            "    with open(log, 'w', encoding='utf-8') as fh:\n"
            "        json.dump({'argv': sys.argv[1:]}, fh)\n"
            "print(json.dumps({'block_ids': ['blk-123']}))\n",
            encoding="utf-8",
        )
        self.rex.chmod(0o700)

        self._orig_cwd = os.getcwd()
        self.addCleanup(os.chdir, self._orig_cwd)
        os.chdir(self.root)
        wb.init(self.root)
        employees.activate_secretary(self.root, "sec-cid")

        self._orig_env = dict(os.environ)
        self.addCleanup(self._restore_env)
        for key in list(os.environ):
            if key.startswith("AGY_SECRETARY_"):
                os.environ.pop(key, None)
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "sec-cid"
        os.environ["TEST_REX_LOG"] = str(self.rex_log)

    def _restore_env(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)

    def _init_git_repo(self) -> tuple[Path, str]:
        repo = self.base / "repo"
        repo.mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, env=env)
        (repo / "README.md").write_text("hello\n", encoding="utf-8")
        subprocess.run(["git", "-C", str(repo), "add", "README.md"], check=True, env=env)
        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True, env=env)
        sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True, env=env).strip()
        return repo, sha

    def test_plain_dir_new_relative_reuse_auto_and_rex_session(self) -> None:
        # 1. Create nested directory via relative path + --auto + --rex-session.
        res = launcher.launch(
            self.root,
            "worktrees/topic/w1",
            text="TASK_SECRET_1",
            auto=True,
            rex_session="sess-1",
            idempotency_key="idem-1",
            agy_bin=str(self.agy),
            rex_bin=str(self.rex),
        )
        self.assertEqual(set(res.keys()), {"id", "cwd", "blockId", "mail"})
        self.assertEqual(res["cwd"], str(self.desk / "worktrees" / "topic" / "w1"))
        self.assertEqual(res["blockId"], "blk-123")
        self.assertTrue((self.desk / "worktrees" / "topic" / "w1").is_dir())
        raw = json.dumps(res)
        for secret in ("TASK_SECRET_1", "argv", "generation"):
            self.assertNotIn(secret, raw)

        rex_call = json.loads(self.rex_log.read_text(encoding="utf-8"))["argv"]
        self.assertIn("-s", rex_call)
        self.assertIn("sess-1", rex_call)
        sep = rex_call.index("--")
        agy_part = rex_call[sep + 1:]
        self.assertIn("--mode", agy_part)
        self.assertIn("auto", agy_part)

        # 2. Reuse an existing plain directory.
        existing = self.desk / "worktrees" / "existing"
        existing.mkdir(parents=True)
        res2 = launcher.launch(
            self.root,
            str(existing),
            text="TASK_2",
            agy_bin=str(self.agy),
            rex_bin=str(self.rex),
        )
        self.assertEqual(res2["cwd"], str(existing))

    def test_git_worktree_creation_and_strip_git_env(self) -> None:
        repo, sha = self._init_git_repo()
        os.environ["GIT_DIR"] = "/nonexistent/git-dir"
        os.environ["GIT_WORK_TREE"] = "/nonexistent/work-tree"

        target = "worktrees/git/wt1"
        res = launcher.launch(
            self.root,
            target,
            text="fix bug",
            repo=str(repo),
            sha=sha,
            source_repo="org/app",
            ref="main",
            agy_bin=str(self.agy),
            rex_bin=str(self.rex),
        )
        wt_path = self.desk / target
        self.assertEqual(res["cwd"], str(wt_path))
        self.assertTrue((wt_path / "README.md").is_file())
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        head = subprocess.check_output(["git", "-C", str(wt_path), "rev-parse", "HEAD"], text=True, env=clean_env).strip()
        self.assertEqual(head, sha)

    def test_replace_and_single_mutate_publish_views_once(self) -> None:
        wt = self.desk / "worktrees" / "w-replace"
        wt.mkdir(parents=True)
        ledger = self.desk / ".secretary" / "state" / "ledger.json"
        ino_before = ledger.stat().st_ino

        with mock.patch("workbench.mutate", wraps=wb.mutate) as m_mutate, \
             mock.patch("workbench.publish_views", wraps=wb.publish_views) as m_pub:
            first = launcher.launch(
                self.root,
                str(wt),
                text="initial task",
                agy_bin=str(self.agy),
                rex_bin=str(self.rex),
            )
            self.assertEqual(m_mutate.call_count, 2)
            self.assertIsNot(m_mutate.call_args_list[0].kwargs.get("publish"), False)
            self.assertIs(m_mutate.call_args_list[1].kwargs.get("publish"), False)
            self.assertEqual(m_pub.call_count, 1)
        self.assertNotEqual(ledger.stat().st_ino, ino_before)

        with mock.patch.object(launcher, "close_block", wraps=launcher.close_block) as m_close:
            second = launcher.launch(
                self.root,
                str(wt),
                text="replacement task",
                replace=first["id"],
                agy_bin=str(self.agy),
                rex_bin=str(self.rex),
            )
            m_close.assert_not_called()
        self.assertNotEqual(second["id"], first["id"])
        state = wb.load(self.root)
        self.assertEqual(state["trees"][first["id"]]["status"], "retired")
        self.assertEqual(state["trees"][first["id"]]["blockId"], "blk-123")
        self.assertEqual(state["trees"][second["id"]]["status"], "registered")
        self.assertEqual(state["trees"][second["id"]]["blockId"], "blk-123")

    def test_stage0_preflight_zero_side_effects(self) -> None:
        target = self.desk / "worktrees" / "never-created" / "w1"
        with self.assertRaises(ValueError):
            launcher.launch(
                self.root,
                str(target),
                text="ok",
                agy_args=["--mode", "plan"],
                auto=True,
                agy_bin=str(self.agy),
                rex_bin=str(self.rex),
            )
        self.assertFalse((self.desk / "worktrees" / "never-created").exists())

        with self.assertRaises(ValueError):
            launcher.launch(
                self.root,
                str(target),
                text="ok",
                rex_session="-bad",
                agy_bin=str(self.agy),
                rex_bin=str(self.rex),
            )
        self.assertFalse((self.desk / "worktrees" / "never-created").exists())

        # Stage 0 pre-validates --agy-arg syntax/JSON with zero directory/worktree side effects.
        repo, sha = self._init_git_repo()
        for bad_agy_args in (
            ["--settings", "invalid-json"],
            ["--add-dir"],
            ["--"],
        ):
            with self.subTest(agy_args=bad_agy_args), self.assertRaises(ValueError):
                launcher.launch(
                    self.root,
                    str(target),
                    text="ok",
                    repo=str(repo),
                    sha=sha,
                    agy_args=bad_agy_args,
                    agy_bin=str(self.agy),
                    rex_bin=str(self.rex),
                )
            self.assertFalse((self.desk / "worktrees" / "never-created").exists())

        # Symlink traversal and bare worktrees rejected.
        outside = self.base / "outside"
        outside.mkdir()
        sym = self.desk / "worktrees" / "sym"
        sym.symlink_to(outside)
        for bad in ("worktrees", str(sym / "sub"), "worktrees/../x", "worktrees/a/"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                launcher.launch(
                    self.root, bad, text="ok", agy_bin=str(self.agy), rex_bin=str(self.rex),
                )

    def test_symlink_root_accepts_absolute_path_under_symlink_prefix(self) -> None:
        desk_link = self.base / "desk-link"
        desk_link.symlink_to(self.desk)
        res = launcher.launch(
            str(desk_link),
            str(desk_link / "worktrees" / "via-link"),
            text="ok",
            agy_bin=str(self.agy),
            rex_bin=str(self.rex),
        )
        self.assertEqual(res["cwd"], str(self.desk / "worktrees" / "via-link"))
        self.assertTrue((self.desk / "worktrees" / "via-link").is_dir())

    def test_invalid_secretary_session_raises_permission_error_in_stage0_and_stage2(self) -> None:
        # Stage 0: stale/inactive secretarySession fails with PermissionError and zero side effects.
        target0 = self.desk / "worktrees" / "denied-s0" / "wt1"
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "wrong-cid"
        with self.assertRaises(PermissionError):
            launcher.launch(
                self.root,
                str(target0),
                text="ok",
                agy_bin=str(self.agy),
                rex_bin=str(self.rex),
            )
        self.assertFalse((self.desk / "worktrees" / "denied-s0").exists())

        # Stage 2: secretarySession deactivated after Stage 0 raises PermissionError and rolls back Stage 1.
        os.environ["ANTIGRAVITY_CONVERSATION_ID"] = "sec-cid"
        repo, sha = self._init_git_repo()
        target2 = self.desk / "worktrees" / "denied-s2" / "wt1"
        orig_mutate = wb.mutate
        tripped = False

        def deactivate_before_txn(root_arg: str, fn: object, **kwargs: object) -> object:
            nonlocal tripped
            if not tripped:
                tripped = True
                employees.deactivate_secretary(root_arg, "sec-cid")
            return orig_mutate(root_arg, fn, **kwargs)

        with mock.patch.object(wb, "mutate", side_effect=deactivate_before_txn):
            with self.assertRaises(PermissionError):
                launcher.launch(
                    self.root,
                    str(target2),
                    text="ok",
                    repo=str(repo),
                    sha=sha,
                    agy_bin=str(self.agy),
                    rex_bin=str(self.rex),
                )
        self.assertFalse(target2.exists())
        self.assertFalse((self.desk / "worktrees" / "denied-s2").exists())

    def test_stage1_head_mismatch_and_preexisting_dir_preservation(self) -> None:
        repo, sha = self._init_git_repo()
        target = self.desk / "worktrees" / "badhead" / "wt"
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if len(cmd) >= 5 and cmd[3:5] == ["rev-parse", "--verify"]:
                return subprocess.CompletedProcess(cmd, 0, stdout="0" * 40 + "\n", stderr="")
            return real_run(cmd, *args, **kwargs)

        with mock.patch("launcher.subprocess.run", side_effect=fake_run):
            with self.assertRaises(ValueError):
                launcher.launch(
                    self.root,
                    str(target),
                    text="ok",
                    repo=str(repo),
                    sha=sha,
                    agy_bin=str(self.agy),
                    rex_bin=str(self.rex),
                )
        self.assertFalse(target.exists())
        self.assertFalse((self.desk / "worktrees" / "badhead").exists())

        # Stage 2 failure must NOT delete a pre-existing directory.
        pre = self.desk / "worktrees" / "preexisting"
        pre.mkdir(parents=True)
        with mock.patch("workbench.mutate", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                launcher.launch(
                    self.root,
                    str(pre),
                    text="ok",
                    agy_bin=str(self.agy),
                    rex_bin=str(self.rex),
                )
        self.assertTrue(pre.is_dir())

    def test_stage3_rex_failure_retires_cleans_and_redacts(self) -> None:
        bad_rex = self.bin_dir / "bad-rex"
        bad_rex.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "gen = [a.split('=', 1)[1] for a in sys.argv if a.startswith('AGY_SECRETARY_GENERATION=')][0]\n"
            "sys.stderr.write(f'boom gen={gen} text=TOP_SECRET_TEXT')\n"
            "sys.exit(7)\n",
            encoding="utf-8",
        )
        bad_rex.chmod(0o700)

        target = self.desk / "worktrees" / "fail-grp" / "wt1"
        with self.assertRaises(OSError) as ctx:
            launcher.launch(
                self.root,
                str(target),
                text="TOP_SECRET_TEXT",
                agy_bin=str(self.agy),
                rex_bin=str(bad_rex),
            )
        msg = str(ctx.exception)
        self.assertIn("retired", msg)
        self.assertIn("cleaned", msg)
        self.assertNotIn("TOP_SECRET_TEXT", msg)
        self.assertNotIn("-i", msg)
        self.assertFalse(target.exists())
        self.assertFalse((self.desk / "worktrees" / "fail-grp").exists())
        trees = wb.load(self.root)["trees"]
        self.assertTrue(all(t["status"] == "retired" for t in trees.values()))
        for tree in trees.values():
            self.assertNotIn(tree["generation"], msg)

    def test_stage3_rex_timeout_retires_but_preserves_worktree(self) -> None:
        slow_rex = self.bin_dir / "slow-rex"
        slow_rex.write_text("#!/bin/sh\nsleep 5\n", encoding="utf-8")
        slow_rex.chmod(0o700)

        target = self.desk / "worktrees" / "slow-grp" / "wt1"
        with self.assertRaises(OSError) as ctx:
            launcher.launch(
                self.root,
                str(target),
                text="slow task",
                agy_bin=str(self.agy),
                rex_bin=str(slow_rex),
                rex_timeout=0.1,
            )
        msg = str(ctx.exception)
        self.assertIn("timed out", msg)
        self.assertIn("retired", msg)
        self.assertIn("preserved", msg)
        self.assertTrue(target.is_dir())
        trees = wb.load(self.root)["trees"]
        self.assertEqual(len(trees), 1)
        emp = next(iter(trees.values()))
        self.assertIn(emp["id"], msg)
        self.assertEqual(emp["status"], "retired")

    def test_stage2_concurrent_registration_preserves_directory(self) -> None:
        repo, sha = self._init_git_repo()
        target = self.desk / "worktrees" / "race-grp" / "wt1"
        orig_mutate = wb.mutate
        raced = False

        def racing_mutate(root_arg: str, fn: object, **kwargs: object) -> object:
            nonlocal raced
            if not raced:
                raced = True
                # Simulate a concurrent launcher registering the same worktree first.
                employees.register(root_arg, str(target), agy_bin=str(self.agy))
            return orig_mutate(root_arg, fn, **kwargs)

        with mock.patch.object(wb, "mutate", side_effect=racing_mutate):
            with self.assertRaises(ValueError) as ctx:
                launcher.launch(
                    self.root,
                    str(target),
                    text="race task",
                    repo=str(repo),
                    sha=sha,
                    agy_bin=str(self.agy),
                    rex_bin=str(self.rex),
                )
        self.assertIn("preserved", str(ctx.exception))
        self.assertTrue(target.is_dir())
        self.assertTrue((target / "README.md").is_file())

    def test_stage3_rex_zero_exit_bad_output_retires_but_preserves_worktree(self) -> None:
        repo, sha = self._init_git_repo()
        for idx, stdout_body in enumerate(("not-json\n", json.dumps({"block_ids": []}) + "\n")):
            bad_out_rex = self.bin_dir / f"bad-out-rex-{idx}"
            bad_out_rex.write_text(
                "#!/usr/bin/env python3\n"
                "import sys\n"
                f"sys.stdout.write({stdout_body!r})\n",
                encoding="utf-8",
            )
            bad_out_rex.chmod(0o700)

            target = self.desk / "worktrees" / f"zero-bad-{idx}" / "wt1"
            with self.assertRaises(OSError) as ctx:
                launcher.launch(
                    self.root,
                    str(target),
                    text="task",
                    repo=str(repo),
                    sha=sha,
                    agy_bin=str(self.agy),
                    rex_bin=str(bad_out_rex),
                )
            msg = str(ctx.exception)
            self.assertIn("retired", msg)
            self.assertIn("preserved", msg)
            self.assertTrue(target.is_dir())
            self.assertTrue((target / "README.md").is_file())
        trees = wb.load(self.root)["trees"]
        self.assertEqual(len(trees), 2)
        self.assertTrue(all(t["status"] == "retired" for t in trees.values()))

    def test_stage3_rex_nonzero_git_worktree_preexisting_and_retire_failure(self) -> None:
        bad_rex = self.bin_dir / "bad-rex-cases"
        bad_rex.write_text("#!/bin/sh\necho 'rex failed' >&2\nexit 9\n", encoding="utf-8")
        bad_rex.chmod(0o700)

        # (a) Self-created git worktree (--repo + --sha) is removed cleanly via git worktree remove --force.
        repo, sha = self._init_git_repo()
        wt_target = self.desk / "worktrees" / "rex-fail-git" / "wt1"
        with self.assertRaises(OSError) as ctx_git:
            launcher.launch(
                self.root,
                str(wt_target),
                text="task",
                repo=str(repo),
                sha=sha,
                agy_bin=str(self.agy),
                rex_bin=str(bad_rex),
            )
        self.assertIn("retired", str(ctx_git.exception))
        self.assertIn("cleaned", str(ctx_git.exception))
        self.assertFalse(wt_target.exists())
        self.assertFalse((self.desk / "worktrees" / "rex-fail-git").exists())
        clean_env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        wt_list = subprocess.check_output(
            ["git", "-C", str(repo), "worktree", "list", "--porcelain"],
            text=True,
            env=clean_env,
        )
        self.assertNotIn(str(wt_target), wt_list)

        # (b) Reusing a pre-existing directory does NOT delete it on Stage 3 rex failure.
        pre = self.desk / "worktrees" / "pre-rex-fail"
        pre.mkdir(parents=True)
        marker = pre / "keep.txt"
        marker.write_text("keep\n", encoding="utf-8")
        with self.assertRaises(OSError) as ctx_pre:
            launcher.launch(
                self.root,
                str(pre),
                text="task",
                agy_bin=str(self.agy),
                rex_bin=str(bad_rex),
            )
        self.assertIn("retired", str(ctx_pre.exception))
        self.assertTrue(pre.is_dir())
        self.assertTrue(marker.is_file())

        # (c) When retire fails during Stage 3 failure handling, the self-created worktree is preserved.
        wt_keep = self.desk / "worktrees" / "rex-fail-retire" / "wt1"
        with mock.patch.object(employees, "retire", side_effect=OSError("retire boom")):
            with self.assertRaises(OSError) as ctx_ret:
                launcher.launch(
                    self.root,
                    str(wt_keep),
                    text="task",
                    repo=str(repo),
                    sha=sha,
                    agy_bin=str(self.agy),
                    rex_bin=str(bad_rex),
                )
        msg_ret = str(ctx_ret.exception)
        self.assertIn("retire failed", msg_ret)
        self.assertIn("worktree preserved because retire failed", msg_ret)
        self.assertTrue(wt_keep.is_dir())
        self.assertTrue((wt_keep / "README.md").is_file())

    def test_launch_persists_block_session_window_and_degrades_on_bind_failure(self) -> None:
        rich_rex = self.bin_dir / "rich-rex"
        rich_rex.write_text(
            "#!/usr/bin/env python3\n"
            "import json\n"
            "print(json.dumps({'block_ids': [' blk-rich-1 '], 'session_id': 'sess-rex', 'window_id': 'win-rex'}))\n",
            encoding="utf-8",
        )
        rich_rex.chmod(0o700)

        res = launcher.launch(
            self.root,
            "worktrees/rich/w1",
            text="task-rich",
            rex_session="sess-arg",
            agy_bin=str(self.agy),
            rex_bin=str(rich_rex),
        )
        self.assertEqual(set(res.keys()), {"id", "cwd", "blockId", "mail"})
        self.assertEqual(res["blockId"], "blk-rich-1")
        tree = wb.load(self.root)["trees"][res["id"]]
        self.assertEqual(tree["blockId"], "blk-rich-1")
        self.assertEqual(tree["sessionId"], "sess-rex")
        self.assertEqual(tree["windowId"], "win-rex")

        # Fallback to rex_session when rex output omits session_id.
        res_fb = launcher.launch(
            self.root,
            "worktrees/rich/w2",
            text="task-fb",
            rex_session="sess-fallback",
            agy_bin=str(self.agy),
            rex_bin=str(self.rex),
        )
        tree_fb = wb.load(self.root)["trees"][res_fb["id"]]
        self.assertEqual(tree_fb["blockId"], "blk-123")
        self.assertEqual(tree_fb["sessionId"], "sess-fallback")
        self.assertNotIn("windowId", tree_fb)

        # bind_block failure does not retire the launched employee, keeps strict 4-key contract,
        # and emits a sanitized warning to stderr.
        def _boom(root, emp_id, generation, block_id, **kwargs):
            raise OSError(f"boom {generation} SECRET_TASK_BODY")

        stderr_buf = io.StringIO()
        with mock.patch.object(employees, "bind_block", side_effect=_boom), mock.patch("sys.stderr", stderr_buf):
            res_warn = launcher.launch(
                self.root,
                "worktrees/rich/w3",
                text="SECRET_TASK_BODY",
                agy_bin=str(self.agy),
                rex_bin=str(self.rex),
            )
        self.assertEqual(set(res_warn.keys()), {"id", "cwd", "blockId", "mail"})
        self.assertNotIn("warning", res_warn)
        tree_warn = wb.load(self.root)["trees"][res_warn["id"]]
        self.assertEqual(tree_warn["status"], "registered")
        warn_text = stderr_buf.getvalue()
        self.assertIn("failed to persist blockId", warn_text)
        self.assertNotIn(tree_warn["generation"], warn_text)
        self.assertNotIn("SECRET_TASK_BODY", warn_text)
        self.assertIn("[redacted]", warn_text)

    def test_close_block_all_reasons_and_redaction(self) -> None:
        close_log = self.base / "close.log"
        close_rex = self.bin_dir / "close-rex"
        close_rex.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys, time\n"
            "log = os.environ.get('TEST_CLOSE_LOG')\n"
            "if log:\n"
            "    with open(log, 'w', encoding='utf-8') as fh:\n"
            "        json.dump({'argv': sys.argv[1:]}, fh)\n"
            "mode = os.environ.get('TEST_CLOSE_MODE', 'ok')\n"
            "if mode == 'sleep':\n"
            "    time.sleep(2.0)\n"
            "if mode == 'fail':\n"
            "    gen = os.environ.get('TEST_CLOSE_GEN', '')\n"
            "    sys.stderr.write(f'err {gen} ' + ('x' * 700))\n"
            "    sys.exit(7)\n"
            "if mode == 'badbytes':\n"
            "    sys.stderr.buffer.write(b'bad \\xff\\xfe bytes')\n"
            "    sys.exit(9)\n",
            encoding="utf-8",
        )
        close_rex.chmod(0o700)

        with mock.patch.dict(os.environ, {"TEST_CLOSE_LOG": str(close_log)}):
            # Closed with session_id.
            ok_sid = launcher.close_block("blk-1", session_id="sess-1", rex_bin=str(close_rex))
            self.assertEqual(
                ok_sid,
                {"attempted": True, "closed": True, "blockId": "blk-1", "reason": "closed"},
            )
            self.assertEqual(
                json.loads(close_log.read_text(encoding="utf-8"))["argv"],
                ["block", "close", "-s", "sess-1", "--", "blk-1"],
            )

            # Closed without session_id.
            ok_nosid = launcher.close_block("blk-2", rex_bin=str(close_rex))
            self.assertTrue(ok_nosid["closed"])
            self.assertEqual(
                json.loads(close_log.read_text(encoding="utf-8"))["argv"],
                ["block", "close", "--", "blk-2"],
            )

            # missing_block_id & invalid_block_id.
            for bad_missing in (None, "", "   "):
                r = launcher.close_block(bad_missing, session_id="sess-m", rex_bin=str(close_rex))
                self.assertEqual(r["reason"], "missing_block_id")
                self.assertFalse(r["attempted"])
                self.assertEqual(r["sessionId"], "sess-m")

            for bad_invalid in ("-flag", "blk\0bad", 123):
                r = launcher.close_block(bad_invalid, session_id="sess-i", rex_bin=str(close_rex))
                self.assertEqual(r["reason"], "invalid_block_id")
                self.assertFalse(r["attempted"])
                self.assertEqual(r["sessionId"], "sess-i")

            # rex_not_found.
            r_nf = launcher.close_block("blk-nf", session_id="sess-nf", rex_bin=str(self.base / "no-such-rex"))
            self.assertEqual(r_nf["reason"], "rex_not_found")
            self.assertFalse(r_nf["attempted"])
            self.assertEqual(r_nf["sessionId"], "sess-nf")

            # timeout.
            with mock.patch.dict(os.environ, {"TEST_CLOSE_MODE": "sleep"}):
                r_to = launcher.close_block("blk-to", session_id="sess-to", rex_bin=str(close_rex), timeout=0.1)
            self.assertEqual(r_to["reason"], "timeout")
            self.assertTrue(r_to["attempted"])
            self.assertEqual(r_to["sessionId"], "sess-to")

            # exec_error.
            with mock.patch("subprocess.run", side_effect=OSError("exec denied")):
                r_ex = launcher.close_block("blk-ex", session_id="sess-ex", rex_bin=str(close_rex))
            self.assertEqual(r_ex["reason"], "exec_error")
            self.assertTrue(r_ex["attempted"])
            self.assertEqual(r_ex["sessionId"], "sess-ex")

            # failed with generation redaction and 512-char truncation.
            secret_gen = "a1b2c3d4" * 4
            with mock.patch.dict(os.environ, {"TEST_CLOSE_MODE": "fail", "TEST_CLOSE_GEN": secret_gen}):
                r_fail = launcher.close_block(
                    "blk-fail", session_id="sess-fail", rex_bin=str(close_rex), generation=secret_gen,
                )
            self.assertEqual(r_fail["reason"], "failed")
            self.assertEqual(r_fail["exitCode"], 7)
            self.assertEqual(r_fail["sessionId"], "sess-fail")
            self.assertLessEqual(len(r_fail["error"]), 512)
            self.assertNotIn(secret_gen, r_fail["error"])
            self.assertIn("[redacted]", r_fail["error"])

            # invalid non-UTF-8 bytes in stderr degrade without UnicodeDecodeError.
            with mock.patch.dict(os.environ, {"TEST_CLOSE_MODE": "badbytes"}):
                r_bad = launcher.close_block("blk-bad", session_id="sess-bad", rex_bin=str(close_rex))
            self.assertEqual(r_bad["reason"], "failed")
            self.assertEqual(r_bad["exitCode"], 9)
            self.assertIn("bad", r_bad["error"])
            self.assertIn("\ufffd", r_bad["error"])

    def test_retire_and_close_and_close_retired_block(self) -> None:
        close_log = self.base / "retire-close.log"
        dual_rex = self.bin_dir / "dual-rex"
        dual_rex.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "if sys.argv[1:2] == ['run']:\n"
            "    print(json.dumps({'block_ids': ['blk-live-1'], 'session_id': 'sess-live-1'}))\n"
            "    sys.exit(0)\n"
            "log = os.environ.get('TEST_DUAL_LOG')\n"
            "if log:\n"
            "    with open(log, 'w', encoding='utf-8') as fh:\n"
            "        json.dump({'argv': sys.argv[1:]}, fh)\n"
            "if os.environ.get('TEST_DUAL_FAIL') == '1':\n"
            "    sys.stderr.write('close failed')\n"
            "    sys.exit(5)\n",
            encoding="utf-8",
        )
        dual_rex.chmod(0o700)

        launched = launcher.launch(
            self.root,
            "worktrees/retclose/w1",
            text="pending-task",
            agy_bin=str(self.agy),
            rex_bin=str(dual_rex),
        )
        emp_id = launched["id"]

        # close_retired_block refuses a still-registered employee.
        with self.assertRaisesRegex(ValueError, "retired"):
            launcher.close_retired_block(self.root, emp_id, rex_bin=str(dual_rex))

        # retire_and_close retires, returns pending mail, and closes block.
        with mock.patch.dict(os.environ, {"TEST_DUAL_LOG": str(close_log)}):
            ret = launcher.retire_and_close(self.root, emp_id, rex_bin=str(dual_rex))
        self.assertTrue(ret["retired"])
        self.assertEqual([m["id"] for m in ret["returned"]], [launched["mail"]["id"]])
        self.assertEqual(
            ret["blockClose"],
            {"attempted": True, "closed": True, "blockId": "blk-live-1", "reason": "closed"},
        )
        self.assertEqual(
            json.loads(close_log.read_text(encoding="utf-8"))["argv"],
            ["block", "close", "-s", "sess-live-1", "--", "blk-live-1"],
        )

        # close_retired_block works on retired employee and degrades on failure.
        with mock.patch.dict(os.environ, {"TEST_DUAL_FAIL": "1"}):
            retry = launcher.close_retired_block(self.root, emp_id, rex_bin=str(dual_rex))
        self.assertEqual(retry["id"], emp_id)
        self.assertEqual(retry["blockClose"]["reason"], "failed")
        self.assertEqual(retry["blockClose"]["sessionId"], "sess-live-1")

        # close_retired_block rejects non-secretary env and wrong secretary session.
        with mock.patch.dict(os.environ, {layout.ENV_ID: emp_id}):
            with self.assertRaises(ValueError):
                launcher.close_retired_block(self.root, emp_id, rex_bin=str(dual_rex))
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "wrong-sec"}):
            with self.assertRaises(PermissionError):
                launcher.close_retired_block(self.root, emp_id, rex_bin=str(dual_rex))

        # retire_and_close preserves returned even if ledger read fails after retire.
        launched2 = launcher.launch(
            self.root,
            "worktrees/retclose/w2",
            text="pending-task-2",
            agy_bin=str(self.agy),
            rex_bin=str(dual_rex),
        )
        with mock.patch("workbench.documents", side_effect=OSError("disk glitch")):
            ret2 = launcher.retire_and_close(self.root, launched2["id"], rex_bin=str(dual_rex))
        self.assertTrue(ret2["retired"])
        self.assertEqual([m["id"] for m in ret2["returned"]], [launched2["mail"]["id"]])
        self.assertEqual(ret2["blockClose"]["reason"], "ledger_read_failed")

        # Manual register without blockId -> missing_block_id.
        wt3 = self.desk / "worktrees" / "retclose" / "w3"
        wt3.mkdir(parents=True)
        emp3 = employees.register(self.root, str(wt3))["id"]
        ret3 = launcher.retire_and_close(self.root, emp3, rex_bin=str(dual_rex))
        self.assertTrue(ret3["retired"])
        self.assertEqual(ret3["blockClose"]["reason"], "missing_block_id")


if __name__ == "__main__":
    unittest.main()
