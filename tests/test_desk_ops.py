"""Tests for local snapshots and read-only desk brief (scripts/desk_ops.py)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import desk_ops
import employees
import layout
import workbench as wb


KEY = "github.com/base/app#42"
GEN = "deadbeef" * 4
TID_LIVE = "a" * 64
TID_IDLE = "b" * 64
TID_OLD = "c" * 64


class TestDeskOps(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = str(Path(tmp.name).resolve())
        wb.init(self.root)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        env = mock.patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_view_aggregates_watcher_liveness_without_leaking_secrets(self):
        def seed(s):
            s["trees"][TID_LIVE] = dict(
                id=TID_LIVE, status="registered", generation=GEN,
                path=f"{self.root}/worktrees/{TID_LIVE}",
                error=f"failed for {GEN} at https://secret.example/x",
            )
            s["trees"][TID_IDLE] = dict(id=TID_IDLE, status="registered", generation=GEN)
            s["trees"][TID_OLD] = dict(id=TID_OLD, status="retired", generation=GEN)
            s["messages"].update(
                m1=dict(id="m1", seq=1, to=TID_LIVE, sender="secretary", generation=GEN, text="secret-letter-body", createdAt=10, claimedAt=None),
                m2=dict(id="m2", seq=2, to="secretary", sender=TID_LIVE, generation=GEN, text="secret-reply", createdAt=12, claimedAt=None),
                m3=dict(id="m3", seq=3, to=TID_OLD, sender="secretary", generation=GEN, text="old", createdAt=5, returnedAt=6),
                m4=dict(id="m4", seq=4, to="secretary", sender=TID_OLD, generation=GEN, text="final-report", createdAt=7, claimedAt=None),
            )

        wb.mutate(self.root, seed)
        lock_path = wb.watcher_lock_path(self.root, TID_LIVE, GEN)
        holder = (
            "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); "
            "fcntl.flock(fd, fcntl.LOCK_EX); sys.stdout.write('ok\\n'); sys.stdout.flush(); sys.stdin.read()"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", holder, lock_path],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), "ok")
            brief = desk_ops.view(self.root)
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()

        dumped = json.dumps(brief)
        self.assertNotIn(GEN, dumped)
        self.assertNotIn("secret-letter-body", dumped)
        self.assertNotIn("secret.example", dumped)
        self.assertGreater(brief["asOf"], 0)
        self.assertEqual(brief["warnings"], [])
        self.assertIs(brief["trees"][TID_LIVE]["watcherActive"], True)
        self.assertIs(brief["trees"][TID_IDLE]["watcherActive"], False)
        self.assertNotIn("watcherActive", brief["trees"][TID_OLD])
        self.assertEqual(brief["unclaimed"], {TID_LIVE: 1, "secretary": 2})
        self.assertEqual(brief["mailActivity"][TID_LIVE],
                         {"received": {"createdAt": 10}, "sent": {"createdAt": 12}})
        self.assertEqual(brief["mailActivity"][TID_OLD]["received"]["returnedAt"], 6)

        # Stale view file surfaces as a warning in view().
        (Path(self.root) / ".secretary" / "views.stale").write_bytes(b"stale\n")
        stale_brief = desk_ops.view(self.root)
        self.assertTrue(any("stale" in w.lower() for w in stale_brief["warnings"]))

    def test_record_project_and_pr_redaction_and_error_preservation(self):
        proj = desk_ops.record(self.root, kind="project", id="app", path="/code/app", remotes=["origin"])
        self.assertEqual(proj["project"]["id"], "app")
        self.assertEqual(desk_ops.view(self.root)["projects"]["app"]["remotes"], ["origin"])

        pr = desk_ops.record(
            self.root, kind="pr", key=KEY, state="open",
            title="Fix auth https://internal.invalid/pr/42 ghp_secret123",
            conflict=True,
            checks=[{"name": "ci", "status": "failure"}, {"name": "lint", "status": "success"}],
            reviews=[
                {"id": "r1", "author": "Ada", "kind": "inline", "state": "CHANGES_REQUESTED", "path": "a.py", "line": 9},
                {"id": "r2", "isResolved": True},
            ],
        )
        snap = pr["pr"]
        self.assertEqual(snap["state"], "OPEN")
        self.assertIsNotNone(snap["fetchedAt"])
        self.assertNotIn("internal.invalid", snap["title"])
        self.assertNotIn("ghp_secret123", snap["title"])
        self.assertEqual(snap["checks"], {"failure": 1, "success": 1})
        self.assertEqual((snap["reviewCount"], snap["activeReviewCount"]), (2, 1))
        self.assertIn("开放 1 / 共 1", Path("DASHBOARD.md").read_text())

        # Failed PR observation preserves previous snapshot and redacts credentials.
        failed = desk_ops.record(self.root, kind="pr", key=KEY, error="auth failed bearer supersecret token=abc")
        self.assertEqual(failed["pr"]["fetchedAt"], snap["fetchedAt"])
        self.assertEqual(failed["pr"]["state"], "OPEN")
        self.assertNotIn("supersecret", failed["pr"]["error"])
        self.assertNotIn("abc", failed["pr"]["error"])

        before = wb.load(self.root)
        for bad in (
            dict(kind="unknown"), dict(kind="project", id="", path="/p"),
            dict(kind="pr", key=KEY, error="x", state="OPEN"),
            dict(kind="pr", key=KEY, state="OPEN", conflict=1),
            dict(kind="pr", key=KEY, state="OPEN", checks=[{"name": "ci"}]),
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                desk_ops.record(self.root, **bad)
        self.assertEqual(wb.load(self.root), before)

    def test_record_rejects_employee_env_and_wrong_cwd(self):
        before = wb.load(self.root)
        for var in (layout.ENV_ROOT, layout.ENV_ID, layout.ENV_GENERATION, "AGY_SECRETARY_CUSTOM"):
            with self.subTest(var=var), mock.patch.dict(os.environ, {var: "1"}):
                with self.assertRaises(ValueError):
                    desk_ops.record(self.root, kind="pr", key=KEY, error="no")
        os.chdir("worktrees")
        with self.assertRaises(ValueError):
            desk_ops.record(self.root, kind="project", id="p", path="/p")
        self.assertEqual(wb.load(self.root), before)

    def test_view_exposes_persisted_block_session_and_window_ids(self):
        employees.activate_secretary(self.root, "sec-view")
        wt = Path(self.root) / "worktrees" / "view-block"
        wt.mkdir(parents=True)
        with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": "sec-view"}):
            emp_id = employees.register(self.root, str(wt), agy_bin=sys.executable)["id"]
            gen = wb.load(self.root)["trees"][emp_id]["generation"]
            employees.bind_block(
                self.root,
                emp_id,
                gen,
                "blk-view-1",
                session_id="sess-view-1",
                window_id="win-view-1",
            )
            brief = desk_ops.view(self.root)
        tree = brief["trees"][emp_id]
        self.assertEqual(tree["blockId"], "blk-view-1")
        self.assertEqual(tree["sessionId"], "sess-view-1")
        self.assertEqual(tree["windowId"], "win-view-1")
        self.assertNotIn(gen, json.dumps(brief))


if __name__ == "__main__":
    unittest.main()
