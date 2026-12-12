"""Unit tests for orca_runtime and github_pr collectors."""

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

import github_pr  # noqa: E402
import orca_runtime  # noqa: E402
import pr_comments  # noqa: E402


class TestOrcaRuntime(unittest.TestCase):
    def test_collect_orca_state_merges_and_degrades(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = os.path.join(tmp, "wt1")
            os.makedirs(wt_dir)

            def fake_runner(cmd: list[str], cwd: str | None = None, timeout: int = 15) -> tuple[int, str, str]:
                if cmd[:3] == ["orca", "repo", "list"]:
                    return 0, json.dumps({"result": {"repos": [{"id": "r1", "displayName": "secretary"}]}}), ""
                if cmd[:3] == ["orca", "worktree", "list"]:
                    return 0, json.dumps({
                        "result": {
                            "worktrees": [
                                {"id": "wt1", "path": wt_dir, "branch": "refs/heads/feat/x", "isArchived": False},
                                {"id": "wt_arch", "path": wt_dir, "branch": "refs/heads/old", "isArchived": True},
                            ]
                        }
                    }), ""
                if cmd[:3] == ["orca", "worktree", "ps"]:
                    return -1, "", "orca ps failed"
                if cmd[:2] == ["git", "rev-parse"]:
                    return 0, "feat/x\n", ""
                if cmd[:2] == ["git", "status"]:
                    return 0, " M a.py\n", ""
                if cmd[:2] == ["git", "remote"]:
                    return 0, "origin\tgit@github.com:org/repo.git (fetch)\n", ""
                if cmd[:2] == ["git", "rev-list"]:
                    return 0, "1\t2\n", ""
                return -1, "", f"unexpected: {cmd}"

            res = orca_runtime.collect_orca_state(runner=fake_runner)
            self.assertFalse(res["orcaPsOk"])
            self.assertTrue(any("orca ps failed" in w for w in res["warnings"]))
            self.assertEqual(len(res["worktrees"]), 2)
            wt1 = next(w for w in res["worktrees"] if w["id"] == "wt1")
            self.assertEqual(wt1["headBranch"], "feat/x")
            self.assertEqual(wt1["dirtyCount"], 1)
            self.assertEqual(wt1["remotes"], ["org/repo"])
            self.assertEqual(wt1["aheadBehind"], {"behind": 1, "ahead": 2})
            self.assertFalse(wt1["orcaPsOk"])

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
                ("root-1", json.dumps([f"file://{wt_dir}"]), "RUNNING", 1, 0, "", "2026-12-11T06:00:00Z"),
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

            agy = orca_runtime.collect_agy_state(brain_dir=brain_dir, db_path=db_path, runner=fake_lsof)
            self.assertEqual(agy["warnings"], [])
            self.assertEqual(agy["liveProcessesByCwd"][wt_dir], [4321])
            self.assertEqual(agy["swarmsByRootId"]["root-1"]["working"], 1)
            self.assertEqual(agy["swarmsByRootId"]["root-1"]["waiting"], 1)

            wt = {
                "path": wt_dir,
                "agents": [
                    {
                        "address": "term_1",
                        "hasLivePty": True,
                        "agentType": "antigravity",
                        "state": "idle",
                        "mainAgent": {"state": "idle"},
                        "prompt": "Run swarm task",
                        "updatedAt": "2026-12-11T06:05:00Z",
                    }
                ],
                "liveTerminalCount": 1,
                "orcaPsOk": True,
            }
            resolved = orca_runtime.resolve_worktree_agent_state(wt, agy)
            self.assertEqual(resolved["agentStatus"], "working")
            self.assertTrue(resolved["isSwarm"])
            self.assertEqual(resolved["swarmWorkingCount"], 1)
            self.assertEqual(resolved["swarmWaitingCount"], 1)
            self.assertEqual(resolved["liveAgyPids"], [4321])
            self.assertEqual(len(resolved["addressableTerminals"]), 1)
            self.assertTrue(resolved["addressableTerminals"][0]["isSwarmPrompt"])
            self.assertEqual(resolved["addressableTerminals"][0]["updatedAt"], "2026-12-11T06:05:00Z")

    def test_resolve_unaddressable_live_agy_and_unknown_ps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = os.path.realpath(tmp)
            agy = {
                "liveProcessesByCwd": {wt_dir: [999]},
                "conversations": [],
                "swarmsByRootId": {},
            }
            wt_unaddr = {
                "path": wt_dir,
                "agents": [{"address": "agent_1", "hasLivePty": False, "state": "idle"}],
                "liveTerminalCount": 0,
                "orcaPsOk": True,
            }
            res1 = orca_runtime.resolve_worktree_agent_state(wt_unaddr, agy)
            self.assertEqual(res1["agentStatus"], "waiting")
            self.assertEqual(res1["addressableTerminals"], [])
            self.assertTrue(res1["unaddressableLiveAgy"])

            wt_unknown = {
                "path": wt_dir,
                "agents": [],
                "liveTerminalCount": 0,
                "orcaPsOk": False,
            }
            res2 = orca_runtime.resolve_worktree_agent_state(wt_unknown, {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}})
            self.assertEqual(res2["agentStatus"], "unknown")

    def test_read_terminal_screen_tail_truncates(self) -> None:
        tail = [f"line-{i}" for i in range(60)]

        def fake_runner(cmd: list[str], timeout: int = 10) -> tuple[int, str, str]:
            return 0, json.dumps({"ok": True, "result": {"terminal": {"tail": tail}}}), ""

        res = orca_runtime.read_terminal_screen_tail("term_abc", lines=10, runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(len(res["lines"]), 10)
        self.assertEqual(res["lines"][0], "line-50")
        self.assertEqual(res["lines"][-1], "line-59")


class TestGithubPr(unittest.TestCase):
    def test_collect_github_prs_pagination_outdated_and_required_checks(self) -> None:
        seen_cmds: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout: int = 20) -> tuple[int, str, str]:
            seen_cmds.append(cmd)
            if cmd[:3] == ["gh", "api", "graphql"]:
                joined = " ".join(cmd)
                if "after=c1" in joined:
                    return 0, json.dumps({
                        "data": {
                            "repository": {
                                "pullRequest": {
                                    "reviewThreads": {
                                        "pageInfo": {"hasNextPage": False, "endCursor": None},
                                        "nodes": [
                                            {
                                                "id": "PRRT_2",
                                                "isResolved": False,
                                                "isOutdated": True,
                                                "path": "a.py",
                                                "line": None,
                                                "originalLine": 42,
                                                "comments": {"nodes": [{"id": "PRRC_2", "body": "fix"}]},
                                            }
                                        ],
                                    }
                                }
                            }
                        }
                    }), ""
                if "q=is:pr is:open author:@me" in joined:
                    return 0, json.dumps({
                        "data": {
                            "viewer": {"login": "alice"},
                            "search": {
                                "pageInfo": {"hasNextPage": False, "endCursor": None},
                                "nodes": [
                                    {
                                        "repository": {"nameWithOwner": "org/repo"},
                                        "number": 12,
                                        "title": "Demo PR",
                                        "url": "https://github.com/org/repo/pull/12",
                                        "isDraft": False,
                                        "headRefName": "feat/demo",
                                        "headRefOid": "deadbeef1234",
                                        "mergeStateStatus": "CLEAN",
                                        "comments": {"nodes": [{"id": "IC_1", "body": "hi"}]},
                                        "reviewThreads": {
                                            "pageInfo": {"hasNextPage": True, "endCursor": "c1"},
                                            "nodes": [
                                                {
                                                    "id": "PRRT_1",
                                                    "isResolved": True,
                                                    "isOutdated": False,
                                                    "path": "b.py",
                                                    "line": 7,
                                                    "originalLine": 7,
                                                    "comments": {"nodes": []},
                                                }
                                            ],
                                        },
                                    }
                                ],
                            },
                        }
                    }), ""
                return 0, json.dumps({"data": {"search": {"pageInfo": {"hasNextPage": False}, "nodes": []}}}), ""
            if cmd[:3] == ["gh", "pr", "checks"]:
                self.assertIn("--required", cmd)
                return 0, json.dumps([{"name": "ci/test", "state": "SUCCESS", "bucket": "pass"}]), ""
            return -1, "", f"unexpected: {cmd}"

        res = github_pr.collect_github_prs(scope="involves", runner=fake_runner)
        self.assertTrue(res["ok"])
        self.assertEqual(res["viewerLogin"], "alice")
        self.assertIn("headRefOid", github_pr._PR_SEARCH_QUERY)
        self.assertEqual(len(res["prs"]), 1)
        pr = res["prs"][0]
        self.assertEqual(pr["headRefOid"], "deadbeef1234")
        self.assertEqual(len(pr["reviewThreads"]), 2)
        t2 = pr["reviewThreads"][1]
        self.assertEqual(t2["id"], "PRRT_2")
        self.assertTrue(t2["isOutdated"])
        self.assertEqual(t2["line"], 42)
        self.assertEqual(t2["originalLine"], 42)
        self.assertEqual(pr["requiredChecks"][0]["bucket"], "pass")
        self.assertEqual(len(pr["issueComments"]), 1)

    def test_collect_github_prs_offline_degrades(self) -> None:
        def offline_runner(cmd: list[str], timeout: int = 20) -> tuple[int, str, str]:
            return 1, "", "error connecting to api.github.com"

        res = github_pr.collect_github_prs(runner=offline_runner)
        self.assertFalse(res["ok"])
        self.assertEqual(res["prs"], [])
        self.assertTrue(len(res["warnings"]) >= 1)

    def test_reply_review_thread_rejects_ic_and_accepts_prrt(self) -> None:
        called: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout: int = 15) -> tuple[int, str, str]:
            called.append(cmd)
            return 0, json.dumps({"data": {}}), ""

        bad = github_pr.reply_review_thread("IC_12345", "done", resolve=True, runner=fake_runner)
        self.assertFalse(bad["ok"])
        self.assertEqual(called, [])

        good = github_pr.reply_review_thread("PRRT_999", "Fixed in abc", resolve=True, runner=fake_runner)
        self.assertTrue(good["ok"])
        self.assertTrue(good["replied"])
        self.assertTrue(good["resolved"])
        self.assertEqual(len(called), 2)

    def test_reply_issue_comment(self) -> None:
        def fake_runner(cmd: list[str], timeout: int = 15) -> tuple[int, str, str]:
            self.assertEqual(cmd[:5], ["gh", "pr", "comment", "12", "-R"])
            return 0, "", ""

        res = github_pr.reply_issue_comment("org/repo", 12, "Looks good", runner=fake_runner)
        self.assertTrue(res["ok"])

    def test_collect_github_prs_repo_filter_and_skip_checks(self) -> None:
        seen_cmds: list[list[str]] = []

        def fake_runner(cmd: list[str], timeout: int = 20) -> tuple[int, str, str]:
            seen_cmds.append(cmd)
            if cmd[:3] == ["gh", "api", "graphql"]:
                return 0, json.dumps({
                    "data": {
                        "viewer": {"login": "alice"},
                        "search": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "repository": {"nameWithOwner": "Org/TargetRepo"},
                                    "number": 10,
                                    "title": "Match PR",
                                    "url": "https://github.com/Org/TargetRepo/pull/10",
                                    "isDraft": False,
                                    "headRefName": "feat/a",
                                    "headRefOid": "sha-match",
                                    "comments": {"nodes": []},
                                    "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                                },
                                {
                                    "repository": {"nameWithOwner": "org/other-repo"},
                                    "number": 20,
                                    "title": "Other PR",
                                    "url": "https://github.com/org/other-repo/pull/20",
                                    "isDraft": False,
                                    "headRefName": "feat/b",
                                    "headRefOid": "sha-other",
                                    "comments": {"nodes": []},
                                    "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                                },
                            ],
                        },
                    }
                }), ""
            raise AssertionError(f"unexpected command: {cmd}")

        res = github_pr.collect_github_prs(
            scope="author",
            runner=fake_runner,
            repo="org/targetrepo",
            fetch_required_checks=False,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["viewerLogin"], "alice")
        self.assertEqual(len(res["prs"]), 1)
        self.assertEqual(res["prs"][0]["number"], 10)
        self.assertEqual(res["prs"][0]["headRefOid"], "sha-match")
        self.assertIsNone(res["prs"][0]["requiredChecks"])
        self.assertFalse(any(cmd[:3] == ["gh", "pr", "checks"] for cmd in seen_cmds))


class TestPrComments(unittest.TestCase):
    def test_normalize_pr_items_with_viewer_login_fallback(self) -> None:
        pr = {
            "repository": "org/repo",
            "number": 7,
            "url": "https://github.com/org/repo/pull/7",
            "author": "",
            "reviewThreads": [
                {
                    "id": "PRRT_self",
                    "isResolved": False,
                    "path": "a.py",
                    "line": 10,
                    "comments": {
                        "nodes": [
                            {"id": "PRRC_1", "body": "please fix", "author": {"login": "reviewer"}},
                            {"id": "PRRC_2", "body": "fixed now", "author": {"login": "Alice"}},
                        ]
                    },
                },
                {
                    "id": "PRRT_other",
                    "isResolved": False,
                    "path": "b.py",
                    "line": 20,
                    "comments": {
                        "nodes": [
                            {"id": "PRRC_3", "body": "nit: rename", "author": {"login": "reviewer"}},
                        ]
                    },
                },
            ],
            "issueComments": [
                {
                    "id": "IC_self",
                    "body": "Updated the PR with requested changes.",
                    "author": {"login": "alice"},
                },
                {
                    "id": "IC_rev",
                    "body": "Please also add unit tests for edge cases.",
                    "author": {"login": "reviewer"},
                },
            ],
        }
        items = pr_comments.normalize_pr_items(pr, viewer_login="alice")
        by_id = {it["id"]: it for it in items}
        self.assertTrue(by_id["PRRT_self"]["awaitingReviewer"])
        self.assertFalse(by_id["PRRT_other"]["awaitingReviewer"])
        self.assertNotIn("IC_self", by_id)
        self.assertIn("IC_rev", by_id)

    def test_state_dir_direct_read_write_without_secretary_subdir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = os.path.join(tmp, "custom", "pr_state")
            pr = {
                "repository": "org/repo",
                "number": 5,
                "url": "https://github.com/org/repo/pull/5",
                "author": "alice",
                "reviewThreads": [
                    {
                        "id": "PRRT_1",
                        "isResolved": False,
                        "path": "x.py",
                        "line": 3,
                        "comments": {"nodes": [{"id": "PRRC_1", "body": "fix bug", "author": {"login": "bob"}}]},
                    }
                ],
                "issueComments": [],
            }
            summary = pr_comments.sync_pr_comments(state_dir, [pr], now_iso="2026-12-11T10:00:00Z")
            self.assertTrue(summary["ok"])
            self.assertEqual(summary["added"], ["org/repo#5:thread:PRRT_1"])
            self.assertTrue(os.path.isfile(os.path.join(state_dir, "pr_comments.json")))
            self.assertTrue(os.path.isfile(os.path.join(state_dir, ".lock")))
            self.assertFalse(os.path.exists(os.path.join(state_dir, ".secretary")))

            listed = pr_comments.list_pr_comments(state_dir, status="pending")
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0]["id"], "PRRT_1")

            marked = pr_comments.mark_comment_state(
                state_dir,
                "org/repo#5:thread:PRRT_1",
                "resolved",
                now_iso="2026-12-11T10:05:00Z",
            )
            self.assertTrue(marked["ok"])
            self.assertEqual(marked["comment"]["status"], "resolved")
            self.assertEqual(pr_comments.list_pr_comments(state_dir, status="pending"), [])
            self.assertEqual(len(pr_comments.list_pr_comments(state_dir, status="resolved")), 1)


if __name__ == "__main__":
    unittest.main()
