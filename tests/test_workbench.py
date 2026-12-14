from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from unittest import mock

SCRIPTS_DIR = os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "scripts")
)
if SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, SCRIPTS_DIR)

import state_store  # noqa: E402
import workbench  # noqa: E402


class TestPluginManifest(unittest.TestCase):
    def test_plugin_json_strict_keys(self) -> None:
        manifest_path = os.path.abspath(
            os.path.join(os.path.dirname(__file__), "..", "plugin.json")
        )
        with open(manifest_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        self.assertEqual(set(data.keys()), {"name", "version", "description"})
        self.assertEqual(data["name"], "agy-secretary")
        self.assertEqual(data["version"], "0.1.0")
        self.assertTrue(isinstance(data["description"], str) and data["description"])


class TestStateStore(unittest.TestCase):
    def test_atomic_write_and_corrupt_backup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "state.json")
            state_store.atomic_write_json(target, {"a": 1, "b": "ok"})
            data, warns = state_store.load_json_safe(target, dict)
            self.assertEqual(data, {"a": 1, "b": "ok"})
            self.assertEqual(warns, [])

            with open(target, "w", encoding="utf-8") as fh:
                fh.write("{corrupt json")

            # Read-only default does NOT move/rename corrupt file
            recovered, warnings = state_store.load_json_safe(target, lambda: {"fresh": True})
            self.assertEqual(recovered, {"fresh": True})
            self.assertEqual(len(warnings), 1)
            self.assertIn("Corrupt JSON", warnings[0])
            self.assertTrue(os.path.exists(target))
            backups = [f for f in os.listdir(tmp) if f.startswith("state.json.corrupt.")]
            self.assertEqual(len(backups), 0)

            # Locked update passes backup_on_corrupt=True and backs up corrupt file
            updated, lock_warns = state_store.update_state_locked(
                target,
                os.path.join(tmp, ".lock"),
                lambda: {"fresh": True},
                lambda s: s,
            )
            self.assertEqual(updated, {"fresh": True})
            self.assertEqual(len(lock_warns), 1)
            self.assertIn("backed up", lock_warns[0])
            backups = [f for f in os.listdir(tmp) if f.startswith("state.json.corrupt.")]
            self.assertEqual(len(backups), 1)

    def test_load_json_safe_oserror_never_replaces_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = os.path.join(tmp, "state.json")
            state_store.atomic_write_json(target, {"ok": True})

            with mock.patch("builtins.open", side_effect=PermissionError("denied")):
                recovered, warnings = state_store.load_json_safe(
                    target, lambda: {"fallback": True}, backup_on_corrupt=True
                )
            self.assertEqual(recovered, {"fallback": True})
            self.assertEqual(len(warnings), 1)
            self.assertIn("Failed to read JSON", warnings[0])
            self.assertTrue(os.path.exists(target))
            backups = [f for f in os.listdir(tmp) if f.startswith("state.json.corrupt.")]
            self.assertEqual(len(backups), 0)

    def test_patrol_singleton_lock_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            lock_path = os.path.join(tmp, ".lock")
            with state_store.PatrolSingletonLock(lock_path) as lock1:
                self.assertTrue(lock1.acquired)
                with self.assertRaises(state_store.LockBusyError):
                    with state_store.PatrolSingletonLock(lock_path):
                        pass
                with state_store.PatrolSingletonLock(lock_path, raise_on_busy=False) as lock2:
                    self.assertFalse(lock2.acquired)

            with state_store.PatrolSingletonLock(lock_path) as lock3:
                self.assertTrue(lock3.acquired)

    def test_iso_time_helpers(self) -> None:
        iso = state_store.utc_now_iso(1700000000)
        self.assertEqual(iso, "2023-11-14T22:13:20Z")
        self.assertEqual(state_store.parse_iso_ts(iso), 1700000000.0)
        self.assertIsNone(state_store.parse_iso_ts("not-a-date"))


class TestWorkbenchD1Validation(unittest.TestCase):
    def test_rejects_business_git_repo_unless_forced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, ".git"))
            res = workbench.validate_workbench_dir(tmp)
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "business_repo_rejected")

            with self.assertRaises(workbench.WorkbenchValidationError) as ctx:
                workbench.init_workbench(tmp)
            self.assertEqual(ctx.exception.code, "business_repo_rejected")

            forced = workbench.init_workbench(tmp, allow_force=True)
            self.assertTrue(forced["ok"])
            self.assertTrue(os.path.isfile(os.path.join(tmp, ".secretary", "workbench.json")))

    def test_allows_ds_store_empty_dir_and_existing_workbench(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, ".DS_Store"), "w", encoding="utf-8") as fh:
                fh.write("x")
            res = workbench.validate_workbench_dir(tmp)
            self.assertTrue(res["ok"])
            self.assertEqual(res["code"], "empty_dir")

            init_res = workbench.init_workbench(tmp)
            self.assertTrue(init_res["ok"])
            self.assertEqual(init_res["views"], [])
            for sub in ("inbox", "notes", "recipes", "archive", ".secretary"):
                self.assertTrue(os.path.isdir(os.path.join(tmp, sub)))
            for view in workbench.RENDERED_VIEWS:
                self.assertFalse(os.path.exists(os.path.join(tmp, view)))

            res2 = workbench.validate_workbench_dir(tmp)
            self.assertTrue(res2["ok"])
            self.assertEqual(res2["code"], "existing_workbench")

            tidy_res = workbench.tidy_workbench(tmp)
            self.assertTrue(tidy_res["ok"])
            for view in workbench.RENDERED_VIEWS:
                self.assertTrue(os.path.isfile(os.path.join(tmp, view)))

    def test_rejects_non_empty_non_workbench_dir(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with open(os.path.join(tmp, "README.md"), "w", encoding="utf-8") as fh:
                fh.write("hello")
            res = workbench.validate_workbench_dir(tmp)
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "non_empty_dir_rejected")

    def test_rejects_subdir_inside_business_git_repo_unless_forced(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, ".git"))
            empty_sub = os.path.join(tmp, "apps", "empty_sub")
            os.makedirs(empty_sub)
            res = workbench.validate_workbench_dir(empty_sub)
            self.assertFalse(res["ok"])
            self.assertEqual(res["code"], "business_repo_rejected")

            # Also rejects non-existent nested dir under a git repo
            nested_new = os.path.join(tmp, "apps", "not_created_yet")
            res_new = workbench.validate_workbench_dir(nested_new)
            self.assertFalse(res_new["ok"])
            self.assertEqual(res_new["code"], "business_repo_rejected")

            # Allowed with allow_force=True; once initialized it validates as existing_workbench
            forced = workbench.init_workbench(empty_sub, allow_force=True)
            self.assertTrue(forced["ok"])
            self.assertEqual(forced["validation"]["code"], "forced_git_repo")
            after = workbench.validate_workbench_dir(empty_sub)
            self.assertTrue(after["ok"])
            self.assertEqual(after["code"], "existing_workbench")


class TestWorkbenchLedgerAndTidy(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        workbench.init_workbench(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_item_crud_and_terminal_state_wins(self) -> None:
        t1 = workbench.add_item(
            self.root, "todo", "Write spec", priority="urgent", now_iso="2026-12-01T00:00:00Z"
        )
        r1 = workbench.add_item(
            self.root,
            "reminder",
            "Check PR",
            due_at="2026-12-10T00:00:00Z",
            now_iso="2026-12-01T00:00:00Z",
        )
        self.assertEqual(t1["id"], "T-001")
        self.assertEqual(r1["id"], "R-001")

        closed = workbench.update_item(
            self.root, "T-001", status="done", now_iso="2026-12-02T00:00:00Z"
        )
        self.assertEqual(closed["status"], "done")
        self.assertEqual(closed["closedAt"], "2026-12-02T00:00:00Z")

        # Terminal-state-wins: attempting to set open without force_reopen keeps done
        kept = workbench.update_item(
            self.root, "T-001", status="open", now_iso="2026-12-03T00:00:00Z"
        )
        self.assertEqual(kept["status"], "done")
        self.assertEqual(kept["closedAt"], "2026-12-02T00:00:00Z")

        reopened = workbench.update_item(
            self.root,
            "T-001",
            status="open",
            force_reopen=True,
            now_iso="2026-12-04T00:00:00Z",
        )
        self.assertEqual(reopened["status"], "open")
        self.assertIsNone(reopened["closedAt"])

        open_only = workbench.list_items(self.root, include_closed=False)
        self.assertEqual(len(open_only), 2)

    def test_employee_crud_and_terminal_state_wins(self) -> None:
        e1 = workbench.upsert_employee(
            self.root,
            title="Fix auth bug",
            agent="codex",
            repo="org/app",
            worktree_id="wt-1",
            branch="fix/auth",
            status="working",
            now_iso="2026-12-01T00:00:00Z",
        )
        self.assertEqual(e1["id"], "E-001")

        # Match by worktree_id and mark done
        e1_done = workbench.upsert_employee(
            self.root,
            worktree_id="wt-1",
            status="done",
            last_progress="Merged",
            now_iso="2026-12-02T00:00:00Z",
        )
        self.assertEqual(e1_done["id"], "E-001")
        self.assertEqual(e1_done["status"], "done")

        # Terminal-state-wins
        e1_stale = workbench.upsert_employee(
            self.root,
            emp_id="E-001",
            status="working",
            now_iso="2026-12-03T00:00:00Z",
        )
        self.assertEqual(e1_stale["status"], "done")

    def test_employee_redispatch_on_terminal_worktree_allocates_new_id(self) -> None:
        e1 = workbench.upsert_employee(
            self.root,
            title="Task 1",
            agent="codex",
            worktree_id="wt-1",
            orca_address="term_1",
            status="done",
            last_progress="PR merged",
            now_iso="2026-12-01T00:00:00Z",
        )
        self.assertEqual(e1["id"], "E-001")

        # Re-dispatching to the same worktree/orcaAddress with emp_id=None skips terminal E-001
        e2 = workbench.upsert_employee(
            self.root,
            title="Task 2",
            agent="claude",
            worktree_id="wt-1",
            orca_address="term_1",
            status="planned",
            now_iso="2026-12-02T00:00:00Z",
        )
        self.assertEqual(e2["id"], "E-002")
        self.assertEqual(e2["status"], "planned")
        self.assertEqual(e2["title"], "Task 2")

        all_emps = {e["id"]: e for e in workbench.list_employees(self.root)}
        self.assertEqual(set(all_emps.keys()), {"E-001", "E-002"})
        self.assertEqual(all_emps["E-001"]["status"], "done")
        self.assertEqual(all_emps["E-001"]["title"], "Task 1")
        self.assertEqual(all_emps["E-001"]["lastProgress"], "PR merged")

    def test_config_update_and_inbox_archive(self) -> None:
        cfg = workbench.update_workbench_config(
            self.root, {"capabilities": {"linear": False}, "archiveAfterDays": 7}
        )
        self.assertEqual(cfg["schemaVersion"], 2)
        self.assertFalse(cfg["capabilities"]["linear"])
        self.assertTrue(cfg["capabilities"]["rex"])
        self.assertNotIn("orca", cfg["capabilities"])
        self.assertEqual(cfg["archiveAfterDays"], 7)

        inbox_file = os.path.join(self.root, "inbox", "note.md")
        with open(inbox_file, "w", encoding="utf-8") as fh:
            fh.write("raw note")
        moved = workbench.archive_inbox_file(self.root, "note.md", dest_subdir="notes")
        self.assertTrue(moved["ok"])
        self.assertFalse(os.path.exists(inbox_file))
        self.assertTrue(os.path.isfile(os.path.join(self.root, "notes", "note.md")))

        with self.assertRaises(FileNotFoundError):
            workbench.archive_inbox_file(self.root, "../DASHBOARD.md")

    def test_archive_inbox_file_prevents_overwrite_and_symlink_escape(self) -> None:
        # 1. Refuse silent overwrite and preserve source
        dest_file = os.path.join(self.root, "notes", "dup.md")
        with open(dest_file, "w", encoding="utf-8") as fh:
            fh.write("existing content")
        inbox_file = os.path.join(self.root, "inbox", "dup.md")
        with open(inbox_file, "w", encoding="utf-8") as fh:
            fh.write("new content")

        with self.assertRaises(FileExistsError):
            workbench.archive_inbox_file(self.root, "dup.md", dest_subdir="notes")
        self.assertTrue(os.path.isfile(inbox_file))
        with open(dest_file, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "existing content")

        # 2. Reject source symlink escaping workbenchRoot
        with tempfile.TemporaryDirectory() as outside:
            secret = os.path.join(outside, "secret.txt")
            with open(secret, "w", encoding="utf-8") as fh:
                fh.write("outside")
            escape_link = os.path.join(self.root, "inbox", "escape.txt")
            os.symlink(secret, escape_link)
            with self.assertRaises(ValueError):
                workbench.archive_inbox_file(self.root, "escape.txt", dest_subdir="archive")
            self.assertTrue(os.path.isfile(secret))

            # 3. Reject destination subdir symlink escaping workbenchRoot
            escape_recipes = os.path.join(self.root, "recipes")
            os.rmdir(escape_recipes)
            os.symlink(outside, escape_recipes)
            src2 = os.path.join(self.root, "inbox", "legit.md")
            with open(src2, "w", encoding="utf-8") as fh:
                fh.write("legit")
            with self.assertRaises(ValueError):
                workbench.archive_inbox_file(self.root, "legit.md", dest_subdir="recipes")
            self.assertTrue(os.path.isfile(src2))

    def test_tidy_archive_failure_does_not_prune_ledger(self) -> None:
        old_item = workbench.add_item(
            self.root, "todo", "Aged item", status="done", now_iso="2026-12-01T00:00:00Z"
        )
        with mock.patch.object(
            workbench, "_append_archive_markdown", side_effect=OSError("disk full")
        ):
            with self.assertRaises(OSError):
                workbench.tidy_workbench(
                    self.root, now_iso="2026-12-20T00:00:00Z"
                )

        remaining_ids = {i["id"] for i in workbench.list_items(self.root)}
        self.assertIn(old_item["id"], remaining_ids)
        ledger, _ = state_store.load_json_safe(
            os.path.join(self.root, ".secretary", workbench.LEDGER_FILE), dict
        )
        self.assertIsNone(ledger.get("lastTidyAt"))
        self.assertNotIn("lastTidyMode", ledger)

    def test_tidy_archiving_deterministic_views_and_idempotency(self) -> None:
        # Old closed item (> 14 days before 2026-12-20)
        old_item = workbench.add_item(
            self.root, "todo", "Old task", status="done", now_iso="2026-12-01T00:00:00Z"
        )
        # Recent closed item (< 14 days)
        recent_item = workbench.add_item(
            self.root, "followup", "Recent task", status="canceled", now_iso="2026-12-15T00:00:00Z"
        )
        # Due reminder + open decision (Needs Human)
        workbench.add_item(
            self.root,
            "reminder",
            "Pay invoice",
            priority="urgent",
            due_at="2026-12-19T12:00:00Z",
            now_iso="2026-12-10T00:00:00Z",
        )
        workbench.add_item(
            self.root, "decision", "Approve release?", now_iso="2026-12-18T00:00:00Z"
        )
        workbench.upsert_employee(
            self.root,
            title="Investigate CI",
            agent="claude",
            status="needs_human",
            last_progress="Needs API key",
            now_iso="2026-12-18T00:00:00Z",
        )
        with open(os.path.join(self.root, "inbox", "todo.txt"), "w", encoding="utf-8") as fh:
            fh.write("inbox item")

        # Write optional radar_cache.json & pr_comments.json
        state_store.atomic_write_json(
            os.path.join(self.root, ".secretary", workbench.RADAR_CACHE_FILE),
            {"prs": [{"number": 42}], "linearIssues": [{"id": "ENG-1"}]},
        )
        state_store.atomic_write_json(
            os.path.join(self.root, ".secretary", workbench.PR_COMMENTS_FILE),
            {"items": [{"key": "k1"}], "needsHuman": [{"summary": "Resolve conflict"}]},
        )

        res1 = workbench.tidy_workbench(
            self.root, now_iso="2026-12-20T00:00:00Z"
        )
        self.assertTrue(res1["ok"])
        self.assertNotIn("mode", res1)
        self.assertEqual(res1["archivedCount"], 1)
        self.assertEqual(res1["archiveFile"], os.path.join("archive", "2026-12", "ledger-archive.md"))
        self.assertEqual(res1["dueReminders"], ["R-001"])
        self.assertEqual(res1["unprocessedInbox"], ["todo.txt"])
        self.assertEqual(res1["needsHumanCount"], 2)

        # Old item pruned, recent item kept
        remaining_ids = {i["id"] for i in workbench.list_items(self.root)}
        self.assertNotIn(old_item["id"], remaining_ids)
        self.assertIn(recent_item["id"], remaining_ids)

        archive_md_path = os.path.join(self.root, "archive", "2026-12", "ledger-archive.md")
        with open(archive_md_path, "r", encoding="utf-8") as fh:
            archive_text_1 = fh.read()
        self.assertIn(old_item["id"], archive_text_1)

        with open(os.path.join(self.root, "DASHBOARD.md"), "r", encoding="utf-8") as fh:
            dash_1 = fh.read()
        self.assertIn("1 PR(s), 1 Linear issue(s)", dash_1)
        self.assertIn("PR comments cache: 1 item(s)", dash_1)
        # Needs Human unified at the bottom
        self.assertGreater(dash_1.index("## Needs Human"), dash_1.index("## External Radar"))
        self.assertIn("Approve release?", dash_1)
        self.assertIn("Investigate CI", dash_1)

        with open(os.path.join(self.root, "TASKS.md"), "r", encoding="utf-8") as fh:
            tasks_1 = fh.read()
        with open(os.path.join(self.root, "EMPLOYEES.md"), "r", encoding="utf-8") as fh:
            emps_1 = fh.read()

        # Idempotency check: second tidy produces identical views and no duplicate archive
        res2 = workbench.tidy_workbench(
            self.root, now_iso="2026-12-20T00:05:00Z"
        )
        self.assertEqual(res2["archivedCount"], 0)
        with open(archive_md_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), archive_text_1)
        with open(os.path.join(self.root, "DASHBOARD.md"), "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), dash_1)
        with open(os.path.join(self.root, "TASKS.md"), "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), tasks_1)
        with open(os.path.join(self.root, "EMPLOYEES.md"), "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), emps_1)


class TestWorkbenchContextAndConfig(unittest.TestCase):
    def test_resolve_default_state_dir_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            custom_sec = os.path.join(tmp, "custom-sec")
            plugin_data = os.path.join(tmp, "plugin-data")
            fake_home = os.path.join(tmp, "home")

            with mock.patch.dict(
                os.environ,
                {
                    "AGY_SECRETARY_STATE_DIR": custom_sec,
                    "PLUGIN_DATA": plugin_data,
                    "HOME": fake_home,
                },
                clear=False,
            ):
                self.assertEqual(
                    state_store.resolve_default_state_dir(), os.path.abspath(custom_sec)
                )

            with mock.patch.dict(
                os.environ,
                {
                    "AGY_SECRETARY_STATE_DIR": "   ",
                    "PLUGIN_DATA": plugin_data,
                    "HOME": fake_home,
                },
                clear=False,
            ):
                self.assertEqual(
                    state_store.resolve_default_state_dir(),
                    os.path.abspath(os.path.join(plugin_data, "state")),
                )

            with mock.patch.dict(
                os.environ,
                {
                    "AGY_SECRETARY_STATE_DIR": "",
                    "PLUGIN_DATA": "",
                    "HOME": fake_home,
                },
                clear=False,
            ):
                self.assertEqual(
                    state_store.resolve_default_state_dir(),
                    os.path.abspath(os.path.join(fake_home, ".local", "state", "agy-secretary")),
                )

    def test_resolve_workbench_initialized_vs_lightweight_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wb_dir = os.path.join(tmp, "wb")
            workbench.init_workbench(wb_dir)
            ctx_wb = workbench.resolve_workbench(workbench_arg=wb_dir)
            self.assertTrue(ctx_wb.has_workbench)
            self.assertEqual(ctx_wb.root, os.path.abspath(wb_dir))
            self.assertEqual(
                ctx_wb.state_dir, os.path.join(os.path.abspath(wb_dir), ".secretary")
            )
            self.assertEqual(ctx_wb.cwd, os.path.abspath(wb_dir))
            self.assertEqual(workbench.require_workbench(ctx_wb), os.path.abspath(wb_dir))

            repo_dir = os.path.join(tmp, "business-repo")
            os.makedirs(os.path.join(repo_dir, ".git"))
            sec_state_dir = os.path.join(tmp, "light-state")
            with mock.patch.dict(
                os.environ, {"AGY_SECRETARY_STATE_DIR": sec_state_dir}, clear=False
            ):
                ctx_repo = workbench.resolve_workbench(cwd=repo_dir)

            self.assertFalse(ctx_repo.has_workbench)
            self.assertIsNone(ctx_repo.root)
            self.assertEqual(ctx_repo.state_dir, os.path.abspath(sec_state_dir))
            self.assertEqual(ctx_repo.cwd, os.path.abspath(repo_dir))
            # Zero pollution: neither .secretary nor state_dir is created
            self.assertFalse(os.path.exists(os.path.join(repo_dir, ".secretary")))
            self.assertFalse(os.path.exists(sec_state_dir))

            with self.assertRaises(workbench.WorkbenchValidationError) as exc_ctx:
                workbench.require_workbench(ctx_repo)
            self.assertEqual(exc_ctx.exception.code, "workbench_not_initialized")

    def test_default_workbench_config_simplified_cooldowns(self) -> None:
        cfg = workbench.default_workbench_config()
        self.assertEqual(cfg["cooldowns"], {"urgentReminderMinutes": 60})

    def test_default_workbench_config_v2_schema(self) -> None:
        cfg = workbench.default_workbench_config()
        self.assertEqual(
            cfg,
            {
                "schemaVersion": 2,
                "capabilities": {
                    "rex": True,
                    "github": True,
                    "linear": True,
                    "prComments": True,
                    "mailbox": True,
                },
                "rex": {
                    "defaultSession": None,
                    "fallbackWakeOnIdle": False,
                    "agyArgs": [],
                },
                "git": {
                    "repoRoots": [],
                    "repos": [],
                    "worktreeBaseDir": None,
                },
                "cooldowns": {"urgentReminderMinutes": 60},
                "archiveAfterDays": 14,
                "linear": {"team": None, "project": None, "limit": 20},
            },
        )

    def test_load_workbench_config_v1_compat_preserves_orca_false_and_custom_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            workbench.init_workbench(tmp)
            cfg_path = os.path.join(tmp, ".secretary", workbench.WORKBENCH_CONFIG)
            v1_cfg = {
                "schemaVersion": 1,
                "capabilities": {
                    "orca": False,
                    "github": True,
                    "linear": False,
                    "prComments": True,
                },
                "cooldowns": {"urgentReminderMinutes": 30},
                "archiveAfterDays": 10,
                "customSection": {"keepMe": [1, 2, 3]},
            }
            state_store.atomic_write_json(cfg_path, v1_cfg)

            loaded = workbench.load_workbench_config(tmp)
            self.assertFalse(loaded["capabilities"]["rex"])
            self.assertTrue(loaded["capabilities"]["github"])
            self.assertFalse(loaded["capabilities"]["linear"])
            self.assertTrue(loaded["capabilities"]["prComments"])
            self.assertTrue(loaded["capabilities"]["mailbox"])
            self.assertEqual(
                loaded["rex"],
                {"defaultSession": None, "fallbackWakeOnIdle": False, "agyArgs": []},
            )
            self.assertEqual(
                loaded["git"],
                {"repoRoots": [], "repos": [], "worktreeBaseDir": None},
            )
            self.assertEqual(loaded["cooldowns"], {"urgentReminderMinutes": 30})
            self.assertEqual(loaded["archiveAfterDays"], 10)
            self.assertEqual(loaded["customSection"], {"keepMe": [1, 2, 3]})

    def test_update_workbench_config_v2_fields_canonical_paths_and_orca_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wb_dir = os.path.join(tmp, "wb")
            workbench.init_workbench(wb_dir)
            cfg_path = os.path.join(wb_dir, ".secretary", workbench.WORKBENCH_CONFIG)

            # Start from a v1 config containing legacy capabilities.orca
            state_store.atomic_write_json(
                cfg_path,
                {
                    "schemaVersion": 1,
                    "capabilities": {"orca": False, "github": True},
                    "customTag": "preserved",
                },
            )

            real_root_dir = os.path.join(tmp, "repos_root")
            real_repo_dir = os.path.join(tmp, "repo_a")
            real_wt_base = os.path.join(tmp, "wt_base")
            os.makedirs(real_root_dir)
            os.makedirs(real_repo_dir)
            os.makedirs(real_wt_base)
            link_root_dir = os.path.join(tmp, "repos_root_link")
            os.symlink(real_root_dir, link_root_dir)

            # 1. Deprecated orca alias maps to rex, emits warning, upgrades to v2, cleans up orca
            updated = workbench.update_workbench_config(
                wb_dir,
                capabilities={"orca": True, "mailbox": False},
                rex_session="secretary-main",
                rex_fallback_wake=True,
                agy_args=["--model", "flash"],
                add_repo_root=[real_root_dir, link_root_dir],
                add_repo=[real_repo_dir, real_repo_dir],
                worktree_base_dir=real_wt_base,
            )
            self.assertEqual(updated["schemaVersion"], 2)
            self.assertTrue(updated["capabilities"]["rex"])
            self.assertFalse(updated["capabilities"]["mailbox"])
            self.assertNotIn("orca", updated["capabilities"])
            self.assertTrue(
                any("orca" in w.lower() and "rex" in w.lower() for w in updated["warnings"])
            )
            self.assertEqual(updated["rex"]["defaultSession"], "secretary-main")
            self.assertTrue(updated["rex"]["fallbackWakeOnIdle"])
            self.assertEqual(updated["rex"]["agyArgs"], ["--model", "flash"])
            self.assertEqual(updated["git"]["repoRoots"], [os.path.realpath(real_root_dir)])
            self.assertEqual(updated["git"]["repos"], [os.path.realpath(real_repo_dir)])
            self.assertEqual(updated["git"]["worktreeBaseDir"], os.path.realpath(real_wt_base))
            self.assertEqual(updated["customTag"], "preserved")

            # Disk file has schemaVersion=2, no capabilities.orca, and no warnings field
            on_disk, _ = state_store.load_json_safe(cfg_path, dict)
            self.assertEqual(on_disk["schemaVersion"], 2)
            self.assertNotIn("orca", on_disk["capabilities"])
            self.assertNotIn("warnings", on_disk)

            # 2. Clear rex_session & worktree_base_dir with empty string; remove paths via symlink
            cleared = workbench.update_workbench_config(
                wb_dir,
                rex_session="",
                worktree_base_dir="",
                remove_repo_root=link_root_dir,
                remove_repo=real_repo_dir,
            )
            self.assertIsNone(cleared["rex"]["defaultSession"])
            self.assertIsNone(cleared["git"]["worktreeBaseDir"])
            self.assertEqual(cleared["git"]["repoRoots"], [])
            self.assertEqual(cleared["git"]["repos"], [])
            self.assertEqual(cleared["warnings"], [])


class TestEmployeeRexMailboxAndMarkdown(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        workbench.init_workbench(self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_employee_rex_mailbox_fields_and_matching_priority(self) -> None:
        e1 = workbench.upsert_employee(
            self.root,
            title="Rex worker",
            agent="antigravity",
            repo="org/app",
            worktree_path="/tmp/wt-alpha",
            worktree_id="wt-alpha",
            rex_block_id="blk_100",
            rex_session="dev",
            rex_window_id="win_1",
            mail_address="addr-0123456789abcdef",
            mail_generation="gen-1",
            conversation_id="conv-abc",
            status="working",
            now_iso="2026-12-01T00:00:00Z",
        )
        self.assertEqual(e1["id"], "E-001")
        self.assertIsNone(e1["orcaAddress"])
        self.assertEqual(e1["rexBlockId"], "blk_100")
        self.assertEqual(e1["rexSession"], "dev")
        self.assertEqual(e1["rexWindowId"], "win_1")
        self.assertEqual(e1["mailAddress"], "addr-0123456789abcdef")
        self.assertEqual(e1["mailGeneration"], "gen-1")
        self.assertEqual(e1["conversationId"], "conv-abc")

        e2 = workbench.upsert_employee(
            self.root,
            title="Second worker",
            agent="codex",
            worktree_path="/tmp/wt-beta",
            rex_block_id="blk_200",
            mail_address="addr-9999999999999999",
            status="working",
            now_iso="2026-12-01T00:01:00Z",
        )
        self.assertEqual(e2["id"], "E-002")

        # mail_address takes precedence over rex_block_id
        matched_by_mail = workbench.upsert_employee(
            self.root,
            mail_address="addr-0123456789abcdef",
            rex_block_id="blk_200",
            last_progress="Matched by mail",
            now_iso="2026-12-01T00:02:00Z",
        )
        self.assertEqual(matched_by_mail["id"], "E-001")
        self.assertEqual(matched_by_mail["lastProgress"], "Matched by mail")

        # rex_block_id matches E-001 now (since rexBlockId updated to blk_200? Wait: check distinct)
        e3 = workbench.upsert_employee(
            self.root,
            title="Third worker",
            agent="claude",
            rex_block_id="blk_300",
            worktree_path="/tmp/wt-gamma",
            status="working",
            now_iso="2026-12-01T00:03:00Z",
        )
        self.assertEqual(e3["id"], "E-003")

        matched_by_rex = workbench.upsert_employee(
            self.root,
            rex_block_id="blk_300",
            worktree_path="/tmp/wt-beta",
            last_progress="Matched by rexBlockId",
            now_iso="2026-12-01T00:04:00Z",
        )
        self.assertEqual(matched_by_rex["id"], "E-003")

        # worktree_path matches active employee when mail/rex not given
        matched_by_wt_path = workbench.upsert_employee(
            self.root,
            worktree_path="/tmp/wt-beta",
            last_progress="Matched by worktreePath",
            now_iso="2026-12-01T00:05:00Z",
        )
        self.assertEqual(matched_by_wt_path["id"], "E-002")

        # Terminal record is skipped for mail_address matching, allocating a new ID
        workbench.upsert_employee(
            self.root, emp_id="E-003", status="done", now_iso="2026-12-01T00:06:00Z"
        )
        e4 = workbench.upsert_employee(
            self.root,
            title="New on blk_300",
            rex_block_id="blk_300",
            status="planned",
            now_iso="2026-12-01T00:07:00Z",
        )
        self.assertEqual(e4["id"], "E-004")

    def test_render_employees_and_dashboard_markdown_rex_orca_and_mail(self) -> None:
        employees = [
            {
                "id": "E-001",
                "title": "Rex Task",
                "agent": "antigravity",
                "branch": "feat/rex",
                "rexBlockId": "blk_42",
                "orcaAddress": "term_legacy",
                "mailAddress": "abcdef0123456789xyz",
                "status": "working",
                "lastProgress": "Coding",
            },
            {
                "id": "E-002",
                "title": "Legacy Orca Task",
                "agent": "codex",
                "orcaAddress": "term_99",
                "status": "waiting_review",
                "lastProgress": "PR open",
            },
        ]

        emp_md = workbench.render_employees_markdown(employees)
        self.assertIn("`blk_42`", emp_md)
        self.assertNotIn("`term_legacy`", emp_md)
        self.assertIn("mail:`abcdef012345`", emp_md)
        self.assertNotIn("abcdef0123456789xyz", emp_md)
        self.assertIn("`term_99`", emp_md)

        dash_md = workbench.render_dashboard_markdown(employees=employees)
        self.assertIn("`blk_42`", dash_md)
        self.assertNotIn("`term_legacy`", dash_md)
        self.assertIn("mail:`abcdef012345`", dash_md)
        self.assertIn("`term_99`", dash_md)


if __name__ == "__main__":
    unittest.main()
