"""Real-subprocess end-to-end workflow and plugin cleanliness contract tests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

PACKAGE = Path(__file__).resolve().parents[1]
SCRIPTS = PACKAGE / "scripts"
CTL = str(SCRIPTS / "secretaryctl.py")
HOOK = str(SCRIPTS / "hook_dispatcher.py")
sys.path.insert(0, str(SCRIPTS))

import employees
import layout
import workbench as wb

_STUB_AGY = (
    "#!/usr/bin/env python3\nimport json, os, sys\n"
    "open(os.environ['STUB_AGY_OUT'], 'w', encoding='utf-8').write(json.dumps({'argv': sys.argv[1:], 'env': dict(os.environ)}))\n"
)
_STUB_REX = (
    "#!/usr/bin/env python3\nimport json, os, subprocess, sys\nargs = sys.argv[1:]\n"
    "if os.environ.get('STUB_REX_OUT'):\n"
    "    open(os.environ['STUB_REX_OUT'], 'w', encoding='utf-8').write(json.dumps({'argv': args}))\n"
    "cwd = args[args.index('-c') + 1] if '-c' in args else None\n"
    "rc = subprocess.run(args[args.index('--') + 1:], cwd=cwd, check=False).returncode\n"
    "if rc: raise SystemExit(rc)\nprint(json.dumps({'block_ids': ['blk-e2e-1']}))\n"
)


def _wait_watcher(root: str, actor: str, generation: str, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if wb.is_watcher_active(root, actor, generation):
            return True
        time.sleep(0.02)
    return False


class TestE2EContract(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()

        self.bin_dir = self.base / "bin"
        self.bin_dir.mkdir()
        for name, body in (("agy", _STUB_AGY), ("rex", _STUB_REX)):
            path = self.bin_dir / name
            path.write_text(body, encoding="utf-8")
            path.chmod(0o700)

        self.repo = self.base / "repo"
        self.repo.mkdir()
        git_env = {**os.environ, "GIT_AUTHOR_NAME": "T", "GIT_AUTHOR_EMAIL": "t@e.co",
                   "GIT_COMMITTER_NAME": "T", "GIT_COMMITTER_EMAIL": "t@e.co"}
        subprocess.run(["git", "init", "-q"], cwd=str(self.repo), env=git_env, check=True)
        (self.repo / "README.md").write_text("# Demo\n", encoding="utf-8")
        subprocess.run(["git", "add", "README.md"], cwd=str(self.repo), env=git_env, check=True)
        subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=str(self.repo), env=git_env, check=True)
        self.sha = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=str(self.repo), text=True).strip()

        self.desk, self.art = self.base / "desk", self.base / "artifacts"
        self.desk.mkdir()
        self.art.mkdir()
        self.root = str(self.desk)
        self.stub_out = self.base / "agy_launch.json"
        self.stub_path = f"{self.bin_dir}:{os.environ.get('PATH', '/usr/bin:/bin')}"

    def _ctl(self, *args: str, cwd: str | None = None, env: dict[str, str] | None = None) -> tuple[int, dict, str]:
        proc = subprocess.run(
            [sys.executable, "-B", CTL, *args],
            cwd=cwd or self.root, env={"PATH": self.stub_path, **(env or {})},
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.stderr, "", proc.stderr)
        lines = proc.stdout.splitlines()
        self.assertEqual(len(lines), 1, proc.stdout)
        return proc.returncode, json.loads(lines[0]), proc.stdout

    def _hook(self, payload: dict, *, env: dict[str, str] | None = None) -> dict:
        proc = subprocess.run(
            [sys.executable, "-B", HOOK],
            input=json.dumps(payload, ensure_ascii=False), cwd=str(PACKAGE),
            env={"PATH": self.stub_path, **(env or {})}, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return json.loads(proc.stdout)

    def test_full_secretary_employee_e2e_lifecycle(self) -> None:
        sec_cid, emp_cid = "sec-e2e-1", "emp-e2e-1"
        sec_env = {"ANTIGRAVITY_CONVERSATION_ID": sec_cid}

        # 1. init + secretary /secretary PreInvocation activation.
        self.assertEqual(self._ctl("init", "--root", str(self.repo))[0], 0)
        hook_out = self._hook({
            "hookEventName": "PreInvocation", "conversationId": sec_cid, "rootConversationId": sec_cid,
            "cwd": self.root, "artifactDirectoryPath": str(self.art), "invocationNum": 0, "lastUserInput": "/secretary",
        })
        hook_msg = hook_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("<agy-secretary>", hook_msg)
        self.assertIn("[AGY_SECRETARY_BOOTSTRAP]", hook_msg)
        self.assertIn("[/AGY_SECRETARY_BOOTSTRAP]", hook_msg)
        # Snapshot fenced body stays within the 8192-char budget; empty/small desk JSON <= 10KB.
        fence_parts = hook_msg.split("~~~~\n")
        self.assertGreaterEqual(len(fence_parts), 3)
        self.assertLessEqual(len(fence_parts[1]), 8192)
        self.assertLessEqual(len(json.dumps(hook_out, ensure_ascii=True).encode("ascii")), 10240)
        sec_session = employees.current_secretary_session(self.root)
        assert sec_session is not None
        sec_gen = sec_session["generation"]

        # 2. Real git worktree under <desk>/worktrees/... + employee register (no hardcoded --mode auto).
        wt = self.desk / "worktrees" / "repo-1"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "--detach", "-q", str(wt), self.sha], check=True)
        rc, res, raw_reg = self._ctl("employee", "register", "--path", str(wt), "--source-repo", "org/repo", "--ref", "main", "--sha", self.sha)
        self.assertEqual((rc, set(res["data"].keys())), (0, {"id", "cwd", "argv"}))
        emp_id, emp_cwd, argv = res["data"]["id"], res["data"]["cwd"], res["data"]["argv"]
        self.assertNotIn("--mode", argv)
        self.assertNotIn("auto", argv)

        # 3. Launch via stub `rex run --shell=none -- *argv`; verify clean env handoff.
        rex_out = subprocess.check_output(
            ["rex", "run", "-c", emp_cwd, "--focus=false", "--json", "--shell=none", "--", *argv],
            env={**sec_env, "PATH": self.stub_path, "STUB_AGY_OUT": str(self.stub_out)}, text=True, timeout=10,
        )
        self.assertEqual(json.loads(rex_out)["block_ids"], ["blk-e2e-1"])
        launched = json.loads(self.stub_out.read_text(encoding="utf-8"))
        self.assertNotIn("ANTIGRAVITY_CONVERSATION_ID", launched["env"])
        self.assertEqual(launched["argv"][-2], "-i")
        launched_prompt = launched["argv"][-1]
        self.assertIn("/swarm", launched_prompt)
        self.assertIn("native_swarm/SKILL.md", launched_prompt)
        self.assertIn("swarm-addon.md", launched_prompt)
        self.assertIn("mail claim", launched_prompt)
        emp_gen = launched["env"][layout.ENV_GENERATION]
        emp_env = {
            layout.ENV_ROOT: launched["env"][layout.ENV_ROOT], layout.ENV_ID: emp_id,
            layout.ENV_GENERATION: emp_gen, "ANTIGRAVITY_CONVERSATION_ID": emp_cid,
        }

        # 4. Secretary sends task.
        task_text = "只读核验提交并汇报 [TASK_SENTINEL_E2E]"
        rc, res, raw_send = self._ctl("mail", "send", "--to", emp_id, "--text", task_text, env=sec_env)
        self.assertEqual(rc, 0, res)
        self.assertNotIn(task_text, raw_reg)
        self.assertNotIn(task_text, raw_send)
        self.assertNotIn(emp_gen, raw_send)

        # 5. Employee PreInvocation binds CID & wakes; mail claim receives task.
        emp_pre = self._hook({
            "hookEventName": "PreInvocation", "conversationId": emp_cid, "rootConversationId": emp_cid,
            "cwd": emp_cwd, "artifactDirectoryPath": str(self.art), "invocationNum": 0, "lastUserInput": "start",
        }, env=emp_env)
        self.assertIn("mail claim", emp_pre["injectSteps"][0]["systemMessage"]["systemMessage"])
        for s in (task_text, emp_gen):
            self.assertNotIn(s, json.dumps(emp_pre))

        rc, res, _ = self._ctl("mail", "claim", cwd=emp_cwd, env=emp_env)
        self.assertEqual((rc, len(res["data"]["messages"])), (0, 1))
        self.assertEqual(res["data"]["messages"][0]["text"], task_text)

        # 6. Secretary watches; employee replies -> sub-second wake, zero leak.
        sec_watch = subprocess.Popen(
            [sys.executable, "-B", CTL, "mail", "watch", "--timeout", "10", "--poll-interval", "1"],
            cwd=self.root, env={"PATH": self.stub_path, **sec_env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(lambda: (sec_watch.kill(), sec_watch.wait()) if sec_watch.poll() is None else None)
        self.assertTrue(_wait_watcher(self.root, "secretary", sec_gen))

        reply_text = "HEAD 已核验通过 [REPLY_SENTINEL_E2E]"
        t0 = time.monotonic()
        self.assertEqual(self._ctl("mail", "send", "--text", reply_text, cwd=emp_cwd, env=emp_env)[0], 0)
        sw_out, sw_err = sec_watch.communicate(timeout=5)
        self.assertEqual(sec_watch.returncode, 0, sw_err)
        self.assertLess(time.monotonic() - t0, 1.0)
        self.assertEqual(json.loads(sw_out)["data"]["status"], "mail_arrived")
        for s in (reply_text, task_text, emp_gen):
            self.assertNotIn(s, sw_out)

        # 7. Employee hangs background mail watch -> Stop hook allows idle exit.
        emp_watch = subprocess.Popen(
            [sys.executable, "-B", CTL, "mail", "watch", "--timeout", "10", "--poll-interval", "1"],
            cwd=emp_cwd, env={"PATH": self.stub_path, **emp_env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(lambda: (emp_watch.kill(), emp_watch.wait()) if emp_watch.poll() is None else None)
        self.assertTrue(_wait_watcher(self.root, emp_id, emp_gen))
        stop_out = self._hook({
            "hookEventName": "Stop", "conversationId": emp_cid, "rootConversationId": emp_cid,
            "cwd": emp_cwd, "artifactDirectoryPath": str(self.art),
            "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "fullyIdle": True,
        }, env=emp_env)
        self.assertEqual(stop_out, {})

        # 8. Secretary claims reply, records project/PR, writes note, renders and verifies views.
        rc, res, _ = self._ctl("mail", "claim", env=sec_env)
        self.assertEqual((rc, res["data"]["messages"][0]["text"]), (0, reply_text))
        self.assertEqual(self._ctl("record", "project", "--id", "repo", "--path", str(self.repo), "--remote", "origin")[0], 0)
        self.assertEqual(self._ctl(
            "record", "pr", "--key", "org/repo#7", "--state", "OPEN", "--title", "E2E PR",
            "--source-repo", "org/repo", "--ref", "main", "--sha", self.sha, "--no-conflict",
        )[0], 0)
        self.assertEqual(self._ctl("notes", "write", "--kind", "project", "--topic", "e2e-note", "--expected-revision", "0", "--text", "核验完成")[0], 0)
        self.assertEqual(self._ctl("render")[0], 0)
        for rel in ("DASHBOARD.md", "EMPLOYEES.md", "TASKS.md", "prs/README.md"):
            self.assertTrue((self.desk / rel).read_text(encoding="utf-8").startswith(layout.GENERATED_MARKER + "\n"), rel)
        self.assertIn("org/repo#7", (self.desk / "DASHBOARD.md").read_text(encoding="utf-8"))
        self.assertIn(emp_id, (self.desk / "EMPLOYEES.md").read_text(encoding="utf-8"))

        # 8b. Multilingual loaded desk stays strictly within 8192-char snapshot body budget.
        for i in range(10):
            self.assertEqual(
                self._ctl(
                    "notes", "write", "--kind", "followup", "--topic", f"中文待办-{i:02d}-{'甲' * 40}",
                    "--expected-revision", "0", "--text", "多语言摘要测试内容" * 20, env=sec_env,
                )[0],
                0,
            )
            self.assertEqual(
                self._ctl(
                    "notes", "write", "--kind", "user", "--topic", f"中文偏好-{i:02d}-{'乙' * 40}",
                    "--expected-revision", "0", "--text", "长期偏好记录内容" * 20, env=sec_env,
                )[0],
                0,
            )
            self.assertEqual(
                self._ctl(
                    "notes", "write", "--kind", "project", "--topic", f"中文项目-{i:02d}-{'丙' * 40}",
                    "--expected-revision", "0", "--text", "项目进展核验记录" * 20, env=sec_env,
                )[0],
                0,
            )
        loaded_out = self._hook({
            "hookEventName": "PreInvocation", "conversationId": sec_cid, "rootConversationId": sec_cid,
            "cwd": self.root, "artifactDirectoryPath": str(self.art), "invocationNum": 0, "lastUserInput": "/secretary",
        })
        loaded_msg = loaded_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        loaded_fence = loaded_msg.split("~~~~\n")
        self.assertGreaterEqual(len(loaded_fence), 3)
        self.assertLessEqual(len(loaded_fence[1]), 8192)
        self.assertEqual(loaded_msg.count("[AGY_SECRETARY_BOOTSTRAP]"), 1)
        self.assertEqual(loaded_msg.count("[/AGY_SECRETARY_BOOTSTRAP]"), 1)

        # 9. employee retire wakes employee watcher with endpoint_retired.
        self.assertEqual(self._ctl("employee", "retire", "--id", emp_id)[0], 0)
        ew_out, ew_err = emp_watch.communicate(timeout=5)
        self.assertEqual(emp_watch.returncode, 0, ew_err)
        self.assertEqual(json.loads(ew_out)["data"]["status"], "endpoint_retired")

    def test_employee_launch_bootstrap_and_snapshot_cas_e2e(self) -> None:
        sec_cid, sec_cid_2, emp_cid = "sec-e2e-launch-1", "sec-e2e-launch-2", "emp-e2e-launch-1"
        sec_env = {"ANTIGRAVITY_CONVERSATION_ID": sec_cid}
        rex_out_path = self.base / "rex_launch.json"

        # 1. Init workbench and activate secretary.
        self.assertEqual(self._ctl("init", "--root", str(self.repo))[0], 0)
        self._hook({
            "hookEventName": "PreInvocation", "conversationId": sec_cid, "rootConversationId": sec_cid,
            "cwd": self.root, "artifactDirectoryPath": str(self.art), "invocationNum": 0, "lastUserInput": "/secretary",
        })

        # 1a. Baseline (register + mail send) writes ledger.json and DASHBOARD.md twice.
        ledger_path = self.desk / ".secretary" / "state" / "ledger.json"
        dash_path = self.desk / "DASHBOARD.md"
        base_dir = self.desk / "worktrees" / "baseline-emp"
        base_dir.mkdir(parents=True)
        ino_l0, ino_d0 = ledger_path.stat().st_ino, dash_path.stat().st_ino
        rc, base_reg, _ = self._ctl("employee", "register", "--path", str(base_dir))
        self.assertEqual(rc, 0)
        ino_l1, ino_d1 = ledger_path.stat().st_ino, dash_path.stat().st_ino
        self.assertNotEqual(ino_l1, ino_l0)
        self.assertNotEqual(ino_d1, ino_d0)
        base_id = base_reg["data"]["id"]
        self.assertEqual(self._ctl("mail", "send", "--to", base_id, "--text", "baseline ping", env=sec_env)[0], 0)
        ino_l2, ino_d2 = ledger_path.stat().st_ino, dash_path.stat().st_ino
        self.assertNotEqual(ino_l2, ino_l1)
        self.assertNotEqual(ino_d2, ino_d1)
        self.assertEqual(self._ctl("employee", "retire", "--id", base_id)[0], 0)

        # 1b. One-stop `employee launch` creates detached worktree, registers, mails & launches in one txn.
        task_text = "一站式派发核验任务 [LAUNCH_TASK_SENTINEL]"
        ino_l_pre, ino_d_pre = ledger_path.stat().st_ino, dash_path.stat().st_ino
        rc, launch_res, raw_launch = self._ctl(
            "employee", "launch",
            "--path", "worktrees/launch-emp",
            "--repo", str(self.repo),
            "--sha", self.sha,
            "--source-repo", "org/repo",
            "--ref", "main",
            "--auto",
            "--text", task_text,
            env={**sec_env, "STUB_AGY_OUT": str(self.stub_out), "STUB_REX_OUT": str(rex_out_path)},
        )
        self.assertEqual(rc, 0, raw_launch)
        self.assertEqual(set(launch_res["data"].keys()), {"id", "cwd", "blockId", "mail"})
        self.assertEqual(launch_res["data"]["blockId"], "blk-e2e-1")
        for forbidden in ("argv", "generation", task_text):
            self.assertNotIn(forbidden, raw_launch)
        self.assertNotEqual(ledger_path.stat().st_ino, ino_l_pre)
        self.assertNotEqual(dash_path.stat().st_ino, ino_d_pre)

        emp_id, emp_cwd = launch_res["data"]["id"], launch_res["data"]["cwd"]
        wt_head = subprocess.check_output(["git", "-C", emp_cwd, "rev-parse", "--verify", "HEAD"], text=True).strip()
        self.assertEqual(wt_head, self.sha)
        branch_ref = subprocess.run(["git", "-C", emp_cwd, "symbolic-ref", "-q", "HEAD"], capture_output=True, text=True)
        self.assertNotEqual(branch_ref.returncode, 0)

        rex_argv = json.loads(rex_out_path.read_text(encoding="utf-8"))["argv"]
        rex_cmd_tail = rex_argv[rex_argv.index("--") + 1:]
        self.assertIn("--mode", rex_cmd_tail)
        self.assertEqual(rex_cmd_tail[rex_cmd_tail.index("--mode") + 1], "auto")

        launched = json.loads(self.stub_out.read_text(encoding="utf-8"))
        self.assertNotIn("ANTIGRAVITY_CONVERSATION_ID", launched["env"])
        self.assertIn("--mode", launched["argv"])
        self.assertEqual(launched["argv"][launched["argv"].index("--mode") + 1], "auto")
        self.assertEqual(launched["argv"][-2], "-i")
        launched_prompt = launched["argv"][-1]
        for marker in ("/swarm", "native_swarm/SKILL.md", "swarm-addon.md", "mail claim"):
            self.assertIn(marker, launched_prompt)
        emp_gen = launched["env"][layout.ENV_GENERATION]
        emp_env = {
            layout.ENV_ROOT: launched["env"][layout.ENV_ROOT],
            layout.ENV_ID: emp_id,
            layout.ENV_GENERATION: emp_gen,
            "ANTIGRAVITY_CONVERSATION_ID": emp_cid,
        }

        # 2. Employee cold-start PreInvocation injects bootstrap + wake; steady-state PreInvocation is {}.
        pre_proc = subprocess.run(
            [sys.executable, "-B", HOOK],
            input=json.dumps({
                "hookEventName": "PreInvocation", "conversationId": emp_cid, "rootConversationId": emp_cid,
                "cwd": emp_cwd, "artifactDirectoryPath": str(self.art), "invocationNum": 0, "stepCount": 0,
                "lastUserInput": "start",
            }, ensure_ascii=False),
            cwd=str(PACKAGE), env={"PATH": self.stub_path, **emp_env}, capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(pre_proc.returncode, 0, pre_proc.stderr)
        pre_lines = pre_proc.stdout.splitlines()
        self.assertEqual(len(pre_lines), 1, pre_proc.stdout)
        pre_lines[0].encode("ascii")
        emp_pre = json.loads(pre_lines[0])
        emp_msg = emp_pre["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[AGY_SECRETARY_EMPLOYEE_BOOTSTRAP]", emp_msg)
        self.assertIn("[/AGY_SECRETARY_EMPLOYEE_BOOTSTRAP]", emp_msg)
        self.assertIn("preloaded:", emp_msg)
        self.assertIn("employee.md", emp_msg)
        self.assertIn("mail claim", emp_msg)
        for secret in (task_text, emp_gen):
            self.assertNotIn(secret, pre_lines[0])

        steady_out = self._hook({
            "hookEventName": "PreInvocation", "conversationId": emp_cid, "rootConversationId": emp_cid,
            "cwd": emp_cwd, "artifactDirectoryPath": str(self.art), "invocationNum": 1, "stepCount": 2,
            "lastUserInput": "continue",
        }, env=emp_env)
        self.assertEqual(steady_out, {})

        # 3. Employee claims task, replies, and secretary does zero-read CAS note write via snapshot rev.
        rc, claim_res, _ = self._ctl("mail", "claim", cwd=emp_cwd, env=emp_env)
        self.assertEqual((rc, len(claim_res["data"]["messages"])), (0, 1))
        self.assertEqual(claim_res["data"]["messages"][0]["text"], task_text)

        reply_text = "launch 闭环核验通过 [LAUNCH_REPLY_SENTINEL]"
        self.assertEqual(self._ctl("mail", "send", "--text", reply_text, cwd=emp_cwd, env=emp_env)[0], 0)
        rc, sec_claim, _ = self._ctl("mail", "claim", env=sec_env)
        self.assertEqual((rc, sec_claim["data"]["messages"][0]["text"]), (0, reply_text))

        long_cn_note = ("中文多字节项目进度与契约核验记录。" * 60) + "尾部标识"
        self.assertGreater(len(long_cn_note.encode("utf-8")), 2048)
        self.assertEqual(
            self._ctl("notes", "write", "--kind", "project", "--topic", "cas-cn-note", "--expected-revision", "0", "--text", long_cn_note, env=sec_env)[0],
            0,
        )

        takeover_out = self._hook({
            "hookEventName": "PreInvocation", "conversationId": sec_cid_2, "rootConversationId": sec_cid_2,
            "cwd": self.root, "artifactDirectoryPath": str(self.art), "invocationNum": 0, "lastUserInput": "/secretary",
        })
        takeover_msg = takeover_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        rev_match = re.search(r"project/cas-cn-note \([^|]+ \| rev=([0-9a-f]{64})\)", takeover_msg)
        self.assertIsNotNone(rev_match, takeover_msg)
        assert rev_match is not None
        snap_rev = rev_match.group(1)

        updated_cn_note = "免读直写 CAS 更新成功：" + ("新进度。" * 20)
        rc, cas_res, _ = self._ctl(
            "notes", "write", "--kind", "project", "--topic", "cas-cn-note",
            "--expected-revision", snap_rev, "--text", updated_cn_note,
            env={"ANTIGRAVITY_CONVERSATION_ID": sec_cid_2},
        )
        self.assertEqual(rc, 0, cas_res)
        self.assertTrue(cas_res["data"]["changed"])
        note_file = self.desk / layout.TOPIC_DIRS["project"] / "cas-cn-note.md"
        self.assertEqual(note_file.read_text(encoding="utf-8"), updated_cn_note)

        self.assertEqual(self._ctl("employee", "retire", "--id", emp_id)[0], 0)

    def test_plugin_validate_and_cleanliness_contract(self) -> None:
        agy_bin = shutil.which("agy")
        self.assertIsNotNone(agy_bin, "Expected agy CLI on PATH")
        proc = subprocess.run([agy_bin, "plugin", "validate", str(PACKAGE), "--strict", "--json"], capture_output=True, text=True, timeout=15)
        self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
        report = json.loads(proc.stdout)
        self.assertEqual((report["components"]["skills"], report["components"]["hooks"]), (1, 1))
        self.assertEqual([f for f in report.get("findings", []) if f.get("severity") in ("error", "warning")], [])

        hooks = json.loads((PACKAGE / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(set(hooks["agy-secretary-guard"].keys()), {"PreInvocation", "Stop"})
        self.assertNotIn("PreToolUse", hooks["agy-secretary-guard"])

        self.assertEqual(len(list((PACKAGE / "skills").rglob("SKILL.md"))), 1)
        skill_doc = (PACKAGE / "skills" / "secretary" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("disable-model-invocation: true", skill_doc)
        self.assertNotIn("[/AGY_SECRETARY_BOOTSTRAP]", skill_doc)
        self.assertIn('ctl() { python3 -B "<plugin_root>/scripts/secretaryctl.py" "$@"; }', skill_doc)
        self.assertLessEqual(len(skill_doc.splitlines()), 80)
        self.assertLess(len(skill_doc.encode("utf-8")), 7168)

        # Verify ctl() works under zsh/sh when plugin_root and workbench paths contain spaces.
        spaced_plugin = self.base / "plugin with spaces"
        spaced_plugin.symlink_to(PACKAGE)
        spaced_desk = self.base / "desk with spaces"
        spaced_desk.mkdir()
        shell_bin = shutil.which("zsh") or "/bin/sh"
        cmd = (
            f'ctl() {{ "{sys.executable}" -B "{spaced_plugin}/scripts/secretaryctl.py" "$@"; }}; '
            f'ctl probe --workbench "{spaced_desk}"'
        )
        ctl_proc = subprocess.run([shell_bin, "-c", cmd], capture_output=True, text=True, timeout=10)
        self.assertEqual(ctl_proc.returncode, 0, ctl_proc.stderr)
        self.assertEqual(json.loads(ctl_proc.stdout), {"ok": True, "data": {"status": "missing"}})
        emp_doc = (PACKAGE / "skills" / "secretary" / "references" / "employee.md").read_text(encoding="utf-8")
        self.assertFalse(emp_doc.lstrip().startswith("---"))
        for marker in ("/swarm", "native_swarm/SKILL.md", "swarm-addon.md", "Swarm Coordinator", ".secretary/"):
            self.assertIn(marker, emp_doc)
        for doc_rel in (
            "skills/secretary/references/rex-launch.md",
            "skills/secretary/SKILL.md",
            "README.md",
        ):
            self.assertIn("/swarm", (PACKAGE / doc_rel).read_text(encoding="utf-8"), doc_rel)

        targets = [PACKAGE / "hooks.json", PACKAGE / "plugin.json", PACKAGE / "README.md"]
        for folder in (PACKAGE / "scripts", PACKAGE / "skills"):
            targets.extend(p for p in folder.rglob("*") if p.is_file() and "__pycache__" not in p.parts and p.suffix != ".pyc")
        for path in targets:
            self.assertNotIn("orca", path.read_text(encoding="utf-8").lower(), f"Found 'orca' in {path}")

    def test_employee_mid_task_watch_wake_e2e(self) -> None:
        sec_cid, emp_cid = "sec-mid-e2e", "emp-mid-e2e"
        sec_env = {"ANTIGRAVITY_CONVERSATION_ID": sec_cid}

        # 1. Init workbench, activate secretary, register employee, and send initial task.
        self.assertEqual(self._ctl("init", "--root", str(self.repo))[0], 0)
        self._hook({
            "hookEventName": "PreInvocation", "conversationId": sec_cid, "rootConversationId": sec_cid,
            "cwd": self.root, "artifactDirectoryPath": str(self.art), "invocationNum": 0, "lastUserInput": "/secretary",
        })
        emp_dir = self.desk / "worktrees" / "mid-worker"
        emp_dir.mkdir(parents=True)
        rc, reg, _ = self._ctl("employee", "register", "--path", str(emp_dir))
        self.assertEqual(rc, 0)
        emp_id = reg["data"]["id"]
        emp_gen = wb.load(self.root)["trees"][emp_id]["generation"]
        emp_cwd = str(emp_dir)
        emp_env = {
            layout.ENV_ROOT: self.root,
            layout.ENV_ID: emp_id,
            layout.ENV_GENERATION: emp_gen,
            "ANTIGRAVITY_CONVERSATION_ID": emp_cid,
        }

        task_1 = "初步排查目标模块 [TASK_1_SENTINEL]"
        self.assertEqual(self._ctl("mail", "send", "--to", emp_id, "--text", task_1, env=sec_env)[0], 0)

        # 2. Employee wakes, claims initial mail, and arms mail watch while mid-task (fullyIdle=False).
        wake_out = self._hook({
            "hookEventName": "PreInvocation", "conversationId": emp_cid, "rootConversationId": emp_cid,
            "cwd": emp_cwd, "artifactDirectoryPath": str(self.art), "invocationNum": 0, "lastUserInput": "start",
        }, env=emp_env)
        wake_msg = wake_out["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("mail claim", wake_msg)
        self.assertIn("mail watch", wake_msg)
        rc, claim_1, _ = self._ctl("mail", "claim", cwd=emp_cwd, env=emp_env)
        self.assertEqual((rc, len(claim_1["data"]["messages"])), (0, 1))

        # Stop(fullyIdle=False) without watcher must block and require mail watch.
        stop_no_watch = self._hook({
            "hookEventName": "Stop", "conversationId": emp_cid, "rootConversationId": emp_cid,
            "cwd": emp_cwd, "artifactDirectoryPath": str(self.art),
            "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "fullyIdle": False,
        }, env=emp_env)
        self.assertEqual(stop_no_watch["decision"], "continue")
        self.assertIn("mail watch", stop_no_watch["reason"])

        # Arm mail watch -> Stop(fullyIdle=False) allows waiting on Swarm/subagents.
        emp_watch = subprocess.Popen(
            [sys.executable, "-B", CTL, "mail", "watch", "--timeout", "10", "--poll-interval", "1"],
            cwd=emp_cwd, env={"PATH": self.stub_path, **emp_env}, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.addCleanup(lambda: (emp_watch.kill(), emp_watch.wait()) if emp_watch.poll() is None else None)
        self.assertTrue(_wait_watcher(self.root, emp_id, emp_gen))
        stop_with_watch = self._hook({
            "hookEventName": "Stop", "conversationId": emp_cid, "rootConversationId": emp_cid,
            "cwd": emp_cwd, "artifactDirectoryPath": str(self.art),
            "terminationReason": "NO_TOOL_CALL", "continuationActive": False, "fullyIdle": False,
        }, env=emp_env)
        self.assertEqual(stop_with_watch, {})

        # 3. Secretary sends mid-task follow-up -> employee mail watch exits with mail_arrived & zero leak.
        mid_msg = "补充要求：同步核对边界条件 [MID_TASK_SENTINEL]"
        self.assertEqual(self._ctl("mail", "send", "--to", emp_id, "--text", mid_msg, env=sec_env)[0], 0)
        ew_out, ew_err = emp_watch.communicate(timeout=5)
        self.assertEqual(emp_watch.returncode, 0, ew_err)
        self.assertIn(json.loads(ew_out)["data"]["status"], ("mail_arrived", "pending_unclaimed"))
        for secret in (mid_msg, task_1, emp_gen):
            self.assertNotIn(secret, ew_out)

        # Mid-task PreInvocation on same emp_cid reminds both mail claim & mail watch with zero leak.
        mid_wake = self._hook({
            "hookEventName": "PreInvocation", "conversationId": emp_cid, "rootConversationId": emp_cid,
            "cwd": emp_cwd, "artifactDirectoryPath": str(self.art), "invocationNum": 1, "lastUserInput": "",
        }, env=emp_env)
        mid_wake_msg = mid_wake["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("mail claim", mid_wake_msg)
        self.assertIn("mail watch", mid_wake_msg)
        mid_wake_json = json.dumps(mid_wake, ensure_ascii=False)
        for secret in (mid_msg, task_1, "MID_TASK_SENTINEL", "TASK_1_SENTINEL", emp_gen):
            self.assertNotIn(secret, mid_wake_json)

        # 4. Employee claims mid-task follow-up cleanly.
        rc, claim_2, _ = self._ctl("mail", "claim", cwd=emp_cwd, env=emp_env)
        self.assertEqual((rc, len(claim_2["data"]["messages"])), (0, 1))
        self.assertEqual(claim_2["data"]["messages"][0]["text"], mid_msg)


if __name__ == "__main__":
    unittest.main()
