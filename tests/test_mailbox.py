from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

SCRIPTS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "scripts")
)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import mailbox  # noqa: E402


def _run_py(code: str, *, env: dict[str, str] | None = None, cwd: str | None = None) -> subprocess.CompletedProcess[str]:
    run_env = os.environ.copy()
    for k in (mailbox.ENV_ROOT, mailbox.ENV_ID, mailbox.ENV_GENERATION):
        run_env.pop(k, None)
    if env:
        run_env.update(env)
    return subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=cwd,
        env=run_env,
        text=True,
        capture_output=True,
        timeout=20,
    )


def _start_py(code: str, *, env: dict[str, str] | None = None, cwd: str | None = None) -> subprocess.Popen[str]:
    run_env = os.environ.copy()
    for k in (mailbox.ENV_ROOT, mailbox.ENV_ID, mailbox.ENV_GENERATION):
        run_env.pop(k, None)
    if env:
        run_env.update(env)
    return subprocess.Popen(
        [sys.executable, "-B", "-c", code],
        cwd=cwd,
        env=run_env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


class TestMailboxStorageAndSecurity(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.wt1 = self.root / "wt1"
        self.wt1.mkdir()
        self.wt2 = self.root / "wt2"
        self.wt2.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_permissions_0700_and_0600(self) -> None:
        reg = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1, employee_id="E-001")
        addr = reg["endpoint"]["address"]
        mailbox.send_message(self.state_dir, to=addr, text="hello", caller_env={})

        m_dir = mailbox.mailbox_dir(self.state_dir)
        self.assertEqual(stat.S_IMODE(os.lstat(m_dir).st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(os.lstat(m_dir / "mailbox.json").st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(m_dir / ".mailbox.lock").st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(os.lstat(m_dir / "notify.seq").st_mode), 0o600)

        res = mailbox.watch_mailbox(
            self.state_dir,
            timeout_seconds=0.1,
            poll_interval=0.05,
            caller_env=reg["env"],
            caller_cwd=self.wt1,
        )
        self.assertEqual(res["status"], "mail_arrived")
        w_dir = m_dir / "watchers"
        self.assertEqual(stat.S_IMODE(os.lstat(w_dir).st_mode), 0o700)
        lock_file = w_dir / f"emp_{addr[:16]}.lock"
        self.assertEqual(stat.S_IMODE(os.lstat(lock_file).st_mode), 0o600)

    def test_symlink_and_hardlink_rejected(self) -> None:
        # Symlink mailbox directory
        evil_dir = self.root / "evil_dir"
        evil_dir.mkdir()
        os.symlink(evil_dir, self.state_dir / "mailbox")
        with self.assertRaises(mailbox.MailboxError):
            mailbox.mailbox_dir(self.state_dir)
        os.unlink(self.state_dir / "mailbox")

        # Symlink mailbox.json
        m_dir = mailbox.mailbox_dir(self.state_dir)
        evil_json = self.root / "evil.json"
        evil_json.write_text("{}", encoding="utf-8")
        os.symlink(evil_json, m_dir / "mailbox.json")
        with self.assertRaises(mailbox.MailboxCorruptError):
            mailbox.list_endpoints(self.state_dir)
        os.unlink(m_dir / "mailbox.json")

        # Hardlink mailbox.json (st_nlink > 1)
        mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1)
        hardlink = self.root / "hardlink.json"
        os.link(m_dir / "mailbox.json", hardlink)
        try:
            with self.assertRaises(mailbox.MailboxCorruptError):
                mailbox.list_endpoints(self.state_dir)
        finally:
            os.unlink(hardlink)

    def test_corrupt_json_and_unknown_schema_never_clears(self) -> None:
        mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1)
        mb_path = mailbox.mailbox_dir(self.state_dir) / "mailbox.json"

        corrupt_text = "{not valid json!!!"
        mb_path.write_text(corrupt_text, encoding="utf-8")
        with self.assertRaises(mailbox.MailboxCorruptError):
            mailbox.register_endpoint(self.state_dir, worktree_path=self.wt2)
        # File must remain untouched, NOT cleared
        self.assertEqual(mb_path.read_text(encoding="utf-8"), corrupt_text)

        unknown_schema = json.dumps(
            {
                "schemaVersion": 999,
                "endpoints": {},
                "messages": {},
                "nextSeq": 1,
                "notifySeq": 0,
                "dirtyTargets": {},
            }
        )
        mb_path.write_text(unknown_schema, encoding="utf-8")
        with self.assertRaises(mailbox.MailboxCorruptError):
            mailbox.list_endpoints(self.state_dir)
        self.assertEqual(mb_path.read_text(encoding="utf-8"), unknown_schema)

    def test_detect_caller_env_strict(self) -> None:
        self.assertEqual(mailbox.detect_caller_env({}), {"role": "secretary"})

        # Partial env must NEVER fall back to secretary
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.detect_caller_env({mailbox.ENV_ROOT: str(self.state_dir)})
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.detect_caller_env({mailbox.ENV_ID: "a" * 64})
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.detect_caller_env({mailbox.ENV_GENERATION: "b" * 32})

        # Relative root, uppercase hex, wrong lengths
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.detect_caller_env(
                {
                    mailbox.ENV_ROOT: "relative/path",
                    mailbox.ENV_ID: "a" * 64,
                    mailbox.ENV_GENERATION: "b" * 32,
                }
            )
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.detect_caller_env(
                {
                    mailbox.ENV_ROOT: str(self.state_dir),
                    mailbox.ENV_ID: "A" * 64,
                    mailbox.ENV_GENERATION: "b" * 32,
                }
            )
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.detect_caller_env(
                {
                    mailbox.ENV_ROOT: str(self.state_dir),
                    mailbox.ENV_ID: "a" * 64,
                    mailbox.ENV_GENERATION: "b" * 31,
                }
            )

        valid = mailbox.detect_caller_env(
            {
                mailbox.ENV_ROOT: str(self.state_dir),
                mailbox.ENV_ID: "a" * 64,
                mailbox.ENV_GENERATION: "b" * 32,
            }
        )
        self.assertEqual(valid["role"], "employee")

    def test_grants_validation(self) -> None:
        self.assertEqual(mailbox.normalize_grants(None), mailbox.DEFAULT_GRANTS)
        self.assertEqual(
            mailbox.normalize_grants({"edit": True, "push": False}),
            {"edit": True, "commit": False, "push": False, "githubWrite": False},
        )
        with self.assertRaises(mailbox.MailboxError):
            mailbox.normalize_grants({"unknownKey": True})
        with self.assertRaises(mailbox.MailboxError):
            mailbox.normalize_grants({"edit": 1})
        with self.assertRaises(mailbox.MailboxError):
            mailbox.normalize_grants({"edit": "true"})


class TestMailboxStateMachine(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.wt1 = self.root / "wt1"
        self.wt1.mkdir()
        self.wt2 = self.root / "wt2"
        self.wt2.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_register_replace_retire_and_directory_recreation(self) -> None:
        r1 = mailbox.register_endpoint(
            self.state_dir,
            worktree_path=self.wt1,
            employee_id="E-001",
            rex_block_id="blk-1",
            rex_session="sess-1",
        )
        addr1 = r1["endpoint"]["address"]
        env1 = r1["env"]

        # Conflict if registering same directory without replace_address
        with self.assertRaises(mailbox.MailboxConflictError):
            mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1)

        # Send a message to E-001
        sent = mailbox.send_message(
            self.state_dir,
            to="E-001",
            text="first task",
            grants={"edit": True},
            caller_env={},
        )
        self.assertFalse(sent["deduplicated"])
        notify_before = mailbox.read_notify_seq(self.state_dir)
        self.assertIsNotNone(notify_before)

        # Replace endpoint -> retires old and returns unclaimed message
        r2 = mailbox.register_endpoint(
            self.state_dir,
            worktree_path=self.wt1,
            employee_id="E-001",
            replace_address=addr1,
        )
        addr2 = r2["endpoint"]["address"]
        env2 = r2["env"]
        self.assertNotEqual(addr1, addr2)
        self.assertEqual(len(r2["returnedMessages"]), 1)
        self.assertEqual(r2["returnedMessages"][0]["text"], "first task")
        self.assertIsNotNone(r2["returnedMessages"][0]["returnedAt"])

        notify_after = mailbox.read_notify_seq(self.state_dir)
        assert notify_before is not None and notify_after is not None
        self.assertGreater(notify_after["seq"], notify_before["seq"])

        # Old env is now rejected
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.claim_messages(self.state_dir, caller_env=env1, caller_cwd=self.wt1)

        # Delete & recreate worktree directory (new inode!)
        shutil.rmtree(self.wt1)
        self.wt1.mkdir()

        # _verify_employee rejects replaced directory
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.claim_messages(self.state_dir, caller_env=env2, caller_cwd=self.wt1)

        # replace_address also rejects replaced directory (must retire first)
        with self.assertRaises(mailbox.MailboxConflictError):
            mailbox.register_endpoint(
                self.state_dir,
                worktree_path=self.wt1,
                replace_address=addr2,
            )

        # Retire by employeeId succeeds even after directory recreation
        ret = mailbox.retire_endpoint(self.state_dir, "E-001", reason="recreated")
        self.assertFalse(ret["alreadyRetired"])
        self.assertEqual(ret["endpoint"]["status"], "retired")
        self.assertEqual(len(mailbox.list_endpoints(self.state_dir)), 0)
        self.assertEqual(len(mailbox.list_endpoints(self.state_dir, include_retired=True)), 2)

        # Now fresh registration on recreated dir succeeds
        r3 = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1, employee_id="E-001")
        self.assertEqual(r3["endpoint"]["status"], "registered")

    def test_idempotency_explicit_and_implicit(self) -> None:
        r1 = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1, employee_id="E-001")
        env1 = r1["env"]

        # Explicit idempotency key: same payload deduplicates
        m1 = mailbox.send_message(
            self.state_dir,
            to="E-001",
            text="do work",
            task="implement",
            grants={"edit": True},
            idempotency_key="key-1",
            caller_env={},
        )
        self.assertFalse(m1["deduplicated"])
        m1_dup = mailbox.send_message(
            self.state_dir,
            to="E-001",
            text="do work",
            task="implement",
            grants={"edit": True},
            idempotency_key="key-1",
            caller_env={},
        )
        self.assertTrue(m1_dup["deduplicated"])
        self.assertEqual(m1["message"]["id"], m1_dup["message"]["id"])

        # Explicit key with different payload -> MailboxConflictError
        with self.assertRaises(mailbox.MailboxConflictError):
            mailbox.send_message(
                self.state_dir,
                to="E-001",
                text="different text",
                task="implement",
                grants={"edit": True},
                idempotency_key="key-1",
                caller_env={},
            )

        # Implicit dedup while unclaimed
        m2 = mailbox.send_message(
            self.state_dir,
            to="E-001",
            text="implicit payload",
            caller_env={},
        )
        self.assertFalse(m2["deduplicated"])
        m2_dup = mailbox.send_message(
            self.state_dir,
            to="E-001",
            text="implicit payload",
            caller_env={},
        )
        self.assertTrue(m2_dup["deduplicated"])
        self.assertEqual(m2["message"]["id"], m2_dup["message"]["id"])

        # Claim both messages
        claimed = mailbox.claim_messages(self.state_dir, caller_env=env1, caller_cwd=self.wt1)
        self.assertEqual(claimed["count"], 2)
        self.assertEqual([m["seq"] for m in claimed["messages"]], [1, 2])

        # After claim, same implicit payload creates a new message
        m3 = mailbox.send_message(
            self.state_dir,
            to="E-001",
            text="implicit payload",
            caller_env={},
        )
        self.assertFalse(m3["deduplicated"])
        self.assertNotEqual(m3["message"]["id"], m2["message"]["id"])

    def test_idempotency_key_scoped_to_sender_and_recipient(self) -> None:
        r1 = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1, employee_id="E-001")
        r2 = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt2, employee_id="E-002")
        env1 = r1["env"]
        env2 = r2["env"]

        # Secretary sending same idempotency_key to two different employees must not conflict
        s1 = mailbox.send_message(
            self.state_dir,
            to="E-001",
            text="task for E-001",
            idempotency_key="dispatch-1",
            caller_env={},
        )
        s2 = mailbox.send_message(
            self.state_dir,
            to="E-002",
            text="task for E-002",
            idempotency_key="dispatch-1",
            caller_env={},
        )
        self.assertFalse(s1["deduplicated"])
        self.assertFalse(s2["deduplicated"])
        self.assertNotEqual(s1["message"]["id"], s2["message"]["id"])

        # Two different employees sending same idempotency_key to secretary must not conflict
        e1 = mailbox.send_message(
            self.state_dir,
            to=mailbox.SECRETARY_ACTOR,
            text="E-001 done",
            idempotency_key="done-report",
            caller_env=env1,
            caller_cwd=self.wt1,
        )
        e2 = mailbox.send_message(
            self.state_dir,
            to=mailbox.SECRETARY_ACTOR,
            text="E-002 done",
            idempotency_key="done-report",
            caller_env=env2,
            caller_cwd=self.wt2,
        )
        self.assertFalse(e1["deduplicated"])
        self.assertFalse(e2["deduplicated"])
        self.assertNotEqual(e1["message"]["id"], e2["message"]["id"])

        # Same (sender, to) with same key and different payload still raises MailboxConflictError
        with self.assertRaises(mailbox.MailboxConflictError):
            mailbox.send_message(
                self.state_dir,
                to=mailbox.SECRETARY_ACTOR,
                text="E-001 different report",
                idempotency_key="done-report",
                caller_env=env1,
                caller_cwd=self.wt1,
            )

    def test_claim_messages_syncs_endpoint_employee_id_from_meta(self) -> None:
        r1 = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1, employee_id="E-001")
        env1 = r1["env"]
        addr1 = r1["endpoint"]["address"]

        mailbox.send_message(
            self.state_dir,
            to=addr1,
            text="second queued task",
            task="implement",
            meta={"employeeId": "E-002"},
            caller_env={},
        )
        claimed = mailbox.claim_messages(self.state_dir, caller_env=env1, caller_cwd=self.wt1)
        self.assertEqual(claimed["count"], 1)

        endpoints = mailbox.list_endpoints(self.state_dir)
        self.assertEqual(len(endpoints), 1)
        self.assertEqual(endpoints[0]["address"], addr1)
        self.assertEqual(endpoints[0]["employeeId"], "E-002")

        # Subsequent sends addressed to E-002 route to the same endpoint
        follow_up = mailbox.send_message(
            self.state_dir,
            to="E-002",
            text="follow-up on E-002",
            caller_env={},
        )
        self.assertEqual(follow_up["message"]["to"], addr1)

    def test_employee_auth_restrictions_and_coordinator_binding(self) -> None:
        r1 = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1, employee_id="E-001")
        r2 = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt2, employee_id="E-002")
        env1 = r1["env"]
        addr1 = r1["endpoint"]["address"]
        gen1 = r1["endpoint"]["generation"]
        addr2 = r2["endpoint"]["address"]

        # Employee cannot send to another employee
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.send_message(
                self.state_dir,
                to=addr2,
                text="hi peer",
                caller_env=env1,
                caller_cwd=self.wt1,
            )

        # Employee cannot forge grants
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.send_message(
                self.state_dir,
                to=mailbox.SECRETARY_ACTOR,
                text="forged",
                grants={"push": True},
                caller_env=env1,
                caller_cwd=self.wt1,
            )

        # Wrong cwd rejected
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.send_message(
                self.state_dir,
                to=mailbox.SECRETARY_ACTOR,
                text="wrong cwd",
                caller_env=env1,
                caller_cwd=self.wt2,
            )

        # Bind coordinator conversation_id
        b1 = mailbox.bind_coordinator_conversation(self.state_dir, addr1, gen1, "conv-main")
        self.assertEqual(
            b1,
            {"bound": True, "isCoordinator": True, "coordinatorConversationId": "conv-main"},
        )
        b2 = mailbox.bind_coordinator_conversation(self.state_dir, addr1, gen1, "conv-main")
        self.assertEqual(
            b2,
            {"bound": False, "isCoordinator": True, "coordinatorConversationId": "conv-main"},
        )
        b3 = mailbox.bind_coordinator_conversation(self.state_dir, addr1, gen1, "conv-subagent")
        self.assertEqual(
            b3,
            {"bound": False, "isCoordinator": False, "coordinatorConversationId": "conv-main"},
        )

        # Swarm subagent with different conversation_id is rejected
        with self.assertRaises(mailbox.MailboxAuthError):
            mailbox.claim_messages(
                self.state_dir,
                caller_env=env1,
                caller_cwd=self.wt1,
                conversation_id="conv-subagent",
            )
        # Main coordinator conversation_id is allowed
        ok = mailbox.send_message(
            self.state_dir,
            to=mailbox.SECRETARY_ACTOR,
            text="report from coordinator",
            caller_env=env1,
            caller_cwd=self.wt1,
            conversation_id="conv-main",
        )
        self.assertFalse(ok["deduplicated"])

    def test_wake_inbox_and_summarize_zero_leak_and_no_grants(self) -> None:
        secret_sentinel = "TOP_SECRET_PAYLOAD_98765"
        r1 = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1, employee_id="E-001")
        env1 = r1["env"]
        addr1 = r1["endpoint"]["address"]

        mailbox.send_message(
            self.state_dir,
            to="E-001",
            text=secret_sentinel,
            grants={"edit": True, "commit": True},
            caller_env={},
        )

        # First wake notifies
        w1 = mailbox.wake_mailbox(self.state_dir, caller_env=env1, caller_cwd=self.wt1)
        self.assertTrue(w1["wake"])
        self.assertEqual(w1["newlyNotifiedCount"], 1)
        self.assertEqual(w1["pendingCount"], 1)
        self.assertNotIn(secret_sentinel, json.dumps(w1))

        # Second wake does NOT rewrite mailbox.json
        mb_path = mailbox.mailbox_dir(self.state_dir) / "mailbox.json"
        mtime_before = os.stat(mb_path).st_mtime_ns
        w2 = mailbox.wake_mailbox(self.state_dir, caller_env=env1, caller_cwd=self.wt1)
        self.assertFalse(w2["wake"])
        self.assertEqual(w2["newlyNotifiedCount"], 0)
        self.assertEqual(w2["pendingCount"], 1)
        self.assertEqual(os.stat(mb_path).st_mtime_ns, mtime_before)

        # Summarize contains no message text
        summary = mailbox.summarize_mailbox(self.state_dir)
        self.assertEqual(summary["registeredCount"], 1)
        self.assertEqual(summary["endpoints"][0]["pendingCount"], 1)
        self.assertNotIn(secret_sentinel, json.dumps(summary))

        # list_inbox hides grants (grants=None, historicalOnly=True)
        inbox = mailbox.list_inbox(self.state_dir, caller_env=env1, caller_cwd=self.wt1)
        self.assertEqual(inbox["count"], 1)
        self.assertIsNone(inbox["messages"][0]["grants"])
        self.assertTrue(inbox["messages"][0]["historicalOnly"])

        # Secretary list_inbox with_actor works by employeeId
        sec_inbox = mailbox.list_inbox(self.state_dir, with_actor="E-001", caller_env={})
        self.assertEqual(sec_inbox["count"], 1)
        self.assertIsNone(sec_inbox["messages"][0]["grants"])

        # update_endpoint_runtime updates fields
        upd = mailbox.update_endpoint_runtime(self.state_dir, addr1, rex_block_id="blk-99")
        self.assertEqual(upd["rexBlockId"], "blk-99")


class TestMailboxConcurrencyAndWatch(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.state_dir = self.root / "state"
        self.state_dir.mkdir()
        self.wt1 = self.root / "wt1"
        self.wt1.mkdir()

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_multiprocess_concurrent_claim_single_winner(self) -> None:
        reg = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1, employee_id="E-001")
        env1 = reg["env"]
        mailbox.send_message(self.state_dir, to="E-001", text="single prize", caller_env={})

        code = (
            f"import json, sys; sys.path.insert(0, {SCRIPTS_DIR!r}); "
            f"import mailbox; "
            f"res = mailbox.claim_messages({str(self.state_dir)!r}); "
            f"print(json.dumps(res))"
        )
        procs = [_start_py(code, env=env1, cwd=str(self.wt1)) for _ in range(6)]
        counts = []
        for p in procs:
            out, err = p.communicate(timeout=15)
            self.assertEqual(p.returncode, 0, f"stderr={err}")
            data = json.loads(out)
            counts.append(data["count"])
        self.assertEqual(sum(counts), 1)
        self.assertEqual(counts.count(1), 1)
        self.assertEqual(counts.count(0), 5)

    def test_watch_mailbox_subprocess_lifecycle_and_zero_leak(self) -> None:
        sentinel = "ULTRA_SECRET_WATCH_BODY_XYZ123"
        reg = mailbox.register_endpoint(self.state_dir, worktree_path=self.wt1, employee_id="E-001")
        env1 = reg["env"]
        addr1 = reg["endpoint"]["address"]

        # 1) Send before watch -> immediate mail_arrived, then pending_unclaimed
        mailbox.send_message(self.state_dir, to="E-001", text=sentinel, caller_env={})
        w_code = (
            f"import json, sys; sys.path.insert(0, {SCRIPTS_DIR!r}); "
            f"import mailbox; "
            f"res = mailbox.watch_mailbox({str(self.state_dir)!r}, timeout_seconds=5, poll_interval=0.1); "
            f"print(json.dumps(res))"
        )
        p1 = _run_py(w_code, env=env1, cwd=str(self.wt1))
        self.assertEqual(p1.returncode, 0, p1.stderr)
        self.assertNotIn(sentinel, p1.stdout)
        d1 = json.loads(p1.stdout)
        self.assertEqual(d1["status"], "mail_arrived")
        self.assertEqual(d1["pendingCount"], 1)
        self.assertEqual(d1["newlyNotifiedCount"], 1)

        p2 = _run_py(w_code, env=env1, cwd=str(self.wt1))
        self.assertEqual(p2.returncode, 0, p2.stderr)
        self.assertNotIn(sentinel, p2.stdout)
        d2 = json.loads(p2.stdout)
        self.assertEqual(d2["status"], "pending_unclaimed")
        self.assertEqual(d2["pendingCount"], 1)

        # Claim it so inbox is empty
        mailbox.claim_messages(self.state_dir, caller_env=env1, caller_cwd=self.wt1)

        # 2) Start blocking watch in subprocess, check active & already_watching, then send mail
        watcher = _start_py(w_code, env=env1, cwd=str(self.wt1))
        try:
            # Wait until watcher holds lock
            deadline = time.monotonic() + 5.0
            active_info = None
            while time.monotonic() < deadline:
                active_info = mailbox.is_watcher_active(self.state_dir, addr1)
                if active_info["active"]:
                    break
                time.sleep(0.05)
            self.assertIsNotNone(active_info)
            assert active_info is not None
            self.assertTrue(active_info["active"])
            self.assertEqual(active_info["metadata"]["pid"], watcher.pid)

            # Duplicate watcher returns already_watching immediately
            dup = _run_py(w_code, env=env1, cwd=str(self.wt1))
            self.assertEqual(dup.returncode, 0, dup.stderr)
            self.assertEqual(json.loads(dup.stdout)["status"], "already_watching")

            # Send mail while watching -> wakes quickly with zero body leak
            t0 = time.monotonic()
            mailbox.send_message(self.state_dir, to="E-001", text=sentinel, caller_env={})
            out, err = watcher.communicate(timeout=5)
            elapsed = time.monotonic() - t0
            self.assertEqual(watcher.returncode, 0, err)
            self.assertLess(elapsed, 2.0)
            self.assertNotIn(sentinel, out)
            res = json.loads(out)
            self.assertEqual(res["status"], "mail_arrived")
            self.assertEqual(res["pendingCount"], 1)
        finally:
            if watcher.poll() is None:
                watcher.kill()
                watcher.wait()

        # Watcher lock released after exit
        self.assertFalse(mailbox.is_watcher_active(self.state_dir, addr1)["active"])
        mailbox.claim_messages(self.state_dir, caller_env=env1, caller_cwd=self.wt1)

        # 3) Retire wakes active watcher immediately with endpoint_retired
        watcher2 = _start_py(w_code, env=env1, cwd=str(self.wt1))
        try:
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if mailbox.is_watcher_active(self.state_dir, addr1)["active"]:
                    break
                time.sleep(0.05)
            self.assertTrue(mailbox.is_watcher_active(self.state_dir, addr1)["active"])

            t0 = time.monotonic()
            mailbox.retire_endpoint(self.state_dir, addr1, reason="done")
            out, err = watcher2.communicate(timeout=5)
            elapsed = time.monotonic() - t0
            self.assertEqual(watcher2.returncode, 0, err)
            self.assertLess(elapsed, 2.0)
            self.assertEqual(json.loads(out), {"ok": True, "status": "endpoint_retired"})
        finally:
            if watcher2.poll() is None:
                watcher2.kill()
                watcher2.wait()

    def test_watch_mailbox_timeout(self) -> None:
        res = mailbox.watch_mailbox(
            self.state_dir,
            timeout_seconds=0.15,
            poll_interval=0.05,
            caller_env={},
        )
        self.assertEqual(res, {"ok": True, "status": "timeout", "pendingCount": 0})


if __name__ == "__main__":
    unittest.main()
