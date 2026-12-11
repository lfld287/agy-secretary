"""Safe Orca + Swarm employee dispatcher and callback status updater."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
import subprocess
from typing import Any, Callable

try:
    from orca_runtime import (
        collect_agy_state,
        collect_orca_state,
        resolve_worktree_agent_state,
    )
    from state_store import utc_now_iso
    from workbench import (
        EMPLOYEE_ACTIVE_STATUSES,
        EMPLOYEE_TERMINAL_STATUSES,
        list_employees,
        render_views,
        upsert_employee,
    )
except ImportError:  # pragma: no cover
    from .orca_runtime import (
        collect_agy_state,
        collect_orca_state,
        resolve_worktree_agent_state,
    )
    from .state_store import utc_now_iso
    from .workbench import (
        EMPLOYEE_ACTIVE_STATUSES,
        EMPLOYEE_TERMINAL_STATUSES,
        list_employees,
        render_views,
        upsert_employee,
    )

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BAD_ARGS = 2
EXIT_NEEDS_HUMAN = 3
EXIT_SKIP_BUSY = 4

SUPPORTED_AGENTS = ("antigravity", "codex", "claude")
_WORKING_STATES = frozenset({"running", "working", "busy", "in_progress", "active"})
_PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def default_runner(
    cmd: list[str],
    input_text: str | None = None,
    timeout: int = 30,
    cwd: str | None = None,
) -> tuple[int, str, str]:
    """Execute a command without shell interpolation and capture output."""
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s"
    except OSError as exc:
        return -1, "", str(exc)


def _compat_collector_runner(
    runner: Callable[..., tuple[int, str, str]],
) -> Callable[..., tuple[int, str, str]]:
    """Adapt a custom runner so collector calls passing cwd= work even if runner omits cwd."""

    def _wrapped(
        cmd: list[str],
        cwd: str | None = None,
        timeout: int = 15,
    ) -> tuple[int, str, str]:
        try:
            return runner(cmd, cwd=cwd, timeout=timeout)
        except TypeError:
            return runner(cmd, timeout=timeout)

    return _wrapped


_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


def _resolve_worktree_name(
    worktree_name: str | None,
    branch: str | None,
    title: str,
) -> str:
    if worktree_name and worktree_name.strip():
        return worktree_name.strip()
    raw = (branch or "").strip() or (title or "").strip()
    slug = re.sub(r"[^a-z0-9-]+", "-", raw.lower()).strip("-")[:48].strip("-")
    if slug:
        return slug
    digest = hashlib.sha1((raw or "task").encode("utf-8")).hexdigest()[:8]
    return f"task-{digest}"


def _build_repo_create_args(repo: str) -> list[str]:
    sel = repo.strip()
    if sel.startswith(("github:", "gitlab:")):
        return ["--project", sel]
    if not sel.startswith(".") and _OWNER_REPO_RE.fullmatch(sel):
        return ["--project", f"github:{sel}"]
    return ["--repo", sel]


def _call_runner(
    runner: Callable[..., tuple[int, str, str]],
    cmd: list[str],
    input_text: str | None = None,
    timeout: int = 30,
) -> tuple[int, str, str]:
    try:
        return runner(cmd, input_text=input_text, timeout=timeout)
    except TypeError:
        return runner(cmd, timeout=timeout)


def _parse_json_output(out: str) -> Any:
    text = (out or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except (ValueError, TypeError):
        return None


def _is_busy_dispatch_error(out: str, err: str) -> bool:
    combined = f"{err}\n{out}".lower()
    return (
        "recipient_delivery_held" in combined
        or "delivery_held" in combined
        or "busy" in combined
    )


def _is_no_sender_terminal_error(out: str, err: str) -> bool:
    combined = f"{out}\n{err}".lower()
    return "no_active_sender_terminal" in combined


def build_swarm_launch_opener(brief: str) -> str:
    """Build explicit /swarm coordinator activation opener for antigravity launch."""
    native_swarm_skill_path = os.path.expanduser(
        "~/.gemini/antigravity-cli/builtin/skills/native_swarm/SKILL.md"
    )
    swarm_addon_path = os.path.expanduser(
        "~/.gemini/config/plugins/gbstack/rules/swarm-addon.md"
    )
    return (
        "请立即进入 /swarm 协调模式（因 CLI --prompt-interactive 会吞掉首行裸 /swarm，故由本指令显式激活）：\n"
        f"1. 第一步必先读取 `{native_swarm_skill_path}`（若存在则同时读取 `{swarm_addon_path}`）；\n"
        "2. 读完后立即作为 Coordinator 调用 `swarm` 工具（`title`、`add`）组建 Swarm 团队协作完成任务，严禁退化为单 Agent 直接操作业务代码或绕过 Swarm。\n"
        "\n"
        f"{brief}"
    )


def select_worktree_dispatch_target(
    wt: dict[str, Any] | None,
    resolved_state: dict[str, Any] | None,
    *,
    agent: str = "antigravity",
    allow_main_worktree: bool = False,
    link_mismatch: bool = False,
) -> tuple[str, str]:
    """Route a worktree dispatch to needs_human, skip_busy, orchestration_send, or agent_launch."""
    if link_mismatch:
        return ("needs_human", "link_mismatch")
    if not wt or not wt.get("path"):
        return ("needs_human", "missing_worktree")
    if wt.get("isArchived"):
        return ("needs_human", "worktree_archived")
    if wt.get("isMainWorktree") and not allow_main_worktree:
        return ("needs_human", "main_worktree_not_allowed")

    state = resolved_state or {}
    if state.get("unaddressableLiveAgy"):
        return ("needs_human", "unaddressable_live_agy")

    agent_status = str(state.get("agentStatus") or "none")
    if agent_status in ("working", "unknown"):
        return ("skip_busy", f"agent_{agent_status}")

    if agent == "antigravity":
        updated_by_addr: dict[str, str] = {}
        for ag in wt.get("agents") or []:
            if isinstance(ag, dict) and ag.get("address"):
                updated_by_addr[str(ag["address"])] = str(ag.get("updatedAt") or "")

        candidates: list[tuple[str, str]] = []
        for term in state.get("addressableTerminals") or []:
            if not isinstance(term, dict):
                continue
            addr = str(term.get("address") or "")
            if not addr.startswith("term_") or not term.get("hasLivePty"):
                continue
            if not term.get("isSwarmPrompt"):
                continue
            term_agent = term.get("agentType")
            if term_agent and term_agent != "antigravity":
                continue
            if str(term.get("state") or "").lower() in _WORKING_STATES:
                continue
            ts = str(term.get("updatedAt") or updated_by_addr.get(addr) or "")
            candidates.append((ts, addr))

        if candidates:
            candidates.sort(key=lambda item: item[0], reverse=True)
            return ("orchestration_send", candidates[0][1])

    wt_id = wt.get("id")
    selector = f"id:{wt_id}" if wt_id else f"path:{wt['path']}"
    return ("agent_launch", selector)


def _resolve_existing_worktree(
    selector: str,
    worktrees: list[dict[str, Any]],
    repo_filter: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    sel = selector.strip()
    matches: list[dict[str, Any]] = []
    if sel.startswith("id:"):
        target = sel[3:]
        matches = [w for w in worktrees if str(w.get("id") or "") == target]
    elif sel.startswith("path:"):
        target = os.path.realpath(sel[5:])
        matches = [w for w in worktrees if w.get("path") and os.path.realpath(str(w["path"])) == target]
    elif sel.startswith("name:"):
        target = sel[5:]
        matches = [w for w in worktrees if str(w.get("name") or "") == target]
    else:
        matches = [
            w for w in worktrees
            if str(w.get("id") or "") == sel
            or str(w.get("name") or "") == sel
            or (w.get("path") and os.path.realpath(str(w["path"])) == os.path.realpath(sel))
        ]

    if repo_filter and len(matches) > 1:
        rf = repo_filter.lower()
        filtered = [
            w for w in matches
            if str(w.get("repoId") or "").lower() == rf
            or any(rf in str(r).lower() for r in (w.get("remotes") or []))
        ]
        if filtered:
            matches = filtered

    if not matches:
        return None, "worktree_not_found"
    if len(matches) > 1:
        return None, "ambiguous_worktree"
    return matches[0], None


def _build_callback_brief(
    workbench_root: str,
    emp_id: str,
    title: str,
    task_brief: str,
    wt_path: str,
) -> str:
    q_ctl = shlex.quote(os.path.join(_PLUGIN_ROOT, "scripts", "secretaryctl.py"))
    q_root = shlex.quote(os.path.abspath(workbench_root))
    q_id = shlex.quote(emp_id)
    callback_cmd = (
        f"python3 {q_ctl} employee report --workbench {q_root} "
        f"--id {q_id} --status done --summary \"...\""
    )
    return (
        f"## 任务: {title} ({emp_id})\n"
        f"- 工作区: `{wt_path}`\n\n"
        f"{task_brief.strip()}\n\n"
        "## 边界与回调要求\n"
        "- 仅在指定工作区内操作，严禁擅自切换分支或跨工作区修改。\n"
        "- 完成、阻塞或阶段汇报时必须执行回调命令（按需将 `--status` 替换为 `done`、`blocked`、`needs_human`、`working` 或 `waiting_review`）：\n"
        f"  `{callback_cmd}`\n"
    )


def _format_employee_prompt(
    brief: str,
    *,
    agent: str,
    route_mode: str,
) -> str:
    if agent != "antigravity":
        return brief
    if route_mode == "agent_launch":
        return build_swarm_launch_opener(brief)
    return f"请在当前活跃的 /swarm 协调会话中继续执行以下任务：\n\n{brief}"


def dispatch_employee(
    workbench_root: str,
    *,
    title: str,
    task_brief: str,
    agent: str = "antigravity",
    worktree: str | None = None,
    worktree_name: str | None = None,
    repo: str | None = None,
    branch: str | None = None,
    new_worktree: bool = False,
    links: list[str] | None = None,
    execute: bool = False,
    runner: Callable[..., tuple[int, str, str]] | None = None,
    orca_collector: Callable[[], dict[str, Any]] | None = None,
    agy_collector: Callable[[], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Plan or execute an Orca+Swarm employee dispatch with dry-run default."""
    if agent not in SUPPORTED_AGENTS:
        return {
            "ok": False,
            "status": "error",
            "exitCode": EXIT_BAD_ARGS,
            "error": f"Unsupported agent {agent!r}; expected one of {SUPPORTED_AGENTS}",
            "warnings": [],
        }
    if not title or not title.strip() or not task_brief or not task_brief.strip():
        return {
            "ok": False,
            "status": "error",
            "exitCode": EXIT_BAD_ARGS,
            "error": "Both title and task_brief must be non-empty",
            "warnings": [],
        }

    runner_fn = runner or default_runner
    abs_root = os.path.abspath(workbench_root)
    warnings: list[str] = []

    if new_worktree:
        if not repo or not branch:
            return {
                "ok": False,
                "status": "error",
                "exitCode": EXIT_BAD_ARGS,
                "error": "--new-worktree requires both --repo and --branch",
                "warnings": [],
            }
        wt_name = _resolve_worktree_name(worktree_name, branch, title)
        repo_args = _build_repo_create_args(repo)
        create_cmd = [
            "orca", "worktree", "create",
            "--name", wt_name,
            *repo_args,
            "--branch", branch,
            "--json",
        ]
        if not execute:
            planned_brief = _build_callback_brief(abs_root, "<planned>", title, task_brief, f"<new:{repo}:{branch}>")
            prompt = _format_employee_prompt(planned_brief, agent=agent, route_mode="agent_launch")
            launch_cmd = [
                "orca", "agent", "launch", "--agent", agent,
                "--surface", "terminal", "--worktree", "<new_worktree>",
                "--prompt", prompt, "--json",
            ]
            return {
                "ok": True,
                "status": "dry_run",
                "dryRun": True,
                "exitCode": EXIT_OK,
                "route": {"mode": "agent_launch", "target": f"new:{repo}:{branch}"},
                "cmd": launch_cmd,
                "createCmd": create_cmd,
                "prompt": prompt,
                "warnings": warnings,
            }

        rc, out, err = _call_runner(runner_fn, create_cmd, input_text=None, timeout=30)
        if rc != 0:
            msg = (err or out or f"exit {rc}").strip()[:300]
            return {
                "ok": False,
                "status": "needs_human",
                "exitCode": EXIT_NEEDS_HUMAN,
                "reason": "worktree_create_failed",
                "error": msg,
                "cmd": create_cmd,
                "warnings": warnings,
            }
        payload = _parse_json_output(out) or {}
        wt = (payload.get("result") or {}).get("worktree") if isinstance(payload, dict) else None
        if not isinstance(wt, dict):
            wt = payload.get("worktree") if isinstance(payload, dict) else None
        if not isinstance(wt, dict):
            wt = {"id": None, "path": f"<new:{repo}:{branch}>", "branchShort": branch}
        route_mode = "agent_launch"
        route_target = f"id:{wt['id']}" if wt.get("id") else f"path:{wt.get('path')}"
    else:
        if not worktree:
            return {
                "ok": False,
                "status": "error",
                "exitCode": EXIT_BAD_ARGS,
                "error": "Specify --worktree or --new-worktree",
                "warnings": [],
            }
        collector_runner = _compat_collector_runner(runner) if runner is not None else None
        orca_state = (
            orca_collector()
            if orca_collector
            else (collect_orca_state(runner=collector_runner) if collector_runner else collect_orca_state())
        )
        agy_state = (
            agy_collector()
            if agy_collector
            else (collect_agy_state(runner=collector_runner) if collector_runner else collect_agy_state())
        )
        warnings.extend(orca_state.get("warnings") or [])
        warnings.extend(agy_state.get("warnings") or [])

        wt, wt_err = _resolve_existing_worktree(worktree, orca_state.get("worktrees") or [], repo_filter=repo)
        if wt_err or wt is None:
            return {
                "ok": False,
                "status": "error",
                "exitCode": EXIT_BAD_ARGS,
                "reason": wt_err or "worktree_not_found",
                "error": f"Unable to resolve worktree {worktree!r}: {wt_err}",
                "warnings": warnings,
            }

        resolved = resolve_worktree_agent_state(wt, agy_state)
        route_mode, route_target = select_worktree_dispatch_target(wt, resolved, agent=agent)
        if route_mode == "needs_human":
            return {
                "ok": False,
                "status": "needs_human",
                "exitCode": EXIT_NEEDS_HUMAN,
                "reason": route_target,
                "route": {"mode": route_mode, "reason": route_target},
                "worktree": wt,
                "warnings": warnings,
            }
        if route_mode == "skip_busy":
            return {
                "ok": False,
                "status": "skip_busy",
                "exitCode": EXIT_SKIP_BUSY,
                "reason": route_target,
                "route": {"mode": route_mode, "reason": route_target},
                "worktree": wt,
                "warnings": warnings,
            }

    wt_path = str(wt.get("path") or "")
    emp_id_preview = "<planned>"
    if execute:
        emp = upsert_employee(
            abs_root,
            title=title,
            agent=agent,
            repo=repo or str(wt.get("repoId") or ""),
            worktree_id=str(wt.get("id")) if wt.get("id") else None,
            worktree_path=wt_path or None,
            branch=branch or wt.get("branchShort") or wt.get("branch"),
            orca_address=route_target if route_mode == "orchestration_send" else None,
            status="planned",
            brief_summary=task_brief.strip()[:200],
            links=links,
            create_new=True,
        )
        emp_id_preview = emp["id"]

    full_brief = _build_callback_brief(abs_root, emp_id_preview, title, task_brief, wt_path)
    prompt = _format_employee_prompt(full_brief, agent=agent, route_mode=route_mode)
    subject = f"Employee Dispatch: {title}"

    if route_mode == "orchestration_send":
        cmd = [
            "orca", "orchestration", "send", "--to", route_target,
            "--type", "handoff", "--subject", subject,
            "--body-file", "-", "--delivery", "immediate", "--json",
        ]
        stdin_text: str | None = prompt
    else:
        cmd = [
            "orca", "agent", "launch", "--agent", agent,
            "--surface", "terminal", "--worktree", route_target,
            "--prompt", prompt, "--json",
        ]
        stdin_text = None

    if not execute:
        return {
            "ok": True,
            "status": "dry_run",
            "dryRun": True,
            "exitCode": EXIT_OK,
            "route": {"mode": route_mode, "target": route_target},
            "cmd": cmd,
            "prompt": prompt,
            "worktree": wt,
            "warnings": warnings,
        }

    rc, out, err = _call_runner(runner_fn, cmd, input_text=stdin_text, timeout=30)
    if rc == 0:
        updated = upsert_employee(
            abs_root,
            emp_id=emp_id_preview,
            status="dispatched",
            last_progress=f"dispatched via {route_mode} ({route_target})",
            last_checked_at=utc_now_iso(),
        )
        render_views(abs_root)
        return {
            "ok": True,
            "status": "dispatched",
            "dryRun": False,
            "exitCode": EXIT_OK,
            "employee": updated,
            "route": {"mode": route_mode, "target": route_target},
            "cmd": cmd,
            "response": _parse_json_output(out),
            "warnings": warnings,
        }

    if route_mode == "orchestration_send" and _is_busy_dispatch_error(out, err):
        canceled = upsert_employee(
            abs_root,
            emp_id=emp_id_preview,
            status="canceled",
            last_progress="canceled: delivery_held",
            last_checked_at=utc_now_iso(),
        )
        render_views(abs_root)
        return {
            "ok": False,
            "status": "skip_busy",
            "dryRun": False,
            "exitCode": EXIT_SKIP_BUSY,
            "reason": "delivery_held",
            "employee": canceled,
            "route": {"mode": route_mode, "target": route_target},
            "cmd": cmd,
            "warnings": warnings,
        }

    final_route: dict[str, Any] = {"mode": route_mode, "target": route_target}
    final_cmd = cmd
    final_rc, final_out, final_err = rc, out, err

    if route_mode == "orchestration_send" and _is_no_sender_terminal_error(out, err):
        fallback_cmd = [
            "orca", "terminal", "send",
            "--terminal", route_target,
            "--text", prompt,
            "--enter",
            "--wait-submit", "10",
            "--json",
        ]
        fb_rc, fb_out, fb_err = _call_runner(runner_fn, fallback_cmd, input_text=None, timeout=30)
        final_route = {
            "mode": "terminal_send",
            "target": route_target,
            "fallbackFrom": "orchestration_send",
        }
        final_cmd = fallback_cmd
        if fb_rc == 0:
            warnings.append("orchestration_send_fallback_to_terminal_send: no_active_sender_terminal")
            updated = upsert_employee(
                abs_root,
                emp_id=emp_id_preview,
                status="dispatched",
                last_progress=f"dispatched via terminal_send ({route_target})",
                last_checked_at=utc_now_iso(),
            )
            render_views(abs_root)
            return {
                "ok": True,
                "status": "dispatched",
                "dryRun": False,
                "exitCode": EXIT_OK,
                "employee": updated,
                "route": final_route,
                "cmd": fallback_cmd,
                "response": _parse_json_output(fb_out),
                "warnings": warnings,
            }
        final_rc, final_out, final_err = fb_rc, fb_out, fb_err

    err_msg = (final_err or final_out or f"exit {final_rc}").strip()[:300]
    updated = upsert_employee(
        abs_root,
        emp_id=emp_id_preview,
        status="needs_human",
        last_progress=f"dispatch error: {err_msg}",
        last_checked_at=utc_now_iso(),
    )
    render_views(abs_root)
    return {
        "ok": False,
        "status": "needs_human",
        "dryRun": False,
        "exitCode": EXIT_NEEDS_HUMAN,
        "reason": "dispatch_failed",
        "error": err_msg,
        "employee": updated,
        "route": final_route,
        "cmd": final_cmd,
        "warnings": warnings,
    }


def report_employee_status(
    workbench_root: str,
    assignment_id: str,
    status: str,
    summary: str = "",
) -> dict[str, Any]:
    """Atomically record an employee callback status and re-render workbench views."""
    valid_reported = EMPLOYEE_ACTIVE_STATUSES | EMPLOYEE_TERMINAL_STATUSES | {"blocked"}
    if status not in valid_reported:
        raise ValueError(f"Unsupported reported status: {status!r}")

    abs_root = os.path.abspath(workbench_root)
    existing = [e for e in list_employees(abs_root) if e.get("id") == assignment_id]
    if not existing:
        raise KeyError(f"Employee assignment not found: {assignment_id}")

    mapped_status = "needs_human" if status == "blocked" else status
    progress = summary.strip()
    if status == "blocked" and progress and not progress.lower().startswith("[blocked]"):
        progress = f"[blocked] {progress}"
    elif status == "blocked" and not progress:
        progress = "[blocked]"

    updated = upsert_employee(
        abs_root,
        emp_id=assignment_id,
        status=mapped_status,
        last_progress=progress if summary or status == "blocked" else None,
        last_checked_at=utc_now_iso(),
    )
    render_views(abs_root)
    return updated
