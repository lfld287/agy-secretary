"""Tests for secretary-only topic notes (scripts/notes.py)."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import layout
import notes
import workbench as wb


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class TestNotes(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.desk = self.base / "desk"
        self.desk.mkdir()
        self.root = str(self.desk)
        wb.init(self.root)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)
        env = mock.patch.dict(os.environ, {}, clear=True)
        env.start()
        self.addCleanup(env.stop)

    def test_secretary_gate_rejects_employee_env_and_wrong_cwd(self):
        for var in (layout.ENV_ROOT, layout.ENV_ID, layout.ENV_GENERATION, "AGY_SECRETARY_EXTRA"):
            with self.subTest(var=var), mock.patch.dict(os.environ, {var: ""}):
                with self.assertRaises(ValueError):
                    notes.require_secretary(self.root)
                with self.assertRaises(ValueError):
                    notes.read(self.root, "project")
                with self.assertRaises(ValueError):
                    notes.write(self.root, "project", "demo", "hello", "0")

        other = self.base / "other"
        other.mkdir()
        os.chdir(other)
        with self.assertRaises(ValueError):
            notes.read(self.root, "project")

        alias = self.base / "alias"
        alias.symlink_to(self.desk)
        os.chdir(self.root)
        # require_secretary accepts symlink pointing to the same directory (e.g. /var vs /private/var),
        # while workbench._directory still blocks user-controlled symlink paths during I/O.
        notes.require_secretary(str(alias))
        with self.assertRaises(ValueError):
            notes.read(str(alias), "project")
        with self.assertRaises(ValueError):
            notes.require_secretary(str(self.base / "nonexistent"))

    def test_optimistic_lock_lifecycle_and_view_refresh(self):
        ledger = self.desk / ".secretary" / "state" / "ledger.json"
        ledger_ino = ledger.stat().st_ino

        self.assertEqual(notes.read(self.root, "project"), [])
        self.assertIsNone(notes.read(self.root, "project", "架构决策"))

        body1 = "第一版说明\n关键约束"
        rev1 = digest(body1)
        with self.assertRaises(ValueError):
            notes.write(self.root, "project", "架构决策", body1, rev1)

        created = notes.write(self.root, "project", "架构决策", body1, "0")
        self.assertEqual(created, {"key": "架构决策", "revision": rev1, "changed": True})
        path = self.desk / "notes" / "架构决策.md"
        self.assertEqual(path.read_bytes(), body1.encode("utf-8"))
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(notes.read(self.root, "project", "架构决策"),
                         {"key": "架构决策", "revision": rev1, "text": body1})
        self.assertIn("架构决策", (self.desk / "DASHBOARD.md").read_text())

        # Same content returns changed=False without rewriting file.
        file_ino = path.stat().st_ino
        same = notes.write(self.root, "project", "架构决策", body1, rev1)
        self.assertEqual(same, {"key": "架构决策", "revision": rev1, "changed": False})
        self.assertEqual(path.stat().st_ino, file_ino)

        # Stale revision raises conflict.
        with self.assertRaisesRegex(ValueError, "conflict"):
            notes.write(self.root, "project", "架构决策", "新内容", "0")

        # Valid update refreshes generated pages and never touches ledger.json.
        body2 = "第二版说明"
        rev2 = digest(body2)
        updated = notes.write(self.root, "project", "架构决策", body2, rev1)
        self.assertEqual(updated, {"key": "架构决策", "revision": rev2, "changed": True})
        self.assertIn("第二版说明", (self.desk / "DASHBOARD.md").read_text())
        self.assertEqual(ledger.stat().st_ino, ledger_ino)

        # Followup kind writes to tasks/ and refreshes TASKS.md.
        notes.write(self.root, "followup", "发布核对", "核对变更日志", "0")
        self.assertTrue((self.desk / "tasks" / "发布核对.md").is_file())
        self.assertIn("核对变更日志", (self.desk / "TASKS.md").read_text())

    def test_nfc_and_case_collision_rejection(self):
        notes.write(self.root, "user", "Café", "偏好一", "0")
        for alias in ("CAFÉ", "Cafe\u0301"):
            with self.subTest(alias=alias):
                with self.assertRaises(ValueError):
                    notes.read(self.root, "user", alias)
                with self.assertRaises(ValueError):
                    notes.write(self.root, "user", alias, "冲突", "0")

        # Non-lowercase .md extension in folder is rejected.
        bad_ext = self.desk / "recipes" / "UPPER.MD"
        bad_ext.write_text("oops")
        with self.assertRaises(ValueError):
            notes.read(self.root, "user")
        bad_ext.unlink()

    def test_limits_and_input_validation(self):
        ok_text = "记" * 4096
        res = notes.write(self.root, "project", "边界", ok_text, "0")
        self.assertEqual(res["revision"], digest(ok_text))

        for bad_text in ("", "   ", "a\0b", "记" * 4097, 123):
            with self.subTest(bad_text=type(bad_text).__name__), self.assertRaises(ValueError):
                notes.write(self.root, "project", "t", bad_text, "0")

        for bad_rev in (0, None, "1", "A" * 64, "a" * 63):
            with self.subTest(bad_rev=bad_rev), self.assertRaises(ValueError):
                notes.write(self.root, "project", "t", "ok", bad_rev)

        for bad_key in ("", ".hidden", "../x", "a/b", "a:b", " key", "a" * 161, "题" * 85):
            with self.subTest(bad_key=bad_key), self.assertRaises(ValueError):
                notes.write(self.root, "project", bad_key, "ok", "0")

        with self.assertRaises(ValueError):
            notes.read(self.root, "unknown")


if __name__ == "__main__":
    unittest.main()
