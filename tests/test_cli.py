"""Real-subprocess CLI tests for scripts/secretaryctl.py."""
from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
SCRIPTS = PACKAGE / "scripts"
CTL = str(SCRIPTS / "secretaryctl.py")
sys.path.insert(0, str(SCRIPTS))

import employees
import layout
import secretaryctl


class TestCLI(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        agy = self.bin_dir / "agy"
        agy.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        agy.chmod(0o700)
        rex = self.bin_dir / "rex"
        rex.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, sys\n"
            "if sys.argv[1:3] == ['block', 'close']:\n"
            "    log = os.environ.get('TEST_CLI_REX_CLOSE_LOG')\n"
            "    if log:\n"
            "        with open(log, 'w', encoding='utf-8') as fh:\n"
            "            json.dump({'argv': sys.argv[1:]}, fh)\n"
            "    if os.environ.get('TEST_CLI_REX_CLOSE_FAIL') == '1':\n"
            "        sys.stderr.write('cli close err')\n"
            "        sys.exit(4)\n"
            "    sys.exit(0)\n"
            "print(json.dumps({'block_ids': ['blk-cli-1']}))\n",
            encoding="utf-8",
        )
        rex.chmod(0o700)

        self.desk = self.base / "desk"
        self.desk.mkdir()
        self.root = str(self.desk)
        self.code = self.base / "code"
        self.code.mkdir()
        self.base_env = {"PATH": f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"}

    def _run(
        self, *args: str, cwd: str | None = None, env: dict[str, str] | None = None,
        stdin_text: str | None = None, stdin_fd: int | None = None,
    ) -> tuple[int, dict, str]:
        kwargs: dict = {
            "cwd": cwd or self.root, "env": {**self.base_env, **(env or {})},
            "stdout": subprocess.PIPE, "stderr": subprocess.PIPE, "text": True, "timeout": 10,
        }
        kwargs["stdin" if stdin_fd is not None else "input"] = stdin_fd if stdin_fd is not None else stdin_text
        proc = subprocess.run([sys.executable, "-B", CTL, *args], **kwargs)
        self.assertEqual(proc.stderr, "", proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, f"Expected single-line JSON: {proc.stdout!r}")
        return proc.returncode, json.loads(lines[0]), proc.stdout

    def _setup_employee(self) -> tuple[str, str, Path, dict[str, str]]:
        self.assertEqual(self._run("init")[0], 0)
        employees.activate_secretary(self.root, "sec-cid")
        wt = self.desk / "worktrees" / "w1"
        wt.mkdir(parents=True)
        rc, res, _ = self._run("employee", "register", "--path", str(wt), "--source-repo", "org/app", "--ref", "main")
        self.assertEqual(rc, 0, res)
        emp_id = res["data"]["id"]
        emp_gen = next(a for a in res["data"]["argv"] if a.startswith(f"{layout.ENV_GENERATION}=")).split("=", 1)[1]
        employees.bind_coordinator(self.root, emp_id, emp_gen, str(wt), "emp-cid")
        emp_env = {
            layout.ENV_ROOT: self.root, layout.ENV_ID: emp_id,
            layout.ENV_GENERATION: emp_gen, "ANTIGRAVITY_CONVERSATION_ID": "emp-cid",
        }
        return emp_id, emp_gen, wt, emp_env

    def test_lifecycle_record_notes_and_render(self) -> None:
        rc, res, _ = self._run("--workbench", self.root, "probe", cwd=str(self.base))
        self.assertEqual((rc, res), (0, {"ok": True, "data": {"status": "missing"}}))

        rc, res, _ = self._run("init", "--root", str(self.code), "--workbench", self.root, cwd=str(self.base))
        self.assertEqual((rc, res["data"]["roots"]), (0, [str(self.code)]))
        self.assertEqual(self._run("probe")[:2], (0, {"ok": True, "data": {"status": "ready"}}))

        rc, res, _ = self._run("record", "project", "--id", "app", "--path", str(self.code), "--remote", "origin", "upstream")
        self.assertEqual((rc, res["data"]["project"]["remotes"]), (0, ["origin", "upstream"]))
        rc, res, _ = self._run("record", "project", "--stdin", stdin_text=json.dumps({"id": "lib", "path": str(self.code)}))
        self.assertEqual((rc, res["data"]["project"]["id"]), (0, "lib"))
        rc, res, _ = self._run("record", "project", "--stdin", stdin_text=json.dumps({"kind": "x", "id": "p", "path": "/tmp"}))
        self.assertEqual((rc, res["ok"]), (1, False))

        rc, res, _ = self._run(
            "record", "pr", "--key", "org/app#1", "--state", "open",
            "--title", "Fix bug", "--source-repo", "org/app", "--ref", "fix", "--sha", "abc123", "--no-conflict",
        )
        self.assertEqual((rc, res["data"]["pr"]["state"], res["data"]["pr"]["conflict"]), (0, "OPEN", False))
        rc, res, _ = self._run("record", "pr", "--key", "org/app#2", "--error", "rate limited")
        self.assertEqual((rc, res["data"]["pr"]["error"]), (0, "rate limited"))
        rc, res, _ = self._run("record", "pr", "--stdin", stdin_text=json.dumps({"key": "org/app#3", "state": "MERGED", "conflict": True}))
        self.assertEqual((rc, res["data"]["pr"]["conflict"]), (0, True))

        rc, res, _ = self._run("notes", "read", "--kind", "project", "--topic", "plan")
        self.assertEqual((rc, res["data"]["found"], res["data"]["revision"]), (0, False, "0"))
        rc, res, _ = self._run("notes", "write", "--kind", "project", "--topic", "plan", "--expected-revision", "0", "--text-file", "-", stdin_text="v1 body\n")
        self.assertEqual(rc, 0)
        rev1 = res["data"]["revision"]
        self.assertEqual(self._run("notes", "write", "--kind", "project", "--topic", "plan", "--expected-revision", "0", "--text", "conflict")[0], 1)
        self.assertEqual(self._run("notes", "write", "--kind", "followup", "--topic", "todo", "--expected-revision", "0", "--text", "check ci")[0], 0)

        rc, res, _ = self._run("notes", "list")
        self.assertEqual({(t["kind"], t["key"]) for t in res["data"]["topics"]}, {("project", "plan"), ("followup", "todo")})
        rc, res, _ = self._run("notes", "list", "--kind", "project")
        self.assertEqual((len(res["data"]["topics"]), res["data"]["topics"][0]["revision"]), (1, rev1))
        self.assertEqual(self._run("notes", "read", "--kind", "project", "--topic", "plan")[1]["data"]["text"], "v1 body\n")

        self.assertIn("org/app#1", self._run("view")[1]["data"]["prs"])
        self.assertEqual(self._run("render")[:2], (0, {"ok": True, "data": {"rendered": True}}))

    def test_employee_register_agy_args_and_mail_redaction(self) -> None:
        emp_id, emp_gen, wt, emp_env = self._setup_employee()
        sec_env = {"ANTIGRAVITY_CONVERSATION_ID": "sec-cid"}

        wt2 = self.desk / "worktrees" / "w2"
        wt2.mkdir(parents=True)
        fake_home = self.base / "cli-home"
        fake_home.mkdir()
        rc, res, _ = self._run(
            "employee", "register", "--path", str(wt2), "--agy-arg", "--mode", "--agy-arg", "auto",
            env={"HOME": str(fake_home)},
        )
        self.assertEqual(rc, 0, res)
        self.assertEqual(set(res["data"].keys()), {"id", "cwd", "argv"})
        self.assertIn("--mode", res["data"]["argv"])
        self.assertIn("auto", res["data"]["argv"])
        self.assertEqual(res["data"]["argv"][-2], "-i")
        prompt = res["data"]["argv"][-1]
        self.assertIn("/swarm", prompt)
        self.assertIn(json.dumps(str(fake_home / ".gemini/antigravity-cli/builtin/skills/native_swarm/SKILL.md")), prompt)
        self.assertIn(json.dumps(str(fake_home / ".gemini/config/plugins/agy-fleet/rules/swarm-addon.md")), prompt)

        rc, res, _ = self._run("employee", "register", "--path", str(wt2), "--replace", res["data"]["id"])
        self.assertEqual(rc, 0)
        rc, res, raw = self._run("employee", "retire", "--id", res["data"]["id"])
        self.assertEqual((rc, res["data"]["retired"]), (0, True))
        self.assertNotIn("generation", raw)

        body_secret = "TASK_SECRET_PAYLOAD_ABC"
        body_file = self.base / "body.txt"
        body_file.write_text(body_secret, encoding="utf-8")

        rc, res, raw = self._run(
            "mail", "send", "--to", emp_id, "--text-file", str(body_file), "--idempotency-key", "k1",
            env=sec_env,
        )
        self.assertEqual(rc, 0, res)
        for s in (body_secret, emp_gen):
            self.assertNotIn(s, raw)

        rc, res, raw = self._run("mail", "send", "--to", emp_id, "--text-file", "-", env=sec_env, stdin_text="SECOND_BODY_999")
        self.assertEqual(rc, 0, res)
        self.assertNotIn("SECOND_BODY_999", raw)

        rc, res, raw = self._run("mail", "inbox", "--unclaimed-only", "--limit", "10", cwd=str(wt), env=emp_env)
        self.assertEqual((rc, len(res["data"]["messages"])), (0, 2))
        self.assertNotIn(emp_gen, raw)

        rc, _, raw = self._run("view", env=sec_env)
        self.assertEqual(rc, 0)
        self.assertNotIn(body_secret, raw)
        self.assertNotIn(emp_gen, raw)

        rc, res, raw = self._run("mail", "watch", "--timeout", "1", "--poll-interval", "0.1", cwd=str(wt), env=emp_env)
        self.assertEqual((rc, res["data"]["status"]), (0, "pending_unclaimed"))
        for s in (body_secret, "SECOND_BODY_999", emp_gen):
            self.assertNotIn(s, raw)

        rc, res, raw = self._run("mail", "claim", cwd=str(wt), env=emp_env)
        self.assertEqual(rc, 0, res)
        self.assertEqual([m["text"] for m in res["data"]["messages"]], [body_secret, "SECOND_BODY_999"])
        self.assertNotIn(emp_gen, raw)

        self.assertEqual(self._run("mail", "send", "--text", "done", cwd=str(wt), env=emp_env)[0], 0)
        rc, res, _ = self._run("mail", "inbox", "--with", emp_id, env=sec_env)
        self.assertEqual((rc, len(res["data"]["messages"])), (0, 3))

    def test_employee_denied_admin_and_mismatched_workbench(self) -> None:
        emp_id, _, wt, emp_env = self._setup_employee()
        other = self.base / "other"
        other.mkdir()
        for cmd in (
            ("init",), ("probe",), ("view",), ("render",), ("notes", "list"),
            ("record", "project", "--id", "x", "--path", str(self.code)),
            ("employee", "register", "--path", str(wt)), ("employee", "retire", "--id", emp_id),
            ("employee", "retire", "--id", emp_id, "--close-block"),
            ("employee", "close-block", "--id", emp_id),
        ):
            rc, res, _ = self._run(*cmd, cwd=str(wt), env=emp_env)
            self.assertEqual((rc, res["ok"]), (1, False), f"{cmd}: {res}")

        self.assertEqual(self._run("--workbench", str(other), "mail", "claim", cwd=str(wt), env=emp_env)[0], 1)
        self.assertEqual(self._run("--workbench", self.root, "mail", "claim", cwd=str(wt), env=emp_env)[0], 0)

    def test_employee_register_auto_and_launch_cli(self) -> None:
        self.assertEqual(self._run("init")[0], 0)
        employees.activate_secretary(self.root, "sec-cid")
        sec_env = {"ANTIGRAVITY_CONVERSATION_ID": "sec-cid"}

        wt_auto = self.desk / "worktrees" / "auto-reg"
        wt_auto.mkdir(parents=True)
        rc, res, _ = self._run("employee", "register", "--path", str(wt_auto), "--auto", env=sec_env)
        self.assertEqual(rc, 0, res)
        self.assertIn("--mode", res["data"]["argv"])
        self.assertIn("auto", res["data"]["argv"])

        rc, res, _ = self._run(
            "employee", "register", "--path", str(wt_auto), "--auto", "--agy-arg", "--mode", "--agy-arg", "plan",
            env=sec_env,
        )
        self.assertEqual((rc, res["ok"]), (1, False))

        rc, res, raw = self._run(
            "employee", "launch", "--path", "worktrees/launched/w1", "--auto",
            "--rex-session", "s1", "--text", "CLI_SECRET_BODY",
            env=sec_env,
        )
        self.assertEqual(rc, 0, res)
        self.assertEqual(set(res["data"].keys()), {"id", "cwd", "blockId", "mail"})
        self.assertEqual(res["data"]["blockId"], "blk-cli-1")
        for secret in ("CLI_SECRET_BODY", "argv", "generation"):
            self.assertNotIn(secret, raw)

        emp_id = res["data"]["id"]
        emp_env = {
            layout.ENV_ROOT: self.root,
            layout.ENV_ID: emp_id,
            layout.ENV_GENERATION: "0" * 32,
            "ANTIGRAVITY_CONVERSATION_ID": "emp-cid",
        }
        rc, res, _ = self._run(
            "employee", "launch", "--path", "worktrees/launched/w2", "--text", "x",
            cwd=res["data"]["cwd"], env=emp_env,
        )
        self.assertEqual((rc, res["ok"]), (1, False))

        # close-block rejects still-registered employee.
        rc, res, _ = self._run("employee", "close-block", "--id", emp_id, env=sec_env)
        self.assertEqual((rc, res["ok"]), (1, False))

        # retire --close-block returns exit 0 with returned mail and blockClose even when close fails.
        close_log = self.base / "cli-close.log"
        rc, res, _ = self._run(
            "employee", "retire", "--id", emp_id, "--close-block",
            env={**sec_env, "TEST_CLI_REX_CLOSE_LOG": str(close_log), "TEST_CLI_REX_CLOSE_FAIL": "1"},
        )
        self.assertEqual(rc, 0, res)
        self.assertTrue(res["ok"])
        self.assertTrue(res["data"]["retired"])
        self.assertEqual(len(res["data"]["returned"]), 1)
        self.assertEqual(res["data"]["blockClose"]["reason"], "failed")
        self.assertEqual(res["data"]["blockClose"]["sessionId"], "s1")
        self.assertEqual(
            json.loads(close_log.read_text(encoding="utf-8"))["argv"],
            ["block", "close", "-s", "s1", "--", "blk-cli-1"],
        )

        # close-block succeeds on the retired employee.
        rc, res, _ = self._run(
            "employee", "close-block", "--id", emp_id,
            env={**sec_env, "TEST_CLI_REX_CLOSE_LOG": str(close_log)},
        )
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["data"]["id"], emp_id)
        self.assertEqual(
            res["data"]["blockClose"],
            {"attempted": True, "closed": True, "blockId": "blk-cli-1", "reason": "closed"},
        )

        # Plain retire without --close-block keeps original contract (no blockClose key).
        rc, res_plain, _ = self._run(
            "employee", "launch", "--path", "worktrees/launched/w-plain", "--text", "plain",
            env=sec_env,
        )
        self.assertEqual(rc, 0, res_plain)
        rc, ret_plain, _ = self._run("employee", "retire", "--id", res_plain["data"]["id"], env=sec_env)
        self.assertEqual(rc, 0, ret_plain)
        self.assertNotIn("blockClose", ret_plain["data"])

    def test_usage_errors_exit_2_and_bodyless_commands_never_read_stdin(self) -> None:
        for cmd in (
            (), ("unknown-cmd",), ("record", "project", "--stdin", "--id", "a", "--path", "/tmp"),
            ("record", "pr", "--key", "org/a#1", "--error", "e", "--state", "OPEN"),
            ("mail", "send", "--to", "a" * 64, "--text", "hi", "--grant", "g"),
            ("mail", "send", "--to", "a" * 64, "--text", "hi", "--grant-file", "/tmp/g"),
            ("notes", "write", "--kind", "project", "--topic", "t", "--expected-revision", "0"),
            ("employee", "register", "--path", str(self.desk / "worktrees" / "x"), "--swarm"),
            ("employee", "register", "--path", str(self.desk / "worktrees" / "x"), "--no-swarm"),
            ("employee", "launch", "--path", "worktrees/x", "--repo", "/tmp", "--text", "hi"),
            ("employee", "launch", "--path", "worktrees/x", "--repo", "/tmp", "--sha", "a" * 40, "--replace", "b" * 64, "--text", "hi"),
            ("employee", "launch", "--path", "worktrees/x", "--text", "hi", "--text-file", "/tmp/f"),
            ("employee", "launch", "--path", "worktrees/x"),
            ("employee", "launch", "--path", "worktrees/x", "--text", "hi", "--grant", "g"),
            ("employee", "launch", "--path", "worktrees/x", "--text", "hi", "--grant-file", "/tmp/g"),
            ("employee", "launch", "--path", "worktrees/x", "--text", "hi", "--swarm"),
            ("employee", "launch", "--path", "worktrees/x", "--text", "hi", "--no-swarm"),
        ):
            rc, res, _ = self._run(*cmd)
            self.assertEqual((rc, res["ok"]), (2, False), f"{cmd}: {res}")

        r_fd, w_fd = os.pipe()
        self.addCleanup(os.close, r_fd)
        self.addCleanup(os.close, w_fd)
        sec_env = {"ANTIGRAVITY_CONVERSATION_ID": "sec-cid"}
        for cmd in (("init",), ("probe",), ("view",), ("render",)):
            self.assertEqual(self._run(*cmd, stdin_fd=r_fd)[0], 0, cmd)
        employees.activate_secretary(self.root, "sec-cid")
        for cmd in (
            ("mail", "claim"), ("mail", "inbox"), ("mail", "watch", "--timeout", "0"),
            ("employee", "launch", "--path", "worktrees/nostdin", "--text", "task"),
        ):
            self.assertEqual(self._run(*cmd, env=sec_env, stdin_fd=r_fd)[0], 0, cmd)

    def test_init_auto_activates_secretary_without_hijacking(self) -> None:
        # 1. Without ANTIGRAVITY_CONVERSATION_ID, init leaves secretarySession as None.
        desk_no_cid = self.base / "desk-no-cid"
        desk_no_cid.mkdir()
        rc, res, _ = self._run("init", cwd=str(desk_no_cid))
        self.assertEqual((rc, res["ok"]), (0, True))
        self.assertIsNone(employees.current_secretary_session(str(desk_no_cid)))

        # 1b. Subagent (CID != ROOT_CID) or missing ROOT_CID does not auto-activate.
        desk_sub = self.base / "desk-sub"
        desk_sub.mkdir()
        rc, res, _ = self._run(
            "init", cwd=str(desk_sub),
            env={"ANTIGRAVITY_CONVERSATION_ID": "sub-cid", "ANTIGRAVITY_ROOT_CONVERSATION_ID": "root-cid"},
        )
        self.assertEqual((rc, res["ok"]), (0, True))
        self.assertIsNone(employees.current_secretary_session(str(desk_sub)))

        desk_no_root = self.base / "desk-no-root"
        desk_no_root.mkdir()
        rc, res, _ = self._run(
            "init", cwd=str(desk_no_root),
            env={"ANTIGRAVITY_CONVERSATION_ID": "sec-only"},
        )
        self.assertEqual((rc, res["ok"]), (0, True))
        self.assertIsNone(employees.current_secretary_session(str(desk_no_root)))

        # 2. Cross-directory --workbench init does not auto-activate even with top-level CID.
        desk_cross = self.base / "desk-cross"
        desk_cross.mkdir()
        rc, res, _ = self._run(
            "init", "--workbench", str(desk_cross), cwd=str(self.base),
            env={"ANTIGRAVITY_CONVERSATION_ID": "sec-cross", "ANTIGRAVITY_ROOT_CONVERSATION_ID": "sec-cross"},
        )
        self.assertEqual((rc, res["ok"]), (0, True))
        self.assertIsNone(employees.current_secretary_session(str(desk_cross)))

        # 3. With AGY_SECRETARY_* env present, init does not auto-activate.
        desk_pref = self.base / "desk-pref"
        desk_pref.mkdir()
        rc, res, _ = self._run(
            "init", cwd=str(desk_pref),
            env={
                "ANTIGRAVITY_CONVERSATION_ID": "sec-pref",
                "ANTIGRAVITY_ROOT_CONVERSATION_ID": "sec-pref",
                "AGY_SECRETARY_EXTRA": "1",
            },
        )
        self.assertEqual((rc, res["ok"]), (0, True))
        self.assertIsNone(employees.current_secretary_session(str(desk_pref)))

        # 4. In-directory init with matching top-level CID/ROOT_CID auto-activates current session atomically.
        rc, res, _ = self._run(
            "init",
            env={"ANTIGRAVITY_CONVERSATION_ID": "sec-auto-1", "ANTIGRAVITY_ROOT_CONVERSATION_ID": "sec-auto-1"},
        )
        self.assertEqual((rc, res["ok"], res["data"]["schemaVersion"]), (0, True, layout.SCHEMA_VERSION))
        session = employees.current_secretary_session(self.root)
        assert session is not None
        self.assertEqual(session["conversationId"], "sec-auto-1")

        # 5. Re-running init under a different top-level CID is a read-only no-op and never hijacks.
        ledger_path = self.desk / ".secretary" / "state" / "ledger.json"
        ino_active = ledger_path.stat().st_ino
        rc, res, _ = self._run(
            "init",
            env={"ANTIGRAVITY_CONVERSATION_ID": "sec-other-2", "ANTIGRAVITY_ROOT_CONVERSATION_ID": "sec-other-2"},
        )
        self.assertEqual((rc, res["ok"]), (0, True))
        self.assertEqual(ledger_path.stat().st_ino, ino_active)
        session_after = employees.current_secretary_session(self.root)
        assert session_after is not None
        self.assertEqual(session_after["conversationId"], "sec-auto-1")
        self.assertEqual(session_after["generation"], session["generation"])

        # 6. After /secretary off (session is None), re-running init stays read-only no-op and does not re-activate.
        employees.deactivate_secretary(self.root, "sec-auto-1")
        self.assertIsNone(employees.current_secretary_session(self.root))
        ino_off = ledger_path.stat().st_ino
        rc, res, _ = self._run(
            "init",
            env={"ANTIGRAVITY_CONVERSATION_ID": "sec-other-3", "ANTIGRAVITY_ROOT_CONVERSATION_ID": "sec-other-3"},
        )
        self.assertEqual((rc, res["ok"]), (0, True))
        self.assertEqual(ledger_path.stat().st_ino, ino_off)
        self.assertIsNone(employees.current_secretary_session(self.root))

    def test_usage_errors_disable_abbrev_and_reject_grant_without_stdin(self) -> None:
        r_fd, w_fd = os.pipe()
        self.addCleanup(os.close, r_fd)
        self.addCleanup(os.close, w_fd)
        cases = (
            ("employee", "launch", "--path", "worktrees/x", "--text", "ok", "--g=foo"),
            ("mail", "send", "--to", "a" * 64, "--text-file", "-", "--grant", "allow"),
            ("mail", "send", "--to", "a" * 64, "--text-file", "-", "--grant=allow"),
            ("mail", "send", "--to", "a" * 64, "--text-file", "-", "--grant-file", "plan.txt"),
            ("employee", "launch", "--path", "worktrees/x", "--text-file", "-", "--grant", "allow"),
        )
        for args in cases:
            with self.subTest(args=args):
                proc = subprocess.run(
                    [sys.executable, "-B", CTL, *args],
                    cwd=self.root,
                    env=self.base_env,
                    stdin=r_fd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=5,
                )
                self.assertEqual(proc.returncode, 2, (args, proc.stdout, proc.stderr))
                self.assertEqual(proc.stderr, "")
                self.assertNotIn("ambiguous option", proc.stdout)
                payload = json.loads(proc.stdout.strip())
                self.assertFalse(payload["ok"])
                self.assertIn("unrecognized arguments:", payload["error"])

    def test_employee_agy_arg_with_workbench_options(self) -> None:
        desk = str(self.desk)
        for argv in (
            ["--workbench", desk, "employee", "launch", "--path", "worktrees/x", "--text", "ok", "--agy-arg", "--mode"],
            [f"--workbench={desk}", "employee", "register", "--path", "worktrees/x", "--agy-arg", "--mode"],
            ["employee", "--workbench", desk, "launch", "--path", "worktrees/x", "--text", "ok", "--agy-arg", "--mode"],
        ):
            with self.subTest(argv=argv):
                ns = secretaryctl._build_parser().parse_args(secretaryctl._normalize_agy_args(argv))
                self.assertEqual(ns.agy_arg, ["--mode"])
                self.assertEqual(ns.workbench, desk)
        for unchanged in (
            ["employee", "register", "--path", "x", "--", "--agy-arg", "--mode"],
            ["--workbench", "--", "employee", "register", "--path", "x", "--agy-arg", "--mode"],
        ):
            with self.subTest(unchanged=unchanged):
                self.assertEqual(secretaryctl._normalize_agy_args(unchanged), unchanged)


if __name__ == "__main__":
    unittest.main()
