"""Tests for the v3 atomic workbench kernel (scripts/workbench.py)."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import layout
import workbench as wb


GEN32 = "a" * 32
EMP64 = "b" * 64


class TestWorkbench(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.desk = self.base / "desk"
        self.desk.mkdir()
        self.root = str(self.desk)
        self.code = self.base / "code"
        self.code.mkdir()
        self.sec = self.desk / ".secretary"
        self.cfg = self.sec / "workbench.json"
        self.ledger = self.sec / "state" / "ledger.json"

    def test_probe_missing_legacy_and_ready(self):
        self.assertEqual(wb.probe(self.root), "missing")
        for fn in (wb.load, wb.config, lambda r: wb.mutate(r, lambda s: s.clear())):
            with self.assertRaises(ValueError):
                fn(self.root)
        self.assertEqual(list(self.desk.iterdir()), [])

        # Legacy v1 and v2 desks are never opened, migrated, or modified.
        self.sec.mkdir()
        self.ledger.parent.mkdir(mode=0o700)
        self.ledger.write_bytes(b"legacy-unreadable-payload")
        for ver in (1, 2):
            self.sec.chmod(0o755 if ver == 1 else 0o700)
            self.cfg.write_text(json.dumps({"schemaVersion": ver, "roots": []}))
            self.cfg.chmod(0o644 if ver == 1 else 0o600)
            before = {p: (p.stat().st_mode, p.read_bytes() if p.is_file() else None)
                      for p in self.desk.rglob("*")}
            with self.subTest(version=ver):
                self.assertEqual(wb.probe(self.root), "legacy")
                for action in (wb.config, wb.load, wb.init, lambda r: wb.mutate(r, lambda s: None)):
                    with self.assertRaisesRegex(ValueError, "new workbench"):
                        action(self.root)
                after = {p: (p.stat().st_mode, p.read_bytes() if p.is_file() else None)
                         for p in self.desk.rglob("*")}
                self.assertEqual(after, before)

    def test_init_rejects_git_nonempty_and_symlinks(self):
        with self.assertRaises(ValueError):
            wb.init("relative")
        alias = self.base / "alias"
        alias.symlink_to(self.desk)
        with self.assertRaises(ValueError):
            wb.init(str(alias))

        for marker in (self.desk / "README", self.base / ".git", self.desk / ".git"):
            marker.touch()
            with self.assertRaises(ValueError):
                wb.init(self.root)
            self.assertFalse(self.sec.exists())
            marker.unlink()

        (self.base / ".git").symlink_to(self.base / "absent")
        with self.assertRaises(ValueError):
            wb.init(self.root)
        self.assertFalse(self.sec.exists())
        (self.base / ".git").unlink()

        for bad_roots in ("not-a-list", [123], ["relative"], [str(self.code / "missing")]):
            with self.subTest(bad_roots=bad_roots), self.assertRaises(ValueError):
                wb.init(self.root, bad_roots)
            self.assertFalse(self.sec.exists())

    def test_init_layout_permissions_idempotency_and_no_notify_seq(self):
        (self.desk / ".DS_Store").touch()
        code_alias = self.base / "code-alias"
        code_alias.symlink_to(self.code)
        cfg = wb.init(self.root, [str(code_alias), str(self.code)])
        self.assertEqual(cfg, {"schemaVersion": layout.SCHEMA_VERSION, "roots": [str(self.code)]})
        self.assertEqual(wb.probe(self.root), "ready")
        self.assertEqual(wb.load(self.root), {
            "schemaVersion": layout.SCHEMA_VERSION, "projects": {}, "prs": {},
            "trees": {}, "messages": {}, "secretarySession": None,
        })
        self.assertFalse((self.sec / "state" / "notify.seq").exists())
        self.assertTrue((self.sec / "watchers").is_dir())

        for d in (self.sec, self.sec / "state", self.sec / "watchers",
                  *(self.desk / name for name in layout.FIXED_DIRS)):
            self.assertEqual(stat.S_IMODE(d.stat().st_mode), 0o700, d)
        for f in (self.cfg, self.ledger, self.desk / "DASHBOARD.md",
                  self.desk / "TASKS.md", self.desk / "EMPLOYEES.md", self.desk / layout.PR_INDEX):
            self.assertEqual(stat.S_IMODE(f.stat().st_mode), 0o600, f)

        # Re-init is a read-only no-op (even if activate_conversation_id is passed).
        ino_before = self.ledger.stat().st_ino
        self.assertEqual(wb.init(self.root, [], activate_conversation_id="sec-late"), cfg)
        self.assertEqual(self.ledger.stat().st_ino, ino_before)
        self.assertIsNone(wb.load(self.root)["secretarySession"])

    def test_init_atomic_activate_conversation_id(self):
        for bad_cid in ("", "   ", " padded ", "bad\0cid", 123):
            with self.subTest(bad_cid=bad_cid), self.assertRaises(ValueError):
                wb.init(self.root, activate_conversation_id=bad_cid)
            self.assertFalse(self.sec.exists())

        cfg = wb.init(self.root, [str(self.code)], activate_conversation_id="conv-init-1")
        self.assertEqual(cfg, {"schemaVersion": layout.SCHEMA_VERSION, "roots": [str(self.code)]})
        session = wb.load(self.root)["secretarySession"]
        assert isinstance(session, dict)
        self.assertEqual(session["conversationId"], "conv-init-1")
        self.assertRegex(session["generation"], r"^[0-9a-f]{32}$")
        self.assertIsInstance(session["activatedAt"], float)

        # Re-init on an existing v3 desk stays a pure read-only no-op and keeps the existing session.
        ino_active = self.ledger.stat().st_ino
        self.assertEqual(wb.init(self.root, activate_conversation_id="conv-hijack"), cfg)
        self.assertEqual(self.ledger.stat().st_ino, ino_active)
        self.assertEqual(wb.load(self.root)["secretarySession"], session)

        # After clearing secretarySession (e.g., /secretary off), re-init still stays a pure read-only no-op.
        wb.mutate(self.root, lambda s: s.update(secretarySession=None))
        ino_cleared = self.ledger.stat().st_ino
        self.assertEqual(wb.init(self.root, activate_conversation_id="conv-reopen"), cfg)
        self.assertEqual(self.ledger.stat().st_ino, ino_cleared)
        self.assertIsNone(wb.load(self.root)["secretarySession"])

    def test_noop_transaction_suppresses_ledger_replace(self):
        wb.init(self.root)
        wb.mutate(
            self.root,
            lambda s: s["messages"].update(
                m1={
                    "id": "m1", "seq": 1, "sender": EMP64, "to": "secretary",
                    "generation": GEN32, "text": "hello", "createdAt": 1.0, "claimedAt": None,
                }
            ),
        )
        reformatted = json.dumps(wb.load(self.root), indent=2).encode("utf-8")
        self.ledger.write_bytes(reformatted)
        ino_before = self.ledger.stat().st_ino

        res = wb.mutate(self.root, lambda s: len(s["messages"]))
        self.assertEqual(res, 1)
        wb.mutate(self.root, lambda s: s["messages"]["m1"].update(claimedAt=None))
        self.assertEqual(self.ledger.stat().st_ino, ino_before)
        self.assertEqual(self.ledger.read_bytes(), reformatted)

        wb.mutate(self.root, lambda s: s["messages"]["m1"].update(claimedAt=10))
        self.assertNotEqual(self.ledger.stat().st_ino, ino_before)
        self.assertEqual(wb.load(self.root)["messages"]["m1"]["claimedAt"], 10)

    def test_corrupt_json_and_bad_permissions_never_reset_ledger(self):
        wb.init(self.root)
        good_cfg = self.cfg.read_bytes()
        good_ledger = self.ledger.read_bytes()

        for bad in (b"", b"{", b'{"schemaVersion": 99}', b'{"schemaVersion": 3, "roots": ["rel"]}'):
            self.cfg.write_bytes(bad)
            with self.assertRaises(ValueError):
                wb.probe(self.root)
            self.assertEqual(self.cfg.read_bytes(), bad)
        self.cfg.write_bytes(b'{"schemaVersion": 4, "roots": []}\n')
        with self.assertRaisesRegex(ValueError, r"found 4, expected 3"):
            wb.probe(self.root)
        self.cfg.write_bytes(good_cfg)

        for bad in (b"{", b'{"schemaVersion": 3}',
                    json.dumps(dict(wb.load(self.root), schemaVersion=2)).encode(),
                    json.dumps(dict(wb.load(self.root), messages=[])).encode(),
                    json.dumps(dict(wb.load(self.root), secretarySession={"bad": 1})).encode()):
            self.ledger.write_bytes(bad)
            with self.assertRaises(ValueError):
                wb.load(self.root)
            self.assertEqual(self.ledger.read_bytes(), bad)
        self.ledger.write_bytes(good_ledger)
        good_state = wb.load(self.root)
        self.ledger.write_bytes(json.dumps(dict(good_state, schemaVersion=4)).encode())
        with self.assertRaisesRegex(ValueError, r"found 4, expected 3"):
            wb.load(self.root)
        self.ledger.write_bytes(good_ledger)
        with self.assertRaisesRegex(ValueError, r"Invalid ledger version: found 4, expected 3"):
            wb._validate_ledger(dict(good_state, schemaVersion=4))

        self.ledger.chmod(0o644)
        with self.assertRaises(ValueError):
            wb.load(self.root)
        self.ledger.chmod(0o600)

        # Hardlink rejection.
        os.link(self.ledger, self.code / "hardlink")
        with self.assertRaises(ValueError):
            wb.load(self.root)
        (self.code / "hardlink").unlink()

    def test_views_stale_degradation_and_render_recovery(self):
        wb.init(self.root)
        dashboard = self.desk / "DASHBOARD.md"
        dashboard.write_text("handwritten without generated marker\n")
        stale_file = self.sec / "views.stale"

        wb.mutate(self.root, lambda s: s["projects"].update(p1={"id": "p1", "path": str(self.code)}))
        self.assertIn("p1", wb.load(self.root)["projects"])
        self.assertTrue(stale_file.is_file())
        self.assertFalse((self.sec / "state" / "views.stale").exists())
        with wb.documents(self.root) as (desk, _, _):
            self.assertTrue(wb.views_stale(desk))

        with self.assertRaises(ValueError):
            wb.render(self.root)

        dashboard.unlink()
        self.assertEqual(wb.render(self.root), {"rendered": True})
        self.assertFalse(stale_file.exists())
        self.assertTrue(dashboard.is_file())
        with wb.documents(self.root) as (desk, _, _):
            self.assertFalse(wb.views_stale(desk))

    def test_secretary_session_persistence_and_validation(self):
        wb.init(self.root)
        session = {"conversationId": "conv-123", "generation": GEN32, "activatedAt": 1700000000.5}
        wb.mutate(self.root, lambda s: s.update(secretarySession=session))
        self.assertEqual(wb.load(self.root)["secretarySession"], session)

        invalid_sessions = [
            "conv-123",
            {},
            {"conversationId": "", "generation": GEN32, "activatedAt": 1},
            {"conversationId": "c", "generation": "short", "activatedAt": 1},
            {"conversationId": "c", "generation": "A" * 32, "activatedAt": 1},
            {"conversationId": "c", "generation": GEN32, "activatedAt": True},
            {"conversationId": "c", "generation": GEN32, "activatedAt": float("nan")},
            {"conversationId": "c", "generation": GEN32, "activatedAt": 1, "extra": 2},
        ]
        for bad in invalid_sessions:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wb.mutate(self.root, lambda s: s.update(secretarySession=bad))
        self.assertEqual(wb.load(self.root)["secretarySession"], session)

        wb.mutate(self.root, lambda s: s.update(secretarySession=None))
        self.assertIsNone(wb.load(self.root)["secretarySession"])

    def test_secretary_paused_persistence_validation_and_v3_compat(self):
        wb.init(self.root)
        # Existing v3 ledger without secretaryPaused loads cleanly.
        self.assertNotIn("secretaryPaused", wb.load(self.root))

        paused = {"conversationId": "conv-paused-1", "pausedAt": 1700000123.5}
        wb.mutate(self.root, lambda s: s.update(secretaryPaused=paused))
        self.assertEqual(wb.load(self.root)["secretaryPaused"], paused)

        invalid_paused = [
            "conv-paused-1",
            {},
            {"conversationId": "", "pausedAt": 1},
            {"conversationId": "   ", "pausedAt": 1},
            {"conversationId": "bad\0cid", "pausedAt": 1},
            {"conversationId": "c", "pausedAt": True},
            {"conversationId": "c", "pausedAt": "123"},
            {"conversationId": "c", "pausedAt": float("nan")},
            {"conversationId": "c", "pausedAt": float("inf")},
            {"conversationId": "c", "pausedAt": 1, "extra": 2},
            {"conversationId": "c"},
        ]
        for bad in invalid_paused:
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                wb.mutate(self.root, lambda s: s.update(secretaryPaused=bad))
        self.assertEqual(wb.load(self.root)["secretaryPaused"], paused)

        # Explicit None is valid; popping restores omitted form.
        wb.mutate(self.root, lambda s: s.update(secretaryPaused=None))
        self.assertIsNone(wb.load(self.root)["secretaryPaused"])
        wb.mutate(self.root, lambda s: s.pop("secretaryPaused", None))
        self.assertNotIn("secretaryPaused", wb.load(self.root))

    def test_watcher_lock_path_and_cross_process_liveness(self):
        wb.init(self.root)
        sec_lock = wb.watcher_lock_path(self.root, "secretary", GEN32)
        emp_lock = wb.watcher_lock_path(self.root, EMP64, GEN32)
        self.assertTrue(sec_lock.endswith(f"/.secretary/watchers/secretary-{GEN32}.lock"))
        self.assertTrue(emp_lock.endswith(f"/.secretary/watchers/{EMP64}-{GEN32}.lock"))
        self.assertNotIn("/.secretary/state/", sec_lock)

        for actor, gen in (("", GEN32), ("other", GEN32), ("B" * 64, GEN32), ("secretary", "bad"), (EMP64, "A" * 32)):
            with self.subTest(actor=actor, gen=gen), self.assertRaises(ValueError):
                wb.watcher_lock_path(self.root, actor, gen)

        self.assertFalse(wb.is_watcher_active(self.root, EMP64, GEN32))

        holder = (
            "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); "
            "fcntl.flock(fd, fcntl.LOCK_EX); sys.stdout.write('ready\\n'); sys.stdout.flush(); sys.stdin.read()"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", holder, emp_lock],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), "ready")
            self.assertTrue(wb.is_watcher_active(self.root, EMP64, GEN32))
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()

        self.assertFalse(wb.is_watcher_active(self.root, EMP64, GEN32))
        self.assertTrue(Path(emp_lock).is_file())

    def test_predicates_and_employee_env_detection(self):
        self.assertTrue(wb.is_tree_registered({"status": "registered"}))
        self.assertFalse(wb.is_tree_registered({"status": "retired"}))
        self.assertFalse(wb.is_tree_registered(None))

        self.assertTrue(wb.is_message_deliverable({"claimedAt": None, "returnedAt": None}))
        self.assertTrue(wb.is_message_deliverable({}))
        self.assertFalse(wb.is_message_deliverable({"claimedAt": 1, "returnedAt": None}))
        self.assertFalse(wb.is_message_deliverable({"claimedAt": None, "returnedAt": 2}))

        self.assertFalse(wb.check_env_is_employee({}))
        for var in (layout.ENV_ROOT, layout.ENV_ID, layout.ENV_GENERATION):
            self.assertTrue(wb.check_env_is_employee({var: ""}))

    def test_mutate_publish_false_preserves_stale_and_noop_inode(self):
        wb.init(self.root)
        stale_path = self.sec / "views.stale"
        stale_path.write_bytes(b"stale\n")
        stale_path.chmod(0o600)
        before_ino = self.ledger.stat().st_ino

        # No-op mutation with publish=False preserves ledger inode and views.stale.
        with mock.patch.object(wb, "publish_views", wraps=wb.publish_views) as pub:
            wb.mutate(self.root, lambda s: None, publish=False)
            self.assertEqual(pub.call_count, 0)
        self.assertEqual(self.ledger.stat().st_ino, before_ino)
        self.assertTrue(stale_path.exists())

        # State change with publish=False atomically replaces ledger.json, skips publish_views, keeps views.stale.
        with mock.patch.object(wb, "publish_views", wraps=wb.publish_views) as pub:
            wb.mutate(
                self.root,
                lambda s: s.update(secretarySession={"conversationId": "c1", "generation": GEN32, "activatedAt": 1.0}),
                publish=False,
            )
            self.assertEqual(pub.call_count, 0)
        self.assertNotEqual(self.ledger.stat().st_ino, before_ino)
        self.assertEqual(wb.load(self.root)["secretarySession"]["conversationId"], "c1")
        self.assertEqual(stale_path.read_bytes(), b"stale\n")

    def test_inspect_desk_missing_legacy_ready_and_corrupt(self):
        with wb.inspect_desk(self.root) as (status, desk_fd, cfg, state):
            self.assertEqual(status, "missing")
            self.assertGreaterEqual(desk_fd, 0)
            self.assertIsNone(cfg)
            self.assertIsNone(state)
        self.assertEqual(list(self.desk.iterdir()), [])

        self.sec.mkdir(mode=0o700)
        self.cfg.write_text(json.dumps({"schemaVersion": 2}) + "\n")
        self.cfg.chmod(0o600)
        with wb.inspect_desk(self.root) as (status, desk_fd, cfg, state):
            self.assertEqual(status, "legacy")
            self.assertGreaterEqual(desk_fd, 0)
            self.assertIsNone(cfg)
            self.assertIsNone(state)

        self.cfg.write_text("{corrupt")
        with self.assertRaises(ValueError):
            with wb.inspect_desk(self.root):
                pass

        self.cfg.unlink()
        self.sec.rmdir()
        wb.init(self.root)
        with wb.inspect_desk(self.root) as (status, desk_fd, cfg, state):
            self.assertEqual(status, "ready")
            self.assertGreaterEqual(desk_fd, 0)
            self.assertEqual(cfg["schemaVersion"], layout.SCHEMA_VERSION)
            self.assertEqual(state["schemaVersion"], layout.SCHEMA_VERSION)
            self.assertFalse(wb.views_stale(desk_fd))

    def test_watcher_active_map_and_mutate_with_desk(self):
        wb.init(self.root)
        emp2 = "c" * 64
        gen2 = "d" * 32
        emp1_lock = wb.watcher_lock_path(self.root, EMP64, GEN32)

        with wb.inspect_desk(self.root) as (status, desk_fd, _, _):
            self.assertEqual(status, "ready")
            self.assertEqual(wb.watcher_active_map(desk_fd, []), {})
            self.assertEqual(
                wb.watcher_active_map(desk_fd, [(EMP64, GEN32), (emp2, gen2)]),
                {EMP64: False, emp2: False},
            )

        holder = (
            "import fcntl, os, sys; fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o600); "
            "fcntl.flock(fd, fcntl.LOCK_EX); sys.stdout.write('ready\\n'); sys.stdout.flush(); sys.stdin.read()"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", holder, emp1_lock],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), "ready")
            before_ino = self.ledger.stat().st_ino
            with mock.patch.object(wb, "publish_views", wraps=wb.publish_views) as pub:
                def txn(desk_fd: int, cfg: dict, state: dict):
                    state["secretarySession"] = {"conversationId": "c2", "generation": GEN32, "activatedAt": 2.0}
                    return {
                        "roots": cfg["roots"],
                        "watchers": wb.watcher_active_map(desk_fd, [(EMP64, GEN32), (emp2, gen2)]),
                    }

                res = wb.mutate_with_desk(self.root, txn, publish=False)
                self.assertEqual(pub.call_count, 0)
            self.assertEqual(res, {"roots": [], "watchers": {EMP64: True, emp2: False}})
            self.assertNotEqual(self.ledger.stat().st_ino, before_ino)
            self.assertEqual(wb.load(self.root)["secretarySession"]["conversationId"], "c2")
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()

        # Per-item error isolation in watcher_active_map: invalid target or symlink lock returns None, valid targets still work.
        bad_lock = Path(wb.watcher_lock_path(self.root, emp2, gen2))
        bad_lock.symlink_to("/etc/passwd")
        with wb.inspect_desk(self.root) as (status, desk_fd, _, _):
            self.assertEqual(status, "ready")
            wmap = wb.watcher_active_map(desk_fd, [(EMP64, GEN32), (emp2, gen2), ("bad-actor", gen2)])
            self.assertEqual(wmap, {EMP64: False, emp2: None, "bad-actor": None})
        bad_lock.unlink()

        # mutate_with_desk callback raising an error must not persist partial state changes.
        before_bytes = self.ledger.read_bytes()
        with self.assertRaises(RuntimeError):
            def failing_txn(_desk_fd: int, _cfg: dict, state: dict):
                state["secretarySession"] = {"conversationId": "c-fail", "generation": GEN32, "activatedAt": 3.0}
                raise RuntimeError("boom")
            wb.mutate_with_desk(self.root, failing_txn, publish=False)
        self.assertEqual(self.ledger.read_bytes(), before_bytes)
        self.assertEqual(wb.load(self.root)["secretarySession"]["conversationId"], "c2")

    def test_corrupt_messages_rejected_by_validate_ledger(self):
        import bootstrap

        wb.init(self.root)
        good_bytes = self.ledger.read_bytes()
        valid_base = {
            "id": "m1", "seq": 1, "sender": EMP64, "to": "secretary",
            "generation": GEN32, "text": "hi", "createdAt": 1.0, "claimedAt": None,
        }
        bad_records = [
            {"m1": {k: v for k, v in valid_base.items() if k != "id"}},  # missing id
            {"m1": {**valid_base, "id": "m-other"}},  # dict key != msg["id"]
            {"m1": {k: v for k, v in valid_base.items() if k != "seq"}},  # missing seq
            {"m1": {**valid_base, "seq": 0}},  # seq < 1
            {"m1": {**valid_base, "seq": True}},  # bool seq
            {"m1": {**valid_base, "sender": "secretary", "to": EMP64, "id": ""}},  # employee task missing id
            {"m1": {k: v for k, v in valid_base.items() if k != "to"}},  # missing to
            {"m1": {k: v for k, v in valid_base.items() if k != "text"}},  # missing text
            {"m1": {**valid_base, "createdAt": "bad"}},  # bad createdAt
            {"m1": {**valid_base, "claimedAt": "not-a-number"}},  # bad claimedAt
            {"m1": {**valid_base, "idempotencyKey": 123}},  # bad idempotencyKey type
        ]
        for bad in bad_records:
            payload = json.loads(good_bytes.decode("utf-8"))
            payload["messages"] = bad
            raw = (json.dumps(payload) + "\n").encode("utf-8")
            self.ledger.write_bytes(raw)
            self.ledger.chmod(0o600)
            before_ino = self.ledger.stat().st_ino
            with self.assertRaises(ValueError):
                wb.load(self.root)
            with self.assertRaises(ValueError):
                with wb.inspect_desk(self.root):
                    pass
            with self.assertRaises(ValueError):
                wb.mutate(self.root, lambda s: s.update(secretarySession={"conversationId": "x", "generation": GEN32, "activatedAt": 1.0}))
            with self.assertRaises(ValueError):
                bootstrap.enter_secretary_and_snapshot(self.root, "sec-corrupt")
            self.assertEqual(self.ledger.read_bytes(), raw)
            self.assertEqual(self.ledger.stat().st_ino, before_ino)
        self.ledger.write_bytes(good_bytes)
        self.ledger.chmod(0o600)

    def test_legacy_v3_ledger_with_grant_field_loads_cleanly(self):
        wb.init(self.root)
        payload = json.loads(self.ledger.read_text(encoding="utf-8"))
        payload["messages"] = {
            "m1": {
                "id": "m1", "seq": 1, "sender": "secretary", "to": EMP64,
                "generation": GEN32, "text": "legacy task", "grant": "old grant",
                "createdAt": 1.0, "claimedAt": None,
            },
        }
        self.ledger.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        self.ledger.chmod(0o600)

        loaded = wb.load(self.root)
        self.assertEqual(loaded["messages"]["m1"]["text"], "legacy task")
        self.assertEqual(loaded["messages"]["m1"]["grant"], "old grant")


if __name__ == "__main__":
    unittest.main()
