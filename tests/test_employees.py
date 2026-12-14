"""Tests for employee registration, coordinator binding, and secretary sessions."""
from __future__ import annotations

import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / "scripts"))
import employees
import layout
import workbench as wb


def _ledger_ino(root: str) -> int:
    return (Path(root) / ".secretary" / "state" / "ledger.json").stat().st_ino


class TestEmployees(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.agy = self.base / "bin dir" / "agy"
        self.agy.parent.mkdir()
        self.agy.write_text(
            "#!/bin/sh\n"
            'printf "%s\\0" "$PWD" "$ANTIGRAVITY_CONVERSATION_ID" "$AGY_SECRETARY_ROLE" '
            '"$AGY_SECRETARY_ROOT" "$AGY_SECRETARY_ID" "$AGY_SECRETARY_GENERATION" "$@"\n'
        )
        self.agy.chmod(0o700)
        env = mock.patch.dict(os.environ, {"PATH": f"{self.agy.parent}:/usr/bin:/bin"}, clear=True)
        env.start()
        self.addCleanup(env.stop)

        self.desk = self.base / "desk"
        self.desk.mkdir()
        self.root = str(self.desk)
        wb.init(self.root)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        self.wt = self.desk / "worktrees" / "topic" / "app"
        self.wt.mkdir(parents=True)

    def test_register_plain_dir_and_git_worktree_and_argv_contract(self):
        with mock.patch.dict(os.environ, {
            "ANTIGRAVITY_CONVERSATION_ID": "sec-cid",
            "ANTIGRAVITY_ROOT_CONVERSATION_ID": "root-cid",
            "AGY_SECRETARY_ROLE": "secretary",
        }):
            # require_secretary rejects AGY_SECRETARY_* env vars.
            with self.assertRaises(ValueError):
                employees.register(self.root, str(self.wt))

        res = employees.register(
            self.root, str(self.wt), source_repo="github.com/org/repo", ref="refs/heads/feat", sha="abc123",
        )
        emp_id = res["id"]
        self.assertRegex(emp_id, r"^[0-9a-f]{64}$")
        self.assertEqual(res["cwd"], str(self.wt))
        argv = res["argv"]
        self.assertEqual(argv[0], "/usr/bin/env")
        for var in ("ANTIGRAVITY_CONVERSATION_ID", "ANTIGRAVITY_ROOT_CONVERSATION_ID",
                    "ANTIGRAVITY_TRAJECTORY_ID", "ANTIGRAVITY_SOURCE_METADATA",
                    "ANTIGRAVITY_AGENT", "AGY_SECRETARY_ROLE"):
            idx = argv.index(var)
            self.assertEqual(argv[idx - 1], "-u")
        self.assertNotIn("--mode", argv)
        self.assertNotIn("auto", argv)
        self.assertEqual(argv[-2], "-i")
        prompt = argv[-1]
        self.assertIn(json.dumps(str(PACKAGE / "skills/secretary/references/employee.md")), prompt)
        self.assertIn(shlex.quote(str(PACKAGE / "scripts/secretaryctl.py")), prompt)
        self.assertIn("mail claim", prompt)
        self.assertNotIn("refs/heads/feat", prompt)

        # Execute the generated argv directly under dirty parent env to verify scrubbing.
        dirty = dict(os.environ, ANTIGRAVITY_CONVERSATION_ID="leak", AGY_SECRETARY_ROLE="secretary")
        out = subprocess.check_output(argv, cwd=res["cwd"], env=dirty).decode().split("\0")
        tree = wb.load(self.root)["trees"][emp_id]
        self.assertEqual(tree["relPath"], "worktrees/topic/app")
        self.assertEqual(out[:8], [str(self.wt), "", "", self.root, emp_id, tree["generation"], "-i", prompt])
        self.assertIn("worktrees/topic/app", (self.desk / "EMPLOYEES.md").read_text())

        # Real git worktree + custom agy_args & agy_bin.
        repo = self.base / "src-repo"
        repo.mkdir()
        git_env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@t",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@t")
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=git_env)
        (repo / "README.md").write_text("hi\n")
        subprocess.run(["git", "add", "."], cwd=repo, check=True, env=git_env)
        subprocess.run(["git", "commit", "-qm", "init"], cwd=repo, check=True, env=git_env)
        git_wt = self.desk / "worktrees" / "git-wt"
        subprocess.run(["git", "worktree", "add", "-q", "-b", "wt1", str(git_wt)], cwd=repo, check=True, env=git_env)
        res2 = employees.register(self.root, str(git_wt), agy_args=["--mode", "auto"], agy_bin=str(self.agy))
        self.assertEqual(res2["argv"][-4:-2], ["--mode", "auto"])

        # Missing agy binary fails cleanly.
        with mock.patch.dict(os.environ, {"PATH": "/nonexistent"}):
            with self.assertRaises(ValueError):
                employees.register(self.root, str(self.wt), replace=emp_id)

    def test_worktrees_boundaries_symlinks_and_apfs_case_alias(self):
        outside = self.base / "outside"
        outside.mkdir()
        sym_parent = self.desk / "worktrees" / "sym-parent"
        sym_parent.symlink_to(self.wt.parent)
        sym_leaf = self.desk / "worktrees" / "sym-leaf"
        sym_leaf.symlink_to(outside)
        regular_file = self.wt / "file.txt"
        regular_file.write_text("x")

        for bad in (
            self.root,
            str(self.desk / ".secretary"),
            str(self.desk / "worktrees"),
            str(outside),
            str(sym_parent / "app"),
            str(sym_leaf),
            str(regular_file),
            "worktrees/topic/app",
            str(self.wt) + "/",
            str(self.wt) + "/.",
            str(self.wt) + "/../app",
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                employees.register(self.root, bad)

        employees.register(self.root, str(self.wt))
        # APFS case-insensitive alias (or same-inode path) must be rejected as duplicate.
        alias = self.desk / "worktrees" / "topic" / "APP"
        if alias.exists() and os.path.samefile(alias, self.wt):
            with self.assertRaises(ValueError):
                employees.register(self.root, str(alias))

    def test_replace_and_retire_return_tasks_but_preserve_reports_to_secretary(self):
        old_id = employees.register(self.root, str(self.wt))["id"]
        old_gen = wb.load(self.root)["trees"][old_id]["generation"]
        other_wt = self.desk / "worktrees" / "other"
        other_wt.mkdir()

        # Cannot replace an employee using a different directory.
        with self.assertRaises(ValueError):
            employees.register(self.root, str(other_wt), replace=old_id)

        def seed(state):
            state["messages"]["t_pending"] = dict(
                id="t_pending", seq=1, sender="secretary", to=old_id, generation=old_gen,
                text="do work", createdAt=1.0, notifiedAt=None, claimedAt=None, returnedAt=None,
            )
            state["messages"]["t_claimed"] = dict(
                id="t_claimed", seq=2, sender="secretary", to=old_id, generation=old_gen,
                text="already claimed", createdAt=2.0, notifiedAt=2.0, claimedAt=3.0, returnedAt=None,
            )
            state["messages"]["r_pending"] = dict(
                id="r_pending", seq=3, sender=old_id, to="secretary", generation=old_gen,
                text="final report", createdAt=4.0, notifiedAt=None, claimedAt=None, returnedAt=None,
            )

        wb.mutate(self.root, seed)
        new_id = employees.register(self.root, str(self.wt), replace=old_id)["id"]
        state = wb.load(self.root)
        self.assertEqual(state["trees"][old_id]["status"], "retired")
        self.assertEqual(state["trees"][new_id]["status"], "registered")
        self.assertIsNotNone(state["messages"]["t_pending"]["returnedAt"])
        self.assertIsNone(state["messages"]["t_claimed"]["returnedAt"])
        self.assertIsNone(state["messages"]["r_pending"]["returnedAt"])

        # Retire works even after the worktree directory is deleted.
        self.wt.rmdir()
        ret = employees.retire(self.root, new_id)
        self.assertTrue(ret["retired"])
        self.assertFalse(employees.registered(wb.load(self.root)["trees"][new_id]))
        with self.assertRaises(ValueError):
            employees.retire(self.root, new_id)

    def test_bind_coordinator_verifies_first_and_blocks_hijack(self):
        emp_id = employees.register(self.root, str(self.wt))["id"]
        gen = wb.load(self.root)["trees"][emp_id]["generation"]
        other_wt = self.desk / "worktrees" / "wrong"
        other_wt.mkdir()

        before_ino = _ledger_ino(self.root)
        with self.assertRaises(PermissionError):
            employees.bind_coordinator(self.root, emp_id, "0" * 32, str(self.wt), "cid-1")
        with self.assertRaises(PermissionError):
            employees.bind_coordinator(self.root, emp_id, gen, str(other_wt), "cid-1")
        self.assertEqual(_ledger_ino(self.root), before_ino)

        bound = employees.bind_coordinator(self.root, emp_id, gen, str(self.wt), "cid-1")
        self.assertEqual(bound, {"id": emp_id, "conversationId": "cid-1", "bound": True})
        after_bind_ino = _ledger_ino(self.root)

        # Idempotent rebind with same CID must not rewrite ledger.
        again = employees.bind_coordinator(self.root, emp_id, gen, str(self.wt), "cid-1")
        self.assertEqual(again, {"id": emp_id, "conversationId": "cid-1", "bound": False})
        self.assertEqual(_ledger_ino(self.root), after_bind_ino)

        # Subagent / another conversation cannot hijack the binding.
        with self.assertRaises(PermissionError):
            employees.bind_coordinator(self.root, emp_id, gen, str(self.wt), "cid-subagent")
        self.assertEqual(_ledger_ino(self.root), after_bind_ino)

    def test_secretary_session_single_active_lifecycle(self):
        self.assertIsNone(employees.current_secretary_session(self.root))
        s1 = employees.activate_secretary(self.root, "sec-1")
        self.assertEqual(s1["conversationId"], "sec-1")
        self.assertRegex(s1["generation"], r"^[0-9a-f]{32}$")
        ino1 = _ledger_ino(self.root)

        # Idempotent same-CID activation does not rewrite ledger.
        self.assertEqual(employees.activate_secretary(self.root, "sec-1"), s1)
        self.assertEqual(_ledger_ino(self.root), ino1)

        # Takeover rotates generation.
        s2 = employees.activate_secretary(self.root, "sec-2")
        self.assertEqual(s2["conversationId"], "sec-2")
        self.assertNotEqual(s2["generation"], s1["generation"])
        ino2 = _ledger_ino(self.root)

        # Mismatched deactivate is a no-op and does not rewrite ledger.
        self.assertEqual(employees.deactivate_secretary(self.root, "sec-1"), {"deactivated": False})
        self.assertEqual(_ledger_ino(self.root), ino2)
        self.assertEqual(employees.current_secretary_session(self.root), s2)

        # Matching deactivate clears session.
        self.assertEqual(employees.deactivate_secretary(self.root, "sec-2")["deactivated"], True)
        self.assertIsNone(employees.current_secretary_session(self.root))


if __name__ == "__main__":
    unittest.main()
