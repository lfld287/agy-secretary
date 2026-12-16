"""Tests for single-ledger bidirectional mailbox (scripts/letters.py)."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

PACKAGE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PACKAGE / "scripts"))
import desk_ops
import employees
import layout
import letters
import notes
import workbench as wb


def _ledger_ino(root: str) -> int:
    return (Path(root) / ".secretary" / "state" / "ledger.json").stat().st_ino


class TestLetters(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.agy = self.base / "bin" / "agy"
        self.agy.parent.mkdir()
        self.agy.write_text("#!/bin/sh\nexit 0\n")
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

        self.wt = self.desk / "worktrees" / "worker-a"
        self.wt.mkdir(parents=True)
        self.emp_id = employees.register(self.root, str(self.wt))["id"]
        self.emp_gen = wb.load(self.root)["trees"][self.emp_id]["generation"]
        self.emp_cid = "emp-cid-1"
        employees.bind_coordinator(self.root, self.emp_id, self.emp_gen, str(self.wt), self.emp_cid)
        self.emp_env = {
            layout.ENV_ROOT: self.root,
            layout.ENV_ID: self.emp_id,
            layout.ENV_GENERATION: self.emp_gen,
            "ANTIGRAVITY_CONVERSATION_ID": self.emp_cid,
        }
        self.sec_env: dict[str, str] = {}

    def test_detect_caller_env_all_or_nothing(self):
        self.assertEqual(letters.detect_caller_env({}), {"role": "secretary"})
        self.assertEqual(
            letters.detect_caller_env(self.emp_env),
            {"role": "employee", "root": self.root, "id": self.emp_id, "generation": self.emp_gen},
        )
        for bad in (
            {layout.ENV_ROOT: self.root},
            {layout.ENV_ROOT: self.root, layout.ENV_ID: self.emp_id},
            {layout.ENV_ID: self.emp_id, layout.ENV_GENERATION: self.emp_gen},
            {layout.ENV_ROOT: "", layout.ENV_ID: self.emp_id, layout.ENV_GENERATION: self.emp_gen},
            {layout.ENV_ROOT: "relative/path", layout.ENV_ID: self.emp_id, layout.ENV_GENERATION: self.emp_gen},
            {layout.ENV_ROOT: self.root, layout.ENV_ID: "bad", layout.ENV_GENERATION: self.emp_gen},
            {layout.ENV_ROOT: self.root, layout.ENV_ID: self.emp_id, layout.ENV_GENERATION: "short"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                letters.detect_caller_env(bad)

    def test_employee_and_secretary_session_verification(self):
        # Unbound employee rejected.
        wt2 = self.desk / "worktrees" / "worker-b"
        wt2.mkdir()
        emp2 = employees.register(self.root, str(wt2))["id"]
        gen2 = wb.load(self.root)["trees"][emp2]["generation"]
        env2 = {layout.ENV_ROOT: self.root, layout.ENV_ID: emp2, layout.ENV_GENERATION: gen2,
                "ANTIGRAVITY_CONVERSATION_ID": "cid-2"}
        with self.assertRaises(PermissionError):
            letters.claim(self.root, env=env2, cwd=str(wt2))

        # Mismatched CID (subagent), wrong cwd, wrong generation all rejected.
        with self.assertRaises(PermissionError):
            letters.claim(self.root, env=self.emp_env, cwd=str(self.wt), conversation_id="subagent-cid")
        with self.assertRaises(PermissionError):
            letters.claim(self.root, env=self.emp_env, cwd=str(wt2))
        bad_gen_env = dict(self.emp_env, **{layout.ENV_GENERATION: "0" * 32})
        with self.assertRaises(PermissionError):
            letters.claim(self.root, env=bad_gen_env, cwd=str(self.wt))

        # Superseded secretary session rejected.
        employees.activate_secretary(self.root, "sec-active")
        with self.assertRaises(PermissionError):
            letters.send(self.root, to=self.emp_id, text="old sec", env=self.sec_env,
                         cwd=self.root, conversation_id="sec-old")
        # Active secretary succeeds.
        receipt = letters.send(self.root, to=self.emp_id, text="active sec", env=self.sec_env,
                               cwd=self.root, conversation_id="sec-active")
        self.assertFalse(receipt["duplicate"])

        # Superseded and deactivated secretary CIDs are blocked on all workbench/mail writes.
        for cid in ("sec-old", "sec-active"):
            if cid == "sec-active":
                employees.deactivate_secretary(self.root, "sec-active")
            with mock.patch.dict(os.environ, {"ANTIGRAVITY_CONVERSATION_ID": cid}):
                with self.assertRaises(PermissionError):
                    notes.write(self.root, "project", "t", "body", "0")
                with self.assertRaises(PermissionError):
                    desk_ops.record(self.root, kind="project", id="p", path="/tmp")
                with self.assertRaises(PermissionError):
                    employees.retire(self.root, self.emp_id)
                with self.assertRaises(PermissionError):
                    letters.send(self.root, to=self.emp_id, text="blocked", cwd=self.root)

        # Replaced directory inode invalidates employee access.
        moved = self.desk / "worktrees" / "moved-a"
        self.wt.rename(moved)
        self.wt.mkdir()
        with self.assertRaises(PermissionError):
            letters.claim(self.root, env=self.emp_env, cwd=str(self.wt))

    def test_isolation_and_secret_redaction(self):
        secret_text = "Implement fix [SECRET_TEXT_XYZ]"
        receipt = letters.send(
            self.root, to=self.emp_id, text=secret_text,
            env=self.sec_env, cwd=self.root,
        )
        self.assertNotIn("text", receipt)
        self.assertNotIn("generation", receipt)
        self.assertNotIn(secret_text, json.dumps(receipt))
        self.assertNotIn(self.emp_gen, json.dumps(receipt))

        # Employee cannot message another employee.
        with self.assertRaises(ValueError):
            letters.send(self.root, to=self.emp_id, text="self", env=self.emp_env, cwd=str(self.wt))

        # wake returns zero body.
        w1 = letters.wake(self.root, env=self.emp_env, cwd=str(self.wt))
        self.assertEqual(w1, {"wake": True, "count": 1})
        ino_after_wake = _ledger_ino(self.root)

        # Second wake is a no-op and preserves ledger inode.
        w2 = letters.wake(self.root, env=self.emp_env, cwd=str(self.wt))
        self.assertEqual(w2, {"wake": False, "count": 0})
        self.assertEqual(_ledger_ino(self.root), ino_after_wake)

        # inbox never exposes generation and is read-only.
        emp_hist = letters.inbox(self.root, env=self.emp_env, cwd=str(self.wt))
        sec_hist = letters.inbox(self.root, with_actor=self.emp_id, env=self.sec_env, cwd=self.root)
        for hist in (emp_hist, sec_hist):
            dumped = json.dumps(hist)
            self.assertNotIn(self.emp_gen, dumped)
            self.assertNotIn("generation", hist["messages"][0])
        self.assertEqual(_ledger_ino(self.root), ino_after_wake)

        # claim delivers text to employee (never generation) and claims once.
        claimed = letters.claim(self.root, env=self.emp_env, cwd=str(self.wt))
        self.assertEqual(len(claimed["messages"]), 1)
        msg = claimed["messages"][0]
        self.assertEqual(msg["text"], secret_text)
        self.assertNotIn("generation", msg)
        ino_after_claim = _ledger_ino(self.root)

        # Empty claim does not rewrite ledger.
        self.assertEqual(letters.claim(self.root, env=self.emp_env, cwd=str(self.wt)), {"messages": []})
        self.assertEqual(_ledger_ino(self.root), ino_after_claim)

    def test_legacy_v3_ledger_grant_field_not_projected_by_inbox_or_claim(self):
        ledger_path = Path(self.root) / ".secretary" / "state" / "ledger.json"
        payload = json.loads(ledger_path.read_text(encoding="utf-8"))
        payload["messages"]["m-legacy"] = {
            "id": "m-legacy",
            "seq": 1,
            "sender": "secretary",
            "to": self.emp_id,
            "generation": self.emp_gen,
            "text": "legacy task",
            "grant": "old grant",
            "createdAt": 1.0,
            "claimedAt": None,
        }
        payload["messages"]["m-legacy-keyed"] = {
            "id": "m-legacy-keyed",
            "seq": 2,
            "sender": "secretary",
            "to": self.emp_id,
            "generation": self.emp_gen,
            "text": "legacy keyed task",
            "grant": "old grant 2",
            "idempotencyKey": "k-legacy",
            "createdAt": 2.0,
            "claimedAt": None,
        }
        payload["nextSeq"] = 3
        ledger_path.write_text(json.dumps(payload) + "\n", encoding="utf-8")
        ledger_path.chmod(0o600)

        # Idempotent retry with same key and implicit dedup without key on legacy records.
        retry = letters.send(
            self.root, to=self.emp_id, text="legacy keyed task",
            idempotency_key="k-legacy", env=self.sec_env, cwd=self.root,
        )
        self.assertTrue(retry["duplicate"])
        self.assertEqual((retry["id"], retry["seq"]), ("m-legacy-keyed", 2))
        self.assertNotIn("grant", retry)
        self.assertNotIn("old grant", json.dumps(retry))

        implicit = letters.send(
            self.root, to=self.emp_id, text="legacy task",
            env=self.sec_env, cwd=self.root,
        )
        self.assertTrue(implicit["duplicate"])
        self.assertEqual((implicit["id"], implicit["seq"]), ("m-legacy", 1))
        self.assertNotIn("grant", implicit)
        self.assertNotIn("old grant", json.dumps(implicit))

        # Conflict on same idempotency key with different text.
        with self.assertRaises(ValueError):
            letters.send(
                self.root, to=self.emp_id, text="legacy keyed edited",
                idempotency_key="k-legacy", env=self.sec_env, cwd=self.root,
            )

        emp_hist = letters.inbox(self.root, env=self.emp_env, cwd=str(self.wt))
        sec_hist = letters.inbox(self.root, with_actor=self.emp_id, env=self.sec_env, cwd=self.root)
        for hist in (emp_hist, sec_hist):
            self.assertEqual(len(hist["messages"]), 2)
            for item in hist["messages"]:
                self.assertNotIn("grant", item)
            self.assertNotIn("old grant", json.dumps(hist))

        claimed = letters.claim(self.root, env=self.emp_env, cwd=str(self.wt))
        self.assertEqual([m["text"] for m in claimed["messages"]], ["legacy task", "legacy keyed task"])
        for item in claimed["messages"]:
            self.assertNotIn("grant", item)
        self.assertNotIn("old grant", json.dumps(claimed))

        # Sending new mail after legacy records and re-reading works cleanly without leaking legacy grant.
        new_mail = letters.send(
            self.root, to=self.emp_id, text="new task after legacy",
            idempotency_key="k-after-legacy", env=self.sec_env, cwd=self.root,
        )
        self.assertFalse(new_mail.get("duplicate", False))
        self.assertEqual(new_mail["seq"], 3)
        reread_hist = letters.inbox(self.root, env=self.emp_env, cwd=str(self.wt))
        self.assertEqual(
            [m["text"] for m in reread_hist["messages"]],
            ["legacy task", "legacy keyed task", "new task after legacy"],
        )
        for item in reread_hist["messages"]:
            self.assertNotIn("grant", item)
        self.assertNotIn("old grant", json.dumps(reread_hist))
        claimed_new = letters.claim(self.root, env=self.emp_env, cwd=str(self.wt))
        self.assertEqual([m["text"] for m in claimed_new["messages"]], ["new task after legacy"])
        self.assertNotIn("grant", claimed_new["messages"][0])
        self.assertNotIn("old grant", json.dumps(claimed_new))

    def test_idempotency_explicit_and_implicit_and_conflicts(self):
        r1 = letters.send(
            self.root, to=self.emp_id, text="task 1", idempotency_key="k1",
            env=self.sec_env, cwd=self.root,
        )
        ino1 = _ledger_ino(self.root)
        r2 = letters.send(
            self.root, to=self.emp_id, text="task 1", idempotency_key="k1",
            env=self.sec_env, cwd=self.root,
        )
        self.assertTrue(r2["duplicate"])
        self.assertEqual((r2["id"], r2["seq"]), (r1["id"], r1["seq"]))
        self.assertEqual(_ledger_ino(self.root), ino1)

        # Conflict on changed text.
        with self.assertRaises(ValueError):
            letters.send(self.root, to=self.emp_id, text="task 1 edited",
                         idempotency_key="k1", env=self.sec_env, cwd=self.root)

        # Implicit dedup merges pending identical mail, then allows resend after claim.
        a1 = letters.send(self.root, to=self.emp_id, text="ping", env=self.sec_env, cwd=self.root)
        a2 = letters.send(self.root, to=self.emp_id, text="ping", env=self.sec_env, cwd=self.root)
        self.assertTrue(a2["duplicate"])
        self.assertEqual(a1["id"], a2["id"])
        letters.claim(self.root, env=self.emp_env, cwd=str(self.wt))
        a3 = letters.send(self.root, to=self.emp_id, text="ping", env=self.sec_env, cwd=self.root)
        self.assertFalse(a3["duplicate"])
        self.assertNotEqual(a3["id"], a1["id"])

    def test_pre_retirement_report_remains_claimable_by_secretary(self):
        letters.send(self.root, text="final status before retire", env=self.emp_env, cwd=str(self.wt))
        employees.retire(self.root, self.emp_id)

        # Retired employee can no longer send or claim.
        with self.assertRaises(PermissionError):
            letters.claim(self.root, env=self.emp_env, cwd=str(self.wt))

        # Secretary still wakes and claims the pre-retirement report.
        pending = letters.pending_messages(wb.load(self.root), "secretary")
        self.assertEqual(len(pending), 1)
        self.assertEqual(letters.wake(self.root, env=self.sec_env, cwd=self.root), {"wake": True, "count": 1})
        claimed = letters.claim(self.root, env=self.sec_env, cwd=self.root)
        self.assertEqual(len(claimed["messages"]), 1)
        self.assertEqual(claimed["messages"][0]["text"], "final status before retire")
        self.assertEqual(claimed["messages"][0]["sender"], self.emp_id)

    def test_multiprocess_concurrent_claim_single_winner(self):
        for i in range(3):
            letters.send(self.root, to=self.emp_id, text=f"job-{i}", env=self.sec_env, cwd=self.root)

        worker_code = (
            "import json, sys; "
            f"sys.path.insert(0, {json.dumps(str(PACKAGE / 'scripts'))}); "
            "import letters; "
            f"res = letters.claim({json.dumps(self.root)}, cwd={json.dumps(str(self.wt))}); "
            "print(json.dumps(res))"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", worker_code],
                env=dict(os.environ, **self.emp_env),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(6)
        ]
        results = []
        for proc in procs:
            out, err = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, err)
            results.append(json.loads(out)["messages"])

        winners = [msgs for msgs in results if msgs]
        self.assertEqual(len(winners), 1)
        self.assertEqual([m["text"] for m in winners[0]], ["job-0", "job-1", "job-2"])

    def test_wake_skips_publish_views_and_lock_ex_when_idle(self):
        # Pure helper marks only unnotified secretary messages.
        state = wb.load(self.root)
        self.assertEqual(letters.mark_unnotified_secretary(state), {"wake": False, "count": 0})

        with mock.patch.object(wb, "publish_views", wraps=wb.publish_views) as pub:
            self.assertEqual(letters.wake(self.root, env=self.sec_env, cwd=self.root), {"wake": False, "count": 0})
            letters.send(self.root, text="report", env=self.emp_env, cwd=str(self.wt))
            pub.reset_mock()
            self.assertEqual(letters.wake(self.root, env=self.sec_env, cwd=self.root), {"wake": True, "count": 1})
            self.assertEqual(pub.call_count, 0)

        # Hold LOCK_SH in another process; idle wake must complete without requesting LOCK_EX.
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
                self.assertEqual(letters.wake(self.root, env=self.sec_env, cwd=self.root), {"wake": False, "count": 0})
                self.assertEqual(mut.call_count, 0)
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()

    def test_multiprocess_concurrent_wake_single_winner(self):
        letters.send(self.root, text="r1", env=self.emp_env, cwd=str(self.wt))
        letters.send(self.root, text="r2", env=self.emp_env, cwd=str(self.wt))

        worker_code = (
            "import json, sys; "
            f"sys.path.insert(0, {json.dumps(str(PACKAGE / 'scripts'))}); "
            "import letters; "
            f"res = letters.wake({json.dumps(self.root)}, cwd={json.dumps(self.root)}); "
            "print(json.dumps(res))"
        )
        procs = [
            subprocess.Popen(
                [sys.executable, "-B", "-c", worker_code],
                env=dict(os.environ, **self.sec_env),
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            )
            for _ in range(6)
        ]
        results = []
        for proc in procs:
            out, err = proc.communicate(timeout=15)
            self.assertEqual(proc.returncode, 0, err)
            results.append(json.loads(out))

        winners = [r for r in results if r["wake"]]
        self.assertEqual(winners, [{"wake": True, "count": 2}])
        self.assertEqual(results.count({"wake": False, "count": 0}), 5)

    def test_apply_secretary_send_and_validation(self):
        letters.validate_secretary_send(text="hello", idempotency_key="k-1")
        for bad in ("", "   ", "bad\0text"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                letters.validate_secretary_send(text=bad)
        with self.assertRaises(ValueError):
            letters.validate_secretary_send(text="ok", idempotency_key="x" * 129)

        state = wb.load(self.root)
        r1 = letters.apply_secretary_send(
            state, to=self.emp_id, text="task", idempotency_key="idem-1", now=42.0,
        )
        self.assertFalse(r1["duplicate"])
        self.assertEqual(r1["createdAt"], 42.0)
        self.assertEqual(r1["to"], self.emp_id)
        self.assertEqual(state["messages"][r1["id"]]["text"], "task")

        r2 = letters.apply_secretary_send(
            state, to=self.emp_id, text="task", idempotency_key="idem-1", now=99.0,
        )
        self.assertTrue(r2["duplicate"])
        self.assertEqual(r2["id"], r1["id"])

        with self.assertRaises(ValueError):
            letters.apply_secretary_send(
                state, to=self.emp_id, text="changed", idempotency_key="idem-1",
            )
        with self.assertRaises(ValueError):
            letters.apply_secretary_send(state, to="0" * 64, text="unknown")

    def test_bind_and_wake_single_transaction_and_fast_path(self):
        wt2 = self.desk / "worktrees" / "worker-bind-wake"
        wt2.mkdir()
        emp2 = employees.register(self.root, str(wt2))["id"]
        gen2 = wb.load(self.root)["trees"][emp2]["generation"]
        other_wt = self.desk / "worktrees" / "wrong-cwd"
        other_wt.mkdir()
        letters.send(self.root, to=emp2, text="first task", env=self.sec_env, cwd=self.root)
        ino_before = _ledger_ino(self.root)

        # Wrong cwd or mismatched generation must reject with PermissionError and zero writes.
        with self.assertRaises(PermissionError):
            letters.bind_and_wake(self.root, emp2, "0" * 32, str(wt2), "cid-bw")
        with self.assertRaises(PermissionError):
            letters.bind_and_wake(self.root, emp2, gen2, str(other_wt), "cid-bw")
        self.assertEqual(_ledger_ino(self.root), ino_before)

        # First bind + wake happens in a single wb.mutate(..., publish=False) -> 1 LOCK_EX, 0 publish_views.
        with mock.patch.object(wb, "mutate", wraps=wb.mutate) as mut, \
                mock.patch.object(wb, "publish_views", wraps=wb.publish_views) as pub:
            res1 = letters.bind_and_wake(self.root, emp2, gen2, str(wt2), "cid-bw")
            self.assertEqual(mut.call_count, 1)
            self.assertEqual(pub.call_count, 0)
        self.assertEqual(res1, {"bound": True, "wake": True, "count": 1})

        # Steady-state call under external LOCK_SH takes fast path (0 wb.mutate, 0 writes).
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
                res2 = letters.bind_and_wake(self.root, emp2, gen2, str(wt2), "cid-bw")
                self.assertEqual(mut.call_count, 0)
            self.assertEqual(res2, {"bound": False, "wake": False, "count": 0})
        finally:
            proc.stdin.close()
            proc.wait(timeout=5)
            proc.stdout.close()

        # Hijack attempt by another conversation is rejected without writing.
        ino_bound = _ledger_ino(self.root)
        with self.assertRaises(PermissionError):
            letters.bind_and_wake(self.root, emp2, gen2, str(wt2), "cid-other")
        self.assertEqual(_ledger_ino(self.root), ino_bound)


if __name__ == "__main__":
    unittest.main()
