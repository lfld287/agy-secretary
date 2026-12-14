import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))

import mailbox
from pr_comments import (
    comment_fingerprint,
    list_pr_comments,
    mark_comment_state,
    sync_pr_comments,
)
import radar
from radar import (
    _match_worktree,
    build_brief,
    format_brief_markdown,
    ingest_linear_items,
    reconcile_prs_and_worktrees,
    refresh_radar,
    summarize_radar,
)
from state_store import PatrolSingletonLock, load_json_safe
from workbench import (
    RADAR_CACHE_FILE,
    RENDERED_VIEWS,
    SECRETARY_DIR,
    WorkbenchContext,
    add_item,
    init_workbench,
    list_employees,
    resolve_workbench,
    update_workbench_config,
    upsert_employee,
)


def _make_pr(
    *,
    repo="acme/app",
    number=42,
    title="ENG-101 fix auth",
    branch="feat/ENG-101-auth",
    url="https://github.com/acme/app/pull/42",
    threads=None,
    issue_comments=None,
    required_checks=None,
):
    return {
        "repository": repo,
        "number": number,
        "title": title,
        "url": url,
        "headRefName": branch,
        "author": "alice",
        "isDraft": False,
        "reviewThreads": threads if threads is not None else [],
        "reviewThreadsIncomplete": False,
        "issueComments": issue_comments if issue_comments is not None else [],
        "requiredChecks": required_checks if required_checks is not None else [],
    }


class TestPrCommentsAndRadar(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        init_workbench(self.root)
        self.ctx = resolve_workbench(self.root)
        self.state_dir = self.ctx.state_dir

    def tearDown(self):
        self._tmp.cleanup()

    def test_pr_comment_fingerprint_and_rollback_protection(self):
        c1 = {
            "kind": "review_thread",
            "id": "PRRT_1",
            "line": 10,
            "isOutdated": False,
            "comments": [{"id": "C1", "author": {"login": "bob"}, "updatedAt": "2026-12-01T00:00:00Z", "body": "Fix null check <!-- meta -->"}],
        }
        c2 = {
            "kind": "review_thread",
            "id": "PRRT_1",
            "line": 99,
            "isOutdated": True,
            "comments": [{"id": "C1", "author": {"login": "bob"}, "updatedAt": "2026-12-01T00:00:00Z", "body": "Fix null check"}],
        }
        self.assertEqual(comment_fingerprint(c1), comment_fingerprint(c2))

        pr_v1 = _make_pr(threads=[{"id": "PRRT_1", "isResolved": False, "path": "a.py", "line": 10, "comments": c1["comments"]}])
        res1 = sync_pr_comments(self.state_dir, [pr_v1], now_iso="2026-12-01T01:00:00Z")
        self.assertEqual(len(res1["added"]), 1)
        cid = res1["added"][0]
        old_fp = list_pr_comments(self.state_dir)[0]["fingerprint"]

        c_v2 = [{"id": "C2", "author": {"login": "bob"}, "updatedAt": "2026-12-01T02:00:00Z", "body": "Actually also handle empty string"}]
        pr_v2 = _make_pr(threads=[{"id": "PRRT_1", "isResolved": False, "path": "a.py", "line": 10, "comments": c_v2}])
        res2 = sync_pr_comments(self.state_dir, [pr_v2], now_iso="2026-12-01T02:05:00Z")
        self.assertEqual(res2["changed"], [cid])

        stale = mark_comment_state(self.state_dir, cid, "auto_fixed", expected_fingerprint=old_fp, now_iso="2026-12-01T02:06:00Z")
        self.assertFalse(stale["ok"])
        self.assertTrue(stale["staleIgnored"])
        self.assertEqual(stale["reason"], "stale_fingerprint")

    def test_pr_comment_terminal_protection_and_14_day_prune(self):
        pr = _make_pr(
            threads=[
                {
                    "id": "PRRT_2",
                    "isResolved": False,
                    "path": "b.py",
                    "line": 5,
                    "comments": [{"id": "C10", "author": {"login": "rev"}, "updatedAt": "2026-12-01T00:00:00Z", "body": "Rename var"}],
                }
            ]
        )
        sync_pr_comments(self.state_dir, [pr], now_iso="2026-12-01T00:00:00Z")
        cid = "acme/app#42:thread:PRRT_2"
        done = mark_comment_state(self.state_dir, cid, "auto_fixed", note="fixed", now_iso="2026-12-01T01:00:00Z")
        self.assertTrue(done["ok"])

        reopen_attempt = mark_comment_state(self.state_dir, cid, "pending", now_iso="2026-12-01T02:00:00Z")
        self.assertFalse(reopen_attempt["ok"])
        self.assertTrue(reopen_attempt["terminalProtected"])

        sync_pr_comments(self.state_dir, [pr], now_iso="2026-12-02T00:00:00Z")
        self.assertEqual(list_pr_comments(self.state_dir, status="auto_fixed")[0]["status"], "auto_fixed")

        pruned = sync_pr_comments(self.state_dir, [], archive_after_days=14, now_iso="2026-12-16T00:00:00Z")
        self.assertEqual(pruned["pruned"], [cid])
        self.assertEqual(list_pr_comments(self.state_dir, pr_url=pr["url"]), [])

    def test_capabilities_pruning_skips_disabled_modules(self):
        update_workbench_config(
            self.root,
            {"capabilities": {"rex": False, "github": False, "linear": False, "prComments": False, "mailbox": False}},
        )
        called = {"rex": 0, "git": 0, "agy": 0, "gh": 0}

        def _rex():
            called["rex"] += 1
            return {"ok": True, "sessions": [], "blocks": []}

        def _git():
            called["git"] += 1
            return {"ok": True, "repos": [], "worktrees": []}

        def _agy():
            called["agy"] += 1
            return {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}}

        def _gh():
            called["gh"] += 1
            return {"ok": True, "prs": []}

        res = refresh_radar(
            self.ctx,
            rex_collector=_rex,
            git_collector=_git,
            agy_collector=_agy,
            github_collector=_gh,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(called, {"rex": 0, "git": 0, "agy": 0, "gh": 0})
        self.assertEqual(
            res["capabilities"],
            {"rex": False, "github": False, "prComments": False, "mailbox": False},
        )

        lin = ingest_linear_items(self.ctx, [{"identifier": "ENG-1", "title": "Skip me"}])
        self.assertTrue(lin["skipped"])

    def test_capabilities_v1_orca_false_skips_rex_agy_git(self):
        cfg_path = os.path.join(self.state_dir, "workbench.json")
        with open(cfg_path, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "schemaVersion": 1,
                    "capabilities": {"orca": False, "github": False, "linear": True, "prComments": False},
                },
                fh,
            )
        called = {"rex": 0, "git": 0, "agy": 0, "gh": 0}

        res = refresh_radar(
            self.ctx,
            rex_collector=lambda: (called.__setitem__("rex", called["rex"] + 1) or {"ok": True, "sessions": [], "blocks": []}),
            git_collector=lambda: (called.__setitem__("git", called["git"] + 1) or {"ok": True, "repos": [], "worktrees": []}),
            agy_collector=lambda: (called.__setitem__("agy", called["agy"] + 1) or {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}}),
            github_collector=lambda: (called.__setitem__("gh", called["gh"] + 1) or {"ok": True, "prs": []}),
        )
        self.assertTrue(res["ok"])
        self.assertFalse(res["capabilities"]["rex"])
        self.assertEqual(called, {"rex": 0, "git": 0, "agy": 0, "gh": 0})

    def test_patrol_singleton_lock_prevents_reentry(self):
        lock_path = os.path.join(self.state_dir, ".radar.lock")
        with PatrolSingletonLock(lock_path):
            res = refresh_radar(
                self.ctx,
                rex_collector=lambda: {"ok": True, "sessions": [], "blocks": []},
                git_collector=lambda: {"ok": True, "repos": [], "worktrees": []},
                agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
                github_collector=lambda: {"ok": True, "prs": []},
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "busy")

    def test_ingest_linear_normalization(self):
        res = ingest_linear_items(
            self.ctx,
            [
                {
                    "identifier": "ENG-101",
                    "title": "Fix auth",
                    "state": {"name": "In Progress", "type": "started"},
                    "priority": 1,
                    "dueDate": "2026-12-20",
                    "updatedAt": "2026-12-10T00:00:00Z",
                    "url": "https://linear.app/acme/issue/ENG-101",
                    "labels": {"nodes": [{"name": "security"}, {"name": "p1"}]},
                    "description": "should be stripped",
                    "comments": ["should be stripped"],
                }
            ],
            now_iso="2026-12-11T00:00:00Z",
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["count"], 1)
        item = res["items"][0]
        self.assertEqual(
            set(item.keys()),
            {"identifier", "title", "state", "priority", "dueDate", "updatedAt", "url", "labels", "fingerprint"},
        )
        self.assertEqual(item["state"], "In Progress")
        self.assertEqual(item["labels"], ["security", "p1"])

    def test_cross_source_correlation_delta_and_needs_human_bottom(self):
        wt_path = os.path.join(self.root, "wt-auth")
        os.makedirs(wt_path, exist_ok=True)
        upsert_employee(
            self.root,
            emp_id="E-001",
            title="Auth worker",
            worktree_id="wt-1",
            worktree_path=wt_path,
            branch="feat/ENG-101-auth",
            status="working",
            links=["ENG-101"],
        )
        upsert_employee(
            self.root,
            emp_id="E-002",
            title="Done worker",
            worktree_id="wt-2",
            branch="feat/ENG-102-done",
            status="done",
        )

        ingest_linear_items(
            self.ctx,
            [{"identifier": "ENG-101", "title": "Fix auth", "state": "In Progress", "priority": 1, "dueDate": None, "updatedAt": "2026-12-10T00:00:00Z", "url": "https://linear.app/acme/issue/ENG-101", "labels": []}],
            now_iso="2026-12-11T00:00:00Z",
        )

        pr = _make_pr(
            threads=[
                {
                    "id": "PRRT_NH",
                    "isResolved": False,
                    "path": "auth.py",
                    "line": 12,
                    "comments": [{"id": "C1", "author": {"login": "bob"}, "updatedAt": "2026-12-11T00:00:00Z", "body": "Needs decision"}],
                }
            ],
            required_checks=[{"name": "ci/test", "bucket": "fail", "state": "FAILURE"}],
        )

        ref = refresh_radar(
            self.ctx,
            rex_collector=lambda: {"ok": True, "sessions": [], "blocks": []},
            git_collector=lambda: {
                "ok": True,
                "repos": [],
                "worktrees": [
                    {"id": "wt-1", "path": wt_path, "branchShort": "feat/ENG-101-auth"},
                    {"id": "wt-2", "path": wt_path + "-missing", "branchShort": "feat/ENG-102-done"},
                ],
            },
            agy_collector=lambda: {
                "liveProcessesByCwd": {os.path.realpath(wt_path): [9999]},
                "conversations": [],
                "swarmsByRootId": {},
            },
            github_collector=lambda: {"ok": True, "prs": [pr]},
            now_iso="2026-12-11T01:00:00Z",
        )
        self.assertTrue(ref["ok"])
        self.assertEqual(len(ref["unaddressableLiveAgy"]), 1)
        self.assertEqual(ref["employeeDeltas"][0]["to"], "waiting_review")
        done_emp = [e for e in list_employees(self.root) if e["id"] == "E-002"][0]
        self.assertEqual(done_emp["status"], "done")

        mark_comment_state(self.state_dir, "acme/app#42:thread:PRRT_NH", "needs_human", note="Confirm API change")

        s1 = summarize_radar(self.ctx, mode="delta", max_chars=4000, now_iso="2026-12-11T01:05:00Z")
        self.assertEqual(len(s1["correlations"]), 1)
        self.assertEqual(s1["correlations"][0]["linear"], "ENG-101")
        self.assertEqual(s1["correlations"][0]["employee"], "E-001")
        self.assertGreater(s1["totalChanged"], 0)
        self.assertLessEqual(len(s1["markdown"]), 4000)
        self.assertGreater(s1["markdown"].rfind("## Needs Human"), s1["markdown"].find("## Changes"))
        self.assertIn("required CI failed", s1["markdown"])
        self.assertIn("Unaddressable live AGY", s1["markdown"])

        s2 = summarize_radar(self.ctx, mode="delta", max_chars=4000, now_iso="2026-12-11T01:06:00Z")
        self.assertEqual(s2["totalChanged"], 0)
        self.assertEqual(s2["stableCounts"]["prs"], 1)

        capped = summarize_radar(self.ctx, mode="full", max_chars=260, now_iso="2026-12-11T01:07:00Z")
        self.assertLessEqual(len(capped["markdown"]), 260)
        self.assertIn("## Needs Human", capped["markdown"])

    def test_sync_pr_comments_partial_scope_and_issue_comment_window_safety(self):
        pr42 = _make_pr(
            number=42,
            url="https://github.com/acme/app/pull/42",
            threads=[
                {
                    "id": "PRRT_42",
                    "isResolved": False,
                    "path": "a.py",
                    "line": 1,
                    "comments": [{"id": "C42", "author": {"login": "bob"}, "updatedAt": "2026-12-01T00:00:00Z", "body": "Please fix check"}],
                }
            ],
            issue_comments=[
                {
                    "id": "IC_42",
                    "url": "https://github.com/acme/app/pull/42#issuecomment-42",
                    "isMinimized": False,
                    "author": {"login": "bob"},
                    "updatedAt": "2026-12-01T00:00:00Z",
                    "body": "Please also update migration docs",
                }
            ],
        )
        pr99 = _make_pr(
            number=99,
            url="https://github.com/acme/app/pull/99",
            threads=[
                {
                    "id": "PRRT_99",
                    "isResolved": False,
                    "path": "b.py",
                    "line": 2,
                    "comments": [{"id": "C99", "author": {"login": "carol"}, "updatedAt": "2026-12-01T00:00:00Z", "body": "Add unit test"}],
                }
            ],
            issue_comments=[
                {
                    "id": "IC_99",
                    "url": "https://github.com/acme/app/pull/99#issuecomment-99",
                    "isMinimized": False,
                    "author": {"login": "carol"},
                    "updatedAt": "2026-12-01T00:00:00Z",
                    "body": "Check backwards compatibility",
                }
            ],
        )
        sync_pr_comments(self.state_dir, [pr42, pr99], now_iso="2026-12-01T01:00:00Z")

        # Partial scope sync containing only PR #42 (thread resolved, issue comment dropped from last:50 window)
        pr42_updated = _make_pr(
            number=42,
            url="https://github.com/acme/app/pull/42",
            threads=[],
            issue_comments=[],
        )
        res = sync_pr_comments(self.state_dir, [pr42_updated], now_iso="2026-12-01T02:00:00Z")
        self.assertEqual(res["resolved"], ["acme/app#42:thread:PRRT_42"])

        by_key = {c["key"]: c["status"] for c in list_pr_comments(self.state_dir)}
        self.assertEqual(by_key["acme/app#42:thread:PRRT_42"], "resolved")
        self.assertEqual(by_key["acme/app#42:issue_comment:IC_42"], "pending")
        self.assertEqual(by_key["acme/app#99:thread:PRRT_99"], "pending")
        self.assertEqual(by_key["acme/app#99:issue_comment:IC_99"], "pending")

        # Incomplete reviewThreads on PR #99 must also not resolve its absent thread
        pr99_incomplete = _make_pr(
            number=99,
            url="https://github.com/acme/app/pull/99",
            threads=[],
            issue_comments=[],
        )
        pr99_incomplete["reviewThreadsIncomplete"] = True
        res2 = sync_pr_comments(self.state_dir, [pr99_incomplete], now_iso="2026-12-01T03:00:00Z")
        self.assertEqual(res2["resolved"], [])
        by_key2 = {c["key"]: c["status"] for c in list_pr_comments(self.state_dir)}
        self.assertEqual(by_key2["acme/app#99:thread:PRRT_99"], "pending")

    def test_summarize_radar_brief_and_full_show_active_details_after_delta(self):
        ingest_linear_items(
            self.ctx,
            [{"identifier": "ENG-50", "title": "Brief contract", "state": "In Progress", "priority": 2, "dueDate": None, "updatedAt": "2026-12-11T00:00:00Z", "url": "https://linear.app/acme/issue/ENG-50", "labels": []}],
            now_iso="2026-12-11T00:00:00Z",
        )
        pr = _make_pr(number=50, title="ENG-50 pr")
        refresh_radar(
            self.ctx,
            rex_collector=lambda: {"ok": True, "sessions": [], "blocks": []},
            git_collector=lambda: {
                "ok": True,
                "repos": [],
                "worktrees": [{"id": "wt-50", "path": self.root, "branchShort": "feat/50"}],
            },
            agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
            github_collector=lambda: {"ok": True, "prs": [pr]},
            now_iso="2026-12-11T00:01:00Z",
        )

        # First delta records fingerprints, second delta shows no changes
        summarize_radar(self.ctx, mode="delta", now_iso="2026-12-11T00:02:00Z")
        d2 = summarize_radar(self.ctx, mode="delta", now_iso="2026-12-11T00:03:00Z")
        self.assertEqual(d2["totalChanged"], 0)
        self.assertIn("_No changes_", d2["markdown"])

        for mode in ("brief", "full"):
            summary = summarize_radar(self.ctx, mode=mode, now_iso="2026-12-11T00:04:00Z")
            self.assertEqual(summary["totalChanged"], 3)
            self.assertNotIn("_No changes_", summary["markdown"])
            self.assertIn("ENG-50", summary["markdown"])
            self.assertIn("feat/50", summary["markdown"])
            self.assertIn("acme/app#50", summary["markdown"])

    def test_ingest_linear_incremental_merge_terminal_removal_replace_and_fetched_at(self):
        cache_path = os.path.join(self.state_dir, RADAR_CACHE_FILE)

        r1 = ingest_linear_items(
            self.ctx,
            [
                {"identifier": "ENG-1", "title": "First", "state": "In Progress"},
                {"identifier": "ENG-2", "title": "Second", "state": "Todo"},
            ],
            now_iso="2026-12-11T01:00:00Z",
        )
        self.assertEqual(r1["count"], 2)
        cache1, _ = load_json_safe(cache_path, dict)
        self.assertEqual(cache1["fetchedAt"], "2026-12-11T01:00:00Z")

        # Default incremental merge: updates/adds active, removes Done/Canceled/Completed/Cancelled
        r2 = ingest_linear_items(
            self.ctx,
            [
                {"identifier": "ENG-1", "title": "First", "state": "Done"},
                {"identifier": "ENG-3", "title": "Third", "state": "In Progress"},
                {"identifier": "ENG-4", "title": "Fourth", "state": {"name": "Duplicate", "type": "canceled"}},
            ],
            now_iso="2026-12-11T02:00:00Z",
        )
        ids2 = [it["identifier"] for it in r2["items"]]
        self.assertEqual(ids2, ["ENG-2", "ENG-3"])
        cache2, _ = load_json_safe(cache_path, dict)
        self.assertEqual(cache2["fetchedAt"], "2026-12-11T02:00:00Z")
        self.assertEqual([it["identifier"] for it in cache2["sources"]["linear"]["items"]], ["ENG-2", "ENG-3"])

        # Full replacement with replace=True
        r3 = ingest_linear_items(
            self.ctx,
            [{"identifier": "ENG-9", "title": "Fresh only", "state": "Todo"}],
            replace=True,
            now_iso="2026-12-11T03:00:00Z",
        )
        self.assertEqual([it["identifier"] for it in r3["items"]], ["ENG-9"])
        cache3, _ = load_json_safe(cache_path, dict)
        self.assertEqual(cache3["fetchedAt"], "2026-12-11T03:00:00Z")

    def test_ingest_linear_shape_validation_and_active_snapshot_replace(self):
        cache_path = os.path.join(self.state_dir, RADAR_CACHE_FILE)

        # Initial active snapshot with two issues
        r1 = ingest_linear_items(
            self.ctx,
            [
                {"identifier": "ENG-10", "title": "Moves to done", "state": "In Progress"},
                {"identifier": "ENG-11", "title": "Stays active", "state": "Todo"},
            ],
            replace=True,
            now_iso="2026-12-11T01:00:00Z",
        )
        self.assertEqual([it["identifier"] for it in r1["items"]], ["ENG-10", "ENG-11"])

        # Dict wrapper {"items": [...]} with replace=True removes ENG-10 (now Done, excluded from active snapshot)
        r2 = ingest_linear_items(
            self.ctx,
            {
                "items": [
                    {"identifier": "ENG-11", "title": "Stays active", "state": "In Progress"},
                    {"identifier": "ENG-12", "title": "New active", "state": "Todo"},
                ]
            },
            replace=True,
            now_iso="2026-12-11T02:00:00Z",
        )
        self.assertEqual([it["identifier"] for it in r2["items"]], ["ENG-11", "ENG-12"])

        # Invalid payload shapes raise ValueError and preserve existing cache even under replace=True
        invalid_payloads = [
            {"issues": [{"identifier": "ENG-99", "title": "Wrong wrapper"}]},
            {"items": "not-a-list"},
            "not-a-list-or-dict",
            None,
            ["not-a-dict"],
            {"items": [{"identifier": "ENG-99"}, 123]},
        ]
        for bad in invalid_payloads:
            for replace_flag in (True, False):
                with self.assertRaises(ValueError):
                    ingest_linear_items(self.ctx, bad, replace=replace_flag, now_iso="2026-12-11T03:00:00Z")
                cache, _ = load_json_safe(cache_path, dict)
                self.assertEqual([it["identifier"] for it in cache["sources"]["linear"]["items"]], ["ENG-11", "ENG-12"])
                self.assertEqual([it["identifier"] for it in cache["linearIssues"]], ["ENG-11", "ENG-12"])

    def test_refresh_radar_rex_and_git_failure_preserves_cached_worktrees(self):
        wt_path = os.path.join(self.root, "wt-keep")
        os.makedirs(wt_path, exist_ok=True)
        refresh_radar(
            self.ctx,
            rex_collector=lambda: {"ok": True, "sessions": [{"sessionId": "s1"}], "blocks": []},
            git_collector=lambda: {
                "ok": True,
                "repos": [{"id": "r1", "githubRepo": "acme/app"}],
                "worktrees": [{"id": "wt-keep", "path": wt_path, "branchShort": "feat/keep"}],
            },
            agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
            github_collector=lambda: {"ok": True, "prs": []},
            now_iso="2026-12-11T01:00:00Z",
        )

        # Second refresh fails on rex -> cached worktrees & repos preserved with warning
        ref_rex_fail = refresh_radar(
            self.ctx,
            rex_collector=lambda: {"ok": False, "sessions": [], "blocks": [], "warnings": ["rex daemon unreachable"]},
            git_collector=lambda: {"ok": True, "repos": [], "worktrees": []},
            agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
            github_collector=lambda: {"ok": True, "prs": []},
            now_iso="2026-12-11T01:05:00Z",
        )
        self.assertIn("rex daemon unreachable", ref_rex_fail["warnings"])
        cache1, _ = load_json_safe(os.path.join(self.state_dir, RADAR_CACHE_FILE), dict)
        self.assertFalse(cache1["sources"]["rex"]["ok"])
        self.assertEqual([w["id"] for w in cache1["worktrees"]], ["wt-keep"])
        self.assertEqual([r["id"] for r in cache1["repos"]], ["r1"])

        # Third refresh fails on git -> cached worktrees & repos preserved with warning
        ref_git_fail = refresh_radar(
            self.ctx,
            rex_collector=lambda: {"ok": True, "sessions": [{"sessionId": "s1"}], "blocks": []},
            git_collector=lambda: {"ok": False, "repos": [], "worktrees": [], "error": "git discovery failed"},
            agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
            github_collector=lambda: {"ok": True, "prs": []},
            now_iso="2026-12-11T01:10:00Z",
        )
        self.assertIn("git discovery failed", ref_git_fail["warnings"])
        cache2, _ = load_json_safe(os.path.join(self.state_dir, RADAR_CACHE_FILE), dict)
        self.assertTrue(cache2["sources"]["rex"]["ok"])
        self.assertFalse(cache2["sources"]["git"]["ok"])
        self.assertEqual([w["id"] for w in cache2["worktrees"]], ["wt-keep"])
        self.assertEqual([r["id"] for r in cache2["repos"]], ["r1"])

    def test_match_worktree_priority_and_locked_waiting_review_protection(self):
        wt_a = os.path.join(self.root, "wt-a")
        wt_b = os.path.join(self.root, "wt-b")
        os.makedirs(wt_a, exist_ok=True)
        os.makedirs(wt_b, exist_ok=True)

        worktrees = [
            {"id": "wt-other", "path": wt_a, "branchShort": "shared-branch"},
            {"id": "wt-exact", "path": wt_b, "branchShort": "other-branch"},
        ]
        # Exact worktreeId wins over earlier branch match
        m1 = _match_worktree({"worktreeId": "wt-exact", "branch": "shared-branch"}, worktrees)
        self.assertEqual(m1["id"], "wt-exact")

        # Exact worktreePath wins over earlier branch match
        m2 = _match_worktree({"worktreePath": wt_b, "branch": "shared-branch"}, worktrees)
        self.assertEqual(m2["id"], "wt-exact")

        # Fallback to branch when neither id nor path matches
        m3 = _match_worktree({"worktreeId": "wt-missing", "branch": "shared-branch"}, worktrees)
        self.assertEqual(m3["id"], "wt-other")

        # Locked writeback re-verifies status == working; concurrent needs_human/done callbacks win
        upsert_employee(
            self.root, emp_id="E-001", title="Race needs_human", worktree_id="wt-1", status="working"
        )
        upsert_employee(
            self.root, emp_id="E-002", title="Race done", worktree_id="wt-2", status="working"
        )

        real_list_employees = radar.list_employees

        def _racy_list_employees(*args, **kwargs):
            snapshot = real_list_employees(*args, **kwargs)
            # Simulate callbacks landing between pre-check read and locked ledger update
            upsert_employee(self.root, emp_id="E-001", status="needs_human", last_progress="Blocked on token")
            upsert_employee(self.root, emp_id="E-002", status="done", last_progress="Merged")
            return snapshot

        with mock.patch.object(radar, "list_employees", side_effect=_racy_list_employees):
            ref = refresh_radar(
                self.ctx,
                rex_collector=lambda: {"ok": True, "sessions": [], "blocks": []},
                git_collector=lambda: {
                    "ok": True,
                    "repos": [],
                    "worktrees": [
                        {"id": "wt-1", "path": wt_a, "branchShort": "b1"},
                        {"id": "wt-2", "path": wt_b, "branchShort": "b2"},
                    ],
                },
                agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
                github_collector=lambda: {"ok": True, "prs": []},
                now_iso="2026-12-11T02:00:00Z",
            )

        self.assertEqual(ref["employeeDeltas"], [])
        emps = {e["id"]: e for e in list_employees(self.root)}
        self.assertEqual(emps["E-001"]["status"], "needs_human")
        self.assertEqual(emps["E-002"]["status"], "done")

    def test_lightweight_mode_zero_cwd_pollution_and_repo_checks_passthrough(self):
        with tempfile.TemporaryDirectory() as cwd_dir, tempfile.TemporaryDirectory() as state_parent:
            state_dir = os.path.join(state_parent, "nested-state")
            ctx = WorkbenchContext(root=None, has_workbench=False, state_dir=state_dir, cwd=cwd_dir)

            captured: dict[str, object] = {}

            def _gh(scope="involves", repo=None, fetch_required_checks=True, timeout=20):
                captured.update(
                    {
                        "scope": scope,
                        "repo": repo,
                        "fetch_required_checks": fetch_required_checks,
                    }
                )
                return {"ok": True, "prs": [{**_make_pr(repo="acme/app", number=77), "requiredChecks": None}]}

            ref = refresh_radar(
                ctx,
                scope="author",
                repo="acme/app",
                fetch_required_checks=False,
                rex_collector=lambda: {"ok": True, "sessions": [], "blocks": []},
                git_collector=lambda: {"ok": True, "repos": [], "worktrees": []},
                agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
                github_collector=_gh,
                now_iso="2026-12-11T03:00:00Z",
            )
            self.assertTrue(ref["ok"])
            self.assertEqual(captured, {"scope": "author", "repo": "acme/app", "fetch_required_checks": False})
            self.assertEqual(os.listdir(cwd_dir), [])
            self.assertTrue(os.path.isfile(os.path.join(state_dir, RADAR_CACHE_FILE)))
            self.assertTrue(os.path.isfile(os.path.join(state_dir, ".radar.lock")))
            self.assertTrue(os.path.isfile(os.path.join(state_dir, "pr_comments.json")))

            brief = build_brief(
                ctx,
                scope="author",
                repo="acme/app",
                fetch_required_checks=False,
                rex_collector=lambda: {"ok": True, "sessions": [], "blocks": []},
                git_collector=lambda: {"ok": True, "repos": [], "worktrees": []},
                agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
                github_collector=_gh,
                now_iso="2026-12-11T03:05:00Z",
            )
            self.assertTrue(brief["ok"])
            self.assertFalse(brief["hasWorkbench"])
            self.assertIsNone(brief["workbench"])
            self.assertEqual(brief["prs"][0]["requiredChecksState"], "unknown")
            self.assertEqual(os.listdir(cwd_dir), [])
            self.assertFalse(os.path.exists(os.path.join(cwd_dir, SECRETARY_DIR)))

    def test_reconcile_prs_and_worktrees_link_mismatch_filters_and_action_states(self):
        repos = [
            {"id": "repo-app", "nameWithOwner": "acme/app", "defaultBranch": "develop"},
            {"id": "repo-web", "nameWithOwner": "acme/web", "defaultBranch": "main"},
        ]
        prs = [
            # Exact linkedPR match -> linkMismatch False, ready_to_merge
            {
                **_make_pr(repo="acme/app", number=10, branch="feat/clean", required_checks=[{"name": "ci", "bucket": "pass"}]),
                "mergeStateStatus": "CLEAN",
                "reviewDecision": "APPROVED",
            },
            # Matched by repo+branch, missing linkedPR -> linkMismatch True, needs_ci
            {
                **_make_pr(repo="acme/app", number=11, branch="feat/unlinked-pr", required_checks=[{"name": "unit", "bucket": "fail"}]),
            },
            # Matched by repo+branch, linkedPR points to wrong PR #999 -> linkMismatch True, needs_conflict
            {
                **_make_pr(repo="acme/app", number=12, branch="feat/wrong-link", required_checks=[]),
                "mergeable": "CONFLICTING",
                "mergeStateStatus": "DIRTY",
            },
            # Same branch name in different repo acme/web must NOT match acme/app worktree; draft state
            {
                **_make_pr(repo="acme/web", number=13, branch="feat/clean", required_checks=[{"name": "lint", "bucket": "pending"}]),
                "isDraft": True,
            },
            # Unresolved comments -> needs_comments
            {
                **_make_pr(
                    repo="acme/app",
                    number=14,
                    branch="feat/comments",
                    threads=[{"id": "PRRT_1", "isResolved": False, "comments": []}],
                    required_checks=[{"name": "ci", "bucket": "pass"}],
                ),
            },
            # Review pending with pending CI
            {
                **_make_pr(
                    repo="acme/app",
                    number=15,
                    branch="feat/pending",
                    required_checks=[{"name": "ci", "bucket": "pending"}],
                ),
                "reviewDecision": "REVIEW_REQUIRED",
            },
        ]
        worktrees = [
            {"id": "wt-clean", "repoId": "repo-app", "path": "/work/wt-clean", "branchShort": "feat/clean", "linkedPR": {"number": 10}, "remotes": ["acme/app"]},
            # D1 natural (repo, branch) unique match without linkedPR -> linkMismatch is False!
            {"id": "wt-natural", "repoId": "repo-app", "path": "/work/wt-natural", "branchShort": "feat/unlinked-pr", "linkedPR": None, "githubRepo": "acme/app", "remotes": ["acme/app"]},
            {"id": "wt-wrong-link", "repoId": "repo-app", "path": "/work/wt-wrong", "branchShort": "feat/wrong-link", "linkedPR": {"number": 999}, "remotes": ["acme/app"]},
            # Should be filtered from unlinkedWorktrees:
            {"id": "wt-main", "repoId": "repo-web", "path": "/work/main", "branchShort": "main", "isMainWorktree": False},
            {"id": "wt-master", "repoId": "repo-web", "path": "/work/master", "branchShort": "master"},
            {"id": "wt-default", "repoId": "repo-app", "path": "/work/dev", "branchShort": "develop"},
            {"id": "wt-is-main", "repoId": "repo-app", "path": "/work/is-main", "branchShort": "custom-base", "isMainWorktree": True},
            {"id": "wt-bare", "repoId": "repo-app", "path": "/work/bare.git", "branchShort": "feat/bare", "isBare": True},
            {"id": "wt-nopr-flag", "repoId": "repo-app", "path": "/work/nopr", "branchShort": "feat/nopr", "noPr": True},
            {"id": "wt-archived", "repoId": "repo-app", "path": "/work/arch", "branchShort": "feat/old", "isArchived": True},
            {"id": "wt-tmp", "repoId": "repo-app", "path": "/tmp/scratch-wt", "branchShort": "feat/scratch"},
            {"id": "wt-priv-tmp", "repoId": "repo-app", "path": "/private/tmp/scratch-2", "branchShort": "feat/scratch2"},
            {"id": "wt-nopr-comment", "repoId": "repo-app", "path": "/work/exp", "branchShort": "feat/exp", "comment": "local probe [no-pr]"},
            {"id": "wt-nopr-name", "repoId": "repo-app", "path": "/work/exp2", "branchShort": "feat/exp2", "name": "spike [NO-PR]"},
            {"id": "wt-bound-other", "repoId": "repo-web", "path": "/work/bound", "branchShort": "feat/bound", "linkedPR": {"number": 500}},
            # Should remain in unlinkedWorktrees:
            {"id": "wt-wip", "repoId": "repo-app", "path": "/work/wip", "branchShort": "feat/wip", "dirtyCount": 3},
        ]

        res = reconcile_prs_and_worktrees(prs, worktrees, repos=repos)
        by_num = {p["number"]: p for p in res["prs"]}

        self.assertEqual(by_num[10]["worktree"]["id"], "wt-clean")
        self.assertFalse(by_num[10]["linkMismatch"])
        self.assertEqual(by_num[10]["requiredChecksState"], "passed")
        self.assertEqual(by_num[10]["prActionState"], "ready_to_merge")

        self.assertEqual(by_num[11]["worktree"]["id"], "wt-natural")
        self.assertFalse(by_num[11]["linkMismatch"])
        self.assertIsNone(by_num[11]["linkMismatchReason"])
        self.assertEqual(by_num[11]["requiredChecksState"], "failed")
        self.assertEqual(by_num[11]["prActionState"], "needs_ci")

        self.assertEqual(by_num[12]["worktree"]["id"], "wt-wrong-link")
        self.assertTrue(by_num[12]["linkMismatch"])
        self.assertIn("#999", by_num[12]["linkMismatchReason"])
        self.assertEqual(by_num[12]["requiredChecksState"], "none")
        self.assertEqual(by_num[12]["prActionState"], "needs_conflict")

        self.assertIsNone(by_num[13]["worktree"])
        self.assertFalse(by_num[13]["linkMismatch"])
        self.assertEqual(by_num[13]["requiredChecksState"], "pending")
        self.assertEqual(by_num[13]["prActionState"], "draft")

        self.assertEqual(by_num[14]["unresolvedCount"], 1)
        self.assertEqual(by_num[14]["prActionState"], "needs_comments")

        self.assertEqual(by_num[15]["requiredChecksState"], "pending")
        self.assertEqual(by_num[15]["prActionState"], "review_pending")

        self.assertEqual([w["id"] for w in res["unlinkedWorktrees"]], ["wt-wip"])

    def test_build_brief_and_format_markdown_lightweight_and_workbench_modes(self):
        # Workbench mode: populate ledger items, inbox, and employees; ensure read-only (no views rendered)
        add_item(self.root, kind="todo", title="Ship v2", priority="urgent", due_at="2026-12-10T00:00:00Z", now_iso="2026-12-10T00:00:00Z")
        add_item(self.root, kind="decision", title="Approve API schema", priority="normal", now_iso="2026-12-10T00:00:00Z")
        upsert_employee(self.root, emp_id="E-010", title="Blocked worker", status="needs_human", last_progress="Waiting on creds", branch="feat/blocked")
        with open(os.path.join(self.root, "inbox", "brief-note.md"), "w", encoding="utf-8") as fh:
            fh.write("inbox item\n")

        pr_conflict = {
            **_make_pr(
                repo="acme/app",
                number=88,
                title="Fix | pipe title",
                branch="feat/conflict",
                required_checks=[{"name": "ci/build", "bucket": "fail"}],
            ),
            "mergeable": "CONFLICTING",
        }
        git_payload = {
            "ok": True,
            "repos": [{"id": "r1", "githubRepo": "acme/app", "defaultBranch": "main"}],
            "worktrees": [
                {
                    "id": "wt-88",
                    "repoId": "r1",
                    "path": "/work/wt-88",
                    "branchShort": "feat/conflict",
                    "remotes": ["acme/app"],
                    "linkedPR": {"number": 777},
                },
                {
                    "id": "wt-orphan",
                    "repoId": "r1",
                    "path": "/work/wt-orphan",
                    "branchShort": "feat/orphan",
                    "dirtyCount": 2,
                },
            ],
        }
        rex_payload = {"ok": True, "sessions": [], "blocks": []}
        agy_payload = {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}}

        wb_brief = build_brief(
            self.ctx,
            rex_collector=lambda: rex_payload,
            git_collector=lambda: git_payload,
            agy_collector=lambda: agy_payload,
            github_collector=lambda: {"ok": True, "prs": [pr_conflict]},
            now_iso="2026-12-11T04:00:00Z",
        )
        self.assertTrue(wb_brief["ok"])
        self.assertTrue(wb_brief["hasWorkbench"])
        self.assertIsNotNone(wb_brief["workbench"])
        self.assertEqual(len(wb_brief["workbench"]["openItems"]), 2)
        self.assertEqual(len(wb_brief["workbench"]["urgentItems"]), 1)
        self.assertEqual(wb_brief["workbench"]["inboxFiles"], ["brief-note.md"])
        self.assertEqual(len(wb_brief["workbench"]["activeEmployees"]), 1)

        # Must NEVER call render_views or create rendered view files in workbench root
        for view in RENDERED_VIEWS:
            self.assertFalse(os.path.exists(os.path.join(self.root, view)))

        md = wb_brief["markdown"]
        self.assertEqual(md, format_brief_markdown(wb_brief))
        idx_pr = md.find("## PR Sync")
        idx_unlinked = md.find("## Unlinked Worktrees")
        idx_wb = md.find("## Workbench Summary")
        idx_nh = md.rfind("## Needs Human")
        self.assertTrue(0 <= idx_pr < idx_unlinked < idx_wb < idx_nh)
        self.assertIn("Fix \\| pipe title", md)
        self.assertIn("wt-orphan", md)
        self.assertIn("brief-note.md", md)
        self.assertIn("Decision [D-001] Approve API schema", md)
        self.assertIn("Employee [E-010] Blocked worker", md)
        self.assertIn("required CI failed", md)
        self.assertIn("merge conflict", md)
        self.assertIn("link mismatch", md)

        # Lightweight mode markdown omits Workbench Summary and keeps Needs Human at bottom
        with tempfile.TemporaryDirectory() as lw_cwd, tempfile.TemporaryDirectory() as lw_state:
            lw_ctx = WorkbenchContext(root=None, has_workbench=False, state_dir=lw_state, cwd=lw_cwd)
            lw_brief = build_brief(
                lw_ctx,
                rex_collector=lambda: rex_payload,
                git_collector=lambda: git_payload,
                agy_collector=lambda: agy_payload,
                github_collector=lambda: {"ok": True, "prs": [pr_conflict]},
                now_iso="2026-12-11T04:05:00Z",
            )
            self.assertTrue(lw_brief["ok"])
            self.assertFalse(lw_brief["hasWorkbench"])
            self.assertIsNone(lw_brief["workbench"])
            lw_md = lw_brief["markdown"]
            self.assertNotIn("## Workbench Summary", lw_md)
            self.assertTrue(0 <= lw_md.find("## PR Sync") < lw_md.find("## Unlinked Worktrees") < lw_md.rfind("## Needs Human"))
            self.assertEqual(os.listdir(lw_cwd), [])

    def test_format_brief_markdown_busy_and_warnings(self):
        busy_md = format_brief_markdown(
            {
                "ok": False,
                "status": "busy",
                "reason": "radar_refresh_in_progress",
                "generatedAt": "2026-12-11T05:00:00Z",
                "hasWorkbench": False,
                "warnings": ["another refresh holds .radar.lock"],
            }
        )
        self.assertIn("Status: `busy`", busy_md)
        self.assertIn("radar_refresh_in_progress", busy_md)
        self.assertNotIn("_No open PRs._", busy_md)
        self.assertIn("## Warnings", busy_md)
        self.assertIn("- another refresh holds .radar.lock", busy_md)

        warn_md = format_brief_markdown(
            {
                "ok": True,
                "status": "ok",
                "generatedAt": "2026-12-11T05:05:00Z",
                "hasWorkbench": False,
                "prs": [],
                "unlinkedWorktrees": [],
                "needsHuman": [{"label": "Check failed"}],
                "warnings": ["gh_cli_timeout", "rex_partial_warning"],
            }
        )
        self.assertIn("## Warnings", warn_md)
        self.assertIn("- gh_cli_timeout", warn_md)
        self.assertIn("- rex_partial_warning", warn_md)
        self.assertTrue(0 <= warn_md.find("## Warnings") < warn_md.rfind("## Needs Human"))

    def test_reconcile_ambiguous_candidates_and_fork_pr_guard(self):
        prs = [
            # Same-repo ambiguous branch match (2 worktrees with feat/dup in acme/app)
            _make_pr(repo="acme/app", number=201, branch="feat/dup"),
            # No-remote worktrees must NOT auto-match by branch name alone
            _make_pr(repo="acme/other", number=202, branch="feat/cross"),
            _make_pr(repo="acme/other", number=206, branch="feat/single-no-remote"),
            _make_pr(repo="acme/app", number=207, branch="feat/gitlab-only"),
            # Fork PR: upstream worktree must NOT match; only fork remote or explicit linkedPR matches
            {
                **_make_pr(repo="acme/app", number=203, branch="feat/fork-only", url="https://github.com/acme/app/pull/203"),
                "headRepository": "contrib/app",
            },
            # Fork PR matching fork worktree remote
            {
                **_make_pr(repo="acme/app", number=204, branch="feat/fork-matched", url="https://github.com/acme/app/pull/204"),
                "headRepository": "contrib/app",
            },
            # Fork PR matching upstream worktree via explicit linkedPR
            {
                **_make_pr(repo="acme/app", number=205, branch="feat/fork-explicit", url="https://github.com/acme/app/pull/205"),
                "headRepository": "contrib/app",
            },
        ]
        worktrees = [
            {"id": "wt-dup-a", "path": "/work/dup-a", "branchShort": "feat/dup", "githubRepo": "acme/app", "remotes": ["acme/app"]},
            {"id": "wt-dup-b", "path": "/work/dup-b", "branchShort": "feat/dup", "githubRepo": "acme/app", "remotes": ["acme/app"]},
            {"id": "wt-cross-a", "path": "/work/cross-a", "branchShort": "feat/cross"},
            {"id": "wt-cross-b", "path": "/work/cross-b", "branchShort": "feat/cross"},
            {"id": "wt-no-remote", "path": "/work/no-remote", "branchShort": "feat/single-no-remote", "remotes": [], "githubRepo": None},
            {"id": "wt-gitlab", "path": "/work/gitlab", "branchShort": "feat/gitlab-only", "remotes": ["https://gitlab.com/acme/app.git"]},
            {"id": "wt-upstream-fork", "path": "/work/up-fork", "branchShort": "feat/fork-only", "remotes": ["acme/app"]},
            {"id": "wt-contrib-fork", "path": "/work/contrib-fork", "branchShort": "feat/fork-matched", "remotes": ["contrib/app"]},
            {
                "id": "wt-explicit-fork",
                "path": "/work/explicit-fork",
                "branchShort": "feat/fork-explicit",
                "remotes": ["acme/app"],
                "linkedPR": {"url": "https://github.com/acme/app/pull/205"},
            },
        ]

        res = reconcile_prs_and_worktrees(prs, worktrees)
        by_num = {p["number"]: p for p in res["prs"]}

        # Ambiguous matches never pick the first candidate and explain conflicting candidates
        self.assertIsNone(by_num[201]["worktree"])
        self.assertTrue(by_num[201]["linkMismatch"])
        self.assertIn("wt-dup-a", by_num[201]["linkMismatchReason"])
        self.assertIn("wt-dup-b", by_num[201]["linkMismatchReason"])

        # Remote-less or non-GitHub worktrees are never auto-matched by branch alone
        self.assertIsNone(by_num[202]["worktree"])
        self.assertFalse(by_num[202]["linkMismatch"])
        self.assertIsNone(by_num[206]["worktree"])
        self.assertFalse(by_num[206]["linkMismatch"])
        self.assertIsNone(by_num[207]["worktree"])
        self.assertFalse(by_num[207]["linkMismatch"])

        # Fork PR does NOT falsely bind to upstream worktree
        self.assertIsNone(by_num[203]["worktree"])
        self.assertFalse(by_num[203]["linkMismatch"])

        # Fork PR binds naturally when worktree remote matches headRepository
        self.assertEqual(by_num[204]["worktree"]["id"], "wt-contrib-fork")
        self.assertFalse(by_num[204]["linkMismatch"])

        # Fork PR binds when explicit linkedPR points to it
        self.assertEqual(by_num[205]["worktree"]["id"], "wt-explicit-fork")
        self.assertFalse(by_num[205]["linkMismatch"])

    def test_blocked_permission_agent_enters_needs_human_advances_ledger_and_screens_not_cached(self):
        wt_blk = os.path.join(self.root, "wt-blocked")
        wt_done = os.path.join(self.root, "wt-done")
        os.makedirs(wt_blk, exist_ok=True)
        os.makedirs(wt_done, exist_ok=True)

        upsert_employee(
            self.root,
            emp_id="E-101",
            title="Blocked worker",
            worktree_id="wt-blk",
            worktree_path=wt_blk,
            branch="feat/blocked",
            status="working",
        )
        upsert_employee(
            self.root,
            emp_id="E-102",
            title="Already done worker",
            worktree_id="wt-done",
            worktree_path=wt_done,
            branch="feat/done",
            status="done",
        )

        rex_state = {
            "ok": True,
            "sessions": [{"sessionId": "s1"}],
            "blocks": [
                {
                    "blockId": "blk-perm-1",
                    "sessionId": "s1",
                    "alive": True,
                    "agentType": "antigravity",
                    "agentCwd": os.path.realpath(wt_blk),
                    "programState": "blocked",
                    "blockedKind": "permission",
                    "blockedMsg": "Approve destructive command",
                },
                {
                    "blockId": "blk-done-1",
                    "sessionId": "s1",
                    "alive": True,
                    "agentType": "antigravity",
                    "agentCwd": os.path.realpath(wt_done),
                    "programState": "error",
                    "blockedKind": "crash",
                    "blockedMsg": "Should not reopen done",
                },
            ],
        }
        git_state = {
            "ok": True,
            "repos": [{"id": "r1", "githubRepo": "acme/app"}],
            "worktrees": [
                {"id": "wt-blk", "repoId": "r1", "path": wt_blk, "branchShort": "feat/blocked"},
                {"id": "wt-done", "repoId": "r1", "path": wt_done, "branchShort": "feat/done"},
            ],
        }
        screen_calls: list[str] = []

        def _screen_reader(block_id: str, timeout: int = 8):
            screen_calls.append(block_id)
            return {"ok": True, "blockId": block_id, "lines": ["EPHEMERAL_SCREEN_LINE_SECRET"], "lineCount": 1}

        brief = build_brief(
            self.ctx,
            with_screens=True,
            rex_collector=lambda: rex_state,
            git_collector=lambda: git_state,
            agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
            github_collector=lambda: {"ok": True, "prs": []},
            screen_reader=_screen_reader,
            now_iso="2026-12-11T06:00:00Z",
        )
        self.assertTrue(brief["ok"])
        self.assertEqual(set(screen_calls), {"blk-perm-1", "blk-done-1"})
        self.assertIn("wt-blk", brief["refresh"]["screenTails"])

        # Raw screen tail MUST NOT be persisted to radar_cache.json
        with open(os.path.join(self.state_dir, RADAR_CACHE_FILE), encoding="utf-8") as fh:
            cache_raw = fh.read()
        self.assertNotIn("EPHEMERAL_SCREEN_LINE_SECRET", cache_raw)
        self.assertNotIn("screenTail", cache_raw)

        # Ledger advanced E-101 -> needs_human, preserved E-102 terminal status done
        emps = {e["id"]: e for e in list_employees(self.root)}
        self.assertEqual(emps["E-101"]["status"], "needs_human")
        self.assertEqual(emps["E-102"]["status"], "done")

        # Both brief and summarize_radar report blocked(permission) in Needs Human
        nh_labels = [nh["label"] for nh in brief["needsHuman"]]
        self.assertTrue(any("permission" in lb and "Approve destructive command" in lb for lb in nh_labels))

        summary = summarize_radar(self.ctx, mode="full", now_iso="2026-12-11T06:01:00Z")
        sum_nh_labels = [nh["label"] for nh in summary["needsHuman"]]
        self.assertTrue(any("permission" in lb and "Approve destructive command" in lb for lb in sum_nh_labels))

    def test_brief_and_summary_include_mailbox_summary_with_zero_body_leak(self):
        wt_mail = os.path.join(self.root, "wt-mail")
        os.makedirs(wt_mail, exist_ok=True)
        reg = mailbox.register_endpoint(
            self.state_dir,
            worktree_path=wt_mail,
            agent="antigravity",
            employee_id="E-200",
            rex_block_id="blk-mail-1",
            rex_session="s-mail",
        )
        ep_addr = reg["endpoint"]["address"]
        emp_env = reg["env"]

        secret_to_emp = "SECRET_TASK_BODY_NEVER_LEAK_EMP"
        secret_to_sec = "SECRET_REPLY_BODY_NEVER_LEAK_SEC"
        mailbox.send_message(self.state_dir, to=ep_addr, text=secret_to_emp, task="review")
        mailbox.send_message(
            self.state_dir,
            to="secretary",
            text=secret_to_sec,
            task="report",
            caller_env=emp_env,
            caller_cwd=wt_mail,
        )

        brief = build_brief(
            self.ctx,
            rex_collector=lambda: {"ok": True, "sessions": [], "blocks": []},
            git_collector=lambda: {"ok": True, "repos": [], "worktrees": []},
            agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
            github_collector=lambda: {"ok": True, "prs": []},
            now_iso="2026-12-11T07:00:00Z",
        )
        mb = brief["mailboxSummary"]
        self.assertIsNotNone(mb)
        self.assertEqual(mb["registeredCount"], 1)
        self.assertEqual(mb["secretaryPendingCount"], 1)
        self.assertEqual(mb["employeePendingCount"], 1)
        self.assertFalse(mb["secretaryWatcherActive"])

        md = brief["markdown"]
        idx_claim = md.find("secretaryctl.py mail claim")
        idx_pr_sync = md.find("## PR Sync")
        self.assertTrue(0 <= idx_claim < idx_pr_sync)

        # Zero message body leakage in brief or summarize_radar
        brief_json = json.dumps(brief, ensure_ascii=False)
        self.assertNotIn(secret_to_emp, brief_json)
        self.assertNotIn(secret_to_sec, brief_json)

        summary = summarize_radar(self.ctx, mode="brief", now_iso="2026-12-11T07:01:00Z")
        self.assertEqual(summary["mailboxSummary"]["secretaryPendingCount"], 1)
        summary_json = json.dumps(summary, ensure_ascii=False)
        self.assertNotIn(secret_to_emp, summary_json)
        self.assertNotIn(secret_to_sec, summary_json)

    def test_refresh_radar_multi_source_git_seeds_and_partial_failure_warning(self):
        repo_a = os.path.join(self.root, "repo-a")
        root_b = os.path.join(self.root, "roots-b")
        emp_wt = os.path.join(self.root, "emp-wt")
        rex_cwd = os.path.join(self.root, "rex-cwd")
        agy_cwd = os.path.join(self.root, "agy-cwd")
        for p in (repo_a, root_b, emp_wt, rex_cwd, agy_cwd):
            os.makedirs(p, exist_ok=True)

        update_workbench_config(self.root, add_repo=repo_a, add_repo_root=root_b)
        upsert_employee(self.root, emp_id="E-300", title="Seed emp", worktree_path=emp_wt, status="working")

        captured_git: dict[str, object] = {}

        def _git(*, seed_dirs=None, repo_roots=None, explicit_repos=None, links_state_dir=None, timeout=10):
            captured_git.update(
                {
                    "seed_dirs": list(seed_dirs or []),
                    "repo_roots": list(repo_roots or []),
                    "explicit_repos": list(explicit_repos or []),
                    "links_state_dir": links_state_dir,
                }
            )
            return {"ok": True, "repos": [], "worktrees": []}

        ref = refresh_radar(
            self.ctx,
            rex_collector=lambda: {
                "ok": True,
                "sessions": [{"sessionId": "s1"}],
                "blocks": [{"blockId": "b1", "alive": True, "agentCwd": rex_cwd}],
                "partialFailure": True,
                "failedSessions": ["s-broken"],
                "warnings": ["session s-broken timed out"],
            },
            git_collector=_git,
            agy_collector=lambda: {"liveProcessesByCwd": {agy_cwd: [1234]}, "conversations": [], "swarmsByRootId": {}},
            github_collector=lambda: {"ok": True, "prs": []},
            now_iso="2026-12-11T08:00:00Z",
        )
        self.assertTrue(ref["ok"])
        self.assertEqual(captured_git["links_state_dir"], self.state_dir)
        self.assertIn(os.path.realpath(repo_a), captured_git["explicit_repos"])
        self.assertIn(os.path.realpath(root_b), captured_git["repo_roots"])
        for expected_seed in (self.ctx.cwd, rex_cwd, agy_cwd, emp_wt):
            self.assertIn(expected_seed, captured_git["seed_dirs"])
        self.assertTrue(any("partialFailure" in w and "s-broken" in w for w in ref["warnings"]))

    def test_collect_git_seeds_discovers_workbench_worktrees_and_base_dir(self):
        import subprocess

        from git_worktrees import discover_git_worktrees

        src_repo = os.path.join(self.root, "external-repo")
        os.makedirs(src_repo, exist_ok=True)
        git_env = {
            **os.environ,
            "GIT_AUTHOR_NAME": "Test",
            "GIT_AUTHOR_EMAIL": "t@example.com",
            "GIT_COMMITTER_NAME": "Test",
            "GIT_COMMITTER_EMAIL": "t@example.com",
        }
        subprocess.run(["git", "-C", src_repo, "init", "-b", "main"], check=True, capture_output=True, env=git_env)
        with open(os.path.join(src_repo, "README.md"), "w", encoding="utf-8") as fh:
            fh.write("hi\n")
        subprocess.run(["git", "-C", src_repo, "add", "README.md"], check=True, capture_output=True, env=git_env)
        subprocess.run(["git", "-C", src_repo, "commit", "-m", "init"], check=True, capture_output=True, env=git_env)

        wb_wts_dir = os.path.join(self.root, "worktrees")
        wt_nested = os.path.join(wb_wts_dir, "my-repo", "feat-1")
        os.makedirs(os.path.dirname(wt_nested), exist_ok=True)
        subprocess.run(
            ["git", "-C", src_repo, "worktree", "add", "-b", "feat/wb-wt", wt_nested],
            check=True,
            capture_output=True,
            env=git_env,
        )

        custom_base = os.path.join(self.root, "custom-wt-base")
        os.makedirs(custom_base, exist_ok=True)
        update_workbench_config(self.root, worktree_base_dir=custom_base)
        cfg = radar._load_config(self.ctx)
        seed_dirs, repo_roots, explicit_repos = radar._collect_git_seeds(self.ctx, cfg, None, None)

        self.assertIn(os.path.abspath(wb_wts_dir), seed_dirs)
        self.assertIn(os.path.realpath(custom_base), [os.path.realpath(p) for p in seed_dirs])

        disc = discover_git_worktrees(
            seed_dirs=seed_dirs,
            repo_roots=repo_roots,
            explicit_repos=explicit_repos,
            links_state_dir=self.state_dir,
        )
        self.assertTrue(disc["ok"])
        wt_paths = {w["path"] for w in disc["worktrees"]}
        self.assertIn(os.path.realpath(wt_nested), wt_paths)

    def test_refresh_radar_forwards_session_to_screen_reader_and_brief_redacts_mail_generation(self):
        wt_sec = os.path.join(self.root, "wt-sec")
        os.makedirs(wt_sec, exist_ok=True)
        secret_gen = "0123456789abcdef0123456789abcdef"
        upsert_employee(
            self.root,
            emp_id="E-400",
            title="Secret token worker",
            worktree_id="wt-sec",
            worktree_path=wt_sec,
            branch="feat/sec",
            status="working",
            mail_generation=secret_gen,
        )

        screen_calls = []

        def _screen_reader_with_session(block_id, timeout=8, *, session=None):
            screen_calls.append((block_id, session))
            return {"ok": True, "blockId": block_id, "lines": ["ok"], "lineCount": 1}

        brief = build_brief(
            self.ctx,
            with_screens=True,
            rex_collector=lambda: {
                "ok": True,
                "sessions": [{"sessionId": "session:s-400"}],
                "blocks": [
                    {
                        "blockId": "block:b-400",
                        "sessionId": "session:s-400",
                        "alive": True,
                        "agentType": "antigravity",
                        "agentCwd": os.path.realpath(wt_sec),
                        "programState": "working",
                    }
                ],
            },
            git_collector=lambda: {
                "ok": True,
                "repos": [],
                "worktrees": [{"id": "wt-sec", "path": wt_sec, "branchShort": "feat/sec"}],
            },
            agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
            github_collector=lambda: {"ok": True, "prs": []},
            screen_reader=_screen_reader_with_session,
            now_iso="2026-12-11T09:00:00Z",
        )
        self.assertTrue(brief["ok"])
        self.assertEqual(screen_calls, [("block:b-400", "session:s-400")])

        active_emps = brief["workbench"]["activeEmployees"]
        self.assertEqual(len(active_emps), 1)
        self.assertEqual(active_emps[0]["mailGeneration"], "<redacted>")
        serialized = json.dumps(brief, ensure_ascii=False)
        self.assertNotIn(secret_gen, serialized)


if __name__ == "__main__":
    unittest.main()
