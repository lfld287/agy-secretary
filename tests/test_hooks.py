from __future__ import annotations

import json
import os
import shlex
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPTS_DIR = os.path.join(REPO_ROOT, "scripts")
CTL_PATH = os.path.join(SCRIPTS_DIR, "secretaryctl.py")
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import hook_dispatcher  # noqa: E402
import mailbox  # noqa: E402
import state_store  # noqa: E402
import workbench  # noqa: E402


class TestHooksJson(unittest.TestCase):
    def test_hooks_json_two_event_schema(self) -> None:
        hooks_path = os.path.join(REPO_ROOT, "hooks.json")
        with open(hooks_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertIn("agy-secretary-guard", data)
        guard = data["agy-secretary-guard"]
        self.assertEqual(set(guard.keys()), {"PreInvocation", "PreToolUse", "Stop"})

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

        self.assertIsInstance(guard["Stop"], list)
        self.assertEqual(len(guard["Stop"]), 1)
        self.assertEqual(guard["Stop"][0]["type"], "command")
        self.assertEqual(
            guard["Stop"][0]["command"], "python3 ./scripts/hook_dispatcher.py"
        )
        self.assertEqual(guard["Stop"][0]["timeout"], 10)


class TestHookDispatcher(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wb_dir = os.path.join(self.tmp.name, "workbench")
        os.makedirs(self.wb_dir, exist_ok=True)
        self.art_dir = os.path.join(self.tmp.name, "artifacts")
        os.makedirs(self.art_dir, exist_ok=True)
        self.conv_id = "conv-test-1"
        self.session_path = os.path.join(self.art_dir, "scratch", "secretary_session.json")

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

    def _invoke(self, text: str, **extra: object) -> dict:
        extra.setdefault("invocationNum", 0)
        return hook_dispatcher.dispatch_hook(self._payload("PreInvocation", lastUserInput=text, **extra))

    def _guard(self, **extra: object) -> str:
        tool = {"name": "run_command", "args": {"CommandLine": "git commit -m x"}}
        return hook_dispatcher.dispatch_hook(self._payload("PreToolUse", toolCall=tool, **extra))["decision"]

    def _role(self, result: dict, *, bound: bool = True) -> str:
        self.assertIn("injectSteps", result)
        self.assertEqual(result["terminationBehavior"], "")
        self.assertEqual(len(result["injectSteps"]), 1)
        msg = result["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertEqual(msg.count("本轮你是秘书"), 1)
        self.assertIn("按需", msg)
        self.assertIn("skills/secretary/SKILL.md", msg)
        self.assertIn("不重跑启动", msg)
        if bound:
            for phrase in ("项目实质变化", "用户明确交代", "定案", "择要更新", "无变化不写", "--workbench"):
                self.assertIn(phrase, msg)
        else:
            self.assertIn("未绑定", msg)
            self.assertIn("不持久化", msg)
            self.assertNotIn("择要更新", msg)
        return msg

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
            "r1 = hook_dispatcher.dispatch_hook({'conversationId': 'a', 'hookEventName': 'PreInvocation', 'invocationNum': 0, 'lastUserInput': 'hi', 'artifactDirectoryPath': %r}); "
            "r2 = hook_dispatcher.dispatch_hook({'conversationId': 'a', 'hookEventName': 'PreToolUse', 'artifactDirectoryPath': %r, 'toolCall': {'name': 'run_command', 'args': {'CommandLine': 'pytest'}}}); "
            "r3 = hook_dispatcher.dispatch_hook({'conversationId': 'a', 'hookEventName': 'Stop', 'terminationReason': 'NO_TOOL_CALL', 'artifactDirectoryPath': %r}); "
            "print(json.dumps({'r1': r1, 'r2': r2, 'r3': r3, 'loaded': [m for m in ('shlex', 'workbench', 'state_store', 'mailbox') if m in sys.modules]}))"
        ) % (SCRIPTS_DIR, self.art_dir, self.art_dir, self.art_dir)
        proc = subprocess.run([sys.executable, "-c", code], text=True, capture_output=True, check=True)
        out = json.loads(proc.stdout)
        self.assertEqual(out["r1"], {})
        self.assertEqual(out["r2"], {"decision": "allow"})
        self.assertEqual(out["r3"], {})
        self.assertEqual(out["loaded"], [])

    def test_only_explicit_first_invocation_can_activate(self) -> None:
        workbench.init_workbench(self.wb_dir)
        for text in ("请当秘书", "解释 /secretary", "/swarm plan\n/secretary", "/compact",
                     "/secretary-other", "/agy-secretary:other", "/secretary off", "/agy-secretary:secretary exit"):
            self.assertEqual(self._invoke(text), {}, text)
        for invocation in (1, -1, None, False, "0"):
            self.assertEqual(self._invoke("/secretary", invocationNum=invocation), {})
        self.assertEqual(hook_dispatcher.dispatch_hook(self._payload("PreInvocation", lastUserInput="/secretary")), {})
        for bad_id in (None, "", "   ", 1, False, [], {}, " bad "):
            self.assertEqual(self._invoke("/secretary", conversationId=bad_id), {})
        payload = self._payload("PreInvocation", lastUserInput="/secretary", invocationNum=0)
        del payload["conversationId"]
        self.assertEqual(hook_dispatcher.dispatch_hook(payload), {})
        self.assertEqual(self._guard(), "allow")
        self.assertFalse(os.path.exists(self.session_path))

    def _assert_enter_conflict(self, **extra: object) -> None:
        result = self._invoke("/secretary", **extra)
        msg = result["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("未进入", msg)
        self.assertIn("新会话", msg)
        self.assertNotIn("brief", msg)
        self.assertNotIn("本轮你是秘书", msg)

    def test_shared_artifacts_and_invalid_states_are_not_adopted_or_changed(self) -> None:
        self._enter_active()
        with open(self.session_path, encoding="utf-8") as fh:
            saved = json.load(fh)
        for other in (None, "", "employee", 123):
            self.assertEqual(self._guard(conversationId=other), "allow")
            for text in ("hello", "/compact", "/secretary off"):
                self.assertEqual(self._invoke(text, conversationId=other, initialNumSteps=8), {})
        self._assert_enter_conflict(conversationId="employee")
        with open(self.session_path, encoding="utf-8") as fh:
            self.assertEqual(json.load(fh), saved)
        self.assertEqual(self._guard(), "deny")

        invalid = ["bad json", "[]", "{}", json.dumps({"conversationId": self.conv_id})]
        for patch in ({"schemaVersion": 1}, {"schemaVersion": 2.0}, {"state": "UNKNOWN"},
                      {"workbenchRoot": 1}, {"workbenchRoot": "relative"}, {"workbenchRoot": "/tmp/../"},
                      {"maxObservedSteps": -1},
                      {"maxObservedSteps": True}, {"injectedBuckets": []}, {"injectedBuckets": {"urgent_due": 1}}):
            invalid.append(json.dumps({**saved, **patch}))
        invalid.extend(json.dumps({k: v for k, v in saved.items() if k != missing}) for missing in saved)
        for raw in invalid:
            with self.subTest(raw=raw):
                with open(self.session_path, "w", encoding="utf-8") as fh:
                    fh.write(raw)
                self.assertEqual(self._guard(), "allow")
                for text in ("hi", "/compact", "/secretary exit"):
                    self.assertEqual(self._invoke(text, initialNumSteps=12), {})
                self._assert_enter_conflict()
                with open(self.session_path, encoding="utf-8") as fh:
                    self.assertEqual(fh.read(), raw)
                self.assertEqual(os.listdir(os.path.dirname(self.session_path)), ["secretary_session.json"])

    def test_existing_v2_turns_compaction_and_namespaced_exit(self) -> None:
        workbench.init_workbench(self.wb_dir)
        root = os.path.realpath(self.wb_dir)
        session = {"schemaVersion": 2, "conversationId": self.conv_id, "workbenchRoot": root,
                   "maxObservedSteps": 8, "injectedBuckets": {}}
        state_store.atomic_write_json(self.session_path, session)
        self.assertEqual(self._guard(), "deny")
        for text in ("hi", "/compact", "/secretary off", "/secretary --workbench .."):
            self.assertEqual(self._invoke(text, invocationNum=1), {})
        for steps in (8, 9, 9):
            msg = self._role(self._invoke("继续", initialNumSteps=steps, cwd=self.tmp.name))
            self.assertIn(f"--workbench {shlex.quote(root)}", msg)
            for unexpected in ("brief", "<agy-secretary_reanchor>", "L1", "复盘", "每轮"):
                self.assertNotIn(unexpected, msg)
        for text, steps in (("/compact", 9), ("接着说", 2)):
            msg = self._role(self._invoke(text, initialNumSteps=steps))
            self.assertIn("<agy-secretary_reanchor>", msg)
            self.assertIn("核心红线", msg)
            self.assertNotIn("brief", msg)
        self.assertNotIn("<agy-secretary_reanchor>", self._role(self._invoke("next", initialNumSteps=3)))
        for end in ("exit", "off"):
            msg = self._role(self._invoke("/agy-secretary:secretary"))
            self.assertEqual(msg.count("brief --format markdown"), 1)
            result = self._invoke(f"/agy-secretary:secretary {end}")
            exit_msg = result["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("失效", exit_msg)
            self.assertNotIn("本轮你是秘书", exit_msg)
            self.assertFalse(os.path.exists(self.session_path))
            self.assertEqual(self._invoke("/compact"), {})
            self.assertEqual(self._guard(), "allow")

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

    def test_multiline_entry_uses_only_leading_command_and_its_arguments(self) -> None:
        workbench.init_workbench(self.wb_dir)
        other = os.path.join(self.tmp.name, "other wb")
        workbench.init_workbench(other)
        switch = f"/agy-secretary:secretary --workbench {shlex.quote(other)}"
        self.assertEqual(self._invoke(f"请解释以下命令\n{switch}"), {})
        self.assertEqual(self._guard(), "allow")

        task = "记录项目进展：don't parse --workbench ."
        first = self._role(self._invoke(f"/secretary --workbench .\n{task}"))
        self.assertIn(f"brief --format markdown --workbench {shlex.quote(os.path.realpath(self.wb_dir))}", first)
        msg = self._role(self._invoke(f"{switch}\r\n{task}"))
        other_arg = f"--workbench {shlex.quote(os.path.realpath(other))}"
        self.assertIn(f"brief --format markdown {other_arg}", msg)
        self.assertNotIn(os.path.realpath(self.wb_dir), msg)
        followup = self._role(self._invoke("任务示例\n/secretary off"))
        self.assertIn(other_arg, followup)
        self.assertNotIn("brief", followup)

        invalid = self._role(self._invoke("/secretary --workbench\n.\n继续"), bound=False)
        self.assertNotIn("brief", invalid)
        self.assertNotIn(other_arg, self._role(self._invoke("继续"), bound=False))
        self._invoke("/agy-secretary:secretary off\n好的")
        self.assertEqual(self._guard(), "allow")

    def test_reentry_pins_brief_and_role_to_same_target_or_drops_binding(self) -> None:
        root = os.path.realpath(self.wb_dir)
        other = os.path.join(self.tmp.name, "other wb")
        workbench.init_workbench(other)
        msg = self._role(self._enter_active())
        link = os.path.join(self.wb_dir, "link")
        os.symlink(other, link)
        self.assertIn(f"brief --format markdown --workbench {shlex.quote(root)}", msg)
        for text, target, bound in (("/secretary --workbench=link", other, True),
                                    ("/secretary", self.wb_dir, True),
                                    ("/secretary --workbench ..", self.tmp.name, False)):
            msg = self._role(self._invoke(text), bound=bound)
            resolved = os.path.realpath(target)
            self.assertEqual(msg.count("brief --format markdown"), 1)
            self.assertIn(f"brief --format markdown --workbench {shlex.quote(resolved)}", msg)
            with open(self.session_path, encoding="utf-8") as fh:
                self.assertEqual(json.load(fh)["workbenchRoot"], resolved if bound else None)
            followup = self._role(self._invoke("继续"), bound=bound)
            if bound:
                self.assertIn(f"--workbench {shlex.quote(resolved)}", followup)
            else:
                self.assertNotIn(root, followup)
        self._invoke("/secretary")
        msg = self._role(self._invoke("/secretary", cwd=self.tmp.name), bound=False)
        self.assertIn(f"brief --format markdown --workbench {shlex.quote(os.path.realpath(self.tmp.name))}", msg)
        self.assertNotIn(root, self._role(self._invoke("/compact"), bound=False))

    def test_malformed_target_never_falls_back_to_cwd_or_previous_binding(self) -> None:
        workbench.init_workbench(self.wb_dir)
        for arg in ("--workbench", "--workbench=", "--workbench ''", "--workbench 'broken",
                    "--workbench --workbench .", "--workbench .. --workbench ."):
            self._role(self._invoke("/secretary"))
            msg = self._role(self._invoke(f"/secretary {arg}"), bound=False)
            self.assertNotIn("brief", msg)
            self.assertNotIn(os.path.realpath(self.wb_dir), msg)
            self._role(self._invoke("继续"), bound=False)
        self.assertNotIn("brief", self._role(self._invoke("/secretary", cwd=""), bound=False))
        self._role(self._invoke(f"/secretary --workbench {shlex.quote(self.wb_dir)}", cwd=""))

    def test_removed_workbench_does_not_suggest_or_permit_recording(self) -> None:
        self._enter_active()
        cfg = os.path.join(self.wb_dir, ".secretary", "workbench.json")
        os.rename(cfg, cfg + ".bak")
        write = self._payload("PreToolUse", toolCall={"name": "write_file", "args": {"Path": "notes/x.md"}})
        self.assertEqual(hook_dispatcher.dispatch_hook(write)["decision"], "deny")
        for text in ("继续", "/compact"):
            self.assertNotIn(os.path.realpath(self.wb_dir), self._role(self._invoke(text), bound=False))
        os.rename(cfg + ".bak", cfg)
        self._role(self._invoke("继续"), bound=False)
        self._role(self._invoke("/secretary"))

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

    def test_l1_cooldown_is_preserved_on_reentry_but_not_shared_across_workbenches(self) -> None:
        other = os.path.join(self.tmp.name, "other")
        for root in (self.wb_dir, other):
            workbench.init_workbench(root)
            workbench.add_item(root, "reminder", os.path.basename(root), priority="urgent",
                               due_at="2020-01-01T00:00:00Z")
        self._role(self._invoke("/secretary"))
        self.assertIn("L1", self._role(self._invoke("hi")))
        self._role(self._invoke("/secretary"))
        self.assertNotIn("L1", self._role(self._invoke("again")))
        self._role(self._invoke("/secretary --workbench ../other"))
        self.assertIn("L1", self._role(self._invoke("new")))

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
        ordinary = self._role(hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="status?"), now_ts=t0 + 5,
        ))
        self.assertNotIn("L1", ordinary)
        self.assertNotIn("Non-urgent task", ordinary)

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
        first = self._role(r1)
        self.assertIn("L1", first)
        self.assertIn("Pay invoice", first)

        cooldown = self._role(hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="again?"), now_ts=t0 + 600,
        ))
        self.assertEqual(cooldown, ordinary)
        r3 = hook_dispatcher.dispatch_hook(
            self._payload("PreInvocation", invocationNum=0, lastUserInput="later"),
            now_ts=t0 + 3700,
        )
        self.assertEqual(self._role(r3), first)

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
        self.assertIn("<agy-secretary_reanchor>", msg)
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

    def _setup_employee_endpoint(self) -> tuple[str, str, dict[str, str], str]:
        workbench.init_workbench(self.wb_dir)
        state_dir = os.path.join(self.wb_dir, ".secretary")
        wt_dir = os.path.join(self.tmp.name, "emp-wt")
        os.makedirs(wt_dir, exist_ok=True)
        reg = mailbox.register_endpoint(state_dir, worktree_path=wt_dir, employee_id="E-1")
        return state_dir, wt_dir, dict(reg["env"]), str(reg["endpoint"]["address"])

    def test_employee_env_isolation_pretooluse_allow_and_reject_secretary(self) -> None:
        _, wt_dir, emp_env, _ = self._setup_employee_endpoint()

        # Pre-existing secretary_session.json must never be read or written in employee mode
        self._enter_active()
        with open(self.session_path, encoding="utf-8") as fh:
            saved_session = fh.read()

        with mock.patch.dict(os.environ, emp_env, clear=False):
            for tool_call in (
                {"name": "write_file", "args": {"Path": os.path.join(wt_dir, "src/app.py")}},
                {"name": "edit_file", "args": {"Path": os.path.join(wt_dir, "src/app.py")}},
                {"name": "run_command", "args": {"CommandLine": "git commit -m feat"}},
                {"name": "run_command", "args": {"CommandLine": "pytest -q"}},
                {"name": "swarm", "args": {"action": "add"}},
            ):
                res = hook_dispatcher.dispatch_hook(
                    self._payload("PreToolUse", cwd=wt_dir, toolCall=tool_call)
                )
                self.assertEqual(res, {}, f"Employee PreToolUse must return {{}} for {tool_call}")

            # /secretary in employee session is rejected and does not modify session file
            refusal = hook_dispatcher.dispatch_hook(
                self._payload(
                    "PreInvocation",
                    conversationId="emp-conv-1",
                    cwd=wt_dir,
                    invocationNum=0,
                    lastUserInput="/secretary",
                )
            )
            self.assertIn("injectSteps", refusal)
            refusal_msg = refusal["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("员工会话", refusal_msg)
            self.assertNotIn("本轮你是秘书", refusal_msg)

        with open(self.session_path, encoding="utf-8") as fh:
            self.assertEqual(fh.read(), saved_session)

        # Incomplete/invalid AGY_SECRETARY_* env vars must return {} and never fall back to secretary
        os.remove(self.session_path)
        for bad_env in (
            {"AGY_SECRETARY_ID": "not-hex"},
            {"AGY_SECRETARY_ROOT": "/tmp"},
            {"AGY_SECRETARY_GENERATION": ""},
        ):
            clean_keys = {k: "" for k in ("AGY_SECRETARY_ID", "AGY_SECRETARY_GENERATION", "AGY_SECRETARY_ROOT")}
            with mock.patch.dict(os.environ, clean_keys, clear=False):
                for k in list(clean_keys):
                    os.environ.pop(k, None)
                os.environ.update(bad_env)
                self.assertEqual(
                    hook_dispatcher.dispatch_hook(
                        self._payload("PreInvocation", cwd=wt_dir, invocationNum=0, lastUserInput="/secretary")
                    ),
                    {},
                )
                self.assertEqual(
                    hook_dispatcher.dispatch_hook(
                        self._payload(
                            "PreToolUse",
                            cwd=wt_dir,
                            toolCall={"name": "run_command", "args": {"CommandLine": "git commit -m x"}},
                        )
                    ),
                    {},
                )
                self.assertFalse(os.path.exists(self.session_path))

    def test_swarm_subagent_isolation_no_steal_no_mail_no_stop(self) -> None:
        state_dir, wt_dir, emp_env, emp_addr = self._setup_employee_endpoint()
        mailbox.send_message(state_dir, to=emp_addr, text="SECRET_SUBAGENT_SENTINEL_101", task="fix")

        app_dir = os.path.join(self.tmp.name, "agy_app_data")
        os.makedirs(app_dir, exist_ok=True)
        # 1) Subagent recorded in conversation_summaries.db
        db_path = os.path.join(app_dir, "conversation_summaries.db")
        con = sqlite3.connect(db_path)
        con.execute(
            "CREATE TABLE conversation_summaries (conversation_id TEXT PRIMARY KEY, parent_conversation_id TEXT NOT NULL DEFAULT '')"
        )
        con.execute(
            "INSERT INTO conversation_summaries (conversation_id, parent_conversation_id) VALUES (?, ?)",
            ("sub-db-1", "root-coord-1"),
        )
        con.commit()
        con.close()

        # 2) Subagent recorded in brain/<parent>/.system_generated/swarm/members.json
        swarm_dir = os.path.join(app_dir, "brain", "root-coord-1", ".system_generated", "swarm")
        os.makedirs(swarm_dir, exist_ok=True)
        with open(os.path.join(swarm_dir, "members.json"), "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "coordinator": {"conversationId": "root-coord-1"},
                    "worker-a": {"conversationId": "sub-swarm-2"},
                },
                fh,
            )

        env_patch = {**emp_env, "AGY_APP_DATA_DIR": app_dir}
        with mock.patch.dict(os.environ, env_patch, clear=False):
            for sub_cid in ("sub-db-1", "sub-swarm-2"):
                self.assertEqual(
                    hook_dispatcher.dispatch_hook(
                        self._payload(
                            "PreInvocation",
                            conversationId=sub_cid,
                            cwd=wt_dir,
                            invocationNum=0,
                            lastUserInput="work",
                        )
                    ),
                    {},
                )
                self.assertEqual(
                    hook_dispatcher.dispatch_hook(
                        self._payload(
                            "Stop",
                            conversationId=sub_cid,
                            cwd=wt_dir,
                            terminationReason="NO_TOOL_CALL",
                            continuationActive=False,
                            fullyIdle=True,
                        )
                    ),
                    {},
                )

            # Coordinator was NOT stolen by subagents; root-coord-1 binds and receives mail wake
            coord_res = hook_dispatcher.dispatch_hook(
                self._payload(
                    "PreInvocation",
                    conversationId="root-coord-1",
                    cwd=wt_dir,
                    invocationNum=0,
                    lastUserInput="start",
                )
            )
            self.assertIn("injectSteps", coord_res)
            msg = coord_res["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("mail claim", msg)
            self.assertNotIn("SECRET_SUBAGENT_SENTINEL_101", msg)

            # Another foreign conversationId is now rejected by bound coordinatorConversationId
            mailbox.send_message(
                state_dir, to=emp_addr, text="SECRET_SUBAGENT_SENTINEL_202", task="fix2", caller_env={}
            )
            self.assertEqual(
                hook_dispatcher.dispatch_hook(
                    self._payload(
                        "PreInvocation",
                        conversationId="foreign-conv-3",
                        cwd=wt_dir,
                        invocationNum=0,
                        lastUserInput="hi",
                    )
                ),
                {},
            )
            self.assertEqual(
                hook_dispatcher.dispatch_hook(
                    self._payload(
                        "Stop",
                        conversationId="foreign-conv-3",
                        cwd=wt_dir,
                        terminationReason="NO_TOOL_CALL",
                        continuationActive=False,
                        fullyIdle=True,
                    )
                ),
                {},
            )

    def test_full_turn_preinvocation_mail_wake_and_zero_body_leakage(self) -> None:
        state_dir, wt_dir, emp_env, emp_addr = self._setup_employee_endpoint()
        self._enter_active()

        # Secretary -> Employee mail with secret sentinel in body and meta
        sentinel_emp_1 = "SENTINEL_EMP_SECRET_BODY_991827"
        sentinel_emp_2 = "SENTINEL_EMP_SECRET_BODY_445566"
        mailbox.send_message(
            state_dir,
            to=emp_addr,
            text=sentinel_emp_1,
            task="impl",
            meta={"senderNote": "SENTINEL_META_773"},
        )

        with mock.patch.dict(os.environ, emp_env, clear=False):
            r0 = hook_dispatcher.dispatch_hook(
                self._payload("PreInvocation", conversationId="emp-coord", cwd=wt_dir, invocationNum=0, lastUserInput="go")
            )
            self.assertIn("injectSteps", r0)
            m0 = r0["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("mail claim", m0)
            self.assertNotIn(sentinel_emp_1, m0)
            self.assertNotIn("SENTINEL_META_773", m0)

            # Subsequent invocation with no new mail returns {}
            self.assertEqual(
                hook_dispatcher.dispatch_hook(
                    self._payload("PreInvocation", conversationId="emp-coord", cwd=wt_dir, invocationNum=2, lastUserInput="go")
                ),
                {},
            )

        # Second mail arrives mid-turn -> invocationNum > 0 wakes employee without leaking body
        mailbox.send_message(state_dir, to=emp_addr, text=sentinel_emp_2, task="followup")
        with mock.patch.dict(os.environ, emp_env, clear=False):
            r3 = hook_dispatcher.dispatch_hook(
                self._payload("PreInvocation", conversationId="emp-coord", cwd=wt_dir, invocationNum=3, lastUserInput="go")
            )
            self.assertIn("injectSteps", r3)
            m3 = r3["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("mail claim", m3)
            self.assertNotIn(sentinel_emp_2, m3)

        # Employee -> Secretary replies with secret sentinels
        sentinel_sec_1 = "SENTINEL_SEC_REPLY_882211"
        sentinel_sec_2 = "SENTINEL_SEC_REPLY_993322"
        mailbox.send_message(
            state_dir,
            to="secretary",
            text=sentinel_sec_1,
            task="report",
            caller_env=emp_env,
            caller_cwd=wt_dir,
            conversation_id="emp-coord",
        )

        # Secretary invocationNum == 0 merges safe mail notice into role message
        sec_r0 = self._invoke("进展如何", invocationNum=0)
        sec_m0 = self._role(sec_r0)
        self.assertIn("mail claim", sec_m0)
        self.assertNotIn(sentinel_sec_1, sec_m0)

        # No new mail -> invocationNum == 1 returns {}
        self.assertEqual(self._invoke("进展如何", invocationNum=1), {})

        # Another employee reply arrives mid-turn -> Secretary invocationNum > 0 injects safe notice
        mailbox.send_message(
            state_dir,
            to="secretary",
            text=sentinel_sec_2,
            task="report2",
            caller_env=emp_env,
            caller_cwd=wt_dir,
            conversation_id="emp-coord",
        )
        sec_r4 = self._invoke("进展如何", invocationNum=4)
        self.assertIn("injectSteps", sec_r4)
        sec_m4 = sec_r4["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("mail claim", sec_m4)
        self.assertNotIn(sentinel_sec_2, sec_m4)

        # Already seen -> next invocationNum == 5 returns {}
        self.assertEqual(self._invoke("进展如何", invocationNum=5), {})

    def test_employee_stop_hook_watch_guard_continuation_limit_and_mail_wake(self) -> None:
        state_dir, wt_dir, emp_env, emp_addr = self._setup_employee_endpoint()

        with mock.patch.dict(os.environ, emp_env, clear=False):
            # 1) Missing watcher + fullyIdle=True -> continue once asking for mail watch
            res_watch = hook_dispatcher.dispatch_hook(
                self._payload(
                    "Stop",
                    conversationId="emp-stop-coord",
                    cwd=wt_dir,
                    terminationReason="NO_TOOL_CALL",
                    continuationActive=False,
                    fullyIdle=True,
                )
            )
            self.assertEqual(res_watch["decision"], "continue")
            self.assertIn("mail watch", res_watch["reason"])

            # 2) continuationActive=True -> must return {} (no infinite loop)
            self.assertEqual(
                hook_dispatcher.dispatch_hook(
                    self._payload(
                        "Stop",
                        conversationId="emp-stop-coord",
                        cwd=wt_dir,
                        terminationReason="NO_TOOL_CALL",
                        continuationActive=True,
                        fullyIdle=True,
                    )
                ),
                {},
            )

            # 3) Non-NO_TOOL_CALL termination -> {}
            self.assertEqual(
                hook_dispatcher.dispatch_hook(
                    self._payload(
                        "Stop",
                        conversationId="emp-stop-coord",
                        cwd=wt_dir,
                        terminationReason="MAX_STEPS",
                        continuationActive=False,
                        fullyIdle=True,
                    )
                ),
                {},
            )

            # 4) Active watcher held -> returns {}
            watcher_code = (
                "import sys, time; sys.path.insert(0, %r); import mailbox; "
                "mailbox.watch_mailbox(%r, timeout_seconds=5.0, poll_interval=0.2, caller_cwd=%r, conversation_id='emp-stop-coord')"
            ) % (SCRIPTS_DIR, state_dir, wt_dir)
            proc = subprocess.Popen(
                [sys.executable, "-c", watcher_code],
                env={**os.environ, **emp_env},
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            try:
                import time

                deadline = time.monotonic() + 3.0
                while time.monotonic() < deadline:
                    if mailbox.is_watcher_active(state_dir, emp_addr)["active"]:
                        break
                    time.sleep(0.05)
                self.assertTrue(mailbox.is_watcher_active(state_dir, emp_addr)["active"])

                self.assertEqual(
                    hook_dispatcher.dispatch_hook(
                        self._payload(
                            "Stop",
                            conversationId="emp-stop-coord",
                            cwd=wt_dir,
                            terminationReason="NO_TOOL_CALL",
                            continuationActive=False,
                            fullyIdle=True,
                        )
                    ),
                    {},
                )
            finally:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

            # 5) Fresh mail arrived right before Stop -> continue with mail claim (no body leakage)
            sentinel = "STOP_MAIL_SECRET_778899"
            mailbox.send_message(state_dir, to=emp_addr, text=sentinel, task="urgent", caller_env={})
            res_mail = hook_dispatcher.dispatch_hook(
                self._payload(
                    "Stop",
                    conversationId="emp-stop-coord",
                    cwd=wt_dir,
                    terminationReason="NO_TOOL_CALL",
                    continuationActive=False,
                    fullyIdle=False,
                )
            )
            self.assertEqual(res_mail["decision"], "continue")
            self.assertIn("mail claim", res_mail["reason"])
            self.assertNotIn(sentinel, res_mail["reason"])

            # 6) Retired endpoint -> Stop returns {} even when fullyIdle=True and no watcher
            mailbox.retire_endpoint(state_dir, emp_addr, reason="done")
            self.assertEqual(
                hook_dispatcher.dispatch_hook(
                    self._payload(
                        "Stop",
                        conversationId="emp-stop-coord",
                        cwd=wt_dir,
                        terminationReason="NO_TOOL_CALL",
                        continuationActive=False,
                        fullyIdle=True,
                    )
                ),
                {},
            )

    def test_secretary_stop_hook_continues_only_on_new_mail(self) -> None:
        state_dir, wt_dir, emp_env, _ = self._setup_employee_endpoint()
        self._enter_active()

        # No mail -> Stop returns {} even if fullyIdle=True (never forces mail watch on secretary)
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload(
                    "Stop",
                    terminationReason="NO_TOOL_CALL",
                    continuationActive=False,
                    fullyIdle=True,
                )
            ),
            {},
        )

        # Employee sends reply -> Secretary Stop continues once with safe claim reminder
        sentinel = "SEC_STOP_SECRET_112233"
        mailbox.send_message(
            state_dir,
            to="secretary",
            text=sentinel,
            task="done",
            caller_env=emp_env,
            caller_cwd=wt_dir,
        )
        res = hook_dispatcher.dispatch_hook(
            self._payload(
                "Stop",
                terminationReason="NO_TOOL_CALL",
                continuationActive=False,
                fullyIdle=True,
            )
        )
        self.assertEqual(res["decision"], "continue")
        self.assertIn("mail claim", res["reason"])
        self.assertNotIn(sentinel, res["reason"])

        # continuationActive=True -> {}
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload(
                    "Stop",
                    terminationReason="NO_TOOL_CALL",
                    continuationActive=True,
                    fullyIdle=True,
                )
            ),
            {},
        )
        # No further new mail -> {}
        self.assertEqual(
            hook_dispatcher.dispatch_hook(
                self._payload(
                    "Stop",
                    terminationReason="NO_TOOL_CALL",
                    continuationActive=False,
                    fullyIdle=True,
                )
            ),
            {},
        )

    def test_secretary_pretooluse_worktree_and_rex_guardrails(self) -> None:
        self._enter_active()

        # Denied writes inside <workbench>/worktrees/
        for tool in ("write_file", "edit_file"):
            for path in ("worktrees", "worktrees/emp-1/src/app.py", "worktrees/emp-1/README.md"):
                res = hook_dispatcher.dispatch_hook(
                    self._payload("PreToolUse", toolCall={"name": tool, "args": {"Path": path}})
                )
                self.assertEqual(res["decision"], "deny", f"Expected deny for {tool} {path}")

        # git worktree write subcommands denied; list allowed
        for cmd in (
            "git worktree add ../wt feat",
            "git -C /tmp/repo worktree remove --force ../wt",
            "git worktree prune",
            "git worktree move a b",
            "git worktree lock a",
            "git worktree unlock a",
            "git worktree repair",
        ):
            res = hook_dispatcher.dispatch_hook(
                self._payload("PreToolUse", toolCall={"name": "run_command", "args": {"CommandLine": cmd}})
            )
            self.assertEqual(res["decision"], "deny", f"Expected deny for: {cmd}")

        for cmd in ("git worktree list", "git worktree list --porcelain"):
            res = hook_dispatcher.dispatch_hook(
                self._payload("PreToolUse", toolCall={"name": "run_command", "args": {"CommandLine": cmd}})
            )
            self.assertEqual(res["decision"], "allow", f"Expected allow for: {cmd}")

        # rex interactive write/launch commands -> ask; read-only & real secretaryctl.py -> allow
        for cmd in (
            'rex send blk_1 "hello"',
            "rex send-key blk_1 Enter",
            "rex run --cwd /tmp agy",
            "rex --session dev send blk_1 hi",
            "rex --timeout 5s send blk_1 hi",
            "rex --server http://127.0.0.1:9000 send-key blk_1 Enter",
            "rex -C cli1 --color never run --cwd /tmp agy",
            "rex --client cli1 send blk_1 hi",
        ):
            res = hook_dispatcher.dispatch_hook(
                self._payload("PreToolUse", toolCall={"name": "run_command", "args": {"CommandLine": cmd}})
            )
            self.assertEqual(res["decision"], "ask", f"Expected ask for: {cmd}")

        for cmd in (
            "rex ls",
            "rex whoami",
            "rex block ls",
            "rex block call blk_1 ping",
            "rex capture blk_1",
            f"python3 {shlex.quote(CTL_PATH)} mail claim --workbench {shlex.quote(self.wb_dir)}",
        ):
            res = hook_dispatcher.dispatch_hook(
                self._payload("PreToolUse", toolCall={"name": "run_command", "args": {"CommandLine": cmd}})
            )
            self.assertEqual(res["decision"], "allow", f"Expected allow for: {cmd}")


if __name__ == "__main__":
    unittest.main()
