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
        self.assertIn("agy-secretary-guard", data)
        guard = data["agy-secretary-guard"]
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
            "print(json.dumps({'r1': r1, 'r2': r2, 'loaded': [m for m in ('shlex', 'workbench', 'state_store') if m in sys.modules]}))"
        ) % (SCRIPTS_DIR, self.art_dir, self.art_dir)
        proc = subprocess.run([sys.executable, "-c", code], text=True, capture_output=True, check=True)
        out = json.loads(proc.stdout)
        self.assertEqual(out["r1"], {})
        self.assertEqual(out["r2"], {"decision": "allow"})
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


if __name__ == "__main__":
    unittest.main()
