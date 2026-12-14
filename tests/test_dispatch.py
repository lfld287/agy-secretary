from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from unittest import mock

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_SCRIPTS = os.path.join(_ROOT, "scripts")
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import dispatch_briefs as db  # noqa: E402
import employee_dispatch as ed  # noqa: E402
import mailbox as mb  # noqa: E402
import pr_comments as pc  # noqa: E402
import workbench as wb  # noqa: E402


def _sample_pr(
    *,
    repo: str = "owner/repo",
    number: int = 42,
    branch: str = "feat/auth",
    mergeable: str = "MERGEABLE",
    merge_state: str = "CLEAN",
    required_checks: list[dict[str, str]] | None = None,
) -> dict[str, object]:
    return {
        "repository": repo,
        "number": number,
        "title": f"PR #{number} title",
        "url": f"https://github.com/{repo}/pull/{number}",
        "author": "alice",
        "headRefName": branch,
        "baseRefName": "main",
        "headRefOid": "abc1234",
        "isDraft": False,
        "mergeable": mergeable,
        "mergeStateStatus": merge_state,
        "requiredChecks": required_checks,
        "reviewThreads": [
            {
                "id": "PRRT_1",
                "isResolved": False,
                "path": "src/app.py",
                "line": 12,
                "comments": [
                    {
                        "id": "PRRC_1",
                        "body": "Please handle None here. SECRET_COMMENT_SENTINEL_999",
                        "author": {"login": "bob"},
                        "updatedAt": "2026-01-02T00:00:00Z",
                    }
                ],
            }
        ],
        "issueComments": [],
    }


def _fake_bin_resolver(name: str) -> str:
    return f"/usr/local/bin/{name}"


class TestNoOrcaInEmployeeDispatch(unittest.TestCase):
    def test_source_file_contains_zero_orca_imports_or_cli_calls(self) -> None:
        src_path = os.path.join(_SCRIPTS, "employee_dispatch.py")
        with open(src_path, "r", encoding="utf-8") as fh:
            content = fh.read()
        self.assertNotIn("orca_runtime", content)
        self.assertNotIn('"orca"', content)
        self.assertNotIn("'orca'", content)


class TestRoutingStateMachine(unittest.TestCase):
    def test_needs_human_gates(self) -> None:
        self.assertEqual(
            ed.select_worktree_dispatch_target({"id": "w1", "path": "/tmp/w1"}, {}, link_mismatch=True),
            ("needs_human", "link_mismatch"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target(None, {}),
            ("needs_human", "missing_worktree"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target({"id": "w1", "path": "/tmp/w1.git", "isBare": True}, {}),
            ("needs_human", "bare_worktree_not_allowed"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target({"id": "w1", "path": "/tmp/w1", "isArchived": True}, {}),
            ("needs_human", "worktree_archived"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target({"id": "w1", "path": "/tmp/w1", "isMainWorktree": True}, {}),
            ("needs_human", "main_worktree_not_allowed"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target(
                {"id": "w1", "path": "/tmp/w1"},
                {"agentStatus": "blocked", "blockedKind": "permission", "blockedMsg": "needs approval"},
            ),
            ("needs_human", "agent_blocked"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target(
                {"id": "w1", "path": "/tmp/w1"},
                {"agentStatus": "error", "blockedKind": "crash", "blockedMsg": "fatal"},
            ),
            ("needs_human", "agent_blocked"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target(
                {"id": "w1", "path": "/tmp/w1"},
                {"unaddressableLiveAgy": True, "agentStatus": "waiting"},
            ),
            ("needs_human", "unaddressable_live_agy"),
        )

    def test_skip_busy_and_queue_if_busy(self) -> None:
        wt = {"id": "w1", "path": "/tmp/w1", "directoryIdentity": "1:100"}
        ep = {
            "address": "a" * 64,
            "status": "registered",
            "agent": "antigravity",
            "worktreePath": "/tmp/w1",
            "directoryIdentity": "1:100",
        }
        self.assertEqual(
            ed.select_worktree_dispatch_target(wt, {"agentStatus": "working"}, mailbox_endpoint=ep),
            ("skip_busy", "agent_working"),
        )
        self.assertEqual(
            ed.select_worktree_dispatch_target(wt, {"agentStatus": "unknown"}, mailbox_endpoint=ep),
            ("skip_busy", "agent_unknown"),
        )
        # queue_if_busy=True with valid registered agy endpoint -> mailbox_queue
        self.assertEqual(
            ed.select_worktree_dispatch_target(
                wt,
                {"agentStatus": "working"},
                agent="antigravity",
                mailbox_endpoint=ep,
                queue_if_busy=True,
            ),
            ("mailbox_queue", "a" * 64),
        )
        # queue_if_busy=True without endpoint still skips busy
        self.assertEqual(
            ed.select_worktree_dispatch_target(
                wt,
                {"agentStatus": "working"},
                agent="antigravity",
                mailbox_endpoint=None,
                queue_if_busy=True,
            ),
            ("skip_busy", "agent_working"),
        )

    def test_mailbox_send_reuse_requires_directory_identity_match(self) -> None:
        wt = {"id": "w1", "path": "/tmp/w1", "directoryIdentity": "1:100"}
        ep_ok = {
            "address": "b" * 64,
            "status": "registered",
            "agent": "antigravity",
            "worktreePath": "/tmp/w1",
            "directoryIdentity": "1:100",
        }
        ep_replaced = {
            "address": "c" * 64,
            "status": "registered",
            "agent": "antigravity",
            "worktreePath": "/tmp/w1",
            "directoryIdentity": "1:999",
        }
        self.assertEqual(
            ed.select_worktree_dispatch_target(wt, {"agentStatus": "waiting"}, agent="agy", mailbox_endpoint=ep_ok),
            ("mailbox_send", "b" * 64),
        )
        # codex never reuses agy mailbox
        self.assertEqual(
            ed.select_worktree_dispatch_target(wt, {"agentStatus": "waiting"}, agent="codex", mailbox_endpoint=ep_ok),
            ("rex_launch", "id:w1"),
        )
        # directoryIdentity mismatch falls back to rex_launch
        self.assertEqual(
            ed.select_worktree_dispatch_target(wt, {"agentStatus": "waiting"}, agent="antigravity", mailbox_endpoint=ep_replaced),
            ("rex_launch", "id:w1"),
        )


class TestRexMailboxDispatchEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = os.path.join(self.tmp.name, "workbench")
        wb.init_workbench(self.root)
        self.ctx = wb.resolve_workbench(self.root)

        self.wt_main_dir = os.path.join(self.tmp.name, "repo_main")
        self.wt_42_dir = os.path.join(self.tmp.name, "wt_42")
        self.wt_new_dir = os.path.join(self.tmp.name, "wt_new")
        for d in (self.wt_main_dir, self.wt_42_dir, self.wt_new_dir):
            os.makedirs(d, exist_ok=True)

        self.git_state = {
            "ok": True,
            "repos": [
                {
                    "id": "repo_1",
                    "name": "repo",
                    "path": self.wt_main_dir,
                    "defaultBranch": "main",
                    "githubRepo": "owner/repo",
                    "remotes": ["owner/repo"],
                }
            ],
            "worktrees": [
                {
                    "id": "wt-main",
                    "name": "repo_main",
                    "path": self.wt_main_dir,
                    "branchShort": "main",
                    "repoId": "repo_1",
                    "githubRepo": "owner/repo",
                    "remotes": ["owner/repo"],
                    "isMainWorktree": True,
                    "isArchived": False,
                    "directoryIdentity": ed._directory_identity_safe(self.wt_main_dir),
                },
                {
                    "id": "wt-42",
                    "name": "feat-auth",
                    "path": self.wt_42_dir,
                    "branchShort": "feat/auth",
                    "repoId": "repo_1",
                    "githubRepo": "owner/repo",
                    "remotes": ["owner/repo"],
                    "isMainWorktree": False,
                    "isArchived": False,
                    "linkedPR": {"number": 42, "repo": "owner/repo"},
                    "directoryIdentity": ed._directory_identity_safe(self.wt_42_dir),
                },
                {
                    "id": "wt-unlinked",
                    "name": "feat-new",
                    "path": self.wt_new_dir,
                    "branchShort": "feat/new",
                    "repoId": "repo_1",
                    "githubRepo": "owner/repo",
                    "remotes": ["owner/repo"],
                    "isMainWorktree": False,
                    "isArchived": False,
                    "directoryIdentity": ed._directory_identity_safe(self.wt_new_dir),
                },
            ],
            "warnings": [],
        }
        self.rex_state = {
            "ok": True,
            "sessions": [],
            "blocks": [],
            "failedSessions": [],
            "partialFailure": False,
            "warnings": [],
        }
        self.agy_state = {
            "liveProcessesByCwd": {},
            "conversations": [],
            "swarmsByRootId": {},
            "warnings": [],
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_dry_run_zero_side_effects(self) -> None:
        launcher = mock.Mock()
        waker = mock.Mock()
        creator = mock.Mock()

        res = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Fix auth",
            instruction="Fix login bug",
            agent="antigravity",
            worktree="id:wt-42",
            dry_run=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            rex_launcher=launcher,
            rex_waker=waker,
            worktree_creator=creator,
            binary_resolver=_fake_bin_resolver,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "dry_run")
        self.assertEqual(res["exitCode"], ed.EXIT_OK)
        self.assertEqual(res["route"], {"mode": "rex_launch", "target": "id:wt-42"})
        self.assertEqual(res["grants"], {"edit": False, "commit": False, "push": False, "githubWrite": False})
        self.assertEqual(res["target"]["worktreeId"], "wt-42")
        self.assertIn("bootstrapPrompt", res["preview"])
        launcher.assert_not_called()
        waker.assert_not_called()
        creator.assert_not_called()
        self.assertEqual(wb.list_employees(self.root), [])
        self.assertFalse(os.path.exists(os.path.join(self.ctx.state_dir, "mailbox")))

    def test_agy_first_launch_register_send_rex_run_no_body_in_argv(self) -> None:
        captured: list[tuple[str, list[str], dict[str, object]]] = []

        def fake_launcher(cwd: str, argv: list[str], **kwargs: object) -> dict[str, object]:
            captured.append((cwd, argv, kwargs))
            return {
                "ok": True,
                "blockId": "blk_101",
                "windowId": "win_1",
                "revision": 1,
                "cwd": cwd,
                "commandRedacted": ["rex", "run", "--", "<redacted>"],
                "error": None,
            }

        sentinel = "TOP_SECRET_TASK_BODY_SENTINEL_777"
        res = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Inspect parser",
            instruction=f"Please analyze {sentinel}",
            agent="agy",  # alias normalized to antigravity
            worktree="id:wt-42",
            rex_session="sess_main",
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            rex_launcher=fake_launcher,
            binary_resolver=_fake_bin_resolver,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["status"], "dispatched")
        self.assertEqual(res["exitCode"], ed.EXIT_OK)
        self.assertEqual(res["deliveryMode"], "rex_launch_mailbox")
        self.assertEqual(res["rex"]["blockId"], "blk_101")
        self.assertEqual(len(captured), 1)

        launch_cwd, launch_argv, launch_kwargs = captured[0]
        self.assertEqual(os.path.realpath(launch_cwd), os.path.realpath(self.wt_42_dir))
        self.assertEqual(launch_kwargs.get("session"), "sess_main")
        joined_argv = " ".join(launch_argv)
        # Task body sentinel MUST NOT appear in launch argv
        self.assertNotIn(sentinel, joined_argv)
        self.assertIn("skills/secretary/references/employee.md", joined_argv)
        self.assertNotIn("skills/employee/SKILL.md", joined_argv)
        self.assertIn("mail claim", joined_argv)
        self.assertIn("/usr/bin/env", launch_argv)
        self.assertIn("-u", launch_argv)
        self.assertIn("ANTIGRAVITY_CONVERSATION_ID", launch_argv)

        # Returned JSON must not leak generation token plaintext
        raw_json = json.dumps(res)
        emps = wb.list_employees(self.root)
        self.assertEqual(len(emps), 1)
        self.assertEqual(emps[0]["status"], "dispatched")
        self.assertEqual(emps[0]["rexBlockId"], "blk_101")
        self.assertEqual(emps[0]["rexSession"], "sess_main")
        self.assertEqual(emps[0]["rexWindowId"], "win_1")
        self.assertTrue(emps[0]["mailAddress"])
        self.assertTrue(emps[0]["mailGeneration"])
        self.assertNotIn(emps[0]["mailGeneration"], raw_json)

        # Verify endpoint updated with rexBlockId and message is claimable with sentinel + grants
        eps = mb.list_endpoints(self.ctx.state_dir)
        self.assertEqual(len(eps), 1)
        self.assertEqual(eps[0]["rexBlockId"], "blk_101")
        emp_env = {
            mb.ENV_ROOT: os.path.realpath(self.ctx.state_dir),
            mb.ENV_ID: eps[0]["address"],
            mb.ENV_GENERATION: eps[0]["generation"],
        }
        claimed = mb.claim_messages(self.ctx.state_dir, caller_env=emp_env, caller_cwd=self.wt_42_dir)
        self.assertEqual(claimed["count"], 1)
        self.assertIn(sentinel, claimed["messages"][0]["text"])
        self.assertEqual(
            claimed["messages"][0]["grants"],
            {"edit": False, "commit": False, "push": False, "githubWrite": False},
        )

    def test_agy_rex_launch_failure_retires_endpoint_and_returns_mail(self) -> None:
        def failing_launcher(cwd: str, argv: list[str], **kwargs: object) -> dict[str, object]:
            return {"ok": False, "blockId": None, "error": "rex daemon unavailable"}

        res = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Fail launch",
            instruction="Do something",
            agent="antigravity",
            worktree="id:wt-42",
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            rex_launcher=failing_launcher,
            binary_resolver=_fake_bin_resolver,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "error")
        self.assertEqual(res["exitCode"], ed.EXIT_ERROR)
        self.assertEqual(res["reason"], "rex_launch_failed")
        self.assertEqual(res["returnedMessageCount"], 1)

        # Endpoint must be retired (zero active endpoints)
        self.assertEqual(mb.list_endpoints(self.ctx.state_dir, include_retired=False), [])
        all_eps = mb.list_endpoints(self.ctx.state_dir, include_retired=True)
        self.assertEqual(len(all_eps), 1)
        self.assertEqual(all_eps[0]["status"], "retired")
        self.assertEqual(all_eps[0]["retireReason"], "rex_launch_failed")

        # Ledger entry canceled
        emps = wb.list_employees(self.root)
        self.assertEqual(len(emps), 1)
        self.assertEqual(emps[0]["status"], "canceled")

    def test_agy_reuse_active_watcher_skips_rex_waker(self) -> None:
        reg = mb.register_endpoint(
            self.ctx.state_dir,
            worktree_path=self.wt_42_dir,
            agent="antigravity",
            rex_block_id="blk_existing",
            rex_session="sess_1",
        )
        addr = reg["endpoint"]["address"]
        waker = mock.Mock()
        launcher = mock.Mock()

        with mock.patch.object(
            mb,
            "is_watcher_active",
            return_value={"active": True, "actor": addr, "lockPath": "/tmp/x.lock", "metadata": {"pid": 123}},
        ):
            res = ed.dispatch_employee(
                self.ctx,
                task="custom",
                title="Follow up",
                instruction="Check edge case",
                agent="antigravity",
                worktree="id:wt-42",
                wake_rex=True,  # even with wake_rex=True, active watcher must NOT touch Rex PTY
                rex_collector=lambda: self.rex_state,
                git_collector=lambda: self.git_state,
                agy_collector=lambda: self.agy_state,
                rex_launcher=launcher,
                rex_waker=waker,
            )

        self.assertTrue(res["ok"])
        self.assertEqual(res["exitCode"], ed.EXIT_OK)
        self.assertEqual(res["deliveryMode"], "mailbox_watcher")
        self.assertEqual(res["route"], {"mode": "mailbox_send", "target": addr})
        launcher.assert_not_called()
        waker.assert_not_called()

    def test_agy_reuse_inactive_watcher_defaults_to_queued_and_explicit_wake_sends_fixed_text(self) -> None:
        reg = mb.register_endpoint(
            self.ctx.state_dir,
            worktree_path=self.wt_42_dir,
            agent="antigravity",
            rex_block_id="blk_existing",
            rex_session="sess_1",
        )
        addr = reg["endpoint"]["address"]
        waker = mock.Mock()

        # Default (wake_rex=False, fallbackWakeOnIdle=False) -> mailbox_queued + warning, no PTY touch
        res_default = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Queued follow up",
            instruction="DO_NOT_SEND_TO_PTY_SENTINEL",
            agent="antigravity",
            worktree="id:wt-42",
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            rex_waker=waker,
        )
        self.assertTrue(res_default["ok"])
        self.assertEqual(res_default["deliveryMode"], "mailbox_queued")
        self.assertIn("no_active_mail_watcher", res_default["warnings"])
        waker.assert_not_called()

        # Explicit wake_rex=True -> sends ONLY FIXED_REX_WAKE_MESSAGE
        waker_calls: list[tuple[str, str, dict[str, object]]] = []

        def ok_waker(block_id: str, fixed_message: str, **kwargs: object) -> dict[str, object]:
            waker_calls.append((block_id, fixed_message, kwargs))
            return {"ok": True, "status": "woken", "blockId": block_id, "sent": True, "enterSent": True}

        res_wake = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Wake follow up",
            instruction="ANOTHER_SECRET_SENTINEL_888",
            agent="antigravity",
            worktree="id:wt-42",
            wake_rex=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            rex_waker=ok_waker,
        )
        self.assertTrue(res_wake["ok"])
        self.assertEqual(res_wake["deliveryMode"], "mailbox_rex_wake")
        self.assertEqual(len(waker_calls), 1)
        self.assertEqual(waker_calls[0][0], "blk_existing")
        self.assertEqual(waker_calls[0][1], db.FIXED_REX_WAKE_MESSAGE)
        self.assertEqual(waker_calls[0][2].get("session"), "sess_1")
        self.assertNotIn("ANOTHER_SECRET_SENTINEL_888", waker_calls[0][1])

        # Stub waker without session kwarg must still work cleanly
        stub_calls: list[tuple[str, str]] = []

        def no_session_waker(block_id: str, fixed_message: str, *, expected_worktree_path: str | None = None) -> dict[str, object]:
            stub_calls.append((block_id, fixed_message))
            return {"ok": True, "status": "woken", "blockId": block_id, "sent": True, "enterSent": True}

        res_stub_wake = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Wake stub compat",
            instruction="Fourth follow up",
            agent="antigravity",
            worktree="id:wt-42",
            wake_rex=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            rex_waker=no_session_waker,
        )
        self.assertTrue(res_stub_wake["ok"])
        self.assertEqual(res_stub_wake["deliveryMode"], "mailbox_rex_wake")
        self.assertEqual(len(stub_calls), 1)

        # Rejected by 4-gate waker -> stays mailbox_queued with rejection warning
        def rejected_waker(block_id: str, fixed_message: str, **kwargs: object) -> dict[str, object]:
            return {
                "ok": False,
                "status": "rejected",
                "gate": "program_status",
                "reason": "program_status state 'working' not in ('idle',)",
                "blockId": block_id,
                "sent": False,
                "enterSent": False,
            }

        res_rej = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Rejected wake",
            instruction="Third follow up",
            agent="antigravity",
            worktree="id:wt-42",
            wake_rex=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            rex_waker=rejected_waker,
        )
        self.assertTrue(res_rej["ok"])
        self.assertEqual(res_rej["deliveryMode"], "mailbox_queued")
        self.assertIn("no_active_mail_watcher", res_rej["warnings"])
        self.assertTrue(any("rex_wake_rejected:program_status" in w for w in res_rej["warnings"]))

    def test_queue_if_busy_in_working_state_queues_mailbox(self) -> None:
        reg = mb.register_endpoint(
            self.ctx.state_dir,
            worktree_path=self.wt_42_dir,
            agent="antigravity",
            rex_block_id="blk_working",
        )
        addr = reg["endpoint"]["address"]
        working_rex = {
            "ok": True,
            "sessions": [],
            "blocks": [
                {
                    "blockId": "blk_working",
                    "alive": True,
                    "agentType": "antigravity",
                    "agentCwd": self.wt_42_dir,
                    "programState": "working",
                }
            ],
            "failedSessions": [],
            "partialFailure": False,
            "warnings": [],
        }

        # Without queue_if_busy -> skip_busy (exit 4)
        res_skip = ed.dispatch_employee(
            self.ctx,
            task="custom",
            instruction="Wait your turn",
            agent="antigravity",
            worktree="id:wt-42",
            rex_collector=lambda: working_rex,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertFalse(res_skip["ok"])
        self.assertEqual(res_skip["status"], "skip_busy")
        self.assertEqual(res_skip["exitCode"], ed.EXIT_SKIP_BUSY)

        # With queue_if_busy=True -> mailbox_queue
        res_q = ed.dispatch_employee(
            self.ctx,
            task="custom",
            instruction="Queue while busy",
            agent="antigravity",
            worktree="id:wt-42",
            queue_if_busy=True,
            rex_collector=lambda: working_rex,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertTrue(res_q["ok"])
        self.assertEqual(res_q["exitCode"], ed.EXIT_OK)
        self.assertEqual(res_q["route"], {"mode": "mailbox_queue", "target": addr})

    def test_blocked_agent_routes_to_needs_human_with_details(self) -> None:
        blocked_rex = {
            "ok": True,
            "sessions": [],
            "blocks": [
                {
                    "blockId": "blk_blocked",
                    "alive": True,
                    "agentType": "antigravity",
                    "agentCwd": self.wt_42_dir,
                    "programState": "blocked",
                    "blockedKind": "permission",
                    "blockedMsg": "Awaiting shell approval",
                }
            ],
            "failedSessions": [],
            "partialFailure": False,
            "warnings": [],
        }
        res = ed.dispatch_employee(
            self.ctx,
            task="custom",
            instruction="Do task",
            worktree="id:wt-42",
            dry_run=True,
            rex_collector=lambda: blocked_rex,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "needs_human")
        self.assertEqual(res["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res["reason"], "agent_blocked")
        self.assertEqual(res["blockedKind"], "permission")
        self.assertEqual(res["blockedMsg"], "Awaiting shell approval")

    def test_codex_and_claude_use_rex_launch_pull(self) -> None:
        for agent_name in ("codex", "claude"):
            with self.subTest(agent=agent_name):
                captured: list[list[str]] = []

                def fake_launcher(cwd: str, argv: list[str], **kwargs: object) -> dict[str, object]:
                    captured.append(argv)
                    return {
                        "ok": True,
                        "blockId": f"blk_{agent_name}",
                        "windowId": "win_2",
                        "commandRedacted": ["rex", "run", "--", agent_name, "<redacted-prompt>"],
                        "error": None,
                    }

                res = ed.dispatch_employee(
                    self.ctx,
                    task="custom",
                    title=f"Run {agent_name}",
                    instruction="Fix login bug",
                    agent=agent_name,
                    worktree="id:wt-42",
                    rex_collector=lambda: self.rex_state,
                    git_collector=lambda: self.git_state,
                    agy_collector=lambda: self.agy_state,
                    rex_launcher=fake_launcher,
                    binary_resolver=_fake_bin_resolver,
                )
                self.assertTrue(res["ok"])
                self.assertEqual(res["exitCode"], ed.EXIT_OK)
                self.assertEqual(res["deliveryMode"], "rex_launch_pull")
                self.assertEqual(len(captured), 1)
                self.assertEqual(captured[0][0], f"/usr/local/bin/{agent_name}")
                self.assertIn("employee report --workbench", captured[0][1])

    def test_new_worktree_resolution_ambiguity_and_creation(self) -> None:
        # 1. Dry-run resolves D1 path under workbench_root/worktrees without calling creator
        creator_spy = mock.Mock()
        res_dry = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="New Feature",
            instruction="Implement feature",
            repo="owner/repo",
            branch="feat/new-thing",
            worktree_name="custom-wt",
            new_worktree=True,
            dry_run=True,
            git_collector=lambda: self.git_state,
            worktree_creator=creator_spy,
        )
        self.assertTrue(res_dry["ok"])
        self.assertEqual(res_dry["status"], "dry_run")
        expected_dest = os.path.join(os.path.realpath(self.root), "worktrees", "repo_main", "custom-wt")
        self.assertEqual(os.path.realpath(res_dry["plannedWorktreePath"]), os.path.realpath(expected_dest))
        creator_spy.assert_not_called()

        # 2. Multi-clone ambiguity returns needs_human with candidates
        ambig_git = {
            "ok": True,
            "repos": [
                {"id": "repo_a", "name": "repo", "path": "/tmp/clone_a", "githubRepo": "owner/repo", "remotes": ["owner/repo"]},
                {"id": "repo_b", "name": "repo", "path": "/tmp/clone_b", "githubRepo": "owner/repo", "remotes": ["owner/repo"]},
            ],
            "worktrees": [],
            "warnings": [],
        }
        res_ambig = ed.dispatch_employee(
            self.ctx,
            task="custom",
            instruction="Do work",
            repo="owner/repo",
            branch="feat/x",
            new_worktree=True,
            dry_run=True,
            git_collector=lambda: ambig_git,
        )
        self.assertFalse(res_ambig["ok"])
        self.assertEqual(res_ambig["status"], "needs_human")
        self.assertEqual(res_ambig["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res_ambig["reason"], "ambiguous_repo")
        self.assertEqual(res_ambig["candidates"], ["/tmp/clone_a", "/tmp/clone_b"])

        # 3. Real execution creates worktree then launches agy via mailbox
        created_wt_dir = os.path.join(self.tmp.name, "created_wt")

        def fake_creator(*, repo_path: str, branch: str, dest_dir: object, base_branch: str | None = None) -> dict[str, object]:
            os.makedirs(created_wt_dir, exist_ok=True)
            return {
                "ok": True,
                "worktreePath": created_wt_dir,
                "branch": branch,
                "baseBranch": base_branch or "main",
                "createdBranch": True,
                "directoryIdentity": ed._directory_identity_safe(created_wt_dir),
                "error": None,
            }

        res_exec = ed.dispatch_employee(
            self.ctx,
            task="create-pr",
            repo="repo_1",
            branch="feat/brand-new",
            new_worktree=True,
            git_collector=lambda: self.git_state,
            worktree_creator=fake_creator,
            rex_launcher=lambda cwd, argv, **kw: {"ok": True, "blockId": "blk_new", "windowId": "w1", "error": None},
            binary_resolver=_fake_bin_resolver,
        )
        self.assertTrue(res_exec["ok"])
        self.assertEqual(res_exec["deliveryMode"], "rex_launch_mailbox")
        self.assertEqual(res_exec["grants"], {"edit": True, "commit": True, "push": True, "githubWrite": True})

    def test_report_employee_status_supports_rex_and_mail_fields(self) -> None:
        emp = wb.upsert_employee(self.root, title="Task A", agent="antigravity", status="dispatched")
        blocked = ed.report_employee_status(
            self.ctx,
            emp["id"],
            "blocked",
            summary="waiting on API key",
            rex_block_id="blk_9",
            mail_address="d" * 64,
        )
        self.assertEqual(blocked["status"], "needs_human")
        self.assertIn("[blocked]", blocked["lastProgress"])
        self.assertEqual(blocked["rexBlockId"], "blk_9")
        self.assertEqual(blocked["mailAddress"], "d" * 64)

        done = ed.report_employee_status(self.root, emp["id"], "done", summary="all tests pass")
        self.assertEqual(done["status"], "done")
        self.assertEqual(done["lastProgress"], "all tests pass")

        for view in wb.RENDERED_VIEWS:
            self.assertFalse(os.path.exists(os.path.join(self.root, view)))

        with self.assertRaises(KeyError):
            ed.report_employee_status(self.ctx, "E-999", "done", summary="nope")

    def test_bare_worktree_rejected_with_needs_human(self) -> None:
        bare_dir = os.path.join(self.tmp.name, "bare_repo.git")
        os.makedirs(bare_dir, exist_ok=True)
        bare_git_state = {
            "ok": True,
            "repos": [],
            "worktrees": [
                {
                    "id": "wt-bare",
                    "name": "bare_repo.git",
                    "path": bare_dir,
                    "branchShort": None,
                    "isMainWorktree": False,
                    "isBare": True,
                    "isArchived": False,
                    "directoryIdentity": ed._directory_identity_safe(bare_dir),
                }
            ],
            "warnings": [],
        }
        launcher = mock.Mock()
        res = ed.dispatch_employee(
            self.ctx,
            task="custom",
            instruction="Inspect bare dir",
            worktree="id:wt-bare",
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: bare_git_state,
            agy_collector=lambda: self.agy_state,
            rex_launcher=launcher,
        )
        self.assertFalse(res["ok"])
        self.assertEqual(res["status"], "needs_human")
        self.assertEqual(res["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res["reason"], "bare_worktree_not_allowed")
        launcher.assert_not_called()

    def test_redispatch_syncs_endpoint_employee_id_and_never_wakes_unbound_block(self) -> None:
        # 1. First dispatch creates E-001 and binds blk_1 / sess_a
        res1 = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Order 1",
            instruction="First order",
            agent="antigravity",
            worktree="id:wt-42",
            rex_session="sess_a",
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            rex_launcher=lambda cwd, argv, **kw: {"ok": True, "blockId": "blk_1", "windowId": "w1", "error": None},
            binary_resolver=_fake_bin_resolver,
        )
        self.assertTrue(res1["ok"])
        self.assertEqual(res1["employee"]["id"], "E-001")
        ed.report_employee_status(self.ctx, "E-001", "done", summary="order 1 finished")

        # 2. Second dispatch on same worktree reuses mailbox (mailbox_send) -> creates E-002 and syncs endpoint.employeeId
        waker_calls: list[tuple[str, str, dict[str, object]]] = []

        def spy_waker(block_id: str, fixed_message: str, **kwargs: object) -> dict[str, object]:
            waker_calls.append((block_id, fixed_message, kwargs))
            return {"ok": True, "status": "woken", "blockId": block_id, "sent": True, "enterSent": True}

        res2 = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Order 2",
            instruction="Second order",
            agent="antigravity",
            worktree="id:wt-42",
            wake_rex=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            rex_waker=spy_waker,
        )
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["route"]["mode"], "mailbox_send")
        self.assertEqual(res2["employee"]["id"], "E-002")
        eps = mb.list_endpoints(self.ctx.state_dir, include_retired=False)
        self.assertEqual(len(eps), 1)
        self.assertEqual(eps[0]["employeeId"], "E-002")
        self.assertEqual(eps[0]["rexBlockId"], "blk_1")
        self.assertEqual(eps[0]["rexSession"], "sess_a")
        self.assertEqual(len(waker_calls), 1)
        self.assertEqual(waker_calls[0][0], "blk_1")
        self.assertEqual(waker_calls[0][2].get("session"), "sess_a")

        # 3. Endpoint without bound rexBlockId must NOT blindly wake an unrelated agy block in the same directory
        mb.register_endpoint(
            self.ctx.state_dir,
            worktree_path=self.wt_new_dir,
            agent="antigravity",
            employee_id="E-090",
            rex_block_id=None,
            rex_session="sess_unbound",
        )
        unrelated_rex = {
            "ok": True,
            "sessions": [],
            "blocks": [
                {
                    "blockId": "blk_unrelated_agy",
                    "alive": True,
                    "agentType": "antigravity",
                    "agentCwd": self.wt_new_dir,
                    "programState": "idle",
                }
            ],
            "failedSessions": [],
            "partialFailure": False,
            "warnings": [],
        }
        unbound_waker = mock.Mock()
        res_unbound = ed.dispatch_employee(
            self.ctx,
            task="custom",
            title="Unbound wake test",
            instruction="Should queue without waking unrelated block",
            agent="antigravity",
            worktree="id:wt-unlinked",
            wake_rex=True,
            rex_collector=lambda: unrelated_rex,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            rex_waker=unbound_waker,
        )
        self.assertTrue(res_unbound["ok"])
        self.assertEqual(res_unbound["deliveryMode"], "mailbox_queued")
        self.assertIn("no_active_mail_watcher", res_unbound["warnings"])
        unbound_waker.assert_not_called()


class TestScenarioDispatchEngine(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.wb_dir = os.path.join(self.tmp.name, "workbench")
        wb.init_workbench(self.wb_dir)
        self.wb_ctx = wb.resolve_workbench(self.wb_dir)

        self.light_dir = os.path.join(self.tmp.name, "lightweight")
        os.makedirs(self.light_dir, exist_ok=True)
        self.light_state_dir = os.path.join(self.tmp.name, "light_state")
        os.makedirs(self.light_state_dir, exist_ok=True)
        self.light_ctx = wb.WorkbenchContext(
            root=None,
            has_workbench=False,
            state_dir=self.light_state_dir,
            cwd=self.light_dir,
        )

        self.wt_main = os.path.join(self.tmp.name, "wt_main")
        self.wt_42 = os.path.join(self.tmp.name, "wt_42")
        self.wt_unlinked = os.path.join(self.tmp.name, "wt_unlinked")
        for d in (self.wt_main, self.wt_42, self.wt_unlinked):
            os.makedirs(d, exist_ok=True)

        self.git_state = {
            "ok": True,
            "repos": [
                {
                    "id": "repo_1",
                    "name": "repo",
                    "path": self.wt_main,
                    "defaultBranch": "main",
                    "githubRepo": "owner/repo",
                    "remotes": ["owner/repo"],
                }
            ],
            "worktrees": [
                {
                    "id": "wt-main",
                    "name": "main-wt",
                    "path": self.wt_main,
                    "branchShort": "main",
                    "repoId": "repo_1",
                    "githubRepo": "owner/repo",
                    "remotes": ["owner/repo"],
                    "isMainWorktree": True,
                    "isArchived": False,
                    "directoryIdentity": ed._directory_identity_safe(self.wt_main),
                },
                {
                    "id": "wt-42",
                    "name": "feat-auth",
                    "path": self.wt_42,
                    "branchShort": "feat/auth",
                    "repoId": "repo_1",
                    "githubRepo": "owner/repo",
                    "remotes": ["owner/repo"],
                    "isMainWorktree": False,
                    "isArchived": False,
                    "linkedPR": {"number": 42, "repo": "owner/repo"},
                    "directoryIdentity": ed._directory_identity_safe(self.wt_42),
                },
                {
                    "id": "wt-unlinked",
                    "name": "feat-new",
                    "path": self.wt_unlinked,
                    "branchShort": "feat/new",
                    "repoId": "repo_1",
                    "githubRepo": "owner/repo",
                    "remotes": ["owner/repo"],
                    "isMainWorktree": False,
                    "isArchived": False,
                    "directoryIdentity": ed._directory_identity_safe(self.wt_unlinked),
                },
            ],
            "warnings": [],
        }
        self.rex_state = {
            "ok": True,
            "sessions": [],
            "blocks": [],
            "failedSessions": [],
            "partialFailure": False,
            "warnings": [],
        }
        self.agy_state = {
            "liveProcessesByCwd": {},
            "conversations": [],
            "swarmsByRootId": {},
            "warnings": [],
        }

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_pr_all_six_tasks_and_fetch_required_checks_flag(self) -> None:
        pr = _sample_pr(
            mergeable="CONFLICTING",
            merge_state="DIRTY",
            required_checks=[{"name": "ci/test", "bucket": "fail", "state": "FAILURE", "link": "https://ci/1"}],
        )
        seen_checks_flags: list[tuple[str, bool]] = []

        def fake_gh(*, scope: str = "involves", repo: str | None = None, fetch_required_checks: bool = True) -> dict[str, object]:
            return {"ok": True, "prs": [pr], "viewerLogin": "alice", "warnings": []}

        for task in ("check-comments", "review-pr", "fix-ci", "fix-conflict", "custom"):
            calls: list[bool] = []

            def _gh_spy(scope: str = "involves", repo: str | None = None, fetch_required_checks: bool = True) -> dict[str, object]:
                calls.append(fetch_required_checks)
                return fake_gh(scope=scope, repo=repo, fetch_required_checks=fetch_required_checks)

            res = ed.dispatch_employee(
                self.wb_ctx,
                task=task,
                pr_spec="owner/repo#42",
                instruction="Extra note" if task == "custom" else "",
                dry_run=True,
                rex_collector=lambda: self.rex_state,
                git_collector=lambda: self.git_state,
                agy_collector=lambda: self.agy_state,
                github_collector=_gh_spy,
            )
            self.assertTrue(res["ok"], msg=f"task={task} failed: {res}")
            self.assertEqual(res["exitCode"], ed.EXIT_OK)
            self.assertEqual(calls, [task == "fix-ci"])
            seen_checks_flags.append((task, calls[0]))

        self.assertEqual(
            dict(seen_checks_flags),
            {
                "check-comments": False,
                "review-pr": False,
                "fix-ci": True,
                "fix-conflict": False,
                "custom": False,
            },
        )

        # 6th task: create-pr works with --worktree (and skips GitHub fetch), forbids --pr
        gh_spy_create = mock.Mock()
        res_create = ed.dispatch_employee(
            self.wb_ctx,
            task="create-pr",
            worktree="id:wt-unlinked",
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            github_collector=gh_spy_create,
            rex_launcher=lambda cwd, argv, **kw: {"ok": True, "blockId": "blk_cp", "windowId": "w1", "error": None},
            binary_resolver=_fake_bin_resolver,
        )
        self.assertTrue(res_create["ok"])
        self.assertEqual(res_create["exitCode"], ed.EXIT_OK)
        gh_spy_create.assert_not_called()

        res_create_pr_bad = ed.dispatch_employee(
            self.wb_ctx,
            task="create-pr",
            pr_spec="owner/repo#42",
        )
        self.assertFalse(res_create_pr_bad["ok"])
        self.assertEqual(res_create_pr_bad["exitCode"], ed.EXIT_USAGE)

    def test_link_mismatch_ambiguous_pr_and_no_linked_pr(self) -> None:
        # 1. linkMismatch: PR branch matches wt-42, but wt-42 has conflicting linkedPR #42
        pr_mismatch = _sample_pr(number=99, branch="feat/auth")
        res_mismatch = ed.dispatch_employee(
            self.wb_ctx,
            task="review-pr",
            pr_spec="owner/repo#99",
            dry_run=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            github_collector=lambda **_: {"ok": True, "prs": [pr_mismatch], "viewerLogin": "alice", "warnings": []},
        )
        self.assertFalse(res_mismatch["ok"])
        self.assertEqual(res_mismatch["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res_mismatch["reason"], "link_mismatch")

        # 2. ambiguous_pr: two repos both have #42 when pr_spec="#42"
        pr_a = _sample_pr(repo="org1/repo", number=42, branch="feat/a")
        pr_b = _sample_pr(repo="org2/repo", number=42, branch="feat/b")
        res_ambig = ed.dispatch_employee(
            self.wb_ctx,
            task="review-pr",
            pr_spec="#42",
            dry_run=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            github_collector=lambda **_: {"ok": True, "prs": [pr_a, pr_b], "viewerLogin": "alice", "warnings": []},
        )
        self.assertFalse(res_ambig["ok"])
        self.assertEqual(res_ambig["exitCode"], ed.EXIT_USAGE)
        self.assertEqual(res_ambig["reason"], "ambiguous_pr")

        # 3. no_linked_pr: --worktree id:wt-unlinked with --task review-pr and no matching PR
        res_no_pr = ed.dispatch_employee(
            self.wb_ctx,
            task="review-pr",
            worktree="id:wt-unlinked",
            dry_run=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            github_collector=lambda **_: {"ok": True, "prs": [], "viewerLogin": "alice", "warnings": []},
        )
        self.assertFalse(res_no_pr["ok"])
        self.assertEqual(res_no_pr["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res_no_pr["reason"], "no_linked_pr")

    def test_create_pr_gates(self) -> None:
        res_main = ed.dispatch_employee(
            self.wb_ctx,
            task="create-pr",
            worktree="id:wt-main",
            dry_run=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertFalse(res_main["ok"])
        self.assertEqual(res_main["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res_main["reason"], "main_worktree_not_allowed")

        res_linked = ed.dispatch_employee(
            self.wb_ctx,
            task="create-pr",
            worktree="id:wt-42",
            dry_run=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertFalse(res_linked["ok"])
        self.assertEqual(res_linked["exitCode"], ed.EXIT_NEEDS_HUMAN)
        self.assertEqual(res_linked["reason"], "worktree_already_has_pr")

    def test_check_comments_syncs_state_dir_only_when_not_dry_run_and_no_comment_in_agy_argv(self) -> None:
        pr = _sample_pr()
        res_dry = ed.dispatch_employee(
            self.wb_ctx,
            task="check-comments",
            pr_spec="owner/repo#42",
            dry_run=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            github_collector=lambda **_: {"ok": True, "prs": [pr], "viewerLogin": "alice", "warnings": []},
        )
        self.assertTrue(res_dry["ok"])
        self.assertFalse(os.path.exists(os.path.join(self.wb_ctx.state_dir, pc.PR_COMMENTS_FILE)))

        captured_argv: list[list[str]] = []
        res_exec = ed.dispatch_employee(
            self.wb_ctx,
            task="check-comments",
            pr_spec="owner/repo#42",
            agent="antigravity",
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            github_collector=lambda **_: {"ok": True, "prs": [pr], "viewerLogin": "alice", "warnings": []},
            rex_launcher=lambda cwd, argv, **kw: (captured_argv.append(argv) or {"ok": True, "blockId": "blk_cc", "error": None}),
            binary_resolver=_fake_bin_resolver,
        )
        self.assertTrue(res_exec["ok"])
        self.assertEqual(res_exec["exitCode"], ed.EXIT_OK)
        self.assertEqual(len(captured_argv), 1)
        self.assertNotIn("SECRET_COMMENT_SENTINEL_999", " ".join(captured_argv[0]))
        items = pc.list_pr_comments(self.wb_ctx.state_dir)
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["key"], "owner/repo#42:thread:PRRT_1")

    def test_lightweight_mode_zero_ledger_write_and_markdown_format(self) -> None:
        pr = _sample_pr()
        res = ed.dispatch_employee(
            self.light_ctx,
            task="check-comments",
            pr_spec="owner/repo#42",
            agent="codex",
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
            github_collector=lambda **_: {"ok": True, "prs": [pr], "viewerLogin": "alice", "warnings": []},
            rex_launcher=lambda cwd, argv, **kw: {"ok": True, "blockId": "blk_l", "error": None},
            binary_resolver=_fake_bin_resolver,
        )
        self.assertTrue(res["ok"])
        self.assertEqual(res["exitCode"], ed.EXIT_OK)
        self.assertIsNone(res["employee"])
        self.assertFalse(os.path.exists(os.path.join(self.light_dir, wb.SECRETARY_DIR)))
        self.assertFalse(os.path.exists(os.path.join(self.light_state_dir, wb.LEDGER_FILE)))
        self.assertTrue(os.path.exists(os.path.join(self.light_state_dir, pc.PR_COMMENTS_FILE)))

        md = ed.format_dispatch_markdown(res)
        self.assertIn("## Dispatch:", md)
        self.assertIn("`dispatched`", md)
        self.assertIn("`check-comments`", md)
        self.assertIn("`rex_launch_pull`", md)

    def test_instruction_file_and_stdin(self) -> None:
        inst_path = os.path.join(self.tmp.name, "inst.txt")
        with open(inst_path, "w", encoding="utf-8") as fh:
            fh.write("Run full regression suite")

        res_file = ed.dispatch_employee(
            self.wb_ctx,
            task="custom",
            worktree="id:wt-42",
            instruction_file=inst_path,
            dry_run=True,
            rex_collector=lambda: self.rex_state,
            git_collector=lambda: self.git_state,
            agy_collector=lambda: self.agy_state,
        )
        self.assertTrue(res_file["ok"])
        self.assertIn("Run full regression suite", res_file["brief"])

        with mock.patch.object(sys, "stdin", io.StringIO("From stdin instruction")):
            res_stdin = ed.dispatch_employee(
                self.wb_ctx,
                task="custom",
                worktree="id:wt-42",
                instruction_file="-",
                dry_run=True,
                rex_collector=lambda: self.rex_state,
                git_collector=lambda: self.git_state,
                agy_collector=lambda: self.agy_state,
            )
        self.assertTrue(res_stdin["ok"])
        self.assertIn("From stdin instruction", res_stdin["brief"])

    def test_new_worktree_rejects_pr_required_tasks_and_pr_worktree_conflict(self) -> None:
        creator = mock.Mock()
        for task in sorted(ed._PR_REQUIRED_TASKS):
            with self.subTest(task=task):
                res = ed.dispatch_employee(
                    self.wb_ctx,
                    task=task,
                    new_worktree=True,
                    repo="owner/repo",
                    branch="feat/orphan",
                    worktree_creator=creator,
                )
                self.assertFalse(res["ok"])
                self.assertEqual(res["exitCode"], ed.EXIT_USAGE)
                self.assertEqual(res["reason"], "new_worktree_forbids_pr_task")
        creator.assert_not_called()

        rex_spy = mock.Mock()
        res_both = ed.dispatch_employee(
            self.wb_ctx,
            task="review-pr",
            pr_spec="owner/repo#42",
            worktree="id:wt-unlinked",
            dry_run=True,
            rex_collector=rex_spy,
        )
        self.assertFalse(res_both["ok"])
        self.assertEqual(res_both["exitCode"], ed.EXIT_USAGE)
        self.assertEqual(res_both["reason"], "conflicting_target")
        rex_spy.assert_not_called()


if __name__ == "__main__":
    unittest.main()
