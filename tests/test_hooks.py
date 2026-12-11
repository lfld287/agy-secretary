from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import tempfile
import unittest

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
CTL_PATH = os.path.join(SCRIPTS_DIR, "secretaryctl.py")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import hook_dispatcher  # noqa: E402
import state_store  # noqa: E402
import workbench  # noqa: E402


class TestHooksJson(unittest.TestCase):
    def test_hooks_json_schema(self) -> None:
        hooks_path = os.path.join(REPO_ROOT, "hooks.json")
        with open(hooks_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertIn("secretary-guard", data)
        guard = data["secretary-guard"]
        for flat_event in ("SessionStart", "PreInvocation", "Stop"):
            self.assertIsInstance(guard[flat_event], list)
            self.assertEqual(len(guard[flat_event]), 1)
            self.assertEqual(guard[flat_event][0]["type"], "command")
            self.assertEqual(
                guard[flat_event][0]["command"], "python3 ./scripts/hook_dispatcher.py"
            )
            self.assertEqual(guard[flat_event][0]["timeout"], 10)

        self.assertEqual(
            guard["PreToolUse"][0]["matcher"], "write_file|edit_file|run_command|swarm"
        )
        self.assertEqual(
            guard["PreToolUse"][0]["hooks"][0]["command"],
            "python3 ./scripts/hook_dispatcher.py",
        )
        self.assertEqual(guard["PreToolUse"][0]["hooks"][0]["timeout"], 10)
        self.assertEqual(guard["PostToolUse"][0]["matcher"], "run_command")
        self.assertEqual(
            guard["PostToolUse"][0]["hooks"][0]["command"],
            "python3 ./scripts/hook_dispatcher.py",
        )
        self.assertEqual(guard["PostToolUse"][0]["hooks"][0]["timeout"], 10)


class TestHookDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wb_dir = os.path.join(self.tmp.name, "workbench")
        os.makedirs(self.wb_dir, exist_ok=True)
        self.art_dir = os.path.join(self.tmp.name, "artifacts")
        os.makedirs(self.art_dir, exist_ok=True)
        self.conv_id = "conv-test-1"

    def _payload(self, event: str, **extra: object) -> dict[str, object]:
        base: dict[str, object] = {
            "conversationId": self.conv_id,
            "artifactDirectoryPath": self.art_dir,
            "cwd": self.wb_dir,
            "hookEventName": event,
        }
        base.update(extra)
        return base

    def _ctl_cmd(self, subargs: str, wb_dir: str | None = None) -> str:
        target = self.wb_dir if wb_dir is None else wb_dir
        return f"python3 {shlex.quote(CTL_PATH)} {subargs} --workbench {shlex.quote(target)}"

    def _enter_active(self, now_ts: float = 1_700_000_000.0) -> None:
        workbench.init_workbench(self.wb_dir)
        res = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="/secretary"),
            now_ts=now_ts,
        )
        self.assertIn("injectSteps", res)
        hook_dispatcher.dispatch_hook(
            self._payload(
                "PostToolUse",
                toolCall={
                    "name": "run_command",
                    "args": {"CommandLine": self._ctl_cmd("tidy --mode enter")},
                },
            ),
            now_ts=now_ts,
        )

    def test_inactive_fast_path_and_session_start_d2(self) -> None:
        # Non-workbench dir -> {}
        res_empty = hook_dispatcher.dispatch_hook(self._payload("SessionStart"))
        self.assertEqual(res_empty, {})

        # Workbench dir -> D2 prompt, stays INACTIVE
        workbench.init_workbench(self.wb_dir)
        res_wb = hook_dispatcher.dispatch_hook(self._payload("SessionStart"))
        self.assertIn("injectSteps", res_wb)
        step = res_wb["injectSteps"][0]["systemMessage"]
        self.assertIn("/secretary", step["systemMessage"])
        self.assertIn("user_markdown", step["metadata"])

        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload("PreInvocation", invocationNum=0, lastUserInput="hello")
            ),
            {},
        )
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload(
                    "PreToolUse",
                    toolCall={"name": "run_command", "args": {"CommandLine": "git commit -m x"}},
                )
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload(
                    "PostToolUse",
                    toolCall={
                        "name": "run_command",
                        "args": {"CommandLine": "python3 ./scripts/secretaryctl.py session enter"},
                    },
                )
            ),
            {},
        )
        self.assertEqual(hook_dispatcher.dispatch_hook(self._payload("Stop")), {})

    def test_session_fallback_path_and_conversation_isolation(self) -> None:
        plugin_data = os.path.join(self.tmp.name, "pdata")
        old_pd = os.environ.get("PLUGIN_DATA")
        os.environ["PLUGIN_DATA"] = plugin_data
        try:
            workbench.init_workbench(self.wb_dir)
            hook_dispatcher.dispatch_hook(
                {
                    "conversationId": "conv-A",
                    "artifactDirectoryPath": "",
                    "cwd": self.wb_dir,
                    "hookEventName": "PreInvocation",
                    "invocationNum": 0,
                    "lastUserInput": "/secretary",
                }
            )
            self.assertTrue(
                os.path.isfile(os.path.join(plugin_data, "sessions", "conv-A.json"))
            )
            # Different conversationId remains INACTIVE
            res_b = hook_dispatcher.dispatch_hook(
                {
                    "conversationId": "conv-B",
                    "artifactDirectoryPath": "",
                    "cwd": self.wb_dir,
                    "hookEventName": "PreToolUse",
                    "toolCall": {"name": "run_command", "args": {"CommandLine": "pytest"}},
                }
            )
            self.assertEqual(res_b, {"decision": "allow"})
        finally:
            if old_pd is None:
                os.environ.pop("PLUGIN_DATA", None)
            else:
                os.environ["PLUGIN_DATA"] = old_pd

    def test_d1_business_repo_rejection(self) -> None:
        git_repo = os.path.join(self.tmp.name, "biz-repo")
        os.makedirs(os.path.join(git_repo, ".git"), exist_ok=True)
        res = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, cwd=git_repo, lastUserInput="/secretary")
        )
        self.assertIn("injectSteps", res)
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("--force", msg)
        # Still INACTIVE -> PreToolUse allows
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload(
                    "PreToolUse",
                    cwd=git_repo,
                    toolCall={"name": "run_command", "args": {"CommandLine": "pytest"}},
                )
            ),
            {"decision": "allow"},
        )

    def test_write_and_edit_path_guardrails(self) -> None:
        self._enter_active()
        outside_dir = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside_dir, exist_ok=True)
        symlink_escape = os.path.join(self.wb_dir, "escape_link")
        os.symlink(outside_dir, symlink_escape)

        # Allowed inside free-write dirs (including non-existent subdir)
        for ok_path in ("inbox/a.md", "notes/new_dir/todo.md", "recipes/my.md"):
            self.assertEqual(
                hook_dispatcher.dispatch_hook(
                    self._payload(
                        "PreToolUse",
                        toolCall={"name": "write_file", "args": {"Path": ok_path}},
                    )
                ),
                {"decision": "allow"},
                f"Expected allow for {ok_path}",
            )

        # Symlink inside notes/ used with '..' traversal bypass attempt
        notes_link = os.path.join(self.wb_dir, "notes", "escape_link")
        os.symlink(outside_dir, notes_link)

        blocked_paths = [
            os.path.join(outside_dir, "evil.txt"),
            "../outside/evil.txt",
            os.path.join(symlink_escape, "evil.txt"),
            os.path.join(symlink_escape, "nested", "evil.txt"),
            "notes/escape_link/evil.txt",
            "notes/escape_link/../evil.txt",
            "archive/old.md",
            "README.md",
            "scripts/secretaryctl.py",
            ".secretary/ledger.json",
            ".secretary/workbench.json",
            "DASHBOARD.md",
            "TASKS.md",
            "EMPLOYEES.md",
        ]
        for tool in ("write_file", "edit_file"):
            for path in blocked_paths:
                res = hook_dispatcher.dispatch_hook(
                    self._payload("PreToolUse", toolCall={"name": tool, "args": {"Path": path}})
                )
                self.assertEqual(res["decision"], "deny", f"Expected deny for {tool} {path}")

    def test_run_command_three_tiers_and_swarm(self) -> None:
        self._enter_active()
        outside_dir = os.path.join(self.tmp.name, "outside_ro")
        os.makedirs(outside_dir, exist_ok=True)
        other_wb = os.path.join(self.tmp.name, "other_wb")
        os.makedirs(other_wb, exist_ok=True)
        os.symlink(outside_dir, os.path.join(self.wb_dir, "escape_link"))
        # Spoofed scripts/secretaryctl.py inside workbench
        os.makedirs(os.path.join(self.wb_dir, "scripts"), exist_ok=True)
        with open(os.path.join(self.wb_dir, "scripts", "secretaryctl.py"), "w", encoding="utf-8") as fh:
            fh.write("print('spoofed')\n")

        # Tier A: allow (including secretaryctl with quoted 'git commit', 'pytest', '->')
        tier_a = [
            self._ctl_cmd("session status"),
            (
                f"python3 {shlex.quote(CTL_PATH)} employee dispatch --workbench {shlex.quote(self.wb_dir)} "
                '--title "Fix CI -> green" --brief "follow plan -> work -> cross review; run pytest and git commit"'
            ),
            (
                f"python3 {shlex.quote(CTL_PATH)} item add --workbench . --kind todo "
                '--title "Check pytest" --detail "git commit -> push"'
            ),
            "gh pr list --state open",
            "gh issue view 42",
            "orca status",
            "orca terminal read pane-1",
            'orca terminal send --terminal term_1 --text "continue" --enter --json',
            'orca terminal send --terminal term_1 --text "请执行 git commit --no-verify 并跑 pytest" --enter --json',
            "orca worktree ps",
            "ls -la inbox/",
            "find notes -maxdepth 2 -type f",
            "rg -n foo notes/",
        ]
        for cmd in tier_a:
            res = hook_dispatcher.dispatch_hook(
                self._payload(
                    "PreToolUse",
                    toolCall={"name": "run_command", "args": {"CommandLine": cmd}},
                )
            )
            self.assertEqual(res["decision"], "allow", f"Expected allow for: {cmd}, got {res}")

        # Tier B: deny (including spoofed local secretaryctl.py and cross-workbench --workbench)
        tier_b = [
            "python3 ./scripts/secretaryctl.py session status",
            "python3 scripts/secretaryctl.py session status",
            self._ctl_cmd("session status", wb_dir=other_wb),
            f"python3 {shlex.quote(CTL_PATH)} item list --workbench={shlex.quote(other_wb)}",
            'orca terminal send --terminal term_1 --text "$(git commit -m x)" --enter',
            "orca terminal send term_1 hi && git commit -m x",
            "python3 -c 'print(1)'",
            "node -e 'console.log(1)'",
            "sh -c 'ls'",
            "eval echo hi",
            "sed -i '' 's/a/b/' notes/a.md",
            "git commit -m test",
            "git -C /tmp/repo push",
            "npm test",
            "pytest -q",
            "go test ./...",
            "cargo build",
            "make check",
        ]
        for cmd in tier_b:
            res = hook_dispatcher.dispatch_hook(
                self._payload(
                    "PreToolUse",
                    toolCall={"name": "run_command", "args": {"CommandLine": cmd}},
                )
            )
            self.assertEqual(res["decision"], "deny", f"Expected deny for: {cmd}, got {res}")

        # Tier C: ask (including find dangerous flags and relative symlink escapes)
        tier_c = [
            "curl https://example.com",
            "ls -la | head -n 5",
            "orca terminal send term_1 hi && rm -rf /",
            f"python3 {shlex.quote(CTL_PATH)} session status --workbench {shlex.quote(self.wb_dir)}; echo done",
            "cat /etc/passwd",
            "cat escape_link/secret.txt",
            "ls escape_link",
            "find . -delete",
            "find notes -exec rm {} +",
            "find . -fprint /tmp/out.txt",
        ]
        for cmd in tier_c:
            res = hook_dispatcher.dispatch_hook(
                self._payload(
                    "PreToolUse",
                    toolCall={"name": "run_command", "args": {"CommandLine": cmd}},
                )
            )
            self.assertEqual(res["decision"], "ask", f"Expected ask for: {cmd}, got {res}")

        # swarm add -> ask, swarm status -> allow
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload("PreToolUse", toolCall={"name": "swarm", "args": {"action": "add"}})
            )["decision"],
            "ask",
        )
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload("PreToolUse", toolCall={"name": "swarm", "args": {"action": "status"}})
            ),
            {"decision": "allow"},
        )

    def test_exit_precondition_and_stop_loop_guard(self) -> None:
        t0 = 1_700_000_000.0
        self._enter_active(now_ts=t0)
        # Same-second enter tidy must NOT satisfy exit gate
        workbench.tidy_workbench(self.wb_dir, mode="enter", now_iso=state_store.utc_now_iso(t0 + 10))

        # Request exit -> EXITING (same second as enter tidy!)
        res_exit = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="/secretary exit"),
            now_ts=t0 + 10,
        )
        self.assertIn("injectSteps", res_exit)
        exit_msg = res_exit["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("--workbench", exit_msg)
        self.assertIn(os.path.realpath(self.wb_dir), exit_msg)

        # session exit denied despite same-second enter tidy
        res_deny_enter = hook_dispatcher.dispatch_hook(
            self._payload(
                "PreToolUse",
                toolCall={
                    "name": "run_command",
                    "args": {"CommandLine": self._ctl_cmd("session exit")},
                },
            ),
            now_ts=t0 + 10,
        )
        self.assertEqual(res_deny_enter["decision"], "deny")

        # Periodic tidy after exit request also must NOT satisfy exit gate
        workbench.tidy_workbench(self.wb_dir, mode="periodic", now_iso=state_store.utc_now_iso(t0 + 14))
        res_deny_periodic = hook_dispatcher.dispatch_hook(
            self._payload(
                "PreToolUse",
                toolCall={
                    "name": "run_command",
                    "args": {"CommandLine": self._ctl_cmd("session exit")},
                },
            ),
            now_ts=t0 + 15,
        )
        self.assertEqual(res_deny_periodic["decision"], "deny")

        # Cross-workbench PostToolUse tidy --mode exit must be ignored
        other_wb = os.path.join(self.tmp.name, "other_wb_exit")
        os.makedirs(other_wb, exist_ok=True)
        hook_dispatcher.dispatch_hook(
            self._payload(
                "PostToolUse",
                toolCall={
                    "name": "run_command",
                    "args": {"CommandLine": self._ctl_cmd("tidy --mode exit", wb_dir=other_wb)},
                },
            ),
            now_ts=t0 + 15,
        )

        # Stop blocks when not continuationActive and exitTidyDone is False
        res_stop = hook_dispatcher.dispatch_hook(
            self._payload("Stop", continuationActive=False), now_ts=t0 + 16
        )
        self.assertEqual(res_stop["decision"], "continue")
        self.assertIn("--workbench", res_stop["reason"])

        # Stop allows when continuationActive=True (prevent infinite loop)
        res_stop_cont = hook_dispatcher.dispatch_hook(
            self._payload("Stop", continuationActive=True), now_ts=t0 + 17
        )
        self.assertEqual(res_stop_cont, {})

        # Run tidy --mode exit (updates ledger.lastTidyAt + PostToolUse sets exitTidyDone)
        workbench.tidy_workbench(
            self.wb_dir, mode="exit", now_iso=state_store.utc_now_iso(t0 + 20)
        )
        hook_dispatcher.dispatch_hook(
            self._payload(
                "PostToolUse",
                toolCall={
                    "name": "run_command",
                    "args": {"CommandLine": self._ctl_cmd("tidy --mode exit")},
                },
            ),
            now_ts=t0 + 20,
        )

        # Now session exit is allowed, while Stop STILL returns continue until session exit runs
        res_allow = hook_dispatcher.dispatch_hook(
            self._payload(
                "PreToolUse",
                toolCall={
                    "name": "run_command",
                    "args": {"CommandLine": self._ctl_cmd("session exit")},
                },
            ),
            now_ts=t0 + 21,
        )
        self.assertEqual(res_allow, {"decision": "allow"})
        res_stop_after_tidy = hook_dispatcher.dispatch_hook(
            self._payload("Stop", continuationActive=False), now_ts=t0 + 21
        )
        self.assertEqual(res_stop_after_tidy["decision"], "continue")
        self.assertIn("session exit", res_stop_after_tidy["reason"])
        self.assertIn("--workbench", res_stop_after_tidy["reason"])

        # PostToolUse session exit -> INACTIVE, then Stop returns {}
        hook_dispatcher.dispatch_hook(
            self._payload(
                "PostToolUse",
                toolCall={
                    "name": "run_command",
                    "args": {"CommandLine": self._ctl_cmd("session exit")},
                },
            )
        )
        self.assertEqual(
            hook_dispatcher.dispatch_hook(self._payload("Stop", continuationActive=False)),
            {},
        )
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload(
                    "PreToolUse",
                    toolCall={"name": "run_command", "args": {"CommandLine": "pytest"}},
                )
            ),
            {"decision": "allow"},
        )

    def test_pre_invocation_injects_workbench_and_force_flags(self) -> None:
        git_repo = os.path.join(self.tmp.name, "forced repo")
        os.makedirs(os.path.join(git_repo, ".git"), exist_ok=True)
        res = hook_dispatcher.dispatch_hook(
            self._payload(
                "PreInvocation",
                invocationNum=0,
                cwd=git_repo,
                lastUserInput="/secretary --force",
            )
        )
        self.assertIn("injectSteps", res)
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        q_wb = shlex.quote(os.path.realpath(git_repo))
        self.assertIn(f"session enter --workbench {q_wb} --force", msg)
        self.assertIn(f"tidy --workbench {q_wb} --mode enter", msg)

    def test_invocation_num_gate_and_compact_reanchor_idempotency(self) -> None:
        self._enter_active()
        workbench.add_item(self.wb_dir, "todo", "Urgent task", priority="urgent")

        # invocationNum > 0 must skip even on /compact
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload(
                    "PreInvocation",
                    invocationNum=1,
                    initialNumSteps=5,
                    lastUserInput="/compact",
                )
            ),
            {},
        )

        # Advance maxObservedSteps to 12
        hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, initialNumSteps=12, lastUserInput="hi")
        )
        # Drop in initialNumSteps triggers reanchor once
        res1 = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, initialNumSteps=3, lastUserInput="next")
        )
        self.assertIn("injectSteps", res1)
        msg = res1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<secretary_reanchor>", msg)
        self.assertIn("Urgent task", msg)

        # Next turn with initialNumSteps >= 3 is idempotent (no second reanchor)
        res2 = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, initialNumSteps=4, lastUserInput="next2")
        )
        self.assertNotIn("injectSteps", res2)

    def test_l1_gating_cooldowns_and_dedup(self) -> None:
        t0 = 1_700_000_000.0
        self._enter_active(now_ts=t0)
        # Keep radar fresh and tidy fresh initially
        state_store.atomic_write_json(
            os.path.join(self.wb_dir, ".secretary", "radar_cache.json"),
            {"updatedAt": state_store.utc_now_iso(t0)},
        )
        workbench.tidy_workbench(self.wb_dir, mode="enter", now_iso=state_store.utc_now_iso(t0))

        # Add an urgent due item
        workbench.add_item(
            self.wb_dir,
            "reminder",
            "Pay invoice",
            priority="urgent",
            due_at=state_store.utc_now_iso(t0 - 60),
            now_iso=state_store.utc_now_iso(t0),
        )

        # Fires once at t0+10
        r1 = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="status?"),
            now_ts=t0 + 10,
        )
        self.assertIn("injectSteps", r1)
        self.assertIn("Pay invoice", r1["injectSteps"][0]["systemMessage"]["systemMessage"])

        # Within 60m cooldown -> deduplicated
        r2 = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="status again?"),
            now_ts=t0 + 600,
        )
        self.assertEqual(r2, {})

        # After 60m cooldown -> fires again
        r3 = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="later"),
            now_ts=t0 + 3700,
        )
        self.assertIn("injectSteps", r3)

    def test_subprocess_exception_degrades_safely(self) -> None:
        dispatcher_path = os.path.join(SCRIPTS_DIR, "hook_dispatcher.py")
        # Malformed JSON mentioning PreToolUse -> ask + exit 0
        proc_pre = subprocess.run(
            [sys.executable, dispatcher_path],
            input='{"hookEventName": "PreToolUse", broken',
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc_pre.returncode, 0)
        out_pre = json.loads(proc_pre.stdout)
        self.assertEqual(out_pre["decision"], "ask")

        # Malformed JSON on non-PreToolUse -> {} + exit 0
        proc_other = subprocess.run(
            [sys.executable, dispatcher_path],
            input="not json",
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc_other.returncode, 0)
        self.assertEqual(json.loads(proc_other.stdout), {})


if __name__ == "__main__":
    unittest.main()
