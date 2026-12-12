"""Safe Orca + Swarm scenario-based employee dispatcher and callback status updater."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
import subprocess
from typing import Any, Callable

try:
    from dispatch_briefs import (
        DISPATCH_TASKS,
        build_swarm_launch_opener,
        build_task_brief,
        format_employee_prompt,
        parse_pr_spec,
        select_actionable_comments,
    )
    from github_pr import collect_github_prs
    from orca_runtime import (
        collect_agy_state,
        collect_orca_state,
        resolve_worktree_agent_state,
    )
    from pr_comments import sync_pr_comments
    from radar import reconcile_prs_and_worktrees
    from state_store import utc_now_iso
    from workbench import (
        EMPLOYEE_ACTIVE_STATUSES,
        EMPLOYEE_TERMINAL_STATUSES,
        WorkbenchContext,
        list_employees,
        require_workbench,
        resolve_workbench,
        upsert_employee,
    )
except ImportError:  # pragma: no cover
    from .dispatch_briefs import (
        DISPATCH_TASKS,
        build_swarm_launch_opener,
        build_task_brief,
        format_employee_prompt,
        parse_pr_spec,
        select_actionable_comments,
    )
    from .github_pr import collect_github_prs
    from .orca_runtime import (
        collect_agy_state,
        collect_orca_state,
        resolve_worktree_agent_state,
    )
    from .pr_comments import sync_pr_comments
    from .radar import reconcile_prs_and_worktrees
    from .state_store import utc_now_iso
    from .workbench import (
        EMPLOYEE_ACTIVE_STATUSES,
        EMPLOYEE_TERMINAL_STATUSES,
        WorkbenchContext,
        list_employees,
        require_workbench,
        resolve_workbench,
        upsert_employee,
    )

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BAD_ARGS = 2
EXIT_NEEDS_HUMAN = 3
EXIT_SKIP_BUSY = 4

SUPPORTED_AGENTS = ("antigravity", "codex", "claude")
_WORKING_STATES = frozenset({"running", "working", "busy", "in_progress", "active"})
_MAIN_BRANCHES = frozenset({"main", "master"})
_PR_REQUIRED_TASKS = frozenset({"check-comments", "review-pr", "fix-ci", "fix-conflict"})
_OWNER_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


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


def _call_gh_collector(
    gh_collector: Callable[..., dict[str, Any]],
    *,
    scope: str,
    repo: str | None,
    fetch_required_checks: bool,
) -> dict[str, Any]:
    try:
        return gh_collector(
            scope=scope,
            repo=repo,
            fetch_required_checks=fetch_required_checks,
        )
    except TypeError:
        return gh_collector()


def _ensure_ctx(ctx: WorkbenchContext | str | None) -> WorkbenchContext:
    if isinstance(ctx, WorkbenchContext):
        return ctx
    return resolve_workbench(ctx)


def _read_instruction_file(instruction_file: str) -> str:
    if instruction_file == "-":
        return sys.stdin.read()
    path = os.path.expanduser(instruction_file)
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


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


def _strip_refs_heads(branch: Any) -> str:
    text = str(branch or "").strip()
    return text[11:] if text.startswith("refs/heads/") else text


def _wt_has_linked_pr(wt: dict[str, Any]) -> bool:
    lp = wt.get("linkedPR")
    if isinstance(lp, bool):
        return False
    if isinstance(lp, int):
        return lp > 0
    if isinstance(lp, str):
        return bool(lp.strip())
    if isinstance(lp, dict):
        return bool(lp.get("url") or lp.get("number") or lp.get("prNumber"))
    return bool(wt.get("prNumber") or wt.get("prUrl"))


def _is_main_branch_worktree(
    wt: dict[str, Any],
    repos: list[dict[str, Any]] | None = None,
) -> bool:
    if wt.get("isMainWorktree"):
        return True
    branch = _strip_refs_heads(
        wt.get("branchShort") or wt.get("headBranch") or wt.get("branch")
    ).lower()
    if not branch:
        return False
    defaults = set(_MAIN_BRANCHES)
    repo_id = wt.get("repoId")
    for r in repos or []:
        if not isinstance(r, dict):
            continue
        rid = r.get("id") or r.get("repoId")
        if repo_id is not None and str(rid) == str(repo_id):
            db = _strip_refs_heads(r.get("defaultBranch") or r.get("default_branch")).lower()
            if db:
                defaults.add(db)
    return branch in defaults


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
        matches = [
            w for w in worktrees
            if w.get("path") and os.path.realpath(str(w["path"])) == target
        ]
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


def _error_result(
    *,
    status: str,
    exit_code: int,
    error: str,
    reason: str | None = None,
    warnings: list[str] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    res: dict[str, Any] = {
        "ok": False,
        "status": status,
        "exitCode": exit_code,
        "error": error,
        "warnings": warnings or [],
    }
    if reason:
        res["reason"] = reason
    res.update(extra)
    return res


def _same_worktree(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a.get("id") and b.get("id"):
        return str(a["id"]) == str(b["id"])
    pa, pb = a.get("path"), b.get("path")
    if pa and pb:
        return os.path.realpath(str(pa)) == os.path.realpath(str(pb))
    return False


def _resolve_target_from_pr_and_worktree(
    *,
    task: str,
    pr_spec: str | None,
    worktree: str | None,
    repo: str | None,
    scope: str,
    runner: Callable[..., tuple[int, str, str]] | None,
    orca_collector: Callable[..., dict[str, Any]] | None,
    agy_collector: Callable[..., dict[str, Any]] | None,
    gh_collector: Callable[..., dict[str, Any]] | None,
    warnings: list[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None, list[dict[str, Any]], dict[str, Any], str | None, dict[str, Any] | None]:
    """Collect Orca/Agy/GitHub state, reconcile, and resolve (pr, wt, repos, agy_state, viewer_login, error_res)."""
    spec_repo: str | None = None
    spec_num: int | None = None
    if pr_spec:
        try:
            spec_repo, spec_num = parse_pr_spec(pr_spec)
        except ValueError as exc:
            return None, None, [], {}, None, _error_result(
                status="error",
                exit_code=EXIT_BAD_ARGS,
                reason="invalid_pr_spec",
                error=str(exc),
                warnings=warnings,
            )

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

    orca_worktrees = orca_state.get("worktrees") or []
    orca_repos = orca_state.get("repos") or []

    skip_github = bool(worktree and not pr_spec and task in ("custom", "create-pr"))
    prs: list[dict[str, Any]] = []
    viewer_login: str | None = None
    if not skip_github:
        effective_repo = repo or spec_repo
        fetch_checks = task == "fix-ci"
        gh_res = _call_gh_collector(
            gh_collector or collect_github_prs,
            scope=scope,
            repo=effective_repo,
            fetch_required_checks=fetch_checks,
        )
        warnings.extend(gh_res.get("warnings") or [])
        prs = gh_res.get("prs") or []
        viewer_login = gh_res.get("viewerLogin")

    reconciled = reconcile_prs_and_worktrees(prs, orca_worktrees, repos=orca_repos)
    reconciled_prs = reconciled["prs"]

    matched_pr: dict[str, Any] | None = None
    wt: dict[str, Any] | None = None

    if pr_spec and spec_num is not None:
        repo_filter = (spec_repo or repo or "").strip().lower()
        pr_matches = [
            p for p in reconciled_prs
            if int(p.get("number") or 0) == spec_num
            and (
                not repo_filter
                or str(p.get("repository") or p.get("repo") or "").lower() == repo_filter
            )
        ]
        if not pr_matches:
            return None, None, orca_repos, agy_state, viewer_login, _error_result(
                status="needs_human",
                exit_code=EXIT_NEEDS_HUMAN,
                reason="pr_not_found",
                error=f"PR not found: {pr_spec}",
                warnings=warnings,
            )
        if len(pr_matches) > 1:
            return None, None, orca_repos, agy_state, viewer_login, _error_result(
                status="error",
                exit_code=EXIT_BAD_ARGS,
                reason="ambiguous_pr",
                error=f"Ambiguous PR spec {pr_spec!r}; specify owner/repo#num or --repo",
                warnings=warnings,
            )
        matched_pr = pr_matches[0]
        wt = matched_pr.get("worktree")
        if matched_pr.get("linkMismatch"):
            return matched_pr, wt, orca_repos, agy_state, viewer_login, _error_result(
                status="needs_human",
                exit_code=EXIT_NEEDS_HUMAN,
                reason="link_mismatch",
                error=f"PR {pr_spec} matched worktree by branch but linkedPR is missing/mismatched",
                pr=matched_pr,
                worktree=wt,
                warnings=warnings,
            )
    elif worktree:
        wt, wt_err = _resolve_existing_worktree(worktree, orca_worktrees, repo_filter=repo)
        if wt_err or wt is None:
            return None, None, orca_repos, agy_state, viewer_login, _error_result(
                status="error",
                exit_code=EXIT_BAD_ARGS,
                reason=wt_err or "worktree_not_found",
                error=f"Unable to resolve worktree {worktree!r}: {wt_err}",
                warnings=warnings,
            )
        if not skip_github:
            for p in reconciled_prs:
                p_wt = p.get("worktree")
                if isinstance(p_wt, dict) and _same_worktree(p_wt, wt):
                    matched_pr = p
                    break
            if matched_pr and matched_pr.get("linkMismatch"):
                return matched_pr, wt, orca_repos, agy_state, viewer_login, _error_result(
                    status="needs_human",
                    exit_code=EXIT_NEEDS_HUMAN,
                    reason="link_mismatch",
                    error=f"Worktree {worktree!r} matched PR by branch but linkedPR is missing/mismatched",
                    pr=matched_pr,
                    worktree=wt,
                    warnings=warnings,
                )
            if matched_pr is None and task in _PR_REQUIRED_TASKS:
                return None, wt, orca_repos, agy_state, viewer_login, _error_result(
                    status="needs_human",
                    exit_code=EXIT_NEEDS_HUMAN,
                    reason="no_linked_pr",
                    error=f"Task {task!r} requires a linked PR for worktree {worktree!r}",
                    worktree=wt,
                    warnings=warnings,
                )

    return matched_pr, wt, orca_repos, agy_state, viewer_login, None


def _execute_dispatch_command(
    ctx: WorkbenchContext,
    *,
    runner_fn: Callable[..., tuple[int, str, str]],
    cmd: list[str],
    stdin_text: str | None,
    prompt: str,
    route_mode: str,
    route_target: str,
    emp_id: str | None,
    extra: dict[str, Any],
    warnings: list[str],
) -> dict[str, Any]:
    rc, out, err = _call_runner(runner_fn, cmd, input_text=stdin_text, timeout=30)
    if rc == 0:
        updated = (
            upsert_employee(
                ctx.root,
                emp_id=emp_id,
                status="dispatched",
                last_progress=f"dispatched via {route_mode} ({route_target})",
                last_checked_at=utc_now_iso(),
            )
            if ctx.has_workbench and ctx.root and emp_id
            else None
        )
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
            **extra,
        }

    if route_mode == "orchestration_send" and _is_busy_dispatch_error(out, err):
        canceled = (
            upsert_employee(
                ctx.root,
                emp_id=emp_id,
                status="canceled",
                last_progress="canceled: delivery_held",
                last_checked_at=utc_now_iso(),
            )
            if ctx.has_workbench and ctx.root and emp_id
            else None
        )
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
            **extra,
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
            updated = (
                upsert_employee(
                    ctx.root,
                    emp_id=emp_id,
                    status="dispatched",
                    last_progress=f"dispatched via terminal_send ({route_target})",
                    last_checked_at=utc_now_iso(),
                )
                if ctx.has_workbench and ctx.root and emp_id
                else None
            )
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
                **extra,
            }
        final_rc, final_out, final_err = fb_rc, fb_out, fb_err

    err_msg = (final_err or final_out or f"exit {final_rc}").strip()[:300]
    updated = (
        upsert_employee(
            ctx.root,
            emp_id=emp_id,
            status="needs_human",
            last_progress=f"dispatch error: {err_msg}",
            last_checked_at=utc_now_iso(),
        )
        if ctx.has_workbench and ctx.root and emp_id
        else None
    )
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
        **extra,
    }


def dispatch_employee(
    ctx: WorkbenchContext | str,
    *,
    task: str = "custom",
    pr_spec: str | None = None,
    worktree: str | None = None,
    new_worktree: bool = False,
    title: str | None = None,
    instruction: str = "",
    instruction_file: str | None = None,
    thread_ids: list[str] | None = None,
    comment_ids: list[str] | None = None,
    base_branch: str | None = None,
    repo: str | None = None,
    scope: str = "involves",
    agent: str = "antigravity",
    worktree_name: str | None = None,
    branch: str | None = None,
    links: list[str] | None = None,
    dry_run: bool = False,
    plugin_root: str | None = None,
    runner: Callable[..., tuple[int, str, str]] | None = None,
    orca_collector: Callable[..., dict[str, Any]] | None = None,
    agy_collector: Callable[..., dict[str, Any]] | None = None,
    gh_collector: Callable[..., dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Plan or execute a scenario-based Orca+Swarm employee dispatch (executes by default)."""
    resolved_ctx = _ensure_ctx(ctx)
    warnings: list[str] = []

    if agent not in SUPPORTED_AGENTS:
        return _error_result(
            status="error",
            exit_code=EXIT_BAD_ARGS,
            reason="unsupported_agent",
            error=f"Unsupported agent {agent!r}; expected one of {SUPPORTED_AGENTS}",
        )
    if task not in DISPATCH_TASKS:
        return _error_result(
            status="error",
            exit_code=EXIT_BAD_ARGS,
            reason="unsupported_task",
            error=f"Unsupported task {task!r}; expected one of {DISPATCH_TASKS}",
        )
    if task == "create-pr" and pr_spec:
        return _error_result(
            status="error",
            exit_code=EXIT_BAD_ARGS,
            reason="create_pr_forbids_pr_spec",
            error="create-pr task cannot be used with --pr",
        )
    if sum(bool(x) for x in (pr_spec, worktree, new_worktree)) > 1:
        return _error_result(
            status="error",
            exit_code=EXIT_BAD_ARGS,
            reason="conflicting_target",
            error="--pr, --worktree, and --new-worktree are mutually exclusive",
        )
    if new_worktree and task in _PR_REQUIRED_TASKS:
        return _error_result(
            status="error",
            exit_code=EXIT_BAD_ARGS,
            reason="new_worktree_forbids_pr_task",
            error=f"Task {task!r} requires an existing PR and cannot be used with --new-worktree",
        )
    if not new_worktree and not pr_spec and not worktree:
        return _error_result(
            status="error",
            exit_code=EXIT_BAD_ARGS,
            reason="missing_target",
            error="Specify --pr, --worktree, or --new-worktree",
        )

    resolved_instruction = instruction
    if instruction_file is not None:
        try:
            resolved_instruction = _read_instruction_file(instruction_file)
        except OSError as exc:
            return _error_result(
                status="error",
                exit_code=EXIT_BAD_ARGS,
                reason="invalid_instruction_file",
                error=f"Unable to read instruction file {instruction_file!r}: {exc}",
            )

    if task == "custom" and not (resolved_instruction or "").strip():
        return _error_result(
            status="error",
            exit_code=EXIT_BAD_ARGS,
            reason="missing_instruction",
            error="custom task requires non-empty instruction or instruction_file",
        )

    runner_fn = runner or default_runner
    matched_pr: dict[str, Any] | None = None
    wt: dict[str, Any] | None = None
    viewer_login: str | None = None
    comments: list[dict[str, Any]] | None = None
    create_cmd: list[str] | None = None

    if new_worktree:
        if not repo or not branch:
            return _error_result(
                status="error",
                exit_code=EXIT_BAD_ARGS,
                reason="missing_repo_or_branch",
                error="--new-worktree requires both --repo and --branch",
            )
        if task == "create-pr" and _strip_refs_heads(branch).lower() in _MAIN_BRANCHES:
            return _error_result(
                status="needs_human",
                exit_code=EXIT_NEEDS_HUMAN,
                reason="main_branch_not_allowed",
                error=f"create-pr cannot target main branch {branch!r}",
            )
        wt_preview = {"id": None, "path": f"<new:{repo}:{branch}>", "branchShort": branch}
        resolved_title, preview_brief = build_task_brief(
            task=task,
            title=title,
            pr=None,
            worktree=wt_preview,
            instruction=resolved_instruction,
            base_branch=base_branch,
            plugin_root=plugin_root,
            workbench_root=resolved_ctx.root if resolved_ctx.has_workbench else None,
            employee_id="<planned>" if resolved_ctx.has_workbench else None,
            state_dir=resolved_ctx.state_dir,
        )
        wt_name = _resolve_worktree_name(worktree_name, branch, resolved_title)
        create_cmd = [
            "orca", "worktree", "create",
            "--name", wt_name,
            *_build_repo_create_args(repo),
            "--branch", branch,
            "--json",
        ]
        if dry_run:
            prompt = format_employee_prompt(
                preview_brief,
                agent=agent,
                route_mode="agent_launch",
                plugin_root=plugin_root,
            )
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
                "task": task,
                "title": resolved_title,
                "route": {"mode": "agent_launch", "target": f"new:{repo}:{branch}"},
                "cmd": launch_cmd,
                "createCmd": create_cmd,
                "prompt": prompt,
                "brief": preview_brief,
                "warnings": warnings,
            }

        rc, out, err = _call_runner(runner_fn, create_cmd, input_text=None, timeout=30)
        if rc != 0:
            msg = (err or out or f"exit {rc}").strip()[:300]
            return _error_result(
                status="needs_human",
                exit_code=EXIT_NEEDS_HUMAN,
                reason="worktree_create_failed",
                error=msg,
                cmd=create_cmd,
                warnings=warnings,
            )
        payload = _parse_json_output(out) or {}
        wt = (payload.get("result") or {}).get("worktree") if isinstance(payload, dict) else None
        if not isinstance(wt, dict):
            wt = payload.get("worktree") if isinstance(payload, dict) else None
        if not isinstance(wt, dict):
            wt = wt_preview
        route_mode = "agent_launch"
        route_target = f"id:{wt['id']}" if wt.get("id") else f"path:{wt.get('path')}"
    else:
        matched_pr, wt, orca_repos, agy_state, viewer_login, err_res = _resolve_target_from_pr_and_worktree(
            task=task,
            pr_spec=pr_spec,
            worktree=worktree,
            repo=repo,
            scope=scope,
            runner=runner,
            orca_collector=orca_collector,
            agy_collector=agy_collector,
            gh_collector=gh_collector,
            warnings=warnings,
        )
        if err_res is not None:
            return err_res

        if task == "create-pr" and wt is not None:
            if _is_main_branch_worktree(wt, orca_repos):
                return _error_result(
                    status="needs_human",
                    exit_code=EXIT_NEEDS_HUMAN,
                    reason="main_worktree_not_allowed",
                    error="create-pr cannot run on main/default branch worktree",
                    worktree=wt,
                    warnings=warnings,
                )
            if _wt_has_linked_pr(wt):
                return _error_result(
                    status="needs_human",
                    exit_code=EXIT_NEEDS_HUMAN,
                    reason="worktree_already_has_pr",
                    error="Worktree already has a linked PR",
                    worktree=wt,
                    warnings=warnings,
                )

        resolved_state = resolve_worktree_agent_state(wt, agy_state) if wt else {}
        route_mode, route_target = select_worktree_dispatch_target(wt, resolved_state, agent=agent)
        if route_mode == "needs_human":
            return {
                "ok": False,
                "status": "needs_human",
                "exitCode": EXIT_NEEDS_HUMAN,
                "reason": route_target,
                "route": {"mode": route_mode, "reason": route_target},
                "pr": matched_pr,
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
                "pr": matched_pr,
                "worktree": wt,
                "warnings": warnings,
            }

        if task == "check-comments" and matched_pr is not None:
            try:
                comments = select_actionable_comments(
                    matched_pr,
                    viewer_login=viewer_login,
                    thread_ids=thread_ids,
                    comment_ids=comment_ids,
                )
            except ValueError as exc:
                return _error_result(
                    status="error",
                    exit_code=EXIT_BAD_ARGS,
                    reason="comment_not_found",
                    error=str(exc),
                    pr=matched_pr,
                    worktree=wt,
                    warnings=warnings,
                )

    pr_comments_sync: dict[str, Any] | None = None
    if task == "check-comments" and not dry_run and matched_pr is not None:
        pr_comments_sync = sync_pr_comments(
            resolved_ctx.state_dir,
            [matched_pr],
            viewer_login=viewer_login,
        )

    resolved_title, preview_brief = build_task_brief(
        task=task,
        title=title,
        pr=matched_pr,
        worktree=wt,
        instruction=resolved_instruction,
        comments=comments,
        base_branch=base_branch,
        plugin_root=plugin_root,
        workbench_root=resolved_ctx.root if resolved_ctx.has_workbench else None,
        employee_id="<planned>" if resolved_ctx.has_workbench else None,
        state_dir=resolved_ctx.state_dir,
    )

    emp_id: str | None = None
    full_brief = preview_brief
    if resolved_ctx.has_workbench and resolved_ctx.root and not dry_run:
        combined_links = list(links or [])
        pr_url = (matched_pr or {}).get("url")
        if pr_url and pr_url not in combined_links:
            combined_links.append(str(pr_url))
        emp = upsert_employee(
            resolved_ctx.root,
            title=resolved_title,
            agent=agent,
            repo=repo
            or str((matched_pr or {}).get("repository") or (matched_pr or {}).get("repo") or "")
            or str((wt or {}).get("repoId") or ""),
            worktree_id=str(wt["id"]) if wt and wt.get("id") else None,
            worktree_path=str(wt.get("path") or "") or None if wt else None,
            branch=branch
            or (matched_pr or {}).get("headRefName")
            or (wt or {}).get("branchShort")
            or (wt or {}).get("branch"),
            orca_address=route_target if route_mode == "orchestration_send" else None,
            status="planned",
            brief_summary=preview_brief.strip()[:200],
            links=combined_links,
            create_new=True,
        )
        emp_id = emp["id"]
        resolved_title, full_brief = build_task_brief(
            task=task,
            title=resolved_title,
            pr=matched_pr,
            worktree=wt,
            instruction=resolved_instruction,
            comments=comments,
            base_branch=base_branch,
            plugin_root=plugin_root,
            workbench_root=resolved_ctx.root,
            employee_id=emp_id,
            state_dir=resolved_ctx.state_dir,
        )

    prompt = format_employee_prompt(
        full_brief,
        agent=agent,
        route_mode=route_mode,
        plugin_root=plugin_root,
    )
    subject = f"Employee Dispatch: {resolved_title}"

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

    extra: dict[str, Any] = {
        "task": task,
        "title": resolved_title,
        "pr": matched_pr,
        "worktree": wt,
    }
    if comments is not None:
        extra["commentCount"] = len(comments)
    if pr_comments_sync is not None:
        extra["prCommentsSync"] = pr_comments_sync
    if create_cmd is not None:
        extra["createCmd"] = create_cmd

    if dry_run:
        return {
            "ok": True,
            "status": "dry_run",
            "dryRun": True,
            "exitCode": EXIT_OK,
            "route": {"mode": route_mode, "target": route_target},
            "cmd": cmd,
            "prompt": prompt,
            "brief": full_brief,
            "warnings": warnings,
            **extra,
        }

    return _execute_dispatch_command(
        resolved_ctx,
        runner_fn=runner_fn,
        cmd=cmd,
        stdin_text=stdin_text,
        prompt=prompt,
        route_mode=route_mode,
        route_target=route_target,
        emp_id=emp_id,
        extra=extra,
        warnings=warnings,
    )


def format_dispatch_markdown(result: dict[str, Any]) -> str:
    """Format a dispatch_employee result dict into concise Markdown."""
    status = str(result.get("status") or ("ok" if result.get("ok") else "error"))
    exit_code = result.get("exitCode")
    title = result.get("title") or status
    lines = [
        f"## Dispatch: {title}",
        f"- Status: `{status}` | Exit: `{exit_code}`"
        + (f" | Task: `{result['task']}`" if result.get("task") else ""),
    ]

    route = result.get("route")
    if isinstance(route, dict) and route:
        target = route.get("target") or route.get("reason") or "-"
        fb = f" (fallback from `{route['fallbackFrom']}`)" if route.get("fallbackFrom") else ""
        lines.append(f"- Route: `{route.get('mode') or '-'}` -> `{target}`{fb}")

    emp = result.get("employee")
    if isinstance(emp, dict) and emp.get("id"):
        lines.append(f"- Employee: `{emp['id']}` (`{emp.get('status')}`)")

    pr = result.get("pr")
    if isinstance(pr, dict):
        repo = pr.get("repository") or pr.get("repo") or ""
        num = pr.get("number") or ""
        lines.append(f"- PR: {repo}#{num}" + (f" ({pr['url']})" if pr.get("url") else ""))

    wt = result.get("worktree")
    if isinstance(wt, dict):
        lines.append(
            f"- Worktree: `{wt.get('id') or wt.get('name') or '-'}` (`{wt.get('path') or '-'}`)"
        )

    if result.get("reason"):
        lines.append(f"- Reason: `{result['reason']}`")
    if result.get("error"):
        lines.append(f"- Error: {result['error']}")

    warnings = result.get("warnings") or []
    if warnings:
        lines.append("- Warnings: " + "; ".join(str(w) for w in warnings))

    return "\n".join(lines)


def report_employee_status(
    ctx_or_root: WorkbenchContext | str,
    assignment_id: str,
    status: str,
    summary: str = "",
) -> dict[str, Any]:
    """Atomically record an employee callback status without rendering views."""
    valid_reported = EMPLOYEE_ACTIVE_STATUSES | EMPLOYEE_TERMINAL_STATUSES | {"blocked"}
    if status not in valid_reported:
        raise ValueError(f"Unsupported reported status: {status!r}")

    abs_root = require_workbench(_ensure_ctx(ctx_or_root))
    existing = [e for e in list_employees(abs_root) if e.get("id") == assignment_id]
    if not existing:
        raise KeyError(f"Employee assignment not found: {assignment_id}")

    mapped_status = "needs_human" if status == "blocked" else status
    progress = summary.strip()
    if status == "blocked" and progress and not progress.lower().startswith("[blocked]"):
        progress = f"[blocked] {progress}"
    elif status == "blocked" and not progress:
        progress = "[blocked]"

    return upsert_employee(
        abs_root,
        emp_id=assignment_id,
        status=mapped_status,
        last_progress=progress if summary or status == "blocked" else None,
        last_checked_at=utc_now_iso(),
    )
