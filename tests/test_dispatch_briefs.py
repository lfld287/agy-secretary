from __future__ import annotations

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS = os.path.join(_ROOT, "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import dispatch_briefs as db  # noqa: E402
import mailbox as mb  # noqa: E402


class TestNoOrcaInDispatchBriefs(unittest.TestCase):
    def test_source_file_contains_zero_orca_references(self) -> None:
        src_path = os.path.join(_SCRIPTS, "dispatch_briefs.py")
        with open(src_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertNotIn("orca", content.lower())


class TestDefaultGrantsForTask(unittest.TestCase):
    def test_default_grants_matrix(self) -> None:
        self.assertEqual(
            db.default_grants_for_task("review-pr"),
            {"edit": False, "commit": False, "push": False, "githubWrite": False},
        )
        self.assertEqual(
            db.default_grants_for_task("custom"),
            {"edit": False, "commit": False, "push": False, "githubWrite": False},
        )
        self.assertEqual(
            db.default_grants_for_task("fix-ci"),
            {"edit": True, "commit": True, "push": True, "githubWrite": False},
        )
        self.assertEqual(
            db.default_grants_for_task("fix-conflict"),
            {"edit": True, "commit": True, "push": True, "githubWrite": False},
        )
        self.assertEqual(
            db.default_grants_for_task("check-comments"),
            {"edit": True, "commit": True, "push": True, "githubWrite": True},
        )
        self.assertEqual(
            db.default_grants_for_task("create-pr"),
            {"edit": True, "commit": True, "push": True, "githubWrite": True},
        )

    def test_overrides_and_validation(self) -> None:
        self.assertEqual(
            db.default_grants_for_task("check-comments", {"read_only": True}),
            {"edit": False, "commit": False, "push": False, "githubWrite": False},
        )
        self.assertEqual(
            db.default_grants_for_task("custom", {"edit": True, "commit": True}),
            {"edit": True, "commit": True, "push": False, "githubWrite": False},
        )
        self.assertEqual(
            db.default_grants_for_task("fix-ci", {"push": False}),
            {"edit": True, "commit": True, "push": False, "githubWrite": False},
        )
        with self.assertRaises(ValueError):
            db.default_grants_for_task("unknown-task")
        with self.assertRaises(mb.MailboxError):
            db.default_grants_for_task("custom", {"unknownFlag": True})
        with self.assertRaises(mb.MailboxError):
            db.default_grants_for_task("custom", {"edit": "yes"})
        with self.assertRaises(ValueError):
            db.default_grants_for_task("custom", {"read_only": 1})


class TestParsePrSpec(unittest.TestCase):
    def test_valid_specs(self) -> None:
        self.assertEqual(
            db.parse_pr_spec("https://github.com/octocat/hello-world/pull/123"),
            ("octocat/hello-world", 123),
        )
        self.assertEqual(
            db.parse_pr_spec("http://github.com/octocat/hello.world/pull/45/files?w=1#diff-0"),
            ("octocat/hello.world", 45),
        )
        self.assertEqual(
            db.parse_pr_spec("  octocat/hello-world#78  "),
            ("octocat/hello-world", 78),
        )
        self.assertEqual(db.parse_pr_spec("#99"), (None, 99))
        self.assertEqual(db.parse_pr_spec("101"), (None, 101))

    def test_invalid_specs(self) -> None:
        invalid_cases = [
            "",
            "   ",
            "0",
            "#0",
            "-12",
            "abc",
            "owner#123",
            "owner/repo#0",
            "https://github.com/owner/repo/issues/123",
            "https://gitlab.com/owner/repo/pull/123",
            "https://github.com/owner/repo/pull/0",
            None,
        ]
        for raw in invalid_cases:
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    db.parse_pr_spec(raw)  # type: ignore[arg-type]


class TestSelectActionableComments(unittest.TestCase):
    def _sample_pr(self) -> dict:
        return {
            "repo": "octocat/hello-world",
            "number": 42,
            "url": "https://github.com/octocat/hello-world/pull/42",
            "author": "alice",
            "reviewThreads": [
                {
                    "id": "th_actionable",
                    "isResolved": False,
                    "path": "src/app.py",
                    "line": 10,
                    "comments": [
                        {"id": "rc_1", "author": {"login": "bob"}, "body": "Please handle None here."}
                    ],
                },
                {
                    "id": "th_awaiting",
                    "isResolved": False,
                    "path": "src/app.py",
                    "line": 20,
                    "comments": [
                        {"id": "rc_2", "author": {"login": "bob"}, "body": "Rename variable?"},
                        {"id": "rc_3", "author": {"login": "alice"}, "body": "Done, renamed."},
                    ],
                },
                {
                    "id": "th_resolved",
                    "isResolved": True,
                    "path": "src/app.py",
                    "line": 30,
                    "comments": [
                        {"id": "rc_4", "author": {"login": "bob"}, "body": "Already fixed."}
                    ],
                },
            ],
            "issueComments": [
                {
                    "id": "ic_actionable",
                    "author": {"login": "carol"},
                    "body": "CI is failing on Python 3.9 syntax.",
                },
                {
                    "id": "ic_noise",
                    "author": {"login": "carol"},
                    "body": "LGTM!",
                },
            ],
        }

    def test_default_filters_out_awaiting_and_noise(self) -> None:
        items = db.select_actionable_comments(self._sample_pr(), viewer_login="alice")
        self.assertEqual([i["id"] for i in items], ["th_actionable", "ic_actionable"])

    def test_explicit_thread_and_comment_ids(self) -> None:
        items = db.select_actionable_comments(
            self._sample_pr(),
            thread_ids=["th_awaiting"],
            comment_ids=["ic_actionable"],
        )
        self.assertEqual([i["id"] for i in items], ["th_awaiting", "ic_actionable"])

    def test_missing_explicit_ids_raises_value_error(self) -> None:
        with self.assertRaises(ValueError):
            db.select_actionable_comments(self._sample_pr(), thread_ids=["th_missing"])
        with self.assertRaises(ValueError):
            db.select_actionable_comments(self._sample_pr(), comment_ids=["ic_missing"])


class TestBuildTaskBrief(unittest.TestCase):
    def _sample_pr(self) -> dict:
        return {
            "repo": "octocat/hello-world",
            "number": 42,
            "url": "https://github.com/octocat/hello-world/pull/42",
            "title": "Fix parser edge case",
            "headRefName": "fix/parser",
            "baseRefName": "develop",
            "headRefOid": "abc1234",
            "isDraft": False,
            "mergeable": "CONFLICTING",
            "mergeStateStatus": "DIRTY",
            "requiredChecksState": "failure",
            "requiredChecks": [
                {"name": "unit-tests", "bucket": "fail", "state": "FAILURE", "link": "https://ci/1"},
                {"name": "lint", "bucket": "pending", "state": "PENDING", "link": "https://ci/2"},
            ],
        }

    def _sample_wt(self) -> dict:
        return {
            "id": "wt-42",
            "name": "fix-parser",
            "path": "/tmp/worktrees/fix-parser",
            "branchShort": "fix/parser",
            "dirtyCount": 2,
            "aheadBehind": {"ahead": 1, "behind": 3},
        }

    def test_dispatch_tasks_constant_and_invalid_task(self) -> None:
        self.assertEqual(
            db.DISPATCH_TASKS,
            ("check-comments", "review-pr", "fix-ci", "fix-conflict", "create-pr", "custom"),
        )
        with self.assertRaises(ValueError):
            db.build_task_brief(task="unknown-task")

    def test_check_comments_lightweight_vs_workbench_and_grant_pruning(self) -> None:
        comments = [
            {
                "kind": "review_thread",
                "id": "th_1",
                "key": "octocat/hello-world#42:thread:th_1",
                "author": "bob",
                "path": "src/app.py",
                "line": 12,
                "fingerprint": "fp1:0123456789abcdef",
                "url": "https://github.com/octocat/hello-world/pull/42#discussion_r1",
                "body": "Check null guard",
            }
        ]
        title, brief_light = db.build_task_brief(
            task="check-comments",
            pr=self._sample_pr(),
            worktree=self._sample_wt(),
            comments=comments,
            plugin_root="/opt/plugin",
            agent="antigravity",
        )
        self.assertIn("check-comments", title)
        self.assertIn("属实", brief_light)
        self.assertIn("非过度防御", brief_light)
        self.assertIn("本 PR 引入或放大", brief_light)
        self.assertIn("plan -> work -> cross review", brief_light)
        self.assertIn("th_1", brief_light)
        self.assertIn("reply-thread", brief_light)
        self.assertIn("reply-comment", brief_light)
        self.assertIn("mark-comment", brief_light)
        self.assertIn("--expected-fingerprint <FINGERPRINT>", brief_light)
        self.assertIn("mail send --to secretary", brief_light)
        self.assertNotIn("mark-comment --workbench", brief_light)
        self.assertNotIn("employee report", brief_light)
        self.assertNotIn("orca", brief_light.lower())

        # When githubWrite=False, omit GitHub reply commands
        _, brief_no_gh = db.build_task_brief(
            task="check-comments",
            pr=self._sample_pr(),
            worktree=self._sample_wt(),
            comments=comments,
            plugin_root="/opt/plugin",
            grants={"edit": True, "commit": False, "push": False, "githubWrite": False},
        )
        self.assertNotIn("reply-thread", brief_no_gh)
        self.assertNotIn("reply-comment", brief_no_gh)
        self.assertIn("严禁 commit", brief_no_gh)
        self.assertIn("严禁 push", brief_no_gh)
        self.assertIn("未授予 `githubWrite`", brief_no_gh)

        # Codex with workbench + employee_id includes employee report, not mail send
        _, brief_codex = db.build_task_brief(
            task="check-comments",
            pr=self._sample_pr(),
            worktree=self._sample_wt(),
            comments=comments,
            plugin_root="/opt/plugin",
            workbench_root="/tmp/wb",
            employee_id="emp-1",
            agent="codex",
        )
        self.assertIn("mark-comment --workbench /tmp/wb", brief_codex)
        self.assertIn("employee report --workbench /tmp/wb --id emp-1", brief_codex)
        self.assertNotIn("mail send --to secretary", brief_codex)

        # Missing employee_id still omits employee report
        _, brief_no_emp = db.build_task_brief(
            task="check-comments",
            pr=self._sample_pr(),
            workbench_root="/tmp/wb",
            employee_id=None,
            agent="codex",
        )
        self.assertNotIn("employee report", brief_no_emp)

    def test_review_pr_is_read_only(self) -> None:
        title, brief = db.build_task_brief(
            task="review-pr",
            title="Custom Review Title",
            pr=self._sample_pr(),
            worktree=self._sample_wt(),
        )
        self.assertEqual(title, "Custom Review Title")
        self.assertIn("cross review", brief)
        self.assertIn("严禁修改代码", brief)
        self.assertIn("严禁 commit", brief)
        self.assertIn("严禁 push", brief)
        self.assertIn("mail claim", brief)
        self.assertNotIn("employee report", brief)

    def test_fix_ci_includes_checks_and_workflow(self) -> None:
        pr = self._sample_pr()
        pr["requiredChecks"].append({"name": "typecheck", "bucket": "fail", "state": "FAILURE", "link": ""})
        _, brief = db.build_task_brief(
            task="fix-ci",
            pr=pr,
            worktree=self._sample_wt(),
        )
        self.assertIn("- `unit-tests`: bucket=fail | state=FAILURE | https://ci/1", brief)
        self.assertIn("lint", brief)
        self.assertIn("- `typecheck`: bucket=fail | state=FAILURE\n", brief)
        self.assertNotIn("state=FAILURE | \n", brief)
        self.assertIn("plan -> work -> cross review", brief)

    def test_fix_conflict_base_branch_and_dirty_protection(self) -> None:
        _, brief_pr_base = db.build_task_brief(
            task="fix-conflict",
            pr=self._sample_pr(),
            worktree=self._sample_wt(),
        )
        self.assertIn("`develop`", brief_pr_base)
        self.assertIn("脏工作区保护", brief_pr_base)
        self.assertIn("plan -> work -> cross review", brief_pr_base)

        _, brief_override = db.build_task_brief(
            task="fix-conflict",
            pr=self._sample_pr(),
            worktree=self._sample_wt(),
            base_branch="release/v2",
        )
        self.assertIn("`release/v2`", brief_override)

    def test_create_pr_uses_gh_and_worktree_link_without_orca(self) -> None:
        _, brief = db.build_task_brief(
            task="create-pr",
            worktree=self._sample_wt(),
            base_branch="main",
            plugin_root="/opt/plugin",
        )
        self.assertNotIn("orca", brief.lower())
        self.assertIn("gh pr create", brief)
        self.assertIn("worktree link --worktree /tmp/worktrees/fix-parser --pr <PR_URL>", brief)
        self.assertNotIn("worktree link --workbench", brief)
        self.assertIn("plan -> work -> cross review", brief)

        _, brief_wb = db.build_task_brief(
            task="create-pr",
            worktree=self._sample_wt(),
            base_branch="main",
            plugin_root="/opt/plugin",
            workbench_root="/tmp/wb",
        )
        self.assertIn(
            "worktree link --workbench /tmp/wb --worktree /tmp/worktrees/fix-parser --pr <PR_URL>",
            brief_wb,
        )

        _, brief_no_gh = db.build_task_brief(
            task="create-pr",
            worktree=self._sample_wt(),
            base_branch="main",
            grants={"edit": True, "commit": True, "push": True, "githubWrite": False},
        )
        self.assertNotIn("gh pr create --base", brief_no_gh)
        self.assertIn("严禁执行 `gh pr create`", brief_no_gh)

    def test_custom_requires_non_empty_instruction(self) -> None:
        with self.assertRaises(ValueError):
            db.build_task_brief(task="custom", instruction="   ")

        _, brief = db.build_task_brief(
            task="custom",
            worktree=self._sample_wt(),
            instruction="Run benchmark and summarize.",
            agent="codex",
        )
        self.assertIn("Run benchmark and summarize.", brief)
        self.assertNotIn("employee report", brief)


class TestBootstrapAndEmployeePrompt(unittest.TestCase):
    def test_agy_bootstrap_prompt_is_fixed_and_leaks_zero_sentinels(self) -> None:
        self.assertEqual(
            db.EMPLOYEE_PROTOCOL_RELPATH,
            os.path.join("skills", "secretary", "references", "employee.md"),
        )
        emp_ref_path = f"/opt/plugin/{db.EMPLOYEE_PROTOCOL_RELPATH}"
        prompt = db.format_agy_bootstrap_prompt(
            "/opt/plugin/scripts/secretaryctl.py",
            state_dir="/tmp/state",
            skill_path=emp_ref_path,
            use_swarm=True,
        )
        self.assertIn("/opt/plugin/skills/secretary/references/employee.md", prompt)
        self.assertNotIn("skills/employee/SKILL.md", prompt)
        self.assertIn("mail claim", prompt)
        self.assertIn("grants", prompt)
        self.assertIn("/swarm", prompt)
        self.assertIn("mail send --to secretary", prompt)
        self.assertIn("mail watch", prompt)
        self.assertIn("WaitMsBeforeAsync=500", prompt)
        self.assertIn("IsDaemon=false", prompt)
        self.assertNotIn("orca", prompt.lower())

        prompt_no_swarm = db.format_agy_bootstrap_prompt(
            "/opt/plugin/scripts/secretaryctl.py",
            state_dir="/tmp/state",
            skill_path=None,
            use_swarm=False,
        )
        self.assertNotIn("/swarm", prompt_no_swarm)
        self.assertNotIn("employee.md", prompt_no_swarm)

        self.assertEqual(
            db.FIXED_REX_WAKE_MESSAGE,
            "工作台有新信件，请运行本插件的 secretaryctl.py mail claim 领取并处理。",
        )

    def test_format_employee_prompt_for_codex_claude_and_agy(self) -> None:
        brief = "## 任务: Demo\n请完成验证。"
        opener = db.build_swarm_launch_opener(brief)
        self.assertIn("/swarm", opener)
        self.assertIn("SKILL.md", opener)
        self.assertIn("agy-fleet/rules/swarm-addon.md", opener)
        self.assertTrue(opener.endswith(brief))

        ag_launch = db.format_employee_prompt(
            brief,
            agent="antigravity",
            route_mode="rex_launch",
            plugin_root="/opt/agy-fleet",
        )
        self.assertIn("/swarm", ag_launch)
        self.assertIn("/opt/agy-fleet/rules/swarm-addon.md", ag_launch)
        self.assertTrue(ag_launch.endswith(brief))

        for other_agent in ("codex", "claude"):
            for mode in ("rex_launch", "reuse"):
                with self.subTest(agent=other_agent, mode=mode):
                    self.assertEqual(
                        db.format_employee_prompt(brief, agent=other_agent, route_mode=mode),
                        brief,
                    )


if __name__ == "__main__":
    unittest.main()
