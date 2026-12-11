import json
import os
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "scripts")))

from pr_comments import (
    comment_fingerprint,
    list_pr_comments,
    mark_comment_state,
    sync_pr_comments,
)
import radar
from radar import _match_worktree, ingest_linear_items, refresh_radar, summarize_radar
from state_store import PatrolSingletonLock, load_json_safe
from workbench import (
    RADAR_CACHE_FILE,
    SECRETARY_DIR,
    init_workbench,
    list_employees,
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
        res1 = sync_pr_comments(self.root, [pr_v1], now_iso="2026-12-01T01:00:00Z")
        self.assertEqual(len(res1["added"]), 1)
        cid = res1["added"][0]
        old_fp = list_pr_comments(self.root)[0]["fingerprint"]

        c_v2 = [{"id": "C2", "author": {"login": "bob"}, "updatedAt": "2026-12-01T02:00:00Z", "body": "Actually also handle empty string"}]
        pr_v2 = _make_pr(threads=[{"id": "PRRT_1", "isResolved": False, "path": "a.py", "line": 10, "comments": c_v2}])
        res2 = sync_pr_comments(self.root, [pr_v2], now_iso="2026-12-01T02:05:00Z")
        self.assertEqual(res2["changed"], [cid])

        stale = mark_comment_state(self.root, cid, "auto_fixed", expected_fingerprint=old_fp, now_iso="2026-12-01T02:06:00Z")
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
        sync_pr_comments(self.root, [pr], now_iso="2026-12-01T00:00:00Z")
        cid = "acme/app#42:thread:PRRT_2"
        done = mark_comment_state(self.root, cid, "auto_fixed", note="fixed", now_iso="2026-12-01T01:00:00Z")
        self.assertTrue(done["ok"])

        reopen_attempt = mark_comment_state(self.root, cid, "pending", now_iso="2026-12-01T02:00:00Z")
        self.assertFalse(reopen_attempt["ok"])
        self.assertTrue(reopen_attempt["terminalProtected"])

        sync_pr_comments(self.root, [pr], now_iso="2026-12-02T00:00:00Z")
        self.assertEqual(list_pr_comments(self.root, status="auto_fixed")[0]["status"], "auto_fixed")

        pruned = sync_pr_comments(self.root, [], archive_after_days=14, now_iso="2026-12-16T00:00:00Z")
        self.assertEqual(pruned["pruned"], [cid])
        self.assertEqual(list_pr_comments(self.root, pr_url=pr["url"]), [])

    def test_capabilities_pruning_skips_disabled_modules(self):
        update_workbench_config(
            self.root,
            {"capabilities": {"orca": False, "github": False, "linear": False, "prComments": False}},
        )
        called = {"orca": 0, "agy": 0, "gh": 0}

        def _orca():
            called["orca"] += 1
            return {"ok": True, "worktrees": []}

        def _agy():
            called["agy"] += 1
            return {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}}

        def _gh():
            called["gh"] += 1
            return {"ok": True, "prs": []}

        res = refresh_radar(self.root, orca_collector=_orca, agy_collector=_agy, gh_collector=_gh)
        self.assertTrue(res["ok"])
        self.assertEqual(called, {"orca": 0, "agy": 0, "gh": 0})

        lin = ingest_linear_items(self.root, [{"identifier": "ENG-1", "title": "Skip me"}])
        self.assertTrue(lin["skipped"])

    def test_patrol_singleton_lock_prevents_reentry(self):
        lock_path = os.path.join(self.root, ".secretary", ".radar.lock")
        with PatrolSingletonLock(lock_path):
            res = refresh_radar(
                self.root,
                orca_collector=lambda: {"ok": True, "worktrees": []},
                agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
                gh_collector=lambda: {"ok": True, "prs": []},
            )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "busy")

    def test_ingest_linear_normalization(self):
        res = ingest_linear_items(
            self.root,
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
            self.root,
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
            self.root,
            orca_collector=lambda: {
                "ok": True,
                "worktrees": [
                    {"id": "wt-1", "path": wt_path, "branchShort": "feat/ENG-101-auth", "agents": [], "liveTerminalCount": 0},
                    {"id": "wt-2", "path": wt_path + "-missing", "branchShort": "feat/ENG-102-done", "agents": [], "liveTerminalCount": 0},
                ],
            },
            agy_collector=lambda: {
                "liveProcessesByCwd": {os.path.realpath(wt_path): [9999]},
                "conversations": [],
                "swarmsByRootId": {},
            },
            gh_collector=lambda: {"ok": True, "prs": [pr]},
            now_iso="2026-12-11T01:00:00Z",
        )
        self.assertTrue(ref["ok"])
        self.assertEqual(len(ref["unaddressableLiveAgy"]), 1)
        self.assertEqual(ref["employeeDeltas"][0]["to"], "waiting_review")
        done_emp = [e for e in list_employees(self.root) if e["id"] == "E-002"][0]
        self.assertEqual(done_emp["status"], "done")

        mark_comment_state(self.root, "acme/app#42:thread:PRRT_NH", "needs_human", note="Confirm API change")

        s1 = summarize_radar(self.root, mode="delta", max_chars=4000, now_iso="2026-12-11T01:05:00Z")
        self.assertEqual(len(s1["correlations"]), 1)
        self.assertEqual(s1["correlations"][0]["linear"], "ENG-101")
        self.assertEqual(s1["correlations"][0]["employee"], "E-001")
        self.assertGreater(s1["totalChanged"], 0)
        self.assertLessEqual(len(s1["markdown"]), 4000)
        self.assertGreater(s1["markdown"].rfind("## Needs Human"), s1["markdown"].find("## Changes"))
        self.assertIn("required CI failed", s1["markdown"])
        self.assertIn("Unaddressable live AGY", s1["markdown"])

        s2 = summarize_radar(self.root, mode="delta", max_chars=4000, now_iso="2026-12-11T01:06:00Z")
        self.assertEqual(s2["totalChanged"], 0)
        self.assertEqual(s2["stableCounts"]["prs"], 1)

        capped = summarize_radar(self.root, mode="full", max_chars=260, now_iso="2026-12-11T01:07:00Z")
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
        sync_pr_comments(self.root, [pr42, pr99], now_iso="2026-12-01T01:00:00Z")

        # Partial scope sync containing only PR #42 (thread resolved, issue comment dropped from last:50 window)
        pr42_updated = _make_pr(
            number=42,
            url="https://github.com/acme/app/pull/42",
            threads=[],
            issue_comments=[],
        )
        res = sync_pr_comments(self.root, [pr42_updated], now_iso="2026-12-01T02:00:00Z")
        self.assertEqual(res["resolved"], ["acme/app#42:thread:PRRT_42"])

        by_key = {c["key"]: c["status"] for c in list_pr_comments(self.root)}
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
        res2 = sync_pr_comments(self.root, [pr99_incomplete], now_iso="2026-12-01T03:00:00Z")
        self.assertEqual(res2["resolved"], [])
        by_key2 = {c["key"]: c["status"] for c in list_pr_comments(self.root)}
        self.assertEqual(by_key2["acme/app#99:thread:PRRT_99"], "pending")

    def test_summarize_radar_brief_and_full_show_active_details_after_delta(self):
        ingest_linear_items(
            self.root,
            [{"identifier": "ENG-50", "title": "Brief contract", "state": "In Progress", "priority": 2, "dueDate": None, "updatedAt": "2026-12-11T00:00:00Z", "url": "https://linear.app/acme/issue/ENG-50", "labels": []}],
            now_iso="2026-12-11T00:00:00Z",
        )
        pr = _make_pr(number=50, title="ENG-50 pr")
        refresh_radar(
            self.root,
            orca_collector=lambda: {"ok": True, "worktrees": [{"id": "wt-50", "path": self.root, "branchShort": "feat/50", "agents": [], "liveTerminalCount": 0}]},
            agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
            gh_collector=lambda: {"ok": True, "prs": [pr]},
            now_iso="2026-12-11T00:01:00Z",
        )

        # First delta records fingerprints, second delta shows no changes
        summarize_radar(self.root, mode="delta", now_iso="2026-12-11T00:02:00Z")
        d2 = summarize_radar(self.root, mode="delta", now_iso="2026-12-11T00:03:00Z")
        self.assertEqual(d2["totalChanged"], 0)
        self.assertIn("_No changes_", d2["markdown"])

        for mode in ("brief", "full"):
            summary = summarize_radar(self.root, mode=mode, now_iso="2026-12-11T00:04:00Z")
            self.assertEqual(summary["totalChanged"], 3)
            self.assertNotIn("_No changes_", summary["markdown"])
            self.assertIn("ENG-50", summary["markdown"])
            self.assertIn("feat/50", summary["markdown"])
            self.assertIn("acme/app#50", summary["markdown"])

    def test_ingest_linear_incremental_merge_terminal_removal_replace_and_fetched_at(self):
        cache_path = os.path.join(self.root, SECRETARY_DIR, RADAR_CACHE_FILE)

        r1 = ingest_linear_items(
            self.root,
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
            self.root,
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
            self.root,
            [{"identifier": "ENG-9", "title": "Fresh only", "state": "Todo"}],
            replace=True,
            now_iso="2026-12-11T03:00:00Z",
        )
        self.assertEqual([it["identifier"] for it in r3["items"]], ["ENG-9"])
        cache3, _ = load_json_safe(cache_path, dict)
        self.assertEqual(cache3["fetchedAt"], "2026-12-11T03:00:00Z")

    def test_ingest_linear_shape_validation_and_active_snapshot_replace(self):
        cache_path = os.path.join(self.root, SECRETARY_DIR, RADAR_CACHE_FILE)

        # Initial active snapshot with two issues
        r1 = ingest_linear_items(
            self.root,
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
            self.root,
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
                    ingest_linear_items(self.root, bad, replace=replace_flag, now_iso="2026-12-11T03:00:00Z")
                cache, _ = load_json_safe(cache_path, dict)
                self.assertEqual([it["identifier"] for it in cache["sources"]["linear"]["items"]], ["ENG-11", "ENG-12"])
                self.assertEqual([it["identifier"] for it in cache["linearIssues"]], ["ENG-11", "ENG-12"])

    def test_refresh_radar_orca_failure_preserves_cached_worktrees(self):
        wt_path = os.path.join(self.root, "wt-keep")
        os.makedirs(wt_path, exist_ok=True)
        refresh_radar(
            self.root,
            orca_collector=lambda: {
                "ok": True,
                "worktrees": [{"id": "wt-keep", "path": wt_path, "branchShort": "feat/keep", "agents": [], "liveTerminalCount": 0}],
            },
            agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
            gh_collector=lambda: {"ok": True, "prs": []},
            now_iso="2026-12-11T01:00:00Z",
        )

        # Second refresh fails on orca
        refresh_radar(
            self.root,
            orca_collector=lambda: {"ok": False, "worktrees": [], "warnings": ["orca unreachable"]},
            agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
            gh_collector=lambda: {"ok": True, "prs": []},
            now_iso="2026-12-11T01:05:00Z",
        )

        cache, _ = load_json_safe(os.path.join(self.root, SECRETARY_DIR, RADAR_CACHE_FILE), dict)
        self.assertFalse(cache["sources"]["orca"]["ok"])
        self.assertEqual([w["id"] for w in cache["worktrees"]], ["wt-keep"])
        self.assertEqual([w["id"] for w in cache["sources"]["orca"]["worktrees"]], ["wt-keep"])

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
                self.root,
                orca_collector=lambda: {
                    "ok": True,
                    "worktrees": [
                        {"id": "wt-1", "path": wt_a, "branchShort": "b1", "agents": [], "liveTerminalCount": 0},
                        {"id": "wt-2", "path": wt_b, "branchShort": "b2", "agents": [], "liveTerminalCount": 0},
                    ],
                },
                agy_collector=lambda: {"liveProcessesByCwd": {}, "conversations": [], "swarmsByRootId": {}},
                gh_collector=lambda: {"ok": True, "prs": []},
                now_iso="2026-12-11T02:00:00Z",
            )

        self.assertEqual(ref["employeeDeltas"], [])
        emps = {e["id"]: e for e in list_employees(self.root)}
        self.assertEqual(emps["E-001"]["status"], "needs_human")
        self.assertEqual(emps["E-002"]["status"], "done")


if __name__ == "__main__":
    unittest.main()
