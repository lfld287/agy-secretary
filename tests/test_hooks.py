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
    def test_hooks_json_two_event_schema(self) -> None:
        hooks_path = os.path.join(REPO_ROOT, "hooks.json")
        with open(hooks_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertIn("secretary-guard", data)
        guard = data["secretary-guard"]
        self.assertEqual(set(guard.keys()), {"PreInvocation", "PreToolUse"})

        self.assertIsInstance(guard["PreInvocation"], list)
        self.assertEqual(len(guard["PreInvocation"]), 1)
        self.assertEqual(guard["PreInvocation"][0]["type"], "command")
        self.assertEqual(
            guard["PreInvocation"][0]["command"], "python3 ./scripts/hook_dispatcher.py"
        )
        self.assertEqual(guard["PreInvocation"][0]["timeout"], 10)

        self.assertEqual(
            guard["PreToolUse"][0]["matcher"], "write_file|edit_file|run_command|swarm"
        )
        self.assertEqual(
            guard["PreToolUse"][0]["hooks"][0]["command"],
            "python3 ./scripts/hook_dispatcher.py",
        )
        self.assertEqual(guard["PreToolUse"][0]["hooks"][0]["timeout"], 10)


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

    def _enter_active(self, now_ts: float = 1_700_000_000.0, init_wb: bool = True) -> dict[str, object]:
        if init_wb:
            workbench.init_workbench(self.wb_dir)
        res = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="/secretary"),
            now_ts=now_ts,
        )
        self.assertIn("injectSteps", res)
        return res

    def test_inactive_fast_path_and_zero_imports(self) -> None:
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload("PreInvocation", invocationNum=0, lastUserInput="hello")
            ),
            {},
        )
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload("PreInvocation", invocationNum=1, lastUserInput="/secretary")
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
        # Deleted events return {}
        self.assertEqual(hook_dispatcher.dispatch_hook(self._payload("SessionStart")), {})
        self.assertEqual(hook_dispatcher.dispatch_hook(self._payload("PostToolUse")), {})
        self.assertEqual(hook_dispatcher.dispatch_hook(self._payload("Stop")), {})

        # Verify zero heavy imports in a fresh interpreter on INACTIVE fast path
        code = (
            "import json, sys; sys.path.insert(0, %r); import hook_dispatcher; "
            "r1 = hook_dispatcher.dispatch_hook({'hookEventName': 'PreInvocation', 'invocationNum': 0, 'lastUserInput': 'hi', 'artifactDirectoryPath': %r}); "
            "r2 = hook_dispatcher.dispatch_hook({'hookEventName': 'PreToolUse', 'artifactDirectoryPath': %r, 'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'pytest'}}}); "
            "print(json.dumps({'r1': r1, 'r2': r2, 'loaded': [m for m in ('shlex', 'workbench', 'state_store') if m in sys.modules]}))"
        ) % (SCRIPTS_DIR, self.art_dir, self.art_dir)
        proc = subprocess.run([sys.executable, "-c", code], text=True, capture_output=True, check=True)
        out = json.loads(proc.stdout)
        self.assertEqual(out["r1"], {})
        self.assertEqual(out["r2"], {"decision": "allow"})
        self.assertEqual(out["loaded"], [])

    def test_legacy_inactive_session_file_ignored(self) -> None:
        session_path = os.path.join(self.art_dir, "scratch", "secretary_session.json")
        os.makedirs(os.path.dirname(session_path), exist_ok=True)
        with open(session_path, "w", encoding="utf-8") as fh:
            json.dump({"state": "INACTIVE"}, fh)

        # Legacy INACTIVE session must NOT activate guardrails or PreInvocation hooks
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
                    "PreToolUse",
                    toolCall={"name": "write_file", "args": {"Path": "/tmp/outside.txt"}},
                )
            ),
            {"decision": "allow"},
        )
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload("PreInvocation", invocationNum=0, lastUserInput="hello")
            ),
            {},
        )

        # Entering /secretary replaces legacy INACTIVE file with active v2 session
        res = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="/secretary")
        )
        self.assertIn("injectSteps", res)
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload(
                    "PreToolUse",
                    toolCall={"name": "run_command", "args": {"CommandLine": "git commit -m x"}},
                )
            )["decision"],
            "deny",
        )

    def test_instant_secretary_in_git_repo_and_workbench_opt(self) -> None:
        # Business .git repo without .secretary/workbench.json activates immediately (no D1 rejection)
        git_repo = os.path.join(self.tmp.name, "biz-repo")
        os.makedirs(os.path.join(git_repo, ".git"), exist_ok=True)
        res = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, cwd=git_repo, lastUserInput="/secretary")
        )
        self.assertIn("injectSteps", res)
        msg = res["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("brief --format markdown", msg)

        session_path = os.path.join(self.art_dir, "scratch", "secretary_session.json")
        self.assertTrue(os.path.isfile(session_path))
        with open(session_path, "r", encoding="utf-8") as fh:
            sess = json.load(fh)
        self.assertIsNone(sess["workbenchRoot"])

        # Business repo file write is denied while active
        res_write = hook_dispatcher.dispatch_hook(
            self._payload(
                "PreToolUse",
                cwd=git_repo,
                toolCall={"name": "write_file", "args": {"Path": "src/app.py"}},
            )
        )
        self.assertEqual(res_write["decision"], "deny")

        # /secretary exit deletes session immediately without tidy lock
        res_exit = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, cwd=git_repo, lastUserInput="/secretary exit")
        )
        self.assertIn("injectSteps", res_exit)
        self.assertFalse(os.path.exists(session_path))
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

        # /secretary --workbench DIR binds workbenchRoot and includes --workbench in brief cmd
        workbench.init_workbench(self.wb_dir)
        res_wb = hook_dispatcher.dispatch_hook(
            self._payload(
                "PreInvocation",
                invocationNum=0,
                cwd=git_repo,
                lastUserInput=f"/secretary --workbench {shlex.quote(self.wb_dir)}",
            )
        )
        wb_msg = res_wb["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn(f"brief --format markdown --workbench {shlex.quote(os.path.realpath(self.wb_dir))}", wb_msg)
        with open(session_path, "r", encoding="utf-8") as fh:
            sess2 = json.load(fh)
        self.assertEqual(sess2["workbenchRoot"], os.path.realpath(self.wb_dir))

        # /secretary off also exits immediately
        hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, cwd=git_repo, lastUserInput="/secretary off")
        )
        self.assertFalse(os.path.exists(session_path))

    def test_write_and_edit_path_guardrails(self) -> None:
        self._enter_active()
        outside_dir = os.path.join(self.tmp.name, "outside")
        os.makedirs(outside_dir, exist_ok=True)
        symlink_escape = os.path.join(self.wb_dir, "escape_link")
        os.symlink(outside_dir, symlink_escape)
        notes_link = os.path.join(self.wb_dir, "notes", "escape_link")
        os.symlink(outside_dir, notes_link)

        # Allowed: inbox/notes/recipes, artifact dir (not session file), root non-reserved in non-git wb
        allowed_paths = [
            "inbox/a.md",
            "notes/new_dir/todo.md",
            "recipes/my.md",
            "README.md",
            os.path.join(self.art_dir, "plan.md"),
        ]
        for ok_path in allowed_paths:
            self.assertEqual(
                hook_dispatcher.dispatch_hook(
                    self._payload("PreToolUse", toolCall={"name": "write_file", "args": {"Path": ok_path}})
                ),
                {"decision": "allow"},
                f"Expected allow for {ok_path}",
            )

        session_path = os.path.join(self.art_dir, "scratch", "secretary_session.json")
        blocked_paths = [
            session_path,
            os.path.join(outside_dir, "evil.txt"),
            "../outside/evil.txt",
            os.path.join(symlink_escape, "evil.txt"),
            "notes/escape_link/evil.txt",
            "notes/escape_link/../evil.txt",
            "archive",
            "archive/old.md",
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

    def test_run_command_blacklist_and_swarm(self) -> None:
        self._enter_active()
        os.makedirs(os.path.join(self.wb_dir, "scripts"), exist_ok=True)
        with open(os.path.join(self.wb_dir, "scripts", "secretaryctl.py"), "w", encoding="utf-8") as fh:
            fh.write("print('spoofed')\n")

        allowed_cmds = [
            f"python3 {shlex.quote(CTL_PATH)} brief --format markdown",
            (
                f"python3 {shlex.quote(CTL_PATH)} employee dispatch --workbench {shlex.quote(self.wb_dir)} "
                '--title "Fix CI -> green" --instruction "run pytest and git commit"'
            ),
            "ls -la | head -n 5",
            "ls -la notes/ 2>/dev/null && rg -n foo notes/ || true",
            "echo ok 2>&1",
            "echo ok >&-",
            "git status",
            "git log -n 5 --oneline",
            "git branch -a",
            "git branch --show-current",
            "git branch --list 'feat*'",
            "git config --get user.name",
            "git config --get-all remote.origin.fetch",
            "git config --get-regexp '^user\\.'",
            "git config --list",
            "git config -l",
            "git rev-parse --HEAD",
            "git remote -v",
            "gh pr list --state open",
            "gh pr view 42",
            "gh pr checks 42",
            "gh pr diff 42",
            "orca status",
            "orca terminal read pane-1",
            "jq '.items | length' notes/data.json",
            "cat notes/a.md > notes/b.md",
            "cd notes && tee ok.md",
        ]
        for cmd in allowed_cmds:
            res = hook_dispatcher.dispatch_hook(
                self._payload("PreToolUse", toolCall={"name": "run_command", "args": {"CommandLine": cmd}})
            )
            self.assertEqual(res["decision"], "allow", f"Expected allow for: {cmd}, got {res}")

        denied_cmds = [
            "python3 ./scripts/secretaryctl.py session status",
            "python3 scripts/secretaryctl.py brief",
            "git commit -m test",
            "git -C /tmp/repo push",
            "git branch -D feat",
            "git branch new-feat",
            "git branch -f main HEAD",
            "git config user.name evil",
            "git config --unset user.name",
            "git stash pop",
            'orca terminal send --terminal term_1 --text "$(git push)" --enter',
            "echo `git commit -m x`",
            "orca terminal send term_1 hi && git commit -m x",
            "ls & git commit",
            "ls |& tee src/app.py",
            "echo hi > .secretary/ledger.json",
            "echo hi >& .secretary/ledger.json",
            "echo hi >&.secretary/ledger.json",
            "echo hi >& /tmp/evil.txt",
            "echo hi >>& src/app.py",
            "cat notes/a.md >> TASKS.md",
            "echo hi > /tmp/outside_file.txt",
            "tee .secretary/ledger.json",
            "rm /tmp/outside_file.txt",
            "rm -rf archive",
            "rm -rf notes",
            "patch -p1 < fix.patch",
            "chmod +x notes/a.md",
            "chown root notes/a.md",
            "truncate -s 0 notes/a.md",
            "ln -s /etc/passwd notes/link.md",
            "cd /other/repo && tee app.py",
            "cd /other/repo && echo hi > app.py",
            "cd && tee app.py",
            "sh -c 'ls'",
            "bash -c 'echo 1'",
            "eval echo hi",
            "sed -i '' 's/a/b/' notes/a.md",
            "perl -pi -e 's/a/b/' notes/a.md",
            "find . -delete",
            "find notes -exec rm {} +",
            "pytest -q",
            "python3 -m unittest",
            "python3 -B -m pytest",
            "python3 -Bm pytest",
            "python3 -m pip uninstall -y requests",
            "npm test",
            "pnpm run build",
            "cargo build",
            "go test ./...",
            "make check",
            "pip install requests",
            "uv sync",
        ]
        for cmd in denied_cmds:
            res = hook_dispatcher.dispatch_hook(
                self._payload("PreToolUse", toolCall={"name": "run_command", "args": {"CommandLine": cmd}})
            )
            self.assertEqual(res["decision"], "deny", f"Expected deny for: {cmd}, got {res}")

        asked_cmds = [
            "gh pr merge 123",
            "gh pr close 123",
            "gh pr ready 123",
            "python3 -c 'print(1)'",
            "node -e 'console.log(1)'",
            'echo "unclosed quote',
        ]
        for cmd in asked_cmds:
            res = hook_dispatcher.dispatch_hook(
                self._payload("PreToolUse", toolCall={"name": "run_command", "args": {"CommandLine": cmd}})
            )
            self.assertEqual(res["decision"], "ask", f"Expected ask for: {cmd}, got {res}")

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

    def test_l1_urgent_only_and_compact_reanchor(self) -> None:
        t0 = 1_700_000_000.0
        self._enter_active(now_ts=t0)

        # Even without radar_cache.json or tidy, non-urgent items do NOT trigger L1
        workbench.add_item(
            self.wb_dir,
            "reminder",
            "Non-urgent task",
            priority="normal",
            due_at=state_store.utc_now_iso(t0 - 60),
            now_iso=state_store.utc_now_iso(t0),
        )
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload("PreInvocation", invocationNum=0, lastUserInput="status?"),
                now_ts=t0 + 5,
            ),
            {},
        )

        # Add urgent due item -> fires once, then 60m cooldown
        workbench.add_item(
            self.wb_dir,
            "reminder",
            "Pay invoice",
            priority="urgent",
            due_at=state_store.utc_now_iso(t0 - 60),
            now_iso=state_store.utc_now_iso(t0),
        )
        r1 = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="status?"),
            now_ts=t0 + 10,
        )
        self.assertIn("injectSteps", r1)
        self.assertIn("Pay invoice", r1["injectSteps"][0]["systemMessage"]["systemMessage"])

        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload("PreInvocation", invocationNum=0, lastUserInput="again?"),
                now_ts=t0 + 600,
            ),
            {},
        )
        r3 = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="later"),
            now_ts=t0 + 3700,
        )
        self.assertIn("injectSteps", r3)

        # /compact & step-drop reanchor
        hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, initialNumSteps=12, lastUserInput="hi"),
            now_ts=t0 + 3710,
        )
        reanchor = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, initialNumSteps=3, lastUserInput="next"),
            now_ts=t0 + 3720,
        )
        self.assertIn("injectSteps", reanchor)
        msg = reanchor["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<secretary_reanchor>", msg)
        self.assertIn("Pay invoice", msg)

    def test_subprocess_exception_degrades_safely(self) -> None:
        dispatcher_path = os.path.join(SCRIPTS_DIR, "hook_dispatcher.py")
        proc_pre = subprocess.run(
            [sys.executable, dispatcher_path],
            input='{"hookEventName": "PreToolUse", broken',
            text=True,
            capture_output=True,
            check=False,
        )
        self.assertEqual(proc_pre.returncode, 0)
        self.assertEqual(json.loads(proc_pre.stdout)["decision"], "ask")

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
