"""Real-subprocess tests for hooks.json and scripts/hook_dispatcher.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock

PACKAGE = Path(__file__).resolve().parents[1]
SCRIPTS = PACKAGE / "scripts"
CTL_PATH = str(SCRIPTS / "secretaryctl.py")
SKILL_PATH = str(PACKAGE / "skills" / "secretary" / "SKILL.md")
sys.path.insert(0, str(SCRIPTS))

import employees
import layout
import letters
import workbench as wb


def _run_hook(
    payload: dict | str,
    *,
    env: dict[str, str] | None = None,
) -> tuple[int, dict, float]:
    raw = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    proc_env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **(env or {})}
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-B", "./scripts/hook_dispatcher.py"],
        input=raw,
        capture_output=True,
        text=True,
        cwd=str(PACKAGE),
        env=proc_env,
        timeout=10,
    )
    elapsed_ms = (time.monotonic() - t0) * 1000.0
    return proc.returncode, json.loads(proc.stdout), elapsed_ms


class TestHooks(unittest.TestCase):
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

        self.art = self.base / "artifacts"
        self.art.mkdir()
        self.wt = self.desk / "worktrees" / "worker-1"
        self.wt.mkdir(parents=True)

        self.emp_id = employees.register(self.root, str(self.wt), agy_bin=str(self.agy))["id"]
        self.emp_gen = wb.load(self.root)["trees"][self.emp_id]["generation"]
        self.emp_env = {
            layout.ENV_ROOT: self.root,
            layout.ENV_ID: self.emp_id,
            layout.ENV_GENERATION: self.emp_gen,
        }

    def _payload(self, event: str, *, cid: str = "conv-1", root_cid: str | None = None, **extra) -> dict:
        data: dict = {
            "hookEventName": event,
            "conversationId": cid,
            "cwd": self.root,
            "artifactDirectoryPath": str(self.art),
        }
        if root_cid is not None:
            data["rootConversationId"] = root_cid
        elif "omit_root" not in extra:
            data["rootConversationId"] = cid
        extra.pop("omit_root", None)
        data.update(extra)
        return data

    def test_hooks_json_strict_two_events(self) -> None:
        data = json.loads((PACKAGE / "hooks.json").read_text(encoding="utf-8"))
        guard = data["agy-secretary-guard"]
        self.assertEqual(set(guard.keys()), {"PreInvocation", "Stop"})
        self.assertNotIn("PreToolUse", guard)
        for event in ("PreInvocation", "Stop"):
            self.assertEqual(len(guard[event]), 1)
            self.assertEqual(guard[event][0]["type"], "command")
            self.assertEqual(guard[event][0]["command"], "python3 -B ./scripts/hook_dispatcher.py")
            self.assertEqual(guard[event][0]["timeout"], 10)

    def test_normal_session_fast_path_zero_writes_and_no_heavy_imports(self) -> None:
        empty_dir = self.base / "normal-cwd"
        empty_dir.mkdir()
        payload = self._payload("PreInvocation", cwd=str(empty_dir), invocationNum=0, lastUserInput="hello")
        # Verify in a fresh interpreter that the normal fast path never imports heavy modules.
        probe_code = (
            f"import json, sys; sys.path.insert(0, {str(SCRIPTS)!r}); import hook_dispatcher; "
            f"res = hook_dispatcher.dispatch_hook({payload!r}, env={{}}); "
            "heavy = [m for m in ('workbench', 'employees', 'letters') if m in sys.modules]; "
            "print(json.dumps({'result': res, 'heavy': heavy}))"
        )
        probe = subprocess.run([sys.executable, "-B", "-c", probe_code], capture_output=True, text=True, timeout=10)
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(json.loads(probe.stdout), {"result": {}, "heavy": []})

        # Warm once, then take median of 3 subprocess runs (< 300ms under macOS load).
        rc0, out0, _ = _run_hook(payload)
        self.assertEqual((rc0, out0), (0, {}))
        samples = []
        for _ in range(3):
            rc, out, ms = _run_hook(payload)
            self.assertEqual((rc, out), (0, {}))
            samples.append(ms)
        median_ms = sorted(samples)[1]
        self.assertLess(median_ms, 300.0, f"Fast path median took {median_ms:.1f}ms (samples={samples})")
        self.assertEqual(list(empty_dir.iterdir()), [])
        self.assertEqual(list(self.art.iterdir()), [])

    def test_subagent_and_missing_root_cid_blocked(self) -> None:
        for extra in ({"root_cid": "other-root"}, {"omit_root": True}):
            rc, out, _ = _run_hook(self._payload("PreInvocation", invocationNum=0, lastUserInput="/secretary", **extra))
            self.assertEqual((rc, out), (0, {}))
            rc, out, _ = _run_hook(
                self._payload("PreInvocation", cwd=str(self.wt), invocationNum=0, lastUserInput="hi", **extra),
                env=self.emp_env,
            )
            self.assertEqual((rc, out), (0, {}))
            rc, out, _ = _run_hook(
                self._payload("Stop", cwd=str(self.wt), terminationReason="NO_TOOL_CALL", continuationActive=False, fullyIdle=True, **extra),
                env=self.emp_env,
            )
            self.assertEqual((rc, out), (0, {}))
        self.assertIsNone(wb.load(self.root)["trees"][self.emp_id]["coordinatorConversationId"])
        self.assertIsNone(employees.current_secretary_session(self.root))

    def test_employee_bind_wake_and_stop_watch_guard(self) -> None:
        # Wrong cwd rejected without binding.
        rc, out, _ = _run_hook(
            self._payload("PreInvocation", cid="emp-1", cwd=self.root, invocationNum=0, lastUserInput="/secretary"),
            env=self.emp_env,
        )
        self.assertEqual((rc, out), (0, {}))
        self.assertIsNone(wb.load(self.root)["trees"][self.emp_id]["coordinatorConversationId"])
        self.assertEqual(list(self.art.iterdir()), [])

        # Valid cwd binds coordinator; send mail before wake to test notification & zero-leak.
        body, grant = "SECRET_TASK_BODY", "SECRET_GRANT_123"
        letters.send(self.root, to=self.emp_id, text=body, grant=grant, env={}, cwd=self.root)
        rc, out, _ = _run_hook(
            self._payload("PreInvocation", cid="emp-1", cwd=str(self.wt), invocationNum=0, lastUserInput="start"),
            env=self.emp_env,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(wb.load(self.root)["trees"][self.emp_id]["coordinatorConversationId"], "emp-1")
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("mail claim", msg)
        for secret in (body, grant, self.emp_gen):
            self.assertNotIn(secret, json.dumps(out))

        # Second PreInvocation without new mail is quiet.
        rc, out, _ = _run_hook(
            self._payload("PreInvocation", cid="emp-1", cwd=str(self.wt), invocationNum=1, lastUserInput=""),
            env=self.emp_env,
        )
        self.assertEqual((rc, out), (0, {}))

        # Stop with pending mail -> continue to claim.
        rc, out, _ = _run_hook(
            self._payload("Stop", cid="emp-1", cwd=str(self.wt), terminationReason="NO_TOOL_CALL", continuationActive=False, fullyIdle=True),
            env=self.emp_env,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out["decision"], "continue")
        self.assertIn("mail claim", out["reason"])

        # Claim mail -> Stop with fullyIdle=True and no watcher -> continue to hang mail watch.
        letters.claim(self.root, env=self.emp_env, cwd=str(self.wt), conversation_id="emp-1")
        rc, out, _ = _run_hook(
            self._payload("Stop", cid="emp-1", cwd=str(self.wt), terminationReason="NO_TOOL_CALL", continuationActive=False, fullyIdle=True),
            env=self.emp_env,
        )
        self.assertEqual(out["decision"], "continue")
        self.assertIn(CTL_PATH, out["reason"])
        self.assertIn("mail watch", out["reason"])

        # With active watcher subprocess -> Stop allows idle exit.
        watch_code = (
            f"import sys; sys.path.insert(0, {str(SCRIPTS)!r}); import watcher; "
            f"watcher.watch({self.root!r}, timeout=5.0, poll_interval=1.0, cwd={str(self.wt)!r}, conversation_id='emp-1')"
        )
        proc = subprocess.Popen(
            [sys.executable, "-B", "-c", watch_code],
            env={"PATH": os.environ.get("PATH", "/usr/bin:/bin"), **self.emp_env, "ANTIGRAVITY_CONVERSATION_ID": "emp-1"},
            cwd=str(self.wt),
        )
        self.addCleanup(lambda: (proc.kill(), proc.wait()) if proc.poll() is None else None)
        deadline = time.monotonic() + 3.0
        while not wb.is_watcher_active(self.root, self.emp_id, self.emp_gen) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(wb.is_watcher_active(self.root, self.emp_id, self.emp_gen))
        rc, out, _ = _run_hook(
            self._payload("Stop", cid="emp-1", cwd=str(self.wt), terminationReason="NO_TOOL_CALL", continuationActive=False, fullyIdle=True),
            env=self.emp_env,
        )
        self.assertEqual((rc, out), (0, {}))
        proc.kill()
        proc.wait()

    def test_secretary_lifecycle_compaction_takeover_and_stop(self) -> None:
        # Missing workbench -> no disk write and updated init auto-activation guidance.
        missing = self.base / "missing-desk"
        missing.mkdir()
        rc, out, _ = _run_hook(self._payload("PreInvocation", cwd=str(missing), invocationNum=0, lastUserInput="/secretary"))
        self.assertEqual(rc, 0)
        missing_msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("init", missing_msg)
        self.assertIn("初始化（初始化后将自动激活当前秘书会话）", missing_msg)
        self.assertEqual(list(missing.iterdir()), [])

        # Legacy workbench -> read-only protection, no disk write.
        legacy = self.base / "legacy-desk"
        (legacy / ".secretary").mkdir(parents=True)
        cfg = legacy / ".secretary" / "workbench.json"
        cfg.write_text(json.dumps({"schemaVersion": 2, "roots": []}) + "\n", encoding="utf-8")
        cfg.chmod(0o600)
        (legacy / ".secretary").chmod(0o700)
        rc, out, _ = _run_hook(self._payload("PreInvocation", cwd=str(legacy), invocationNum=0, lastUserInput="/secretary"))
        self.assertIn("旧版", out["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertFalse((legacy / ".secretary" / "state").exists())

        # Ready workbench -> enter + status + reply wake + compaction re-anchor + Stop + takeover + off.
        employees.bind_coordinator(self.root, self.emp_id, self.emp_gen, str(self.wt), "emp-cid-r")
        reply_body = "EMPLOYEE_SECRET_REPLY_777"
        letters.send(self.root, to="secretary", text=reply_body, env=self.emp_env, cwd=str(self.wt), conversation_id="emp-cid-r")

        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-1", invocationNum=0, lastUserInput="/secretary", stepCount=10))
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<agy-secretary>", msg)
        self.assertIn(SKILL_PATH, msg)
        self.assertIn("mail claim", msg)
        self.assertNotIn(reply_body, msg)
        self.assertEqual(employees.current_secretary_session(self.root)["conversationId"], "sec-1")

        # Status reports pending count without body.
        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-1", invocationNum=0, lastUserInput="/agy-secretary:secretary status", stepCount=12))
        status_msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("1 封", status_msg)
        self.assertNotIn(reply_body, status_msg)

        # Compaction (stepCount < maxObservedSteps) re-injects <agy-secretary>.
        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-1", invocationNum=0, lastUserInput="continue", stepCount=3))
        self.assertIn("<agy-secretary>", out["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Stop with unclaimed reply -> continue.
        rc, out, _ = _run_hook(self._payload("Stop", cid="sec-1", terminationReason="NO_TOOL_CALL", continuationActive=False))
        self.assertEqual(out["decision"], "continue")
        self.assertNotIn(reply_body, out["reason"])

        # Takeover by sec-2 invalidates sec-1 and clears its local binding.
        employees.activate_secretary(self.root, "sec-2")
        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-1", invocationNum=0, lastUserInput="hello", stepCount=4))
        self.assertEqual((rc, out), (0, {}))
        self.assertFalse((self.art / "scratch" / "secretary_session.json").exists())

        # sec-2 exits via /secretary off.
        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-2", invocationNum=0, lastUserInput="/secretary off"))
        self.assertIn("已退出秘书模式", out["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertIsNone(employees.current_secretary_session(self.root))

    def test_protojson_omitted_zero_and_false_defaults(self) -> None:
        # PreInvocation omitting invocationNum activates /secretary; non-zero or non-int does not.
        for bad_inv in (1, False, "0"):
            rc, out, _ = _run_hook(
                self._payload("PreInvocation", cid="sec-p", invocationNum=bad_inv, lastUserInput="/secretary")
            )
            self.assertEqual((rc, out), (0, {}))
        self.assertIsNone(employees.current_secretary_session(self.root))

        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-p", lastUserInput="/secretary"))
        self.assertEqual(rc, 0)
        self.assertIn("<agy-secretary>", out["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(employees.current_secretary_session(self.root)["conversationId"], "sec-p")

        # Employee Stop omitting continuationActive -> continue; continuationActive=True -> {}.
        employees.bind_coordinator(self.root, self.emp_id, self.emp_gen, str(self.wt), "emp-p")
        letters.send(self.root, to=self.emp_id, text="task", env={}, cwd=self.root)
        rc, out, _ = _run_hook(
            self._payload("Stop", cid="emp-p", cwd=str(self.wt), terminationReason="NO_TOOL_CALL"),
            env=self.emp_env,
        )
        self.assertEqual(rc, 0)
        self.assertEqual(out["decision"], "continue")
        rc, out, _ = _run_hook(
            self._payload("Stop", cid="emp-p", cwd=str(self.wt), terminationReason="NO_TOOL_CALL", continuationActive=True),
            env=self.emp_env,
        )
        self.assertEqual((rc, out), (0, {}))

        # Secretary Stop omitting continuationActive -> continue; continuationActive=True -> {}.
        letters.send(self.root, to="secretary", text="reply", env=self.emp_env, cwd=str(self.wt), conversation_id="emp-p")
        rc, out, _ = _run_hook(self._payload("Stop", cid="sec-p", terminationReason="NO_TOOL_CALL"))
        self.assertEqual(rc, 0)
        self.assertEqual(out["decision"], "continue")
        rc, out, _ = _run_hook(
            self._payload("Stop", cid="sec-p", terminationReason="NO_TOOL_CALL", continuationActive=True)
        )
        self.assertEqual((rc, out), (0, {}))

    def test_bad_stdin_fail_open(self) -> None:
        for bad in ("", "{not-json", "[]", "null"):
            rc, out, _ = _run_hook(bad)
            self.assertEqual((rc, out), (0, {}))

    def test_auto_attach_after_init_and_ctl_cmd_and_unknown_subcommand(self) -> None:
        import hook_dispatcher

        self.assertTrue(hook_dispatcher._ctl_cmd().startswith("python3 -B "))
        self.assertTrue(hook_dispatcher._ctl_cmd("mail claim").startswith("python3 -B "))

        # Unknown subcommand lists /secretary exit.
        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-u", invocationNum=0, lastUserInput="/secretary bogus"))
        self.assertEqual(rc, 0)
        self.assertIn("/secretary exit", out["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Unsupported schemaVersion (e.g. v4) reports found 4, expected 3.
        v4_desk = self.base / "v4-desk"
        (v4_desk / ".secretary").mkdir(parents=True)
        cfg = v4_desk / ".secretary" / "workbench.json"
        cfg.write_text(json.dumps({"schemaVersion": 4, "roots": []}) + "\n", encoding="utf-8")
        cfg.chmod(0o600)
        (v4_desk / ".secretary").chmod(0o700)
        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-v4", cwd=str(v4_desk), invocationNum=0, lastUserInput="/secretary"))
        self.assertEqual(rc, 0)
        self.assertIn("found 4, expected 3", out["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Auto-attach: session_path does not exist yet, but cwd/.secretary is already activated for sec-auto.
        session_file = self.art / "scratch" / "secretary_session.json"
        self.assertFalse(session_file.exists())

        # Before activation, normal PreInvocation in workbench dir stays quiet and does not write session_path.
        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-auto", invocationNum=0, lastUserInput="hi", stepCount=2))
        self.assertEqual((rc, out), (0, {}))
        self.assertFalse(session_file.exists())

        # Simulate secretaryctl.py init auto-activation for sec-auto, plus a pending employee reply.
        employees.activate_secretary(self.root, "sec-auto")
        employees.bind_coordinator(self.root, self.emp_id, self.emp_gen, str(self.wt), "emp-auto")
        letters.send(self.root, to="secretary", text="auto-reply", env=self.emp_env, cwd=str(self.wt), conversation_id="emp-auto")

        # Another conversation in the same dir is NOT attached.
        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="other-cid", invocationNum=0, lastUserInput="hi", stepCount=2))
        self.assertEqual((rc, out), (0, {}))
        self.assertFalse(session_file.exists())

        # First PreInvocation for sec-auto auto-attaches, writes session_path, injects <agy-secretary> and wake notice.
        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-auto", invocationNum=0, lastUserInput="next", stepCount=5))
        self.assertEqual(rc, 0)
        msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<agy-secretary>", msg)
        self.assertIn("python3 -B ", msg)
        self.assertIn("mail claim", msg)
        self.assertTrue(session_file.is_file())
        saved = json.loads(session_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["sec-auto"]["workbenchRoot"], self.root)
        self.assertEqual(saved["sec-auto"]["maxObservedSteps"], 5)

        # Subsequent PreInvocation without compaction or new mail is quiet (no duplicate identity injection).
        rc, out, _ = _run_hook(self._payload("PreInvocation", cid="sec-auto", invocationNum=0, lastUserInput="more", stepCount=6))
        self.assertEqual((rc, out), (0, {}))

    def test_auto_attach_does_not_persist_local_session_when_wake_fails(self) -> None:
        import hook_dispatcher

        session_file = self.art / "scratch" / "secretary_session.json"
        self.assertFalse(session_file.exists())
        employees.activate_secretary(self.root, "sec-retry")

        payload1 = self._payload("PreInvocation", cid="sec-retry", invocationNum=0, lastUserInput="first", stepCount=3)
        with mock.patch.object(letters, "wake", side_effect=OSError("transient wake failure")):
            out1 = hook_dispatcher.dispatch_hook(payload1, env={})
        self.assertEqual(out1, {})
        self.assertFalse(session_file.exists())

        # Once wake recovers on the next turn, <agy-secretary> is still injected and session_file is persisted.
        payload2 = self._payload("PreInvocation", cid="sec-retry", invocationNum=0, lastUserInput="second", stepCount=4)
        out2 = hook_dispatcher.dispatch_hook(payload2, env={})
        msg2 = out2["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<agy-secretary>", msg2)
        self.assertTrue(session_file.is_file())
        saved = json.loads(session_file.read_text(encoding="utf-8"))
        self.assertEqual(saved["sec-retry"]["workbenchRoot"], self.root)
        self.assertEqual(saved["sec-retry"]["maxObservedSteps"], 4)


if __name__ == "__main__":
    unittest.main()
