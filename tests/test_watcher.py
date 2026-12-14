"""Real-subprocess tests for the one-shot blocking mailbox watcher (scripts/watcher.py)."""
from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
import select
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

PACKAGE = Path(__file__).resolve().parents[1]
SCRIPTS = PACKAGE / "scripts"
sys.path.insert(0, str(SCRIPTS))

import employees
import layout
import letters
import watcher
import workbench as wb


def _spawn_watcher(
    root: str,
    *,
    timeout: float = 10.0,
    poll_interval: float = 5.0,
    env: dict[str, str],
    cwd: str,
    conversation_id: str | None = None,
    force_poll: bool = False,
) -> subprocess.Popen[str]:
    code = (
        "import json, sys; "
        f"sys.path.insert(0, {str(SCRIPTS)!r}); "
        "import watcher; "
        f"res = watcher.watch({root!r}, timeout={timeout!r}, poll_interval={poll_interval!r}, "
        f"cwd={cwd!r}, conversation_id={conversation_id!r}, force_poll={force_poll!r}); "
        "print(json.dumps(res, ensure_ascii=False))"
    )
    proc_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **env}
    return subprocess.Popen(
        [sys.executable, "-B", "-c", code],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=proc_env,
        cwd=cwd,
    )


def _wait_active(root: str, actor: str, generation: str, deadline: float = 3.0) -> None:
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        if wb.is_watcher_active(root, actor, generation):
            return
        time.sleep(0.02)
    raise AssertionError(f"Watcher did not become active for {actor}")


def _finish(proc: subprocess.Popen[str], timeout: float = 6.0) -> dict:
    out, err = proc.communicate(timeout=timeout)
    if proc.returncode != 0:
        raise AssertionError(f"Watcher exited {proc.returncode}: {err}\nstdout={out}")
    return json.loads(out)


class TestWatcher(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.agy = self.base / "bin" / "agy"
        self.agy.parent.mkdir()
        self.agy.write_text("#!/bin/sh\nexit 0\n")
        self.agy.chmod(0o700)
        env_patch = mock.patch.dict(os.environ, {"PATH": os.environ.get("PATH", "/usr/bin:/bin")}, clear=True)
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self.desk = self.base / "desk"
        self.desk.mkdir()
        self.root = str(self.desk)
        wb.init(self.root)
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.root)

        self.wt = self.desk / "worktrees" / "worker-a"
        self.wt.mkdir(parents=True)
        self.emp_id = employees.register(self.root, str(self.wt), agy_bin=str(self.agy))["id"]
        self.emp_gen = wb.load(self.root)["trees"][self.emp_id]["generation"]
        self.emp_cid = "emp-cid-watch-1"
        employees.bind_coordinator(self.root, self.emp_id, self.emp_gen, str(self.wt), self.emp_cid)
        self.emp_env = {
            layout.ENV_ROOT: self.root,
            layout.ENV_ID: self.emp_id,
            layout.ENV_GENERATION: self.emp_gen,
            "ANTIGRAVITY_CONVERSATION_ID": self.emp_cid,
        }
        self.sec_cid = "sec-cid-watch-1"
        self.sec_session = employees.activate_secretary(self.root, self.sec_cid)
        self.sec_gen = self.sec_session["generation"]

    def _assert_no_secrets(self, text: str, *secrets_list: str) -> None:
        for secret in secrets_list:
            self.assertNotIn(secret, text)

    def test_pending_unclaimed_and_zero_leakage(self) -> None:
        body = "SECRET_MAIL_BODY_12345"
        grant = "SECRET_GRANT_TOKEN_98765"
        letters.send(self.root, to=self.emp_id, text=body, grant=grant, env={}, cwd=self.root, conversation_id=self.sec_cid)

        res = watcher.watch(self.root, timeout=5.0, poll_interval=1.0, env=self.emp_env, cwd=str(self.wt))
        self.assertEqual(res, {"status": "pending_unclaimed", "actor": self.emp_id, "pendingCount": 1})
        self._assert_no_secrets(json.dumps(res), body, grant, self.emp_gen)

        lock_path = Path(wb.watcher_lock_path(self.root, self.emp_id, self.emp_gen))
        self.assertTrue(lock_path.is_file())
        self.assertFalse(wb.is_watcher_active(self.root, self.emp_id, self.emp_gen))
        self._assert_no_secrets(lock_path.read_text(encoding="utf-8"), body, grant, self.emp_gen)

    def test_already_watching_cross_process(self) -> None:
        proc = _spawn_watcher(self.root, timeout=10.0, poll_interval=5.0, env=self.emp_env, cwd=str(self.wt))
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        _wait_active(self.root, self.emp_id, self.emp_gen)

        dup = watcher.watch(self.root, timeout=5.0, poll_interval=1.0, env=self.emp_env, cwd=str(self.wt))
        self.assertEqual(dup, {"status": "already_watching", "actor": self.emp_id, "pendingCount": 0})

        letters.send(self.root, to=self.emp_id, text="wake up", env={}, cwd=self.root, conversation_id=self.sec_cid)
        res = _finish(proc)
        self.assertEqual(res["status"], "mail_arrived")
        self.assertEqual(res["pendingCount"], 1)
        self.assertFalse(wb.is_watcher_active(self.root, self.emp_id, self.emp_gen))

    @unittest.skipUnless(hasattr(select, "kqueue"), "kqueue is required for sub-second wake test")
    def test_kqueue_subsecond_wakeup_on_cross_process_send(self) -> None:
        proc = _spawn_watcher(self.root, timeout=10.0, poll_interval=5.0, env=self.emp_env, cwd=str(self.wt))
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        _wait_active(self.root, self.emp_id, self.emp_gen)

        body = "KQUEUE_SECRET_BODY"
        grant = "KQUEUE_SECRET_GRANT"
        t0 = time.monotonic()
        letters.send(self.root, to=self.emp_id, text=body, grant=grant, env={}, cwd=self.root, conversation_id=self.sec_cid)
        res = _finish(proc)
        elapsed = time.monotonic() - t0

        self.assertEqual(res, {"status": "mail_arrived", "actor": self.emp_id, "pendingCount": 1})
        self.assertLess(elapsed, 0.5, f"Expected kqueue wake < 0.5s, got {elapsed:.3f}s")
        self._assert_no_secrets(json.dumps(res), body, grant, self.emp_gen)

    def test_force_poll_fallback(self) -> None:
        proc = _spawn_watcher(
            self.root, timeout=5.0, poll_interval=0.05, env=self.emp_env, cwd=str(self.wt), force_poll=True
        )
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        _wait_active(self.root, self.emp_id, self.emp_gen)

        letters.send(self.root, to=self.emp_id, text="poll wake", env={}, cwd=self.root, conversation_id=self.sec_cid)
        res = _finish(proc)
        self.assertEqual(res, {"status": "mail_arrived", "actor": self.emp_id, "pendingCount": 1})

    def test_retire_and_replace_trigger_endpoint_retired(self) -> None:
        proc = _spawn_watcher(self.root, timeout=10.0, poll_interval=5.0, env=self.emp_env, cwd=str(self.wt))
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        _wait_active(self.root, self.emp_id, self.emp_gen)

        employees.retire(self.root, self.emp_id)
        self.assertEqual(_finish(proc), {"status": "endpoint_retired", "actor": self.emp_id, "pendingCount": 0})

        # Register + replace on same worktree also triggers endpoint_retired.
        emp2 = employees.register(self.root, str(self.wt), agy_bin=str(self.agy))["id"]
        gen2 = wb.load(self.root)["trees"][emp2]["generation"]
        employees.bind_coordinator(self.root, emp2, gen2, str(self.wt), "emp-cid-2")
        env2 = {
            layout.ENV_ROOT: self.root,
            layout.ENV_ID: emp2,
            layout.ENV_GENERATION: gen2,
            "ANTIGRAVITY_CONVERSATION_ID": "emp-cid-2",
        }
        proc2 = _spawn_watcher(self.root, timeout=10.0, poll_interval=5.0, env=env2, cwd=str(self.wt))
        self.addCleanup(lambda: proc2.kill() if proc2.poll() is None else None)
        _wait_active(self.root, emp2, gen2)

        employees.register(self.root, str(self.wt), replace=emp2, agy_bin=str(self.agy))
        self.assertEqual(_finish(proc2), {"status": "endpoint_retired", "actor": emp2, "pendingCount": 0})

    def test_secretary_deactivate_and_takeover_trigger_session_changed(self) -> None:
        # Mismatched CID rejected before watching.
        with self.assertRaises(PermissionError):
            watcher.watch(self.root, timeout=1.0, env={}, cwd=self.root, conversation_id="wrong-cid")

        # Deactivate triggers session_changed.
        proc = _spawn_watcher(
            self.root, timeout=10.0, poll_interval=5.0, env={}, cwd=self.root, conversation_id=self.sec_cid
        )
        self.addCleanup(lambda: proc.kill() if proc.poll() is None else None)
        _wait_active(self.root, "secretary", self.sec_gen)
        employees.deactivate_secretary(self.root, self.sec_cid)
        self.assertEqual(_finish(proc), {"status": "session_changed", "actor": "secretary", "pendingCount": 0})

        # Takeover triggers session_changed.
        s2 = employees.activate_secretary(self.root, "sec-cid-2")
        proc2 = _spawn_watcher(
            self.root, timeout=10.0, poll_interval=5.0, env={}, cwd=self.root, conversation_id="sec-cid-2"
        )
        self.addCleanup(lambda: proc2.kill() if proc2.poll() is None else None)
        _wait_active(self.root, "secretary", s2["generation"])
        employees.activate_secretary(self.root, "sec-cid-3")
        self.assertEqual(_finish(proc2), {"status": "session_changed", "actor": "secretary", "pendingCount": 0})

    def test_timeout(self) -> None:
        t0 = time.monotonic()
        res = watcher.watch(self.root, timeout=0.08, poll_interval=0.04, env=self.emp_env, cwd=str(self.wt))
        self.assertEqual(res, {"status": "timeout", "actor": self.emp_id, "pendingCount": 0})
        self.assertGreaterEqual(time.monotonic() - t0, 0.06)

    def test_acquire_lock_retries_past_transient_probe_contention(self) -> None:
        lock_path = wb.watcher_lock_path(self.root, self.emp_id, self.emp_gen)
        probe_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        fcntl.flock(probe_fd, fcntl.LOCK_SH | fcntl.LOCK_NB)

        def release() -> None:
            time.sleep(0.01)
            fcntl.flock(probe_fd, fcntl.LOCK_UN)
            os.close(probe_fd)

        t = threading.Thread(target=release)
        t.start()
        fd = watcher._acquire_lock(lock_path, self.emp_id)
        t.join(timeout=2)
        self.assertIsNotNone(fd)
        assert fd is not None
        os.close(fd)


if __name__ == "__main__":
    unittest.main()
