from __future__ import annotations

import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
import unittest
from typing import Any

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HOOK_SCRIPT = os.path.join(REPO_ROOT, "scripts", "hook_dispatcher.py")
CTL_SCRIPT = os.path.join(REPO_ROOT, "scripts", "secretaryctl.py")
SKILL_PATH = os.path.join(REPO_ROOT, "skills", "secretary", "SKILL.md")


def _write_executable(path: str, content: str) -> None:
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, os.stat(path).st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


class TestSecretaryE2EContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

        self.git_repo = os.path.join(self.tmp.name, "biz_repo")
        os.makedirs(os.path.join(self.git_repo, ".git"), exist_ok=True)

        self.wb_dir = os.path.join(self.tmp.name, "workbench")
        os.makedirs(self.wb_dir, exist_ok=True)

        self.art_dir = os.path.join(self.tmp.name, "artifacts")
        os.makedirs(self.art_dir, exist_ok=True)

        self.state_dir = os.path.join(self.tmp.name, "state")
        os.makedirs(self.state_dir, exist_ok=True)

        self.stub_bin = os.path.join(self.tmp.name, "stub_bin")
        os.makedirs(self.stub_bin, exist_ok=True)
        self._install_offline_stubs()

        self.conv_id = "e2e-conv-001"
        self.env = {
            **os.environ,
            "PLUGIN_ROOT": REPO_ROOT,
            "AGY_SECRETARY_STATE_DIR": self.state_dir,
            "PATH": f"{self.stub_bin}{os.pathsep}{os.environ.get('PATH', '')}",
        }

    def _install_offline_stubs(self) -> None:
        orca_stub = f"""#!{sys.executable}
import json
import sys

args = sys.argv[1:]
if args[:3] == ["repo", "list", "--json"]:
    print(json.dumps({{
        "ok": True,
        "repos": [{{"id": "repo-1", "name": "demo-repo", "path": {self.git_repo!r}, "defaultBranch": "main"}}],
    }}))
elif args[:3] == ["worktree", "list", "--json"]:
    print(json.dumps({{"ok": True, "worktrees": []}}))
elif args[:3] == ["worktree", "ps", "--json"]:
    print(json.dumps({{"ok": True, "worktrees": []}}))
else:
    print(json.dumps({{"ok": True}}))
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
        _write_executable(os.path.join(self.stub_bin, "orca"), orca_stub)
        _write_executable(os.path.join(self.stub_bin, "gh"), gh_stub)

    def _run_hook(self, event: str, *, cwd: str | None = None, **extra: Any) -> dict[str, Any]:
        work_cwd = cwd or self.wb_dir
        payload: dict[str, Any] = {
            "conversationId": self.conv_id,
            "artifactDirectoryPath": self.art_dir,
            "cwd": work_cwd,
            "hookEventName": event,
        }
        payload.update(extra)
        proc = subprocess.run(
            [sys.executable, HOOK_SCRIPT],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            cwd=work_cwd,
            env=self.env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"hook stderr: {proc.stderr}")
        return json.loads(proc.stdout.strip() or "{}")

    def _run_ctl(
        self,
        args: list[str],
        *,
        cwd: str | None = None,
        expect_json: bool = True,
    ) -> tuple[int, Any]:
        work_cwd = cwd or self.wb_dir
        cmd = [sys.executable, CTL_SCRIPT, *args]
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            cwd=work_cwd,
            env=self.env,
            timeout=15,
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

        # 3. Execute injected brief command via subprocess with isolated state dir & offline stubs
        tokens = shlex.split(brief_cmd)
        proc = subprocess.run(
            [sys.executable, *tokens[1:]],
            capture_output=True,
            text=True,
            cwd=self.git_repo,
            env=self.env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"brief failed: {proc.stdout}\n{proc.stderr}")
        self.assertIn("Secretary Brief", proc.stdout)

        # Zero pollution in .git repo
        self.assertEqual(os.listdir(self.git_repo), [".git"])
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
        self.assertEqual(self._run_hook("PreInvocation", conversationId="employee", invocationNum=0,
                                        lastUserInput="/swarm plan"), {})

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
        # 1. Populate lightweight state dir via brief --format json (using offline stubs)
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
        self.assertEqual(os.listdir(self.git_repo), [".git"])

    def test_4_skill_frontmatter_and_plugin_validate_strict(self) -> None:
        with open(SKILL_PATH, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertTrue(content.startswith("---\n"))
        frontmatter = content.split("---\n", 2)[1]
        self.assertIn("name: secretary", frontmatter)
        self.assertIn("disable-model-invocation: true", frontmatter)
        self.assertNotIn("disable-slash-command: true", frontmatter)

        proc = subprocess.run(
            ["agy", "plugin", "validate", REPO_ROOT, "--strict", "--json"],
            capture_output=True,
            text=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, f"agy plugin validate failed: {proc.stderr or proc.stdout}")
        report = json.loads(proc.stdout)
        self.assertEqual(report.get("name"), "agy-secretary")
        self.assertEqual((report.get("components") or {}).get("skills"), 1)
        errors_or_warnings = [
            f
            for f in (report.get("findings") or [])
            if f.get("severity") in ("error", "warning")
        ]
        self.assertEqual(errors_or_warnings, [], f"Unexpected findings: {errors_or_warnings}")


if __name__ == "__main__":
    unittest.main()
