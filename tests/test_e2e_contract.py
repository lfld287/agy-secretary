from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from typing import Any

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK_SCRIPT = os.path.join(REPO_ROOT, "scripts", "hook_dispatcher.py")
CTL_SCRIPT = os.path.join(REPO_ROOT, "scripts", "secretaryctl.py")
SKILL_PATH = os.path.join(REPO_ROOT, "skills", "secretary", "SKILL.md")
EMPLOYEE_REF_PATH = os.path.join(REPO_ROOT, "skills", "secretary", "references", "employee.md")
LEGACY_EMPLOYEE_SKILL_DIR = os.path.join(REPO_ROOT, "skills", "employee")


def _write_executable(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _init_real_git_repo(repo_dir: str) -> None:
    os.makedirs(repo_dir, exist_ok=True)
    git_env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "E2E Tester",
        "GIT_AUTHOR_EMAIL": "e2e@example.com",
        "GIT_COMMITTER_NAME": "E2E Tester",
        "GIT_COMMITTER_EMAIL": "e2e@example.com",
        "GIT_OPTIONAL_LOCKS": "0",
    }
    subprocess.run(
        ["git", "init", "-b", "main"],
        cwd=repo_dir,
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "remote", "add", "origin", "https://github.com/org/demo-repo.git"],
        cwd=repo_dir,
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
    )
    with open(os.path.join(repo_dir, "README.md"), "w", encoding="utf-8") as fh:
        fh.write("# demo-repo\n")
    subprocess.run(
        ["git", "add", "README.md"],
        cwd=repo_dir,
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "initial commit"],
        cwd=repo_dir,
        env=git_env,
        check=True,
        capture_output=True,
        text=True,
    )


class TestSecretaryE2EContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        self.git_repo = os.path.join(self.tmp.name, "demo-repo")
        _init_real_git_repo(self.git_repo)

        self.wt_base = os.path.join(self.tmp.name, "worktrees")
        os.makedirs(self.wt_base, exist_ok=True)

        self.wb_dir = os.path.join(self.tmp.name, "workbench")
        os.makedirs(self.wb_dir, exist_ok=True)

        self.art_dir = os.path.join(self.tmp.name, "artifacts")
        os.makedirs(self.art_dir, exist_ok=True)

        self.state_dir = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state_dir, exist_ok=True)

        self.rex_log = os.path.join(self.tmp.name, "rex_stub.jsonl")

        self.stub_bin = os.path.join(self.tmp.name, "stub_bin")
        os.makedirs(self.stub_bin, exist_ok=True)
        self._install_offline_stubs()

        self.conv_id = "e2e-conv-001"
        base_env = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "AGY_SECRETARY_ID",
                "AGY_SECRETARY_GENERATION",
                "AGY_SECRETARY_ROOT",
                "ANTIGRAVITY_CONVERSATION_ID",
                "AGY_SECRETARY_ROLE",
            )
        }
        self.env = {
            **base_env,
            "PLUGIN_ROOT": REPO_ROOT,
            "AGY_SECRETARY_STATE_DIR": self.state_dir,
            "REX_STUB_LOG": self.rex_log,
            "PATH": f"{self.stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        }

    def _install_offline_stubs(self) -> None:
        rex_stub = f"""#!{sys.executable}
import json
import os
import sys

args = sys.argv[1:]
log_path = os.environ.get("REX_STUB_LOG")
if log_path:
    with open(log_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps({{"argv": args}}, ensure_ascii=False) + "\\n")

if args == ["ls", "--json"]:
    print(json.dumps({{"sessions": [{{"session_id": "sess-e2e", "label": "e2e"}}]}}))
    sys.exit(0)

if len(args) == 5 and args[:3] == ["block", "ls", "-s"] and args[4] == "--json":
    print(json.dumps({{"blocks": []}}))
    sys.exit(0)

if len(args) == 5 and args[:3] == ["block", "call", "-b"] and args[4] == "process":
    print(json.dumps({{"foreground": None, "last_exit": None}}))
    sys.exit(0)

if len(args) == 5 and args[:3] == ["block", "call", "-b"] and args[4] == "program_status":
    print(json.dumps({{"records": []}}))
    sys.exit(0)

if args and args[0] == "run":
    if "--" not in args:
        print("rex stub error: missing -- separator", file=sys.stderr)
        sys.exit(2)
    sep = args.index("--")
    opts = args[1:sep]
    if "--shell=none" not in opts or "--json" not in opts or "-c" not in opts:
        print(f"rex stub error: missing required flags in {{opts}}", file=sys.stderr)
        sys.exit(2)
    if any(tok == "--env" or tok.startswith("--env=") for tok in opts):
        print("rex stub error: --env is forbidden for identity injection", file=sys.stderr)
        sys.exit(2)
    print(json.dumps({{"block_ids": ["block:e2e-emp-1"], "window_id": "win-e2e", "revision": 1}}))
    sys.exit(0)

print(f"strict rex stub rejected unexpected args: {{args}}", file=sys.stderr)
sys.exit(2)
"""
        gh_stub = f"""#!{sys.executable}
import json
import sys

args = sys.argv[1:]
if args[:2] == ["api", "graphql"]:
    joined = " ".join(args)
    if "viewer" in joined:
        print(json.dumps({{
            "data": {{
                "viewer": {{"login": "tester"}},
                "search": {{
                    "pageInfo": {{"hasNextPage": False, "endCursor": None}},
                    "nodes": [
                        {{
                            "repository": {{"nameWithOwner": "org/demo-repo"}},
                            "number": 42,
                            "title": "Fix E2E flow",
                            "url": "https://github.com/org/demo-repo/pull/42",
                            "isDraft": False,
                            "headRefName": "feat/e2e",
                            "headRefOid": "abc1234",
                            "baseRefName": "main",
                            "mergeable": "MERGEABLE",
                            "mergeStateStatus": "CLEAN",
                            "reviewDecision": "CHANGES_REQUESTED",
                            "updatedAt": "2026-12-11T00:00:00Z",
                            "author": {{"login": "tester", "__typename": "User"}},
                            "comments": {{"nodes": []}},
                            "reviewThreads": {{
                                "pageInfo": {{"hasNextPage": False, "endCursor": None}},
                                "nodes": [
                                    {{
                                        "id": "THREAD_42",
                                        "isResolved": False,
                                        "isOutdated": False,
                                        "path": "src/app.py",
                                        "line": 10,
                                        "originalLine": 10,
                                        "comments": {{
                                            "nodes": [
                                                {{
                                                    "id": "CMT_101",
                                                    "url": "https://github.com/org/demo-repo/pull/42#discussion_r101",
                                                    "body": "Please add a test for this edge case.",
                                                    "createdAt": "2026-12-11T00:00:00Z",
                                                    "updatedAt": "2026-12-11T00:00:00Z",
                                                    "author": {{"login": "reviewer1", "__typename": "User"}},
                                                }}
                                            ]
                                        }},
                                    }}
                                ],
                            }},
                        }}
                    ],
                }},
            }}
        }}))
    else:
        print(json.dumps({{"data": {{}}}}))
else:
    print(json.dumps({{}}))
"""
        _write_executable(os.path.join(self.stub_bin, "rex"), rex_stub)
        _write_executable(os.path.join(self.stub_bin, "gh"), gh_stub)

    def _read_rex_log(self) -> list[list[str]]:
        if not os.path.isfile(self.rex_log):
            return []
        entries: list[list[str]] = []
        with open(self.rex_log, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    entries.append(json.loads(line)["argv"])
        return entries

    def _run_hook(
        self,
        event: str,
        *,
        cwd: str | None = None,
        extra_env: dict[str, str] | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        work_cwd = cwd or self.wb_dir
        payload: dict[str, Any] = {
            "conversationId": self.conv_id,
            "artifactDirectoryPath": self.art_dir,
            "cwd": work_cwd,
            "hookEventName": event,
        }
        payload.update(extra)
        run_env = dict(self.env)
        if extra_env:
            run_env.update(extra_env)
        proc = subprocess.run(
            [sys.executable, "-B", HOOK_SCRIPT],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            cwd=work_cwd,
            env=run_env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"hook stderr: {proc.stderr}")
        return json.loads(proc.stdout.strip() or "{}")

    def _run_ctl(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        extra_env: dict[str, str] | None = None,
        expect_json: bool = True,
    ) -> tuple[int, Any]:
        work_cwd = cwd or self.wb_dir
        run_env = dict(self.env)
        if extra_env:
            run_env.update(extra_env)
        cmd = [sys.executable, "-B", CTL_SCRIPT, *args]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=work_cwd,
            env=run_env,
            timeout=20,
        )
        out = proc.stdout.strip()
        if expect_json:
            return proc.returncode, json.loads(out or "{}")
        return proc.returncode, out

    def test_1_lightweight_git_repo_enter_guardrails_and_instant_exit(self) -> None:
        # 1. PreInvocation (/secretary) in a .git business repo: no D1 block, activates & injects brief
        pre_enter = self._run_hook(
            "PreInvocation",
            cwd=self.git_repo,
            invocationNum=0,
            lastUserInput="/secretary",
        )
        self.assertIn("injectSteps", pre_enter)
        enter_msg = pre_enter["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("ACTIVE", enter_msg)
        self.assertIn("本轮你是秘书", enter_msg)
        self.assertIn("不持久化", enter_msg)
        self.assertIn("brief --format markdown", enter_msg)

        cmds = re.findall(r"`(python3 [^`]+)`", enter_msg)
        self.assertEqual(len(cmds), 1, f"Expected single brief command in: {enter_msg}")
        brief_cmd = cmds[0]

        # 2. Injected brief command is allowed by PreToolUse
        pre_brief = self._run_hook(
            "PreToolUse",
            cwd=self.git_repo,
            toolCall={"name": "run_command", "args": {"CommandLine": brief_cmd}},
        )
        self.assertEqual(pre_brief.get("decision"), "allow", f"Expected allow for brief: {pre_brief}")

        # 3. Execute injected brief command via subprocess with isolated state dir & strict Rex stub
        tokens = shlex.split(brief_cmd)
        proc = subprocess.run(
            [sys.executable, "-B", *tokens[1:]],
            capture_output=True,
            text=True,
            cwd=self.git_repo,
            env=self.env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"brief failed: {proc.stdout}\n{proc.stderr}")
        self.assertIn("Secretary Brief", proc.stdout)

        # Zero pollution in .git repo
        self.assertEqual(sorted(os.listdir(self.git_repo)), [".git", "README.md"])
        self.assertFalse(os.path.exists(os.path.join(self.git_repo, ".secretary")))

        # 4. ACTIVE guardrails: read-only pipes/chains/redirs allowed; repo writes & git writes denied; gh pr merge ask
        for allowed_cmd in ("ls | head", "git status && git log -n 2", "ls 2>/dev/null"):
            res = self._run_hook(
                "PreToolUse",
                cwd=self.git_repo,
                toolCall={"name": "run_command", "args": {"CommandLine": allowed_cmd}},
            )
            self.assertEqual(res.get("decision"), "allow", f"Should allow {allowed_cmd}: {res}")

        deny_write = self._run_hook(
            "PreToolUse",
            cwd=self.git_repo,
            toolCall={
                "name": "write_file",
                "args": {"Path": os.path.join(self.git_repo, "src", "app.py"), "Content": "x = 1\n"},
            },
        )
        self.assertEqual(deny_write.get("decision"), "deny")

        for denied_cmd in ("git commit -m x", "echo {} > .secretary/ledger.json"):
            res = self._run_hook(
                "PreToolUse",
                cwd=self.git_repo,
                toolCall={"name": "run_command", "args": {"CommandLine": denied_cmd}},
            )
            self.assertEqual(res.get("decision"), "deny", f"Should deny {denied_cmd}: {res}")

        ask_merge = self._run_hook(
            "PreToolUse",
            cwd=self.git_repo,
            toolCall={"name": "run_command", "args": {"CommandLine": "gh pr merge 1"}},
        )
        self.assertEqual(ask_merge.get("decision"), "ask")

        # 5. Instant exit via /secretary exit -> git commit -m x immediately allowed
        pre_exit = self._run_hook(
            "PreInvocation",
            cwd=self.git_repo,
            invocationNum=0,
            lastUserInput="/secretary exit",
        )
        self.assertIn("失效", pre_exit["injectSteps"][0]["systemMessage"]["systemMessage"])
        self.assertEqual(self._run_hook("PreInvocation", invocationNum=0, lastUserInput="/compact"), {})
        after_exit = self._run_hook(
            "PreToolUse",
            cwd=self.git_repo,
            toolCall={"name": "run_command", "args": {"CommandLine": "git commit -m x"}},
        )
        self.assertEqual(after_exit.get("decision"), "allow")

    def test_2_explicit_workbench_init_reanchor_l1_cooldown_and_tidy(self) -> None:
        # 1. Explicit workbench init creates .secretary/ without rendering views yet
        rc_init, init_data = self._run_ctl(["workbench", "init", "--workbench", self.wb_dir])
        self.assertEqual(rc_init, 0, init_data)
        self.assertTrue(init_data["ok"])
        self.assertTrue(os.path.isdir(os.path.join(self.wb_dir, ".secretary")))
        for view in ("DASHBOARD.md", "TASKS.md", "EMPLOYEES.md"):
            self.assertFalse(os.path.exists(os.path.join(self.wb_dir, view)), f"{view} should not exist before tidy")

        # Initializing a workbench alone does not activate the plugin.
        self.assertEqual(self._run_hook("PreInvocation", invocationNum=0, lastUserInput="记录项目进展"), {})
        # Enter ACTIVE on the initialized workbench
        pre_enter = self._run_hook(
            "PreInvocation",
            cwd=self.wb_dir,
            invocationNum=0,
            lastUserInput="/secretary",
        )
        enter_body = pre_enter["injectSteps"][0]["systemMessage"]["systemMessage"]
        root_arg = f"--workbench {shlex.quote(os.path.realpath(self.wb_dir))}"
        self.assertIn(f"brief --format markdown {root_arg}", enter_body)
        self.assertEqual(
            self._run_hook("PreInvocation", conversationId="employee", invocationNum=0, lastUserInput="/swarm plan"),
            {},
        )

        # 2. item add urgent due reminder -> still no rendered views
        rc_add, add_data = self._run_ctl(
            [
                "item",
                "add",
                "--workbench",
                self.wb_dir,
                "--kind",
                "reminder",
                "--title",
                "Urgent E2E check",
                "--priority",
                "urgent",
                "--due",
                "2020-01-01T00:00:00Z",
            ]
        )
        self.assertEqual(rc_add, 0, add_data)
        self.assertTrue(add_data["ok"])
        for view in ("DASHBOARD.md", "TASKS.md", "EMPLOYEES.md"):
            self.assertFalse(os.path.exists(os.path.join(self.wb_dir, view)), f"{view} should not exist before tidy")

        # 3. /compact triggers <agy-secretary_reanchor> including urgent item summary
        reanchor = self._run_hook(
            "PreInvocation",
            cwd=self.wb_dir,
            invocationNum=0,
            initialNumSteps=6,
            lastUserInput="/compact",
        )
        self.assertIn("injectSteps", reanchor)
        reanchor_body = reanchor["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<agy-secretary_reanchor>", reanchor_body)
        self.assertIn("本轮你是秘书", reanchor_body)
        self.assertIn("择要更新", reanchor_body)
        self.assertIn(os.path.realpath(self.wb_dir), reanchor_body)
        self.assertIn("Urgent E2E check", reanchor_body)

        # 4. PreInvocation triggers urgent L1 reminder once, then deduplicates within 60m cooldown
        first_l1 = self._run_hook(
            "PreInvocation",
            cwd=self.wb_dir,
            invocationNum=0,
            initialNumSteps=7,
            lastUserInput="今天有什么安排？",
        )
        self.assertIn("injectSteps", first_l1)
        l1_body = first_l1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("本轮你是秘书", l1_body)
        self.assertIn("【秘书 L1 轻量提醒】", l1_body)
        self.assertIn("Urgent E2E check", l1_body)

        second_l1 = self._run_hook(
            "PreInvocation",
            cwd=self.wb_dir,
            invocationNum=0,
            initialNumSteps=8,
            lastUserInput="继续说说",
        )
        self.assertEqual(len(second_l1["injectSteps"]), 1)
        second_body = second_l1["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("本轮你是秘书", second_body)
        self.assertIn(root_arg, second_body)
        for unexpected in ("L1", "Urgent E2E check", "brief", "agy-secretary_reanchor"):
            self.assertNotIn(unexpected, second_body)

        # 5. Explicit tidy generates DASHBOARD.md, TASKS.md, EMPLOYEES.md
        rc_tidy, tidy_data = self._run_ctl(["tidy", "--workbench", self.wb_dir])
        self.assertEqual(rc_tidy, 0, tidy_data)
        self.assertTrue(tidy_data["ok"])
        for view in ("DASHBOARD.md", "TASKS.md", "EMPLOYEES.md"):
            self.assertTrue(os.path.isfile(os.path.join(self.wb_dir, view)), f"{view} should exist after tidy")

    def test_3_lightweight_pr_comments_and_dispatch_dry_run(self) -> None:
        # 1. Populate lightweight state dir via brief --format json (using strict Rex + gh stubs)
        rc_brief, brief_data = self._run_ctl(
            ["brief", "--format", "json", "--no-required-checks"],
            cwd=self.git_repo,
        )
        self.assertEqual(rc_brief, 0, brief_data)
        self.assertTrue(brief_data["ok"])

        # 2. pr list-comments & pr mark-comment operate on AGY_SECRETARY_STATE_DIR only
        rc_list, list_data = self._run_ctl(["pr", "list-comments"], cwd=self.git_repo)
        self.assertEqual(rc_list, 0, list_data)
        self.assertTrue(list_data["ok"])
        comments = list_data["data"]["comments"]
        self.assertGreaterEqual(len(comments), 1)
        comment_key = comments[0]["key"]

        rc_mark, mark_data = self._run_ctl(
            [
                "pr",
                "mark-comment",
                "--id",
                comment_key,
                "--status",
                "auto_fixed",
                "--note",
                "verified in e2e",
            ],
            cwd=self.git_repo,
        )
        self.assertEqual(rc_mark, 0, mark_data)
        self.assertTrue(mark_data["ok"])

        rc_filtered, filtered_data = self._run_ctl(
            ["pr", "list-comments", "--status", "auto_fixed"],
            cwd=self.git_repo,
        )
        self.assertEqual(rc_filtered, 0, filtered_data)
        self.assertEqual([c["key"] for c in filtered_data["data"]["comments"]], [comment_key])

        # 3. dispatch --new-worktree ... --dry-run succeeds without polluting working directory
        rc_disp, disp_data = self._run_ctl(
            [
                "dispatch",
                "--new-worktree",
                "--name",
                "feat-e2e",
                "--repo",
                "demo-repo",
                "--branch",
                "feat/e2e",
                "--task",
                "custom",
                "--instruction",
                "Handle review comment",
                "--dry-run",
                "--format",
                "json",
            ],
            cwd=self.git_repo,
        )
        self.assertEqual(rc_disp, 0, disp_data)
        self.assertTrue(disp_data["ok"])
        self.assertEqual(disp_data["status"], "dry_run")
        self.assertTrue(os.path.isfile(os.path.join(self.state_dir, "pr_comments.json")))
        self.assertEqual(sorted(os.listdir(self.git_repo)), [".git", "README.md"])

    def test_4_rex_git_bidirectional_mailbox_and_hook_e2e(self) -> None:
        dispatch_sentinel = "E2E_DISPATCH_BODY_SENTINEL_9942"
        reply_sentinel = "E2E_EMPLOYEE_REPLY_SENTINEL_7731"

        # 1. workbench init
        rc_init, init_data = self._run_ctl(["workbench", "init", "--workbench", self.wb_dir])
        self.assertEqual(rc_init, 0, init_data)
        self.assertTrue(init_data["ok"])

        # 2. config set --add-repo & --worktree-base
        rc_cfg, cfg_data = self._run_ctl(
            [
                "config",
                "set",
                "--workbench",
                self.wb_dir,
                "--add-repo",
                self.git_repo,
                "--worktree-base",
                self.wt_base,
            ]
        )
        self.assertEqual(rc_cfg, 0, cfg_data)
        self.assertTrue(cfg_data["ok"])
        self.assertIn(os.path.realpath(self.git_repo), cfg_data["data"]["git"]["repos"])

        # 3. brief (real Git worktree discovery + strict Rex stub + gh stub)
        rc_brief, brief_data = self._run_ctl(
            ["brief", "--workbench", self.wb_dir, "--format", "json", "--no-required-checks"]
        )
        self.assertEqual(rc_brief, 0, brief_data)
        self.assertTrue(brief_data["ok"])

        # 4. dispatch --new-worktree --task custom (creates real Git worktree + launches via strict Rex stub)
        rc_disp, disp_data = self._run_ctl(
            [
                "dispatch",
                "--workbench",
                self.wb_dir,
                "--new-worktree",
                "--name",
                "feat-e2e-emp",
                "--repo",
                "demo-repo",
                "--branch",
                "feat/e2e-emp",
                "--task",
                "custom",
                "--edit",
                "--instruction",
                dispatch_sentinel,
                "--format",
                "json",
            ]
        )
        self.assertEqual(rc_disp, 0, disp_data)
        self.assertTrue(disp_data["ok"])
        self.assertEqual(disp_data["status"], "dispatched")

        # Inspect strict Rex stub log: rex run argv MUST NOT contain dispatch body sentinel
        rex_calls = self._read_rex_log()
        run_calls = [argv for argv in rex_calls if argv and argv[0] == "run"]
        self.assertEqual(len(run_calls), 1, f"Expected single rex run call, got: {run_calls}")
        run_argv = run_calls[0]
        self.assertIn("--shell=none", run_argv)
        self.assertNotIn(dispatch_sentinel, " ".join(run_argv))

        # Extract employee identity env vars & worktree path from rex run argv
        sep_idx = run_argv.index("--")
        opts = run_argv[1:sep_idx]
        emp_wt_path = opts[opts.index("-c") + 1]
        self.assertTrue(os.path.isdir(emp_wt_path), f"Expected real git worktree dir at {emp_wt_path}")

        emp_env_vars: dict[str, str] = {}
        for tok in run_argv[sep_idx + 1 :]:
            if "=" in tok and not tok.startswith("/"):
                k, v = tok.split("=", 1)
                if k in ("AGY_SECRETARY_ID", "AGY_SECRETARY_GENERATION", "AGY_SECRETARY_ROOT"):
                    emp_env_vars[k] = v
        self.assertEqual(
            set(emp_env_vars.keys()),
            {"AGY_SECRETARY_ID", "AGY_SECRETARY_GENERATION", "AGY_SECRETARY_ROOT"},
            f"Missing employee identity env vars in rex run argv: {run_argv}",
        )
        emp_id = emp_env_vars["AGY_SECRETARY_ID"]
        emp_gen = emp_env_vars["AGY_SECRETARY_GENERATION"]
        emp_coord_cid = "emp-coord-cid-e2e-001"

        # Verify bootstrap prompt references skills/secretary/references/employee.md (never skills/employee/SKILL.md)
        self.assertIn("skills/secretary/references/employee.md", " ".join(run_argv))
        self.assertNotIn("skills/employee/SKILL.md", " ".join(run_argv))

        # 5. Employee PreInvocation Hook binds coordinator CID and emits zero-body reminder
        emp_hook = self._run_hook(
            "PreInvocation",
            cwd=emp_wt_path,
            extra_env=emp_env_vars,
            conversationId=emp_coord_cid,
            invocationNum=0,
            lastUserInput="start",
        )
        self.assertIn("injectSteps", emp_hook)
        emp_wake_msg = emp_hook["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("mail claim", emp_wake_msg)
        self.assertNotIn(dispatch_sentinel, emp_wake_msg)

        # Verify coordinatorConversationId is bound on endpoint & brief/endpoints never leak generation
        rc_eps, eps_data = self._run_ctl(["mail", "endpoints", "--workbench", self.wb_dir])
        self.assertEqual(rc_eps, 0, eps_data)
        self.assertNotIn(emp_gen, json.dumps(eps_data))
        matched_ep = next((e for e in eps_data["data"]["endpoints"] if e.get("address") == emp_id), None)
        self.assertIsNotNone(matched_ep)
        self.assertEqual(matched_ep["coordinatorConversationId"], emp_coord_cid)

        rc_brief2, brief2_data = self._run_ctl(
            ["brief", "--workbench", self.wb_dir, "--format", "json", "--no-required-checks"]
        )
        self.assertEqual(rc_brief2, 0, brief2_data)
        self.assertNotIn(emp_gen, json.dumps(brief2_data))

        # Employee without ANTIGRAVITY_CONVERSATION_ID is rejected once coordinatorConversationId is bound
        rc_no_cid, no_cid_data = self._run_ctl(["mail", "claim"], cwd=emp_wt_path, extra_env=emp_env_vars)
        self.assertEqual(rc_no_cid, 1)
        self.assertEqual(no_cid_data.get("status"), "auth_error")

        # 6. Employee mail claim retrieves first order and top-level grants (and redacts generation)
        emp_cli_env = {**emp_env_vars, "ANTIGRAVITY_CONVERSATION_ID": emp_coord_cid}
        rc_claim, claim_data = self._run_ctl(["mail", "claim"], cwd=emp_wt_path, extra_env=emp_cli_env)
        self.assertEqual(rc_claim, 0, claim_data)
        self.assertTrue(claim_data["ok"])
        self.assertNotIn(emp_gen, json.dumps(claim_data))
        self.assertEqual(claim_data["data"]["count"], 1)
        claimed_msg = claim_data["data"]["messages"][0]
        self.assertEqual(claimed_msg["generation"], "<redacted>")
        self.assertIn(dispatch_sentinel, claimed_msg["text"])
        self.assertEqual(
            claimed_msg["grants"],
            {"edit": True, "commit": False, "push": False, "githubWrite": False},
        )

        # 7 & 8. Start secretary mail watch in background, then employee sends --to secretary --status done
        watch_proc = subprocess.Popen(
            [
                sys.executable,
                "-B",
                CTL_SCRIPT,
                "mail",
                "watch",
                "--workbench",
                self.wb_dir,
                "--timeout",
                "10",
                "--poll-interval",
                "0.05",
            ],
            cwd=self.wb_dir,
            env=self.env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            # Wait until secretary watcher lock is active before employee replies
            watcher_ready = False
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                if watch_proc.poll() is not None:
                    break
                rc_ep_chk, ep_chk = self._run_ctl(["mail", "endpoints", "--workbench", self.wb_dir])
                if rc_ep_chk == 0 and (ep_chk["data"].get("secretaryWatcher") or {}).get("active"):
                    watcher_ready = True
                    break
                time.sleep(0.05)
            self.assertTrue(watcher_ready, "Secretary mail watch did not become active in time")

            send_start = time.monotonic()
            rc_send, send_data = self._run_ctl(
                [
                    "mail",
                    "send",
                    "--to",
                    "secretary",
                    "--status",
                    "done",
                    "--text",
                    reply_sentinel,
                ],
                cwd=emp_wt_path,
                extra_env=emp_cli_env,
            )
            self.assertEqual(rc_send, 0, send_data)
            self.assertTrue(send_data["ok"])
            self.assertEqual((send_data["data"].get("employeeStatus") or {}).get("status"), "done")

            watch_stdout, watch_stderr = watch_proc.communicate(timeout=5)
            wake_elapsed = time.monotonic() - send_start
        finally:
            if watch_proc.poll() is None:
                watch_proc.terminate()
                try:
                    watch_proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    watch_proc.kill()
                    watch_proc.wait(timeout=3)

        self.assertEqual(watch_proc.returncode, 0, f"mail watch failed: {watch_stderr}")
        self.assertLess(wake_elapsed, 3.0, f"Expected sub-second/fast wakeup, took {wake_elapsed:.2f}s")
        # Zero-body invariant: mail watch stdout MUST NOT leak reply body sentinel
        self.assertNotIn(reply_sentinel, watch_stdout)
        watch_json = json.loads(watch_stdout)
        self.assertTrue(watch_json["ok"])
        self.assertEqual(watch_json["status"], "mail_arrived")
        self.assertGreaterEqual(watch_json["data"]["pendingCount"], 1)

        # 9. Secretary mail claim & inbox receive employee report without leaking generation
        rc_sec_claim, sec_claim = self._run_ctl(["mail", "claim", "--workbench", self.wb_dir])
        self.assertEqual(rc_sec_claim, 0, sec_claim)
        self.assertTrue(sec_claim["ok"])
        self.assertNotIn(emp_gen, json.dumps(sec_claim))
        self.assertEqual(sec_claim["data"]["count"], 1)
        sec_msg = sec_claim["data"]["messages"][0]
        self.assertEqual(sec_msg["sender"], emp_id)
        self.assertEqual(sec_msg["generation"], "<redacted>")
        self.assertIn(reply_sentinel, sec_msg["text"])

        rc_inbox, inbox_data = self._run_ctl(["mail", "inbox", "--workbench", self.wb_dir])
        self.assertEqual(rc_inbox, 0, inbox_data)
        self.assertNotIn(emp_gen, json.dumps(inbox_data))

        # 10. employee retire revokes mailbox endpoint
        rc_ret, ret_data = self._run_ctl(
            [
                "employee",
                "retire",
                "--workbench",
                self.wb_dir,
                "--target",
                emp_id,
                "--reason",
                "e2e_complete",
            ]
        )
        self.assertEqual(rc_ret, 0, ret_data)
        self.assertTrue(ret_data["ok"])
        self.assertEqual(ret_data["status"], "retired")
        self.assertEqual(ret_data["data"]["endpoint"]["status"], "retired")

        # Retired employee can no longer send mail
        rc_after_ret, after_ret = self._run_ctl(
            ["mail", "send", "--to", "secretary", "--text", "should fail"],
            cwd=emp_wt_path,
            extra_env=emp_cli_env,
        )
        self.assertNotEqual(rc_after_ret, 0)
        self.assertFalse(after_ret["ok"])

        # Assert zero Orca runtime dependency remnants
        self.assertFalse(os.path.exists(os.path.join(self.stub_bin, "orca")))
        self.assertFalse(os.path.exists(os.path.join(REPO_ROOT, "scripts", "orca_runtime.py")))

    def test_5_skill_frontmatter_and_plugin_validate_strict(self) -> None:
        # Only /secretary skill exists; skills/employee/ must NOT exist (zero extra skills exposed to normal chat)
        self.assertFalse(
            os.path.exists(LEGACY_EMPLOYEE_SKILL_DIR),
            f"Legacy employee skill directory must be removed: {LEGACY_EMPLOYEE_SKILL_DIR}",
        )
        with open(SKILL_PATH, "r", encoding="utf-8") as fh:
            skill_content = fh.read()
        self.assertTrue(skill_content.startswith("---\n"), f"{SKILL_PATH} missing frontmatter")
        frontmatter = skill_content.split("---\n", 2)[1]
        self.assertIn("name: secretary", frontmatter)
        self.assertIn("disable-model-invocation: true", frontmatter)
        self.assertNotIn("disable-slash-command: true", frontmatter)

        # Employee protocol lives under skills/secretary/references/employee.md without skill YAML frontmatter
        self.assertTrue(os.path.isfile(EMPLOYEE_REF_PATH), f"Missing employee reference: {EMPLOYEE_REF_PATH}")
        with open(EMPLOYEE_REF_PATH, "r", encoding="utf-8") as fh:
            emp_ref_content = fh.read()
        self.assertFalse(emp_ref_content.startswith("---\n"), "Employee reference must not have skill YAML frontmatter")
        self.assertIn("mail claim", emp_ref_content)
        self.assertIn("mail watch", emp_ref_content)
        self.assertNotIn("orca", emp_ref_content.lower())

        proc = subprocess.run(
            ["agy", "plugin", "validate", REPO_ROOT, "--strict", "--json"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"agy plugin validate failed: {proc.stderr or proc.stdout}")
        report = json.loads(proc.stdout)
        self.assertEqual(report.get("name"), "agy-secretary")
        components = report.get("components") or {}
        self.assertEqual(components.get("skills"), 1)
        self.assertEqual(components.get("hooks"), 1)
        errors_or_warnings = [
            f
            for f in (report.get("findings") or [])
            if f.get("severity") in ("error", "warning")
        ]
        self.assertEqual(errors_or_warnings, [], f"Unexpected findings: {errors_or_warnings}")

        # Verify zero Orca runtime references across scripts/ and skills/
        self.assertFalse(os.path.exists(os.path.join(REPO_ROOT, "scripts", "orca_runtime.py")))
        orca_pat = re.compile(r"orca_runtime|orca (repo|worktree|agent|orchestration|terminal)")
        for subdir in ("scripts", "skills"):
            base = os.path.join(REPO_ROOT, subdir)
            for root_dir, _, files in os.walk(base):
                for fname in files:
                    if not fname.endswith((".py", ".md")):
                        continue
                    fpath = os.path.join(root_dir, fname)
                    with open(fpath, "r", encoding="utf-8") as fh:
                        text = fh.read()
                    self.assertIsNone(orca_pat.search(text), f"Residual Orca runtime ref in {fpath}")


if __name__ == "__main__":
    unittest.main()
