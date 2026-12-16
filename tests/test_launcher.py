"""Tests for scripts/launcher.py."""
from __future__ import annotations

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
            grant="GRANT_SECRET_1",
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
        for secret in ("TASK_SECRET_1", "GRANT_SECRET_1", "argv", "generation"):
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
            self.assertEqual(m_mutate.call_count, 1)
            self.assertEqual(m_pub.call_count, 1)
        self.assertNotEqual(ledger.stat().st_ino, ino_before)

        second = launcher.launch(
            self.root,
            str(wt),
            text="replacement task",
            replace=first["id"],
            agy_bin=str(self.agy),
            rex_bin=str(self.rex),
        )
        self.assertNotEqual(second["id"], first["id"])
        state = wb.load(self.root)
        self.assertEqual(state["trees"][first["id"]]["status"], "retired")
        self.assertEqual(state["trees"][second["id"]]["status"], "registered")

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
            "sys.stderr.write(f'boom gen={gen} grant=TOP_SECRET_GRANT text=TOP_SECRET_TEXT')\n"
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
                grant="TOP_SECRET_GRANT",
                agy_bin=str(self.agy),
                rex_bin=str(bad_rex),
            )
        msg = str(ctx.exception)
        self.assertIn("retired", msg)
        self.assertIn("cleaned", msg)
        self.assertNotIn("TOP_SECRET_GRANT", msg)
        self.assertNotIn("TOP_SECRET_TEXT", msg)
        self.assertNotIn("-i", msg)
        self.assertFalse(target.exists())
        self.assertFalse((self.desk / "worktrees" / "fail-grp").exists())
        trees = wb.load(self.root)["trees"]
        self.assertTrue(all(t["status"] == "retired" for t in trees.values()))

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


if __name__ == "__main__":
    unittest.main()
