"""Unit tests for rex_runtime collectors, launcher, screen capture, and gated wake."""

from __future__ import annotations

import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import mailbox  # noqa: E402
import rex_runtime  # noqa: E402


class TestCollectRexState(unittest.TestCase):
    def test_two_step_collection_no_dash_a_and_ancestor_agy_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_a = os.path.realpath(os.path.join(tmp, "wt-a"))
            wt_b = os.path.realpath(os.path.join(tmp, "wt-b"))
            os.makedirs(wt_a)
            os.makedirs(wt_b)

            seen_cmds: list[list[str]] = []

            def fake_runner(cmd: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
                seen_cmds.append(list(cmd))
                if cmd == ["rex", "ls", "--json"]:
                    return 0, json.dumps({
                        "sessions": [
                            {"session_id": "session:111", "label": "work"},
                            {"session_id": "session:222", "label": "broken"},
                        ]
                    }), ""
                if cmd == ["rex", "block", "ls", "-s", "session:111", "--json"]:
                    return 0, json.dumps({
                        "blocks": [
                            {
                                "block_id": "block:term-1",
                                "label": "agy-wt-a",
                                "creator_name": "com.superlogical.terminal",
                                "flavor": "com.superlogical.terminal.shell",
                                "placement": "placed",
                                "window_id": "window:w1",
                            },
                            {
                                "block_id": "block:term-2",
                                "label": "agy-wt-b",
                                "creator_name": "com.superlogical.terminal",
                                "flavor": "com.superlogical.terminal.shell",
                                "placement": "placed",
                                "window_id": "window:w1",
                            },
                            {
                                "block_id": "block:browser-1",
                                "label": "docs",
                                "creator_name": "com.superlogical.browser",
                                "flavor": "com.superlogical.browser.web",
                                "placement": "placed",
                                "window_id": "window:w1",
                            },
                        ]
                    }), ""
                if cmd == ["rex", "block", "ls", "-s", "session:222", "--json"]:
                    return 1, "", "session disconnected"
                if cmd == ["rex", "block", "call", "-s", "session:111", "-b", "block:term-1", "process"]:
                    # Child python3 in foreground, agy in ancestors
                    return 0, json.dumps({
                        "last_exit": None,
                        "child": {"pid": 1000, "name": "zsh", "path": "/bin/zsh", "argv0": "-zsh", "cwd": wt_a},
                        "foreground": {"pid": 1050, "name": "python3", "path": "/usr/bin/python3", "argv0": "python3", "cwd": os.path.join(wt_a, "sub")},
                        "ancestors": [
                            {"pid": 1020, "name": "agy", "path": "/Users/u/.local/bin/agy", "argv0": "agy", "cwd": wt_a},
                        ],
                    }), ""
                if cmd == ["rex", "block", "call", "-s", "session:111", "-b", "block:term-1", "program_status"]:
                    return 0, json.dumps({
                        "records": [
                            {
                                "state": "working",
                                "app": "antigravity",
                                "effective_app": "antigravity",
                                "updated_at": "2026-12-14T13:12:04+08:00",
                                "owner": {"pid": 1020, "name": "agy"},
                            }
                        ]
                    }), ""
                if cmd == ["rex", "block", "call", "-s", "session:111", "-b", "block:term-2", "process"]:
                    return 0, json.dumps({
                        "last_exit": None,
                        "child": {"pid": 2020, "name": "agy", "path": "/Users/u/.local/bin/agy", "argv0": "agy", "cwd": wt_b},
                        "foreground": {"pid": 2020, "name": "agy", "path": "/Users/u/.local/bin/agy", "argv0": "agy", "cwd": wt_b},
                    }), ""
                if cmd == ["rex", "block", "call", "-s", "session:111", "-b", "block:term-2", "program_status"]:
                    return 0, json.dumps({
                        "records": [
                            {
                                "state": "blocked",
                                "kind": "permission",
                                "app": "antigravity",
                                "effective_app": "antigravity",
                                "msg": "Trust this folder?",
                                "updated_at": "2026-12-14T13:11:27+08:00",
                                "owner": {"pid": 2020, "name": "agy"},
                            }
                        ]
                    }), ""
                raise AssertionError(f"unexpected command: {cmd}")

            res = rex_runtime.collect_rex_state(runner=fake_runner, max_workers=4)
            self.assertTrue(res["ok"])
            self.assertTrue(res["partialFailure"])
            self.assertEqual(res["failedSessions"], ["session:222"])
            self.assertTrue(any("session disconnected" in w for w in res["warnings"]))

            # Strictly verify rex block ls -A is never called and block calls pass -s <sid>
            block_call_cmds = [c for c in seen_cmds if c[:3] == ["rex", "block", "call"]]
            self.assertEqual(len(block_call_cmds), 4)
            for cmd in block_call_cmds:
                self.assertEqual(cmd[3:5], ["-s", "session:111"])
            for cmd in seen_cmds:
                if cmd[:3] == ["rex", "block", "ls"]:
                    self.assertNotIn("-A", cmd)
                    self.assertIn("-s", cmd)
                # Non-terminal block must never be queried
                self.assertNotIn("block:browser-1", cmd)

            by_id = {b["blockId"]: b for b in res["blocks"]}
            self.assertEqual(set(by_id.keys()), {"block:term-1", "block:term-2"})

            b1 = by_id["block:term-1"]
            self.assertEqual(b1["sessionId"], "session:111")
            self.assertTrue(b1["alive"])
            self.assertEqual(b1["agentType"], "antigravity")
            self.assertEqual(b1["agentPid"], 1020)
            self.assertEqual(b1["agentCwd"], wt_a)
            self.assertEqual(b1["foreground"]["name"], "python3")
            self.assertEqual(b1["programState"], "working")

            b2 = by_id["block:term-2"]
            self.assertEqual(b2["sessionId"], "session:111")
            self.assertEqual(b2["agentType"], "antigravity")
            self.assertEqual(b2["agentPid"], 2020)
            self.assertEqual(b2["agentCwd"], wt_b)
            self.assertEqual(b2["programState"], "blocked")
            self.assertEqual(b2["blockedKind"], "permission")
            self.assertEqual(b2["blockedMsg"], "Trust this folder?")

    def test_rex_ls_failure_returns_ok_false(self) -> None:
        def failing_runner(cmd: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
            return 1, "", "rex daemon unavailable"

        res = rex_runtime.collect_rex_state(runner=failing_runner)
        self.assertFalse(res["ok"])
        self.assertEqual(res["blocks"], [])
        self.assertTrue(any("rex daemon unavailable" in w for w in res["warnings"]))


class TestResolveWorktreeAgentState(unittest.TestCase):
    def test_blocked_permission_and_working_and_mailbox_addressability(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_blocked = os.path.realpath(os.path.join(tmp, "wt-blocked"))
            wt_unaddr = os.path.realpath(os.path.join(tmp, "wt-unaddr"))
            wt_unknown = os.path.realpath(os.path.join(tmp, "wt-unknown"))
            wt_idle = os.path.realpath(os.path.join(tmp, "wt-idle"))
            for p in (wt_blocked, wt_unaddr, wt_unknown, wt_idle):
                os.makedirs(p)

            rex_state = {
                "ok": True,
                "partialFailure": False,
                "blocks": [
                    {
                        "blockId": "block:blk-1",
                        "sessionId": "session:1",
                        "alive": True,
                        "agentType": "antigravity",
                        "agentPid": 5001,
                        "agentCwd": wt_blocked,
                        "foreground": {"pid": 5001, "name": "agy", "cwd": wt_blocked},
                        "programState": "blocked",
                        "blockedKind": "permission",
                        "blockedMsg": "Trust this folder?",
                    }
                ],
            }
            agy_state = {
                "liveProcessesByCwd": {wt_blocked: [5001], wt_unaddr: [6001]},
                "conversations": [
                    {
                        "conversationId": "c-hist",
                        "workspacePaths": [wt_idle],
                        "status": "IDLE",
                        "notFullyIdle": False,
                        "killed": False,
                        "parentConversationId": "",
                    }
                ],
                "swarmsByRootId": {},
            }

            # Blocked permission takes top priority
            res_blocked = rex_runtime.resolve_worktree_agent_state(
                {"path": wt_blocked},
                agy_state,
                rex_state,
                mailbox_endpoints={"block:blk-1": "mail://worker-1"},
            )
            self.assertEqual(res_blocked["agentStatus"], "blocked")
            self.assertEqual(res_blocked["blockedKind"], "permission")
            self.assertEqual(res_blocked["blockedMsg"], "Trust this folder?")
            self.assertFalse(res_blocked["unaddressableLiveAgy"])
            self.assertEqual(len(res_blocked["addressableTerminals"]), 1)
            term = res_blocked["addressableTerminals"][0]
            self.assertEqual(term["blockId"], "block:blk-1")
            self.assertEqual(term["address"], "block:blk-1")
            self.assertTrue(term["hasLivePty"])
            self.assertEqual(term["mailAddress"], "mail://worker-1")

            # Live agy without Rex agy block and without mailbox -> unaddressableLiveAgy=True
            res_unaddr = rex_runtime.resolve_worktree_agent_state({"path": wt_unaddr}, agy_state, rex_state)
            self.assertEqual(res_unaddr["agentStatus"], "waiting")
            self.assertTrue(res_unaddr["unaddressableLiveAgy"])

            # With valid mailbox endpoint -> unaddressableLiveAgy=False
            res_mailed = rex_runtime.resolve_worktree_agent_state(
                {"path": wt_unaddr},
                agy_state,
                rex_state,
                mailbox_endpoints=[{"worktreePath": wt_unaddr, "address": "mail://wt-unaddr", "valid": True}],
            )
            self.assertFalse(res_mailed["unaddressableLiveAgy"])

            # Rex partialFailure with no lsof/SQLite evidence -> unknown; with SQLite history -> idle
            partial_rex = {"ok": True, "partialFailure": True, "blocks": []}
            res_unk = rex_runtime.resolve_worktree_agent_state({"path": wt_unknown}, agy_state, partial_rex)
            self.assertEqual(res_unk["agentStatus"], "unknown")

            res_idle = rex_runtime.resolve_worktree_agent_state({"path": wt_idle}, agy_state, partial_rex)
            self.assertEqual(res_idle["agentStatus"], "idle")

    def test_mailbox_real_endpoints_rex_block_id_retired_and_directory_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = os.path.join(tmp, "state")
            wt_real = os.path.realpath(os.path.join(tmp, "wt-real"))
            os.makedirs(state_dir)
            os.makedirs(wt_real)

            reg = mailbox.register_endpoint(
                state_dir,
                worktree_path=wt_real,
                employee_id="E-100",
                rex_block_id="block:real-1",
                rex_session="session:s-real",
            )
            ep_addr = reg["endpoint"]["address"]
            ep_dir_id = reg["endpoint"]["directoryIdentity"]
            endpoints = mailbox.list_endpoints(state_dir, include_retired=False)

            rex_state = {
                "ok": True,
                "partialFailure": False,
                "blocks": [
                    {
                        "blockId": "block:real-1",
                        "sessionId": "session:s-real",
                        "alive": True,
                        "processOk": True,
                        "statusOk": True,
                        "agentType": "antigravity",
                        "agentPid": 7001,
                        "agentCwd": wt_real,
                        "foreground": {"pid": 7001, "name": "agy", "cwd": wt_real},
                        "programState": "idle",
                    }
                ],
            }
            agy_state = {"liveProcessesByCwd": {wt_real: [7001]}, "conversations": [], "swarmsByRootId": {}}

            # Real list_endpoints() rexBlockId + matching directoryIdentity -> matched
            res_ok = rex_runtime.resolve_worktree_agent_state(
                {"path": wt_real, "directoryIdentity": ep_dir_id},
                agy_state,
                rex_state,
                mailbox_endpoints=endpoints,
            )
            self.assertFalse(res_ok["unaddressableLiveAgy"])
            self.assertEqual(res_ok["addressableTerminals"][0]["mailAddress"], ep_addr)

            # Directory recreated (different directoryIdentity) -> endpoint rejected, does NOT suppress unaddressableLiveAgy
            rex_no_agy = {"ok": True, "partialFailure": False, "blocks": []}
            res_mismatch = rex_runtime.resolve_worktree_agent_state(
                {"path": wt_real, "directoryIdentity": "999999:888888"},
                agy_state,
                rex_no_agy,
                mailbox_endpoints=endpoints,
            )
            self.assertTrue(res_mismatch["unaddressableLiveAgy"])

            # Retired endpoint -> rejected even if passed in list
            mailbox.retire_endpoint(state_dir, ep_addr, reason="done")
            all_endpoints = mailbox.list_endpoints(state_dir, include_retired=True)
            res_retired = rex_runtime.resolve_worktree_agent_state(
                {"path": wt_real, "directoryIdentity": ep_dir_id},
                agy_state,
                rex_no_agy,
                mailbox_endpoints=all_endpoints,
            )
            self.assertTrue(res_retired["unaddressableLiveAgy"])
            res_retired_with_blk = rex_runtime.resolve_worktree_agent_state(
                {"path": wt_real, "directoryIdentity": ep_dir_id},
                agy_state,
                rex_state,
                mailbox_endpoints=all_endpoints,
            )
            self.assertIsNone(res_retired_with_blk["addressableTerminals"][0]["mailAddress"])

    def test_status_ok_false_returns_unknown_unless_working_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = os.path.realpath(os.path.join(tmp, "wt-stat-fail"))
            os.makedirs(wt)
            rex_state = {
                "ok": True,
                "partialFailure": True,
                "blocks": [
                    {
                        "blockId": "block:stat-fail",
                        "sessionId": "session:1",
                        "alive": True,
                        "processOk": True,
                        "statusOk": False,
                        "agentType": "antigravity",
                        "agentPid": 8100,
                        "agentCwd": wt,
                        "foreground": {"pid": 8100, "name": "agy", "cwd": wt},
                        "programState": "unknown",
                    }
                ],
            }
            idle_agy = {
                "liveProcessesByCwd": {wt: [8100]},
                "conversations": [
                    {
                        "conversationId": "c-1",
                        "workspacePaths": [wt],
                        "status": "IDLE",
                        "notFullyIdle": False,
                        "killed": False,
                        "parentConversationId": "",
                    }
                ],
                "swarmsByRootId": {},
            }
            res_unknown = rex_runtime.resolve_worktree_agent_state({"path": wt}, idle_agy, rex_state)
            self.assertEqual(res_unknown["agentStatus"], "unknown")

            # Active SQLite/lsof working evidence still yields working
            working_agy = {
                "liveProcessesByCwd": {wt: [8100]},
                "conversations": [
                    {
                        "conversationId": "c-1",
                        "workspacePaths": [wt],
                        "status": "RUNNING",
                        "notFullyIdle": True,
                        "killed": False,
                        "parentConversationId": "",
                    }
                ],
                "swarmsByRootId": {},
            }
            res_working = rex_runtime.resolve_worktree_agent_state({"path": wt}, working_agy, rex_state)
            self.assertEqual(res_working["agentStatus"], "working")


class TestScreenCaptureAndLaunch(unittest.TestCase):
    def test_read_terminal_screen_tail(self) -> None:
        captured_cmds: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout: float = 8.0) -> tuple[int, str, str]:
            captured_cmds.append(cmd)
            return 0, "\n".join(f"line-{i}" for i in range(50)) + "\n", ""

        res = rex_runtime.read_terminal_screen_tail("block:abc", lines=5, runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(captured_cmds[0], ["rex", "capture", "-b", "block:abc", "--trim", "--unwrap"])
        self.assertEqual(res["blockId"], "block:abc")
        self.assertEqual(res["terminal"], "block:abc")
        self.assertEqual(res["lineCount"], 5)
        self.assertEqual(res["lines"], ["line-45", "line-46", "line-47", "line-48", "line-49"])

        zero = rex_runtime.read_terminal_screen_tail("block:abc", lines=0, runner=fake_runner)
        self.assertTrue(zero["ok"])
        self.assertEqual(zero["lines"], [])
        self.assertEqual(zero["lineCount"], 0)

        with_sess = rex_runtime.read_terminal_screen_tail(
            "block:abc", lines=3, session="session:remote-9", runner=fake_runner
        )
        self.assertTrue(with_sess["ok"])
        self.assertEqual(
            captured_cmds[-1],
            ["rex", "capture", "-s", "session:remote-9", "-b", "block:abc", "--trim", "--unwrap"],
        )

    def test_build_agent_launch_argv_and_launch_redaction(self) -> None:
        def fake_which(name: str) -> str | None:
            return f"/usr/local/bin/{name}"

        secret_gen = "gen-secret-token-99999"
        secret_id = "sec-id-secret-88888"
        long_prompt = "Please review PR #42 and fix all failing unit tests across the entire repository right now."

        argv = rex_runtime.build_agent_launch_argv(
            "antigravity",
            long_prompt,
            env_overrides={
                "AGY_SECRETARY_GENERATION": secret_gen,
                "AGY_SECRETARY_ID": secret_id,
            },
            agy_args=["--model", "gemini-2.5-pro"],
            binary_resolver=fake_which,
        )
        self.assertEqual(
            argv[:6],
            [
                "/usr/bin/env",
                "-u",
                "ANTIGRAVITY_CONVERSATION_ID",
                "-u",
                "AGY_SECRETARY_ROLE",
                f"AGY_SECRETARY_GENERATION={secret_gen}",
            ],
        )
        self.assertEqual(argv[-5:], ["/usr/local/bin/agy", "--model", "gemini-2.5-pro", "-i", long_prompt])

        codex_argv = rex_runtime.build_agent_launch_argv("codex", "fix bug", binary_resolver=fake_which)
        self.assertEqual(codex_argv, ["/usr/local/bin/codex", "fix bug"])

        claude_argv = rex_runtime.build_agent_launch_argv("claude", "fix bug", binary_resolver=fake_which)
        self.assertEqual(claude_argv, ["/usr/local/bin/claude", "fix bug"])

        with tempfile.TemporaryDirectory() as tmp:
            seen_cmds: list[list[str]] = []

            def fake_launch_runner(cmd: list[str], timeout: float = 15.0) -> tuple[int, str, str]:
                seen_cmds.append(cmd)
                return 0, json.dumps({
                    "window_id": "window:w-99",
                    "block_ids": ["block:b-99"],
                    "revision": 42,
                }), ""

            res = rex_runtime.launch_rex_process(
                tmp,
                argv,
                session="session:s1",
                label="emp-1",
                focus=False,
                keep_open=True,
                runner=fake_launch_runner,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["blockId"], "block:b-99")
            self.assertEqual(res["windowId"], "window:w-99")
            self.assertEqual(res["revision"], 42)

            actual_cmd = seen_cmds[0]
            self.assertIn("--shell=none", actual_cmd)
            self.assertIn("--focus=false", actual_cmd)
            self.assertIn("--json", actual_cmd)
            self.assertIn("--keep-open", actual_cmd)
            self.assertNotIn("--env", actual_cmd)

            # Verify redaction never exposes secret tokens or long prompt
            joined_redacted = " ".join(res["commandRedacted"])
            self.assertNotIn(secret_gen, joined_redacted)
            self.assertNotIn(secret_id, joined_redacted)
            self.assertNotIn(long_prompt, joined_redacted)
            self.assertIn("AGY_SECRETARY_GENERATION=<redacted>", res["commandRedacted"])
            self.assertIn("AGY_SECRETARY_ID=<redacted>", res["commandRedacted"])
            self.assertIn("<redacted-prompt>", res["commandRedacted"])


class TestWakeIdleRexBlock(unittest.TestCase):
    def _make_runner(
        self,
        *,
        proc_payload: dict,
        status_payload: dict,
        send_rc: int = 0,
        enter_rc: int = 0,
        calls: list[tuple[list[str], str | None]],
    ):
        def fake_runner(
            cmd: list[str],
            timeout: float = 8.0,
            input_text: str | None = None,
        ) -> tuple[int, str, str]:
            calls.append((list(cmd), input_text))
            if cmd[:3] == ["rex", "block", "call"] and cmd[-1] == "process":
                return 0, json.dumps(proc_payload), ""
            if cmd[:3] == ["rex", "block", "call"] and cmd[-1] == "program_status":
                return 0, json.dumps(status_payload), ""
            if cmd[:2] == ["rex", "send"]:
                return send_rc, "", "" if send_rc == 0 else "send error"
            if cmd[:2] == ["rex", "send-key"]:
                return enter_rc, "", "" if enter_rc == 0 else "enter error"
            raise AssertionError(f"unexpected cmd: {cmd}")

        return fake_runner

    def test_wake_idle_passes_all_4_gates_and_uses_stdin(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = os.path.realpath(tmp)
            calls: list[tuple[list[str], str | None]] = []
            runner = self._make_runner(
                proc_payload={
                    "last_exit": None,
                    "foreground": {"pid": 7777, "name": "agy", "cwd": wt},
                },
                status_payload={
                    "records": [
                        {
                            "state": "idle",
                            "app": "antigravity",
                            "updated_at": "2026-12-14T13:12:04+08:00",
                            "owner": {"pid": 7777, "name": "agy"},
                        }
                    ]
                },
                calls=calls,
            )
            agy_state = {
                "liveProcessesByCwd": {wt: [7777]},
                "conversations": [
                    {
                        "conversationId": "c1",
                        "workspacePaths": [wt],
                        "status": "IDLE",
                        "notFullyIdle": False,
                        "killed": False,
                        "parentConversationId": "",
                    }
                ],
                "swarmsByRootId": {},
            }
            msg = "Check your mailbox now."
            res = rex_runtime.wake_idle_rex_block(
                "block:idle-1",
                msg,
                expected_worktree_path=wt,
                agy_state=agy_state,
                runner=runner,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(res["status"], "woken")
            self.assertTrue(res["sent"])
            self.assertTrue(res["enterSent"])

            send_calls = [(c, inp) for c, inp in calls if c[:2] == ["rex", "send"]]
            self.assertEqual(len(send_calls), 1)
            self.assertEqual(send_calls[0][0], ["rex", "send", "-b", "block:idle-1"])
            self.assertNotIn(msg, send_calls[0][0])
            self.assertEqual(send_calls[0][1], msg)

            enter_calls = [c for c, _ in calls if c[:2] == ["rex", "send-key"]]
            self.assertEqual(enter_calls, [["rex", "send-key", "-b", "block:idle-1", "enter"]])

    def test_wake_rejects_non_idle_states_and_wrong_foreground_and_worktree_and_swarm(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = os.path.realpath(os.path.join(tmp, "wt1"))
            other_wt = os.path.realpath(os.path.join(tmp, "wt2"))
            os.makedirs(wt)
            os.makedirs(other_wt)

            # Gate 3: working / blocked / done / error / empty records all rejected
            for bad_state in ("working", "blocked", "done", "error"):
                calls: list[tuple[list[str], str | None]] = []
                runner = self._make_runner(
                    proc_payload={"last_exit": None, "foreground": {"pid": 8001, "name": "agy", "cwd": wt}},
                    status_payload={"records": [{"state": bad_state, "owner": {"pid": 8001, "name": "agy"}}]},
                    calls=calls,
                )
                res = rex_runtime.wake_idle_rex_block("block:b1", "wake", expected_worktree_path=wt, runner=runner)
                self.assertFalse(res["ok"], f"state={bad_state} must be rejected")
                self.assertEqual(res["gate"], "program_status")
                self.assertFalse(any(c[:2] == ["rex", "send"] for c, _ in calls))

            # Gate 1: non-agy foreground (e.g. python3) rejected
            calls = []
            runner = self._make_runner(
                proc_payload={
                    "last_exit": None,
                    "foreground": {"pid": 8002, "name": "python3", "cwd": wt},
                    "ancestors": [{"pid": 8001, "name": "agy", "cwd": wt}],
                },
                status_payload={"records": [{"state": "idle", "owner": {"pid": 8001, "name": "agy"}}]},
                calls=calls,
            )
            res = rex_runtime.wake_idle_rex_block("block:b1", "wake", expected_worktree_path=wt, runner=runner)
            self.assertFalse(res["ok"])
            self.assertEqual(res["gate"], "foreground_process")
            self.assertFalse(any(c[:2] == ["rex", "send"] for c, _ in calls))

            # Gate 2: mismatched worktree path rejected
            calls = []
            runner = self._make_runner(
                proc_payload={"last_exit": None, "foreground": {"pid": 8001, "name": "agy", "cwd": other_wt}},
                status_payload={"records": [{"state": "idle", "owner": {"pid": 8001, "name": "agy"}}]},
                calls=calls,
            )
            res = rex_runtime.wake_idle_rex_block("block:b1", "wake", expected_worktree_path=wt, runner=runner)
            self.assertFalse(res["ok"])
            self.assertEqual(res["gate"], "worktree_path")

            # Gate 4: active swarm / running conversation rejected
            calls = []
            runner = self._make_runner(
                proc_payload={"last_exit": None, "foreground": {"pid": 8001, "name": "agy", "cwd": wt}},
                status_payload={"records": [{"state": "idle", "owner": {"pid": 8001, "name": "agy"}}]},
                calls=calls,
            )
            busy_agy = {
                "liveProcessesByCwd": {wt: [8001]},
                "conversations": [
                    {
                        "conversationId": "root-1",
                        "workspacePaths": [wt],
                        "status": "RUNNING",
                        "notFullyIdle": True,
                        "killed": False,
                        "parentConversationId": "",
                    }
                ],
                "swarmsByRootId": {
                    "root-1": {"working": 2, "waiting": 0, "memberConversationIds": ["m1", "m2"]},
                },
            }
            res = rex_runtime.wake_idle_rex_block(
                "block:b1", "wake", expected_worktree_path=wt, agy_state=busy_agy, runner=runner
            )
            self.assertFalse(res["ok"])
            self.assertEqual(res["gate"], "agy_swarm_state")
            self.assertFalse(any(c[:2] == ["rex", "send"] for c, _ in calls))

    def test_wake_send_ok_enter_fail_returns_wake_uncertain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = os.path.realpath(tmp)
            calls: list[tuple[list[str], str | None]] = []
            runner = self._make_runner(
                proc_payload={"last_exit": None, "foreground": {"pid": 9001, "name": "agy", "cwd": wt}},
                status_payload={"records": [{"state": "idle", "owner": {"pid": 9001, "name": "agy"}}]},
                send_rc=0,
                enter_rc=1,
                calls=calls,
            )
            res = rex_runtime.wake_idle_rex_block("block:b-uncertain", "wake", expected_worktree_path=wt, runner=runner)
            self.assertFalse(res["ok"])
            self.assertEqual(res["status"], "wake_uncertain")
            self.assertTrue(res["sent"])
            self.assertFalse(res["enterSent"])

    def test_wake_passes_session_flag_and_rejects_unavailable_agy_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = os.path.realpath(tmp)
            calls: list[tuple[list[str], str | None]] = []
            runner = self._make_runner(
                proc_payload={"last_exit": None, "foreground": {"pid": 9100, "name": "agy", "cwd": wt}},
                status_payload={"records": [{"state": "idle", "owner": {"pid": 9100, "name": "agy"}}]},
                calls=calls,
            )

            # Cross-session wake must attach -s <session> to block call, send, and send-key
            res = rex_runtime.wake_idle_rex_block(
                "block:cross-1",
                "Check mailbox.",
                session="session:other-2",
                expected_worktree_path=wt,
                runner=runner,
            )
            self.assertTrue(res["ok"])
            self.assertEqual(
                [c for c, _ in calls],
                [
                    ["rex", "block", "call", "-s", "session:other-2", "-b", "block:cross-1", "process"],
                    ["rex", "block", "call", "-s", "session:other-2", "-b", "block:cross-1", "program_status"],
                    ["rex", "send", "-s", "session:other-2", "-b", "block:cross-1"],
                    ["rex", "send-key", "-s", "session:other-2", "-b", "block:cross-1", "enter"],
                ],
            )

            # agy_state with ok=False must reject wake without calling rex send
            calls_unavail: list[tuple[list[str], str | None]] = []
            runner_unavail = self._make_runner(
                proc_payload={"last_exit": None, "foreground": {"pid": 9100, "name": "agy", "cwd": wt}},
                status_payload={"records": [{"state": "idle", "owner": {"pid": 9100, "name": "agy"}}]},
                calls=calls_unavail,
            )
            rej = rex_runtime.wake_idle_rex_block(
                "block:cross-1",
                "Check mailbox.",
                session="session:other-2",
                expected_worktree_path=wt,
                agy_state={"ok": False, "warnings": ["sqlite unavailable"]},
                runner=runner_unavail,
            )
            self.assertFalse(rej["ok"])
            self.assertEqual(rej["status"], "rejected")
            self.assertEqual(rej["reason"], "agy_state_unavailable")
            self.assertFalse(rej["sent"])
            self.assertFalse(any(c[:2] == ["rex", "send"] for c, _ in calls_unavail))


class TestCollectAgyStateCompatibility(unittest.TestCase):
    def test_collect_agy_state_three_signals(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = os.path.realpath(os.path.join(tmp, "wt"))
            os.makedirs(wt_dir)
            db_path = os.path.join(tmp, "conversation_summaries.db")
            conn = sqlite3.connect(db_path)
            conn.execute(
                "CREATE TABLE conversation_summaries ("
                "conversation_id TEXT, workspace_uris TEXT, status TEXT, "
                "not_fully_idle INTEGER, killed INTEGER, parent_conversation_id TEXT, last_modified_time TEXT)"
            )
            conn.execute(
                "INSERT INTO conversation_summaries VALUES (?, ?, ?, ?, ?, ?, ?)",
                ("root-1", json.dumps([f"file://{wt_dir}"]), "RUNNING", 1, 0, "", "2026-12-14T06:00:00Z"),
            )
            conn.commit()
            conn.close()

            brain_dir = os.path.join(tmp, "brain")
            swarm_dir = os.path.join(brain_dir, "root-1", ".system_generated", "swarm")
            os.makedirs(swarm_dir)
            with open(os.path.join(swarm_dir, "swarm.json"), "w", encoding="utf-8") as fh:
                json.dump({"swarm_id": "root-1"}, fh)
            with open(os.path.join(swarm_dir, "members.json"), "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "members": {
                            "w1": {"conversation_id": "c1", "wake_mode": "working", "killed": False},
                            "w2": {"conversation_id": "c2", "wake_mode": "waiting", "killed": False},
                            "w3": {"conversation_id": "c3", "wake_mode": "working", "killed": True},
                        }
                    },
                    fh,
                )

            def fake_lsof(cmd: list[str], **_: object) -> tuple[int, str, str]:
                return 0, f"p4321\nn{wt_dir}\n", ""

            agy = rex_runtime.collect_agy_state(brain_dir=brain_dir, db_path=db_path, runner=fake_lsof)
            self.assertEqual(agy["warnings"], [])
            self.assertEqual(agy["liveProcessesByCwd"][wt_dir], [4321])
            self.assertEqual(agy["swarmsByRootId"]["root-1"]["working"], 1)
            self.assertEqual(agy["swarmsByRootId"]["root-1"]["waiting"], 1)

            resolved = rex_runtime.resolve_worktree_agent_state({"path": wt_dir}, agy)
            self.assertEqual(resolved["agentStatus"], "working")
            self.assertTrue(resolved["isSwarm"])
            self.assertEqual(resolved["swarmStatus"], "working")
            self.assertEqual(resolved["liveAgyPids"], [4321])


if __name__ == "__main__":
    unittest.main()
