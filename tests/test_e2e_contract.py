from __future__ import annotations

import json
import os
import re
import shlex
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


class TestSecretaryE2EContract(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wb_dir = os.path.join(self.tmp.name, "workbench")
        os.makedirs(self.wb_dir, exist_ok=True)
        self.outside_dir = os.path.join(self.tmp.name, "outside_repo")
        os.makedirs(self.outside_dir, exist_ok=True)
        self.art_dir = os.path.join(self.tmp.name, "artifacts")
        os.makedirs(self.art_dir, exist_ok=True)
        self.conv_id = "e2e-conv-001"
        self.env = {**os.environ, "PLUGIN_ROOT": REPO_ROOT}

    def _run_hook(self, event: str, **extra: Any) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "conversationId": self.conv_id,
            "artifactDirectoryPath": self.art_dir,
            "cwd": self.wb_dir,
            "hookEventName": event,
        }
        payload.update(extra)
        proc = subprocess.run(
            [sys.executable, HOOK_SCRIPT],
            input=json.dumps(payload, ensure_ascii=False),
            capture_output=True,
            text=True,
            cwd=self.wb_dir,
            env=self.env,
            timeout=15,
        )
        self.assertEqual(proc.returncode, 0, f"hook stderr: {proc.stderr}")
        return json.loads(proc.stdout.strip() or "{}")

    def _run_ctl(self, args: list[str], *, stdin_text: str | None = None) -> tuple[int, dict[str, Any]]:
        cmd = [sys.executable, CTL_SCRIPT, *args]
        proc = subprocess.run(
            cmd,
            input=stdin_text,
            capture_output=True,
            text=True,
            cwd=self.wb_dir,
            env=self.env,
            timeout=15,
        )
        data = json.loads(proc.stdout.strip() or "{}")
        return proc.returncode, data

    def _run_ctl_with_post_hook(self, args: list[str], *, stdin_text: str | None = None) -> dict[str, Any]:
        cmd_str = " ".join([sys.executable, CTL_SCRIPT, *args])
        pre = self._run_hook(
            "PreToolUse",
            toolCall={"name": "run_command", "args": {"CommandLine": cmd_str}},
        )
        self.assertEqual(pre.get("decision"), "allow", f"unexpected PreToolUse: {pre}")
        rc, data = self._run_ctl(args, stdin_text=stdin_text)
        self.assertEqual(rc, 0, f"secretaryctl failed: {data}")
        self._run_hook(
            "PostToolUse",
            toolCall={"name": "run_command", "args": {"CommandLine": cmd_str}},
        )
        return data

    def _enter_active_via_subprocesses(self) -> None:
        pre = self._run_hook("PreInvocation", invocationNum=0, lastUserInput="/secretary")
        self.assertIn("injectSteps", pre)
        self._run_ctl_with_post_hook(["session", "enter", "--workbench", self.wb_dir])
        linear_sample = json.dumps(
            [
                {
                    "identifier": "ENG-101",
                    "title": "Finish E2E contract",
                    "state": {"name": "In Progress"},
                    "priority": 1,
                    "dueDate": "2026-12-20",
                    "updatedAt": "2026-12-11T00:00:00Z",
                    "url": "https://linear.app/eng/issue/ENG-101",
                    "labels": {"nodes": [{"name": "secretary"}]},
                }
            ]
        )
        ing = self._run_ctl_with_post_hook(
            ["radar", "ingest-linear", "--workbench", self.wb_dir, "--stdin"],
            stdin_text=linear_sample,
        )
        self.assertTrue(ing["ok"])
        self.assertEqual(ing["data"]["count"], 1)
        tidy = self._run_ctl_with_post_hook(["tidy", "--workbench", self.wb_dir, "--mode", "enter"])
        self.assertTrue(tidy["ok"])

    def test_1_full_lifecycle_enter_linear_tidy_views(self) -> None:
        # Uninitialized dir -> SessionStart returns {}
        self.assertEqual(self._run_hook("SessionStart"), {})

        # Enter flow -> ACTIVE -> views generated
        self._enter_active_via_subprocesses()
        for view in ("DASHBOARD.md", "TASKS.md", "EMPLOYEES.md"):
            self.assertTrue(
                os.path.isfile(os.path.join(self.wb_dir, view)),
                f"Expected rendered view {view} to exist",
            )

        # New conversation on initialized workbench -> SessionStart emits D2 prompt
        other_conv = self._run_hook("SessionStart", conversationId="e2e-conv-fresh")
        self.assertIn("injectSteps", other_conv)
        msg = other_conv["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("/secretary", msg)

    def test_2_guardrails_write_and_command_enforcement(self) -> None:
        self._enter_active_via_subprocesses()

        # Deny write_file outside workbench, to .secretary/, and to rendered views
        for forbidden in (
            os.path.join(self.outside_dir, "hack.py"),
            os.path.join(self.wb_dir, ".secretary", "ledger.json"),
            os.path.join(self.wb_dir, "DASHBOARD.md"),
        ):
            res = self._run_hook(
                "PreToolUse",
                toolCall={"name": "write_file", "args": {"Path": forbidden, "Content": "x"}},
            )
            self.assertEqual(res.get("decision"), "deny", f"should deny write to {forbidden}")

        # Deny Tier B commands
        for bad_cmd in ("git commit -m test",):
            res = self._run_hook(
                "PreToolUse",
                toolCall={"name": "run_command", "args": {"CommandLine": bad_cmd}},
            )
            self.assertEqual(res.get("decision"), "deny", f"should deny cmd: {bad_cmd}")

        # Allow free-write areas and secretaryctl.py
        for allowed in (
            os.path.join(self.wb_dir, "inbox", "note.md"),
            os.path.join(self.wb_dir, "notes", "summary.md"),
            os.path.join(self.wb_dir, "recipes", "custom.md"),
        ):
            res = self._run_hook(
                "PreToolUse",
                toolCall={"name": "write_file", "args": {"Path": allowed, "Content": "# ok\n"}},
            )
            self.assertEqual(res.get("decision"), "allow", f"should allow write to {allowed}")

        ctl_res = self._run_hook(
            "PreToolUse",
            toolCall={
                "name": "run_command",
                "args": {"CommandLine": f"{sys.executable} {CTL_SCRIPT} item list --workbench {self.wb_dir}"},
            },
        )
        self.assertEqual(ctl_res.get("decision"), "allow")

        orca_send_res = self._run_hook(
            "PreToolUse",
            toolCall={
                "name": "run_command",
                "args": {"CommandLine": "orca terminal send --terminal term_1 --text hello --enter"},
            },
        )
        self.assertEqual(orca_send_res.get("decision"), "allow")

    def test_3_compact_reanchor_and_l1_reminder_dedup(self) -> None:
        self._enter_active_via_subprocesses()

        # Add an already-due urgent reminder
        added = self._run_ctl_with_post_hook(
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
        self.assertTrue(added["ok"])

        # /compact re-anchor (twice -> idempotent)
        for step_count in (8, 2):
            reanchor = self._run_hook(
                "PreInvocation",
                invocationNum=0,
                initialNumSteps=step_count,
                lastUserInput="/compact",
            )
            self.assertIn("injectSteps", reanchor)
            body = reanchor["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("<secretary_reanchor>", body)
            self.assertIn(os.path.realpath(self.wb_dir), body)
            self.assertIn("SKILL.md", body)

        # L1 due reminder fires once, then deduplicates within cooldown
        first_l1 = self._run_hook(
            "PreInvocation",
            invocationNum=0,
            initialNumSteps=3,
            lastUserInput="今天有什么安排？",
        )
        self.assertIn("injectSteps", first_l1)
        self.assertIn("【秘书 L1 轻量提醒】", first_l1["injectSteps"][0]["systemMessage"]["systemMessage"])

        second_l1 = self._run_hook(
            "PreInvocation",
            invocationNum=0,
            initialNumSteps=4,
            lastUserInput="继续说说",
        )
        self.assertEqual(second_l1, {})

    def test_4_exit_gate_tidy_and_stop_loop_guard(self) -> None:
        self._enter_active_via_subprocesses()
        # Ensure exitRequestedAt (1s ISO resolution) is strictly newer than enter tidy's lastTidyAt.
        time.sleep(1.05)

        # Request exit
        req = self._run_hook("PreInvocation", invocationNum=0, lastUserInput="/secretary exit")
        self.assertIn("injectSteps", req)

        # Direct session exit without tidy --mode exit -> denied
        deny_exit = self._run_hook(
            "PreToolUse",
            toolCall={
                "name": "run_command",
                "args": {"CommandLine": f"{sys.executable} {CTL_SCRIPT} session exit --workbench {self.wb_dir}"},
            },
        )
        self.assertEqual(deny_exit.get("decision"), "deny")

        # Stop before tidy -> continue; with continuationActive=True -> {}
        self.assertEqual(self._run_hook("Stop").get("decision"), "continue")
        self.assertEqual(self._run_hook("Stop", continuationActive=True), {})

        # Run tidy --mode exit -> Stop still returns continue until session exit runs
        self._run_ctl_with_post_hook(["tidy", "--workbench", self.wb_dir, "--mode", "exit"])
        stop_after_tidy = self._run_hook("Stop")
        self.assertEqual(stop_after_tidy.get("decision"), "continue")
        self.assertIn("session exit", stop_after_tidy.get("reason", ""))

        # Now session exit succeeds and returns to INACTIVE
        exit_res = self._run_ctl_with_post_hook(["session", "exit", "--workbench", self.wb_dir])
        self.assertTrue(exit_res["ok"])
        self.assertEqual(exit_res["status"], "exited")
        self.assertEqual(self._run_hook("Stop"), {})

        # Back in INACTIVE: git commit is allowed again
        after_exit = self._run_hook(
            "PreToolUse",
            toolCall={"name": "run_command", "args": {"CommandLine": "git commit -m ok"}},
        )
        self.assertEqual(after_exit.get("decision"), "allow")

    def test_6_injected_commands_executable_and_hardened_guardrails_e2e(self) -> None:
        # 1. Execute exact commands injected by PreInvocation (/secretary and /secretary exit)
        pre_enter = self._run_hook("PreInvocation", invocationNum=0, lastUserInput="/secretary")
        enter_msg = pre_enter["injectSteps"][0]["systemMessage"]["systemMessage"]
        enter_cmds = re.findall(r"`(python3 [^`]+)`", enter_msg)
        self.assertGreaterEqual(len(enter_cmds), 2, f"Expected injected enter commands in: {enter_msg}")
        for cmd_str in enter_cmds:
            pre = self._run_hook(
                "PreToolUse",
                toolCall={"name": "run_command", "args": {"CommandLine": cmd_str}},
            )
            self.assertEqual(pre.get("decision"), "allow", f"Injected cmd not allowed: {cmd_str} -> {pre}")
            tokens = shlex.split(cmd_str)
            proc = subprocess.run(
                [sys.executable, *tokens[1:]],
                capture_output=True,
                text=True,
                cwd=self.wb_dir,
                env=self.env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"Injected cmd failed: {cmd_str}\n{proc.stdout}\n{proc.stderr}")
            self._run_hook(
                "PostToolUse",
                toolCall={"name": "run_command", "args": {"CommandLine": cmd_str}},
            )

        # 2. secretaryctl with quoted 'git commit', 'pytest', '->' is allowed and runs cleanly
        rich_cmd = (
            f"{shlex.quote(sys.executable)} {shlex.quote(CTL_SCRIPT)} item add "
            f"--workbench {shlex.quote(self.wb_dir)} --kind todo "
            '--title "Plan -> Work" --detail "Ask worker to run pytest and git commit"'
        )
        pre_rich = self._run_hook(
            "PreToolUse",
            toolCall={"name": "run_command", "args": {"CommandLine": rich_cmd}},
        )
        self.assertEqual(pre_rich.get("decision"), "allow", f"Expected allow for rich text cmd: {pre_rich}")
        rich_tokens = shlex.split(rich_cmd)
        rc_rich, data_rich = self._run_ctl(rich_tokens[2:])
        self.assertEqual(rc_rich, 0)
        self.assertTrue(data_rich["ok"])

        # 3. radar ingest-linear --file avoids pipe ask and works E2E
        lin_file = os.path.join(self.wb_dir, "inbox", "linear.json")
        with open(lin_file, "w", encoding="utf-8") as fh:
            json.dump([{"identifier": "ENG-202", "title": "File ingest"}], fh)
        file_ing = self._run_ctl_with_post_hook(
            ["radar", "ingest-linear", "--workbench", self.wb_dir, "--file", lin_file]
        )
        self.assertTrue(file_ing["ok"])
        self.assertEqual(file_ing["data"]["count"], 1)

        # 4. Spoofed local secretaryctl.py and cross-workbench --workbench are denied
        os.makedirs(os.path.join(self.wb_dir, "scripts"), exist_ok=True)
        with open(os.path.join(self.wb_dir, "scripts", "secretaryctl.py"), "w", encoding="utf-8") as fh:
            fh.write("print('fake')\n")
        spoof_res = self._run_hook(
            "PreToolUse",
            toolCall={"name": "run_command", "args": {"CommandLine": "python3 ./scripts/secretaryctl.py session status"}},
        )
        self.assertEqual(spoof_res.get("decision"), "deny")

        cross_res = self._run_hook(
            "PreToolUse",
            toolCall={
                "name": "run_command",
                "args": {"CommandLine": f"{sys.executable} {CTL_SCRIPT} session status --workbench {self.outside_dir}"},
            },
        )
        self.assertEqual(cross_res.get("decision"), "deny")

        # 5. session exit CLI returns non-zero before tidy --mode exit
        rc_premature, out_premature = self._run_ctl(["session", "exit", "--workbench", self.wb_dir])
        self.assertNotEqual(rc_premature, 0)
        self.assertFalse(out_premature["ok"])
        self.assertEqual(out_premature["status"], "needs_tidy")

        # 6. Execute exact commands injected by /secretary exit
        pre_exit = self._run_hook("PreInvocation", invocationNum=0, lastUserInput="/secretary exit")
        exit_msg = pre_exit["injectSteps"][0]["systemMessage"]["systemMessage"]
        exit_cmds = re.findall(r"`(python3 [^`]+)`", exit_msg)
        self.assertEqual(len(exit_cmds), 2, f"Expected 2 injected exit commands in: {exit_msg}")
        for cmd_str in exit_cmds:
            pre = self._run_hook(
                "PreToolUse",
                toolCall={"name": "run_command", "args": {"CommandLine": cmd_str}},
            )
            self.assertEqual(pre.get("decision"), "allow", f"Injected exit cmd not allowed: {cmd_str} -> {pre}")
            tokens = shlex.split(cmd_str)
            proc = subprocess.run(
                [sys.executable, *tokens[1:]],
                capture_output=True,
                text=True,
                cwd=self.wb_dir,
                env=self.env,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, f"Injected exit cmd failed: {cmd_str}\n{proc.stdout}\n{proc.stderr}")
            self._run_hook(
                "PostToolUse",
                toolCall={"name": "run_command", "args": {"CommandLine": cmd_str}},
            )
        self.assertEqual(self._run_hook("Stop"), {})

    def test_5_skill_frontmatter_and_plugin_validate_strict(self) -> None:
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
        self.assertEqual(report.get("name"), "secretary")
        self.assertEqual((report.get("components") or {}).get("skills"), 1)
        errors_or_warnings = [
            f for f in (report.get("findings") or [])
            if f.get("severity") in ("error", "warning")
        ]
        self.assertEqual(errors_or_warnings, [], f"Unexpected findings: {errors_or_warnings}")


if __name__ == "__main__":
    unittest.main()
