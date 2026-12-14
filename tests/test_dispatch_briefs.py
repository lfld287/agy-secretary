from __future__ import annotations

import os
import sys
import unittest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS = os.path.join(_ROOT, "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import dispatch_briefs as db  # noqa: E402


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

    def test_check_comments_lightweight_vs_workbench(self) -> None:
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
        self.assertNotIn("mark-comment --workbench", brief_light)
        self.assertNotIn("employee report", brief_light)

        _, brief_wb = db.build_task_brief(
            task="check-comments",
            pr=self._sample_pr(),
            worktree=self._sample_wt(),
            comments=comments,
            plugin_root="/opt/plugin",
            workbench_root="/tmp/wb",
            employee_id="emp-1",
        )
        self.assertIn("mark-comment --workbench /tmp/wb", brief_wb)
        self.assertIn("--expected-fingerprint <FINGERPRINT>", brief_wb)
        self.assertIn("employee report --workbench /tmp/wb --id emp-1", brief_wb)

        # Missing employee_id still omits employee report
        _, brief_no_emp = db.build_task_brief(
            task="check-comments",
            pr=self._sample_pr(),
            workbench_root="/tmp/wb",
            employee_id=None,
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

    def test_create_pr_includes_orca_set_command(self) -> None:
        _, brief = db.build_task_brief(
            task="create-pr",
            worktree=self._sample_wt(),
            base_branch="main",
        )
        self.assertIn("orca worktree set --worktree id:wt-42 --pr <num> --json", brief)
        self.assertIn("plan -> work -> cross review", brief)

    def test_custom_requires_non_empty_instruction(self) -> None:
        with self.assertRaises(ValueError):
            db.build_task_brief(task="custom", instruction="   ")

        _, brief = db.build_task_brief(
            task="custom",
            worktree=self._sample_wt(),
            instruction="Run benchmark and summarize.",
        )
        self.assertIn("Run benchmark and summarize.", brief)
        self.assertNotIn("employee report", brief)


class TestFormatEmployeePrompt(unittest.TestCase):
    def test_antigravity_launch_vs_reuse_and_other_agents(self) -> None:
        brief = "## 任务: Demo\n请完成验证。"
        opener = db.build_swarm_launch_opener(brief)
        self.assertIn("/swarm", opener)
        self.assertIn("SKILL.md", opener)
        self.assertIn("agy-fleet/rules/swarm-addon.md", opener)
        self.assertTrue(opener.endswith(brief))

        ag_launch = db.format_employee_prompt(
            brief,
            agent="antigravity",
            route_mode="launch",
            plugin_root="/opt/agy-fleet",
        )
        self.assertIn("/swarm", ag_launch)
        self.assertIn("/opt/agy-fleet/rules/swarm-addon.md", ag_launch)
        self.assertTrue(ag_launch.endswith(brief))

        ag_reuse = db.format_employee_prompt(
            brief,
            agent="antigravity",
            route_mode="reuse",
        )
        self.assertNotIn("SKILL.md", ag_reuse)
        self.assertIn(brief, ag_reuse)

        for other_agent in ("codex", "claude"):
            for mode in ("launch", "reuse"):
                with self.subTest(agent=other_agent, mode=mode):
                    self.assertEqual(
                        db.format_employee_prompt(brief, agent=other_agent, route_mode=mode),
                        brief,
                    )


if __name__ == "__main__":
    unittest.main()
