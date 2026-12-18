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
        expected_home = Path.home()
        expected_native_swarm = expected_home / ".gemini" / "antigravity-cli" / "builtin" / "skills" / "native_swarm" / "SKILL.md"
        expected_swarm_addon = expected_home / ".gemini" / "config" / "plugins" / "agy-fleet" / "rules" / "swarm-addon.md"
        self.assertIn(json.dumps(str(PACKAGE / "skills/secretary/references/employee.md")), prompt)
        self.assertIn(json.dumps(str(expected_native_swarm)), prompt)
        self.assertIn(json.dumps(str(expected_swarm_addon)), prompt)
        self.assertIn(f"python3 -B {shlex.quote(str(PACKAGE / 'scripts/secretaryctl.py'))} mail claim", prompt)
        self.assertIn("/swarm", prompt)
        self.assertFalse(prompt.lstrip().startswith("/"))
        self.assertIn("Swarm Coordinator", prompt)
        self.assertIn("mail watch", prompt)
        self.assertIn("worktree", prompt)
        self.assertIn("git push", prompt)
        self.assertNotIn("Explicitly enter", prompt)
        self.assertIn("请显式进入 /swarm 协调模式", prompt)
        self.assertNotIn("refs/heads/feat", prompt)

        expected_settings = json.dumps({"trustedWorkspaces": [os.path.realpath(str(self.wt))]}, separators=(",", ":"))
        agy_idx = argv.index(str(self.agy))
        self.assertEqual(argv[agy_idx + 1:agy_idx + 3], ["--settings", expected_settings])

        # Execute the generated argv directly under dirty parent env to verify scrubbing.
        dirty = dict(os.environ, ANTIGRAVITY_CONVERSATION_ID="leak", AGY_SECRETARY_ROLE="secretary")
        out = subprocess.check_output(argv, cwd=res["cwd"], env=dirty).decode().split("\0")
        tree = wb.load(self.root)["trees"][emp_id]
        self.assertEqual(tree["relPath"], "worktrees/topic/app")
        self.assertEqual(
            out[:10],
            [str(self.wt), "", "", self.root, emp_id, tree["generation"], "--settings", expected_settings, "-i", prompt],
        )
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

    def test_register_isolated_home_expands_swarm_paths_without_requiring_files(self):
        fake_home = self.base / "isolated home"
        fake_home.mkdir()
        self.assertFalse((fake_home / ".gemini").exists())
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
            res = employees.register(self.root, str(self.wt))
        argv = res["argv"]
        self.assertEqual(argv[-2], "-i")
        prompt = argv[-1]
        expected_native_swarm = fake_home / ".gemini" / "antigravity-cli" / "builtin" / "skills" / "native_swarm" / "SKILL.md"
        expected_swarm_addon = fake_home / ".gemini" / "config" / "plugins" / "agy-fleet" / "rules" / "swarm-addon.md"
        self.assertIn(json.dumps(str(expected_native_swarm)), prompt)
        self.assertIn(json.dumps(str(expected_swarm_addon)), prompt)
        self.assertIn("/swarm", prompt)
        self.assertFalse(prompt.lstrip().startswith("/"))

    def test_settings_trusted_workspaces_injection_and_merge(self):
        real_wt = os.path.realpath(str(self.wt))
        extra1 = self.base / "extra1"
        extra1.mkdir()
        extra2 = self.base / "extra2"
        extra2.mkdir()
        sym_extra1 = self.base / "sym-extra1"
        sym_extra1.symlink_to(extra1)

        # --add-dir and --add-dir= paths are resolved via realpath and deduplicated into trustedWorkspaces.
        res1 = employees.register(
            self.root,
            str(self.wt),
            agy_args=["--add-dir", str(sym_extra1), f"--add-dir={extra2}", "--add-dir", str(extra1)],
        )
        argv1 = res1["argv"]
        self.assertEqual(argv1.count("--settings"), 1)
        idx1 = argv1.index("--settings")
        self.assertLess(argv1.index(str(self.agy)), idx1)
        self.assertLess(idx1, argv1.index("-i"))
        self.assertEqual(
            json.loads(argv1[idx1 + 1]),
            {"trustedWorkspaces": [real_wt, os.path.realpath(str(extra1)), os.path.realpath(str(extra2))]},
        )

        # Existing --settings <json> is merged in place, preserving other keys and avoiding duplicates.
        res2 = employees.register(
            self.root,
            str(self.wt),
            replace=res1["id"],
            agy_args=[
                "--mode", "auto",
                "--settings", json.dumps({"theme": "dark", "trustedWorkspaces": ["/existing", real_wt]}),
                "--add-dir", str(sym_extra1),
            ],
        )
        argv2 = res2["argv"]
        self.assertEqual(sum(1 for a in argv2 if a == "--settings" or a.startswith("--settings=")), 1)
        idx2 = argv2.index("--settings")
        self.assertEqual(argv2[idx2 - 2:idx2], ["--mode", "auto"])
        self.assertEqual(
            json.loads(argv2[idx2 + 1]),
            {"theme": "dark", "trustedWorkspaces": ["/existing", real_wt, os.path.realpath(str(extra1))]},
        )

        # Existing --settings=<json> is normalized to single --settings <compact_json> and preserves other keys.
        res3 = employees.register(
            self.root,
            str(self.wt),
            replace=res2["id"],
            agy_args=[f"--settings={json.dumps({'model': 'pro'})}", f"--add-dir={extra2}"],
        )
        argv3 = res3["argv"]
        self.assertEqual(sum(1 for a in argv3 if a == "--settings" or a.startswith("--settings=")), 1)
        idx3 = argv3.index("--settings")
        self.assertEqual(
            argv3[idx3 + 1],
            json.dumps({"model": "pro", "trustedWorkspaces": [real_wt, os.path.realpath(str(extra2))]}, separators=(",", ":")),
        )

        # Relative --add-dir / --add-dir= paths resolve against worktree_path (not secretary cwd).
        shared_dir = self.wt.parent / "shared"
        shared_dir.mkdir()
        sub_dir = self.wt / "sub"
        sub_dir.mkdir()
        self.assertEqual(os.path.realpath(os.getcwd()), os.path.realpath(self.root))
        res_rel = employees.register(
            self.root,
            str(self.wt),
            replace=res3["id"],
            agy_args=["--add-dir", "../shared", "--add-dir=./sub", "--add-dir", str(extra1)],
        )
        argv_rel = res_rel["argv"]
        idx_rel = argv_rel.index("--settings")
        self.assertEqual(
            json.loads(argv_rel[idx_rel + 1]),
            {
                "trustedWorkspaces": [
                    real_wt,
                    os.path.realpath(str(shared_dir)),
                    os.path.realpath(str(sub_dir)),
                    os.path.realpath(str(extra1)),
                ]
            },
        )

        # Standalone '--' is rejected.
        for sep_args in (["--"], ["--mode", "auto", "--", "--settings", "{}"]):
            with self.subTest(sep_args=sep_args), self.assertRaisesRegex(ValueError, "Standalone '--' is not allowed"):
                employees.register(self.root, str(self.wt), replace=res_rel["id"], agy_args=sep_args)

        # Invalid --settings JSON explicitly states file paths are not supported.
        for bad_json_args in (
            ["--settings", "/tmp/settings.json"],
            ["--settings=/tmp/settings.json"],
            ["--settings", "{not-json"],
            ["--settings=not-json"],
        ):
            with self.subTest(bad_json_args=bad_json_args), self.assertRaisesRegex(
                ValueError, r"file paths are not supported"
            ):
                employees.register(self.root, str(self.wt), replace=res_rel["id"], agy_args=bad_json_args)

        # Non-dict JSON, bad trustedWorkspaces type, duplicate --settings/--settings=, or missing values raise ValueError.
        for bad_args in (
            ["--settings", "[]"],
            ["--settings", '{"trustedWorkspaces": "not-a-list"}'],
            ["--settings", '{"trustedWorkspaces": [123]}'],
            ["--settings", '{"trustedWorkspaces": null}'],
            ["--settings"],
            ["--settings", "{}", "--settings", "{}"],
            ["--settings", "{}", "--settings={}"],
            ["--settings={}", "--settings", "{}"],
            ["--settings={}", "--settings={}"],
            ["--add-dir"],
            ["--add-dir="],
        ):
            with self.subTest(bad_args=bad_args), self.assertRaises(ValueError):
                employees.register(self.root, str(self.wt), replace=res_rel["id"], agy_args=bad_args)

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

    def test_deactivate_secretary_paused_and_clear_semantics(self):
        employees.activate_secretary(self.root, "sec-p")
        # Mismatched paused deactivate is a no-op.
        self.assertEqual(employees.deactivate_secretary(self.root, "sec-other", paused=True), {"deactivated": False})
        self.assertEqual(employees.current_secretary_session(self.root)["conversationId"], "sec-p")
        self.assertIsNone(wb.load(self.root).get("secretaryPaused"))

        # Matching paused deactivate clears session and records secretaryPaused.
        res = employees.deactivate_secretary(self.root, "sec-p", paused=True)
        self.assertEqual(res, {"deactivated": True, "paused": True, "conversationId": "sec-p"})
        self.assertIsNone(employees.current_secretary_session(self.root))
        paused_rec = wb.load(self.root).get("secretaryPaused")
        self.assertIsInstance(paused_rec, dict)
        self.assertEqual(paused_rec["conversationId"], "sec-p")
        self.assertIsInstance(paused_rec["pausedAt"], float)

        # Repeated paused deactivate while already paused is a no-op and preserves secretaryPaused.
        self.assertEqual(employees.deactivate_secretary(self.root, "sec-p", paused=True), {"deactivated": False})
        self.assertEqual(wb.load(self.root).get("secretaryPaused"), paused_rec)

        # Non-paused deactivate while paused clears secretaryPaused and keeps deactivated=False.
        clear_res = employees.deactivate_secretary(self.root, "sec-any", paused=False)
        self.assertEqual(clear_res, {"deactivated": False, "clearedPaused": True})
        self.assertIsNone(wb.load(self.root).get("secretaryPaused"))

        # Calling deactivate again when both are already absent returns {"deactivated": False}.
        self.assertEqual(employees.deactivate_secretary(self.root, "sec-any"), {"deactivated": False})

        # Activating (including same-session re-entry) clears any stale secretaryPaused.
        employees.activate_secretary(self.root, "sec-re")
        wb.mutate(self.root, lambda s: s.update(secretaryPaused={"conversationId": "old", "pausedAt": 1.0}))
        employees.activate_secretary(self.root, "sec-re")
        self.assertIsNone(wb.load(self.root).get("secretaryPaused"))

        # Taken-over session: mismatched non-paused deactivate leaves both session and paused untouched.
        wb.mutate(self.root, lambda s: s.update(secretaryPaused={"conversationId": "stale", "pausedAt": 2.0}))
        self.assertEqual(employees.deactivate_secretary(self.root, "sec-wrong"), {"deactivated": False})
        self.assertEqual(employees.current_secretary_session(self.root)["conversationId"], "sec-re")
        self.assertIsNotNone(wb.load(self.root).get("secretaryPaused"))

    def test_apply_activate_secretary_and_no_publish_views(self):
        state = {"schemaVersion": layout.SCHEMA_VERSION, "projects": {}, "prs": {}, "trees": {}, "messages": {}, "secretarySession": None}
        s1 = employees.apply_activate_secretary(state, "sec-a")
        self.assertEqual(s1["conversationId"], "sec-a")
        self.assertEqual(state["secretarySession"], s1)
        self.assertEqual(employees.apply_activate_secretary(state, "sec-a"), s1)
        s2 = employees.apply_activate_secretary(state, "sec-b")
        self.assertEqual(s2["conversationId"], "sec-b")
        self.assertNotEqual(s2["generation"], s1["generation"])

        emp_id = employees.register(self.root, str(self.wt))["id"]
        gen = wb.load(self.root)["trees"][emp_id]["generation"]
        with mock.patch.object(wb, "publish_views", wraps=wb.publish_views) as pub:
            employees.activate_secretary(self.root, "sec-1")
            employees.bind_coordinator(self.root, emp_id, gen, str(self.wt), "cid-1")
            employees.deactivate_secretary(self.root, "sec-1")
            self.assertEqual(pub.call_count, 0)

    def test_bind_coordinator_already_bound_does_not_take_lock_ex(self):
        emp_id = employees.register(self.root, str(self.wt))["id"]
        gen = wb.load(self.root)["trees"][emp_id]["generation"]
        employees.bind_coordinator(self.root, emp_id, gen, str(self.wt), "cid-1")

        holder = (
            "import fcntl, os, select, sys; fd = os.open(sys.argv[1], os.O_RDONLY); "
            "fcntl.flock(fd, fcntl.LOCK_SH); sys.stdout.write('locked\\n'); sys.stdout.flush(); "
            "select.select([sys.stdin], [], [], 5.0)"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", holder, self.root],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), "locked")
            with mock.patch.object(wb, "mutate", wraps=wb.mutate) as mut:
                res = employees.bind_coordinator(self.root, emp_id, gen, str(self.wt), "cid-1")
                self.assertEqual(mut.call_count, 0)
            self.assertEqual(res, {"id": emp_id, "conversationId": "cid-1", "bound": False})
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()

    def test_expand_agy_args_and_register_auto_flag(self):
        self.assertEqual(employees.expand_agy_args(None), [])
        self.assertEqual(employees.expand_agy_args(["--add-dir", "/tmp"]), ["--add-dir", "/tmp"])
        self.assertEqual(employees.expand_agy_args(["--add-dir", "/tmp"], auto=True), ["--add-dir", "/tmp", "--mode", "auto"])

        for conflict in (["--mode", "auto"], ["--mode", "manual"], ["--mode=auto"], ["--add-dir", "/tmp", "--mode=manual"]):
            with self.subTest(conflict=conflict), self.assertRaisesRegex(ValueError, "--mode"):
                employees.expand_agy_args(conflict, auto=True)
            with self.subTest(conflict=conflict), self.assertRaisesRegex(ValueError, "--mode"):
                employees.register(self.root, str(self.wt), agy_args=conflict, auto=True)

        res = employees.register(self.root, str(self.wt), auto=True)
        self.assertEqual(res["argv"][-4:-2], ["--mode", "auto"])

    def test_apply_register_and_bootstrap_shortcut_prompt(self):
        state = {
            "schemaVersion": layout.SCHEMA_VERSION,
            "projects": {},
            "prs": {},
            "trees": {},
            "messages": {},
            "secretarySession": None,
        }
        res = employees.apply_register(
            state,
            self.root,
            str(self.wt),
            source_repo="org/app",
            ref="main",
            sha="deadbeef",
            auto=True,
            now=123.5,
        )
        emp_id = res["id"]
        self.assertRegex(emp_id, r"^[0-9a-f]{64}$")
        self.assertEqual(state["trees"][emp_id]["registeredAt"], 123.5)
        self.assertEqual(state["trees"][emp_id]["sourceRepo"], "org/app")
        self.assertEqual(res["argv"][-4:-2], ["--mode", "auto"])
        prompt = res["argv"][-1]
        self.assertIn("/swarm", prompt)
        self.assertFalse(prompt.lstrip().startswith("/"))
        self.assertIn("[AGY_SECRETARY_EMPLOYEE_BOOTSTRAP]", prompt)
        self.assertIn("[AGY_FLEET_SWARM_BOOTSTRAP]", prompt)
        self.assertNotIn("[/AGY_SECRETARY_EMPLOYEE_BOOTSTRAP]", prompt)
        self.assertNotIn("[/AGY_FLEET_SWARM_BOOTSTRAP]", prompt)
        self.assertIn("mail claim", prompt)
        self.assertTrue(callable(employees.check_bind_target))
        self.assertIs(employees._check_bind_target, employees.check_bind_target)

    def test_bind_block_persist_idempotent_conflict_auth_and_retired(self):
        emp_id = employees.register(self.root, str(self.wt))["id"]
        gen = wb.load(self.root)["trees"][emp_id]["generation"]

        with mock.patch("workbench.publish_views", wraps=wb.publish_views) as m_pub:
            res = employees.bind_block(
                self.root,
                emp_id,
                gen,
                " blk-1 ",
                session_id=" sess-1 ",
                window_id=" win-1 ",
            )
            self.assertEqual(m_pub.call_count, 0)
        self.assertEqual(
            res,
            {"id": emp_id, "blockId": "blk-1", "sessionId": "sess-1", "windowId": "win-1", "bound": True},
        )
        tree = wb.load(self.root)["trees"][emp_id]
        self.assertEqual(tree["blockId"], "blk-1")
        self.assertEqual(tree["sessionId"], "sess-1")
        self.assertEqual(tree["windowId"], "win-1")

        # Idempotent repeat does not rewrite ledger.
        ino_before = _ledger_ino(self.root)
        res_same = employees.bind_block(
            self.root, emp_id, gen, "blk-1", session_id="sess-1", window_id="win-1",
        )
        self.assertFalse(res_same["bound"])
        self.assertEqual(_ledger_ino(self.root), ino_before)
        res_partial = employees.bind_block(self.root, emp_id, gen, "blk-1")
        self.assertFalse(res_partial["bound"])
        self.assertEqual(_ledger_ino(self.root), ino_before)

        # Conflicting values raise ValueError without rewriting ledger.
        for kwargs in (
            dict(block_id="blk-other"),
            dict(block_id="blk-1", session_id="sess-other"),
            dict(block_id="blk-1", window_id="win-other"),
        ):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                employees.bind_block(self.root, emp_id, gen, **kwargs)
        self.assertEqual(_ledger_ino(self.root), ino_before)

        # Invalid arguments and unknown employee/generation mismatch raise ValueError.
        for args, kwargs in (
            (("bad-id", gen, "blk-2"), {}),
            ((emp_id, "bad-gen", "blk-2"), {}),
            ((emp_id, "0" * 32, "blk-2"), {}),
            (("f" * 64, gen, "blk-2"), {}),
            ((emp_id, gen, ""), {}),
            ((emp_id, gen, "   "), {}),
            ((emp_id, gen, "-flag"), {}),
            ((emp_id, gen, "blk\0bad"), {}),
            ((emp_id, gen, "blk-1"), {"session_id": ""}),
            ((emp_id, gen, "blk-1"), {"session_id": "-s"}),
            ((emp_id, gen, "blk-1"), {"session_id": "s\0x"}),
            ((emp_id, gen, "blk-1"), {"window_id": ""}),
            ((emp_id, gen, "blk-1"), {"window_id": "-w"}),
            ((emp_id, gen, "blk-1"), {"window_id": "w\0x"}),
        ):
            with self.subTest(args=args, kwargs=kwargs), self.assertRaises(ValueError):
                employees.bind_block(self.root, *args, **kwargs)

        # Employee environment is rejected by require_secretary.
        with mock.patch.dict(os.environ, {layout.ENV_ID: emp_id}):
            with self.assertRaises(ValueError):
                employees.bind_block(self.root, emp_id, gen, "blk-1")

        # Allowed after employee is retired and even after secretary session rotates.
        wt2 = self.desk / "worktrees" / "retired-bind"
        wt2.mkdir(parents=True)
        emp2 = employees.register(self.root, str(wt2))["id"]
        gen2 = wb.load(self.root)["trees"][emp2]["generation"]
        employees.retire(self.root, emp2)
        employees.activate_secretary(self.root, "other-sec-cid")
        res2 = employees.bind_block(self.root, emp2, gen2, "blk-retired", session_id="sess-r")
        self.assertTrue(res2["bound"])
        tree2 = wb.load(self.root)["trees"][emp2]
        self.assertEqual(tree2["status"], "retired")
        self.assertEqual(tree2["blockId"], "blk-retired")
        self.assertEqual(tree2["sessionId"], "sess-r")


if __name__ == "__main__":
    unittest.main()
