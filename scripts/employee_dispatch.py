"""Safe Rex + Git Worktrees + agy<->agy mailbox scenario-based employee dispatcher."""

from __future__ import annotations

import hashlib
import inspect
import os
import re
import subprocess
import sys
from typing import Any, Callable, Mapping

try:
    from dispatch_briefs import (
        DISPATCH_TASKS,
        EMPLOYEE_PROTOCOL_RELPATH,
        FIXED_REX_WAKE_MESSAGE,
        build_swarm_launch_opener,
        build_task_brief,
        default_grants_for_task,
        format_agy_bootstrap_prompt,
        format_employee_prompt,
        parse_pr_spec,
        select_actionable_comments,
    )
    import git_worktrees
    from github_pr import collect_github_prs
    import mailbox
    from pr_comments import sync_pr_comments
    from radar import reconcile_prs_and_worktrees
    import rex_runtime
    from state_store import read_json_strict, utc_now_iso
    from workbench import (
        EMPLOYEE_ACTIVE_STATUSES,
        EMPLOYEE_TERMINAL_STATUSES,
        WorkbenchContext,
        default_workbench_config,
        list_employees,
        load_workbench_config,
        require_workbench,
        resolve_workbench,
        upsert_employee,
    )
except ImportError:  # pragma: no cover
    from .dispatch_briefs import (
        DISPATCH_TASKS,
        EMPLOYEE_PROTOCOL_RELPATH,
        FIXED_REX_WAKE_MESSAGE,
        build_swarm_launch_opener,
        build_task_brief,
        default_grants_for_task,
        format_agy_bootstrap_prompt,
        format_employee_prompt,
        parse_pr_spec,
        select_actionable_comments,
    )
    from . import git_worktrees
    from .github_pr import collect_github_prs
    from . import mailbox
    from .pr_comments import sync_pr_comments
    from .radar import reconcile_prs_and_worktrees
    from . import rex_runtime
    from .state_store import read_json_strict, utc_now_iso
    from .workbench import (
        EMPLOYEE_ACTIVE_STATUSES,
        EMPLOYEE_TERMINAL_STATUSES,
        WorkbenchContext,
        default_workbench_config,
        list_employees,
        load_workbench_config,
        require_workbench,
        resolve_workbench,
        upsert_employee,
    )

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_USAGE = 2
EXIT_BAD_ARGS = EXIT_USAGE
EXIT_NEEDS_HUMAN = 3
EXIT_SKIP_BUSY = 4

SUPPORTED_AGENTS = ("antigravity", "codex", "claude")
_AGENT_ALIASES = {
    "antigravity": "antigravity",
    "agy": "antigravity",
    "codex": "codex",
    "claude": "claude",
}
_MAIN_BRANCHES = frozenset({"main", "master"})
_PR_REQUIRED_TASKS = frozenset({"check-comments", "review-pr", "fix-ci", "fix-conflict"})
_PLUGIN_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def normalize_agent(agent: str | None) -> str | None:
    """Normalize supported agent names (maps 'agy' -> 'antigravity')."""
    if not isinstance(agent, str):
        return None
    return _AGENT_ALIASES.get(agent.strip().lower())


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
    """Adapt a custom runner so collector calls passing cwd=/input_text= work with simpler fakes."""

    def _wrapped(
        cmd: list[str],
        cwd: str | None = None,
        timeout: int = 15,
        input_text: str | None = None,
    ) -> tuple[int, str, str]:
        kwargs: dict[str, Any] = {"timeout": timeout}
        if cwd is not None:
            kwargs["cwd"] = cwd
        if input_text is not None:
            kwargs["input_text"] = input_text
        try:
            return runner(cmd, **kwargs)
        except TypeError:
            if cwd is not None:
                kwargs.pop("cwd", None)
                try:
                    return runner(cmd, **kwargs)
                except TypeError:
                    pass
            return runner(cmd, timeout=timeout)

    return _wrapped


def _call_injectable(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke an injectable callable passing only accepted keyword arguments."""
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return fn(*args, **kwargs)
        accepted = {k: v for k, v in kwargs.items() if k in params}
        return fn(*args, **accepted)
    except (TypeError, ValueError):
        return fn(*args)


def _ensure_ctx(ctx: WorkbenchContext | str | None) -> WorkbenchContext:
    if isinstance(ctx, WorkbenchContext):
        return ctx
    return resolve_workbench(ctx)


def _load_config(ctx: WorkbenchContext) -> dict[str, Any]:
    if ctx.has_workbench and ctx.root:
        return load_workbench_config(ctx.root)
    return default_workbench_config()


def _read_instruction_file(instruction_file: str) -> str:
    if instruction_file == "-":
        return sys.stdin.read()
    path = os.path.expanduser(instruction_file)
    with open(path, "r", encoding="utf-8") as fh:
        return fh.read()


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


def _directory_identity_safe(path: str | None) -> str | None:
    if not isinstance(path, str) or not path.strip():
        return None
    try:
        st = os.stat(path)
        return f"{st.st_dev}:{st.st_ino}"
    except OSError:
        return None


def _paths_match(path_a: str | None, path_b: str | None) -> bool:
    if not isinstance(path_a, str) or not path_a.strip():
        return False
    if not isinstance(path_b, str) or not path_b.strip():
        return False
    try:
        if os.path.exists(path_a) and os.path.exists(path_b):
            return os.path.samefile(path_a, path_b)
    except OSError:
        pass
    return os.path.realpath(path_a) == os.path.realpath(path_b)


def _is_valid_registered_endpoint(
    ep: dict[str, Any] | None,
    wt: dict[str, Any] | None,
) -> bool:
    if not isinstance(ep, dict) or not isinstance(wt, dict):
        return False
    if ep.get("status") != "registered":
        return False
    addr = ep.get("address")
    if not isinstance(addr, str) or not addr.strip():
        return False
    ep_agent = normalize_agent(str(ep.get("agent") or "antigravity"))
    if ep_agent != "antigravity":
        return False

    wt_path = wt.get("path")
    ep_path = ep.get("worktreePath")
    wt_dir_id = wt.get("directoryIdentity") or _directory_identity_safe(wt_path)
    ep_dir_id = ep.get("directoryIdentity")
    if wt_dir_id and ep_dir_id:
        if str(wt_dir_id) != str(ep_dir_id):
            return False
    elif ep_path and wt_path:
        if not _paths_match(str(ep_path), str(wt_path)):
            return False
    else:
        return False
    return True


def _load_registered_endpoints(state_dir: str, *, dry_run: bool) -> list[dict[str, Any]]:
    """Read registered mailbox endpoints without creating files/locks when mailbox does not exist."""
    mailbox_file = os.path.join(os.path.abspath(state_dir), "mailbox", "mailbox.json")
    if not os.path.isfile(mailbox_file):
        return []
    if dry_run:
        try:
            data = read_json_strict(mailbox_file)
        except Exception:
            return []
        if not isinstance(data, dict) or not isinstance(data.get("endpoints"), dict):
            return []
        result = [
            dict(ep)
            for ep in data["endpoints"].values()
            if isinstance(ep, dict) and ep.get("status") == "registered"
        ]
        result.sort(key=lambda e: str(e.get("registeredAt") or ""))
        return result
    try:
        return mailbox.list_endpoints(state_dir, include_retired=False)
    except Exception:
        return []


def _find_worktree_mailbox_endpoint(
    wt: dict[str, Any] | None,
    endpoints: list[dict[str, Any]],
) -> dict[str, Any] | None:
    if not isinstance(wt, dict) or not endpoints:
        return None
    matches = [ep for ep in endpoints if _is_valid_registered_endpoint(ep, wt)]
    if not matches:
        return None
    matches.sort(key=lambda e: str(e.get("registeredAt") or ""))
    return matches[-1]


def select_worktree_dispatch_target(
    wt: dict[str, Any] | None,
    resolved_state: dict[str, Any] | None,
    *,
    agent: str = "antigravity",
    allow_main_worktree: bool = False,
    link_mismatch: bool = False,
    mailbox_endpoint: dict[str, Any] | None = None,
    queue_if_busy: bool = False,
) -> tuple[str, str]:
    """Route a worktree dispatch to needs_human, skip_busy, mailbox_queue, mailbox_send, or rex_launch."""
    if link_mismatch:
        return ("needs_human", "link_mismatch")
    if not wt or not wt.get("path"):
        return ("needs_human", "missing_worktree")
    if wt.get("isBare"):
        return ("needs_human", "bare_worktree_not_allowed")
    if wt.get("isArchived"):
        return ("needs_human", "worktree_archived")
    if wt.get("isMainWorktree") and not allow_main_worktree:
        return ("needs_human", "main_worktree_not_allowed")

    state = resolved_state or {}
    agent_status = str(state.get("agentStatus") or "none")
    if agent_status in ("blocked", "error"):
        return ("needs_human", "agent_blocked")
    if state.get("unaddressableLiveAgy"):
        return ("needs_human", "unaddressable_live_agy")

    norm_agent = normalize_agent(agent) or agent
    has_valid_ep = norm_agent == "antigravity" and _is_valid_registered_endpoint(mailbox_endpoint, wt)

    if agent_status in ("working", "unknown"):
        if has_valid_ep and queue_if_busy:
            assert mailbox_endpoint is not None
            return ("mailbox_queue", str(mailbox_endpoint["address"]))
        return ("skip_busy", f"agent_{agent_status}")

    if has_valid_ep:
        assert mailbox_endpoint is not None
        return ("mailbox_send", str(mailbox_endpoint["address"]))

    wt_id = wt.get("id")
    selector = f"id:{wt_id}" if wt_id else f"path:{wt['path']}"
    return ("rex_launch", selector)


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
        target = os.path.realpath(os.path.expanduser(sel[5:]))
        matches = [
            w for w in worktrees
            if w.get("path") and os.path.realpath(str(w["path"])) == target
        ]
    elif sel.startswith("name:"):
        target = sel[5:]
        matches = [w for w in worktrees if str(w.get("name") or "") == target]
    else:
        sel_real = os.path.realpath(os.path.expanduser(sel))
        matches = [
            w for w in worktrees
            if str(w.get("id") or "") == sel
            or str(w.get("name") or "") == sel
            or (w.get("path") and os.path.realpath(str(w["path"])) == sel_real)
        ]

    if repo_filter and len(matches) > 1:
        rf = repo_filter.lower()
        filtered = [
            w for w in matches
            if str(w.get("repoId") or "").lower() == rf
            or str(w.get("githubRepo") or "").lower() == rf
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
        "warnings": list(warnings or []),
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
        return _paths_match(str(pa), str(pb))
    return False


def _sanitize_employee_for_output(emp: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(emp, dict):
        return None
    sanitized = dict(emp)
    if sanitized.get("mailGeneration"):
        sanitized["mailGeneration"] = "<redacted>"
    return sanitized


def _build_git_discovery_args(
    ctx: WorkbenchContext,
    cfg: dict[str, Any],
    *,
    rex_state: dict[str, Any] | None = None,
    agy_state: dict[str, Any] | None = None,
    extra_paths: list[str] | None = None,
) -> tuple[list[str], list[str], list[str]]:
    git_cfg = cfg.get("git") if isinstance(cfg.get("git"), dict) else {}
    explicit_repos = [str(p) for p in (git_cfg.get("repos") or []) if isinstance(p, str) and p.strip()]
    repo_roots = [str(p) for p in (git_cfg.get("repoRoots") or []) if isinstance(p, str) and p.strip()]

    seed_dirs: list[str] = []
    seen: set[str] = set()

    def _add_seed(raw: Any) -> None:
        if not isinstance(raw, str) or not raw.strip():
            return
        expanded = os.path.abspath(os.path.expanduser(raw.strip()))
        if expanded not in seen and os.path.isdir(expanded):
            seen.add(expanded)
            seed_dirs.append(expanded)

    _add_seed(ctx.cwd)
    if ctx.root:
        _add_seed(ctx.root)
        _add_seed(os.path.join(ctx.root, "worktrees"))
    _add_seed(git_cfg.get("worktreeBaseDir"))

    for raw in extra_paths or []:
        _add_seed(raw)

    if isinstance(rex_state, dict):
        for blk in rex_state.get("blocks") or []:
            if isinstance(blk, dict):
                _add_seed(blk.get("agentCwd"))

    if isinstance(agy_state, dict):
        for cwd_path in (agy_state.get("liveProcessesByCwd") or {}).keys():
            _add_seed(cwd_path)

    return seed_dirs, repo_roots, explicit_repos


def _resolve_repo_for_new_worktree(
    repo_spec: str,
    *,
    ctx: WorkbenchContext,
    cfg: dict[str, Any],
    git_collector: Callable[..., dict[str, Any]] | None,
    warnings: list[str],
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Resolve --repo (local path, repoId, or owner/repo) via git_worktrees discovery."""
    sel = repo_spec.strip()
    sel_no_id = sel[3:] if sel.startswith("id:") else sel
    sel_nwo = sel.lower()
    if sel_nwo.startswith("github:"):
        sel_nwo = sel_nwo[len("github:") :]

    expanded_path = os.path.abspath(os.path.expanduser(sel))
    is_local_dir = os.path.isdir(expanded_path)
    extra_explicit = [expanded_path] if is_local_dir else []

    if git_collector is not None:
        git_state = _call_injectable(
            git_collector,
            links_state_dir=ctx.state_dir,
        )
    else:
        seed_dirs, repo_roots, explicit_repos = _build_git_discovery_args(
            ctx, cfg, extra_paths=extra_explicit
        )
        git_state = git_worktrees.discover_git_worktrees(
            seed_dirs=seed_dirs,
            repo_roots=repo_roots,
            explicit_repos=explicit_repos + extra_explicit,
            links_state_dir=ctx.state_dir,
        )
    if isinstance(git_state, dict):
        warnings.extend(git_state.get("warnings") or [])
    repos = [r for r in ((git_state or {}).get("repos") or []) if isinstance(r, dict)]

    matches: list[dict[str, Any]] = []
    if is_local_dir:
        sel_real = os.path.realpath(expanded_path)
        matches = [
            r for r in repos
            if r.get("path") and os.path.realpath(str(r["path"])) == sel_real
        ]
        if not matches:
            for wt in (git_state or {}).get("worktrees") or []:
                if isinstance(wt, dict) and wt.get("path") and os.path.realpath(str(wt["path"])) == sel_real:
                    rid = wt.get("repoId")
                    matches = [r for r in repos if str(r.get("id") or "") == str(rid)]
                    if matches:
                        break
    if not matches:
        matches = [
            r for r in repos
            if str(r.get("id") or "") in (sel, sel_no_id)
        ]
    if not matches:
        matches = [
            r for r in repos
            if str(r.get("githubRepo") or "").lower() == sel_nwo
            or str(r.get("nameWithOwner") or "").lower() == sel_nwo
            or any(str(rem).lower() == sel_nwo for rem in (r.get("remotes") or []))
        ]
    if not matches:
        matches = [
            r for r in repos
            if str(r.get("name") or "") == sel
        ]

    if not matches:
        return None, _error_result(
            status="needs_human",
            exit_code=EXIT_NEEDS_HUMAN,
            reason="repo_not_found",
            error=f"Unable to resolve local repository for {repo_spec!r}",
            warnings=warnings,
        )
    if len(matches) > 1:
        candidates = [str(r.get("path") or r.get("id") or "") for r in matches]
        return None, _error_result(
            status="needs_human",
            exit_code=EXIT_NEEDS_HUMAN,
            reason="ambiguous_repo",
            error=f"Multiple local clones match {repo_spec!r}: {', '.join(candidates)}",
            candidates=candidates,
            warnings=warnings,
        )
    return matches[0], None


def _resolve_target_from_pr_and_worktree(
    *,
    ctx: WorkbenchContext,
    cfg: dict[str, Any],
    task: str,
    pr_spec: str | None,
    worktree: str | None,
    repo: str | None,
    scope: str,
    runner: Callable[..., tuple[int, str, str]] | None,
    rex_collector: Callable[..., dict[str, Any]] | None,
    git_collector: Callable[..., dict[str, Any]] | None,
    agy_collector: Callable[..., dict[str, Any]] | None,
    github_collector: Callable[..., dict[str, Any]] | None,
    warnings: list[str],
) -> tuple[
    dict[str, Any] | None,
    dict[str, Any] | None,
    list[dict[str, Any]],
    dict[str, Any],
    dict[str, Any],
    str | None,
    dict[str, Any] | None,
]:
    """Collect Rex/AGY/Git/GitHub state, reconcile, and resolve target PR + worktree."""
    spec_repo: str | None = None
    spec_num: int | None = None
    if pr_spec:
        try:
            spec_repo, spec_num = parse_pr_spec(pr_spec)
        except ValueError as exc:
            return None, None, [], {}, {}, None, _error_result(
                status="error",
                exit_code=EXIT_USAGE,
                reason="invalid_pr_spec",
                error=str(exc),
                warnings=warnings,
            )

    collector_runner = _compat_collector_runner(runner) if runner is not None else None
    rex_state = (
        _call_injectable(rex_collector)
        if rex_collector is not None
        else (
            rex_runtime.collect_rex_state(runner=collector_runner)
            if collector_runner
            else rex_runtime.collect_rex_state()
        )
    )
    agy_state = (
        _call_injectable(agy_collector)
        if agy_collector is not None
        else (
            rex_runtime.collect_agy_state(runner=collector_runner)
            if collector_runner
            else rex_runtime.collect_agy_state()
        )
    )
    if isinstance(rex_state, dict):
        warnings.extend(rex_state.get("warnings") or [])
    else:
        rex_state = {}
    if isinstance(agy_state, dict):
        warnings.extend(agy_state.get("warnings") or [])
    else:
        agy_state = {}

    extra_paths: list[str] = []
    if worktree:
        raw_wt = worktree[5:] if worktree.startswith("path:") else worktree
        if os.path.isdir(os.path.expanduser(raw_wt)):
            extra_paths.append(raw_wt)
    if repo and os.path.isdir(os.path.expanduser(repo)):
        extra_paths.append(repo)

    if git_collector is not None:
        git_state = _call_injectable(git_collector, links_state_dir=ctx.state_dir)
    else:
        seed_dirs, repo_roots, explicit_repos = _build_git_discovery_args(
            ctx, cfg, rex_state=rex_state, agy_state=agy_state, extra_paths=extra_paths
        )
        git_state = git_worktrees.discover_git_worktrees(
            seed_dirs=seed_dirs,
            repo_roots=repo_roots,
            explicit_repos=explicit_repos,
            links_state_dir=ctx.state_dir,
        )
    if isinstance(git_state, dict):
        warnings.extend(git_state.get("warnings") or [])
    else:
        git_state = {}

    git_worktrees_list = git_state.get("worktrees") or []
    git_repos = git_state.get("repos") or []

    skip_github = bool(worktree and not pr_spec and task in ("custom", "create-pr"))
    prs: list[dict[str, Any]] = []
    viewer_login: str | None = None
    if not skip_github:
        effective_repo = repo or spec_repo
        fetch_checks = task == "fix-ci"
        gh_fn = github_collector or collect_github_prs
        gh_res = _call_injectable(
            gh_fn,
            scope=scope,
            repo=effective_repo,
            fetch_required_checks=fetch_checks,
        )
        if isinstance(gh_res, dict):
            warnings.extend(gh_res.get("warnings") or [])
            prs = gh_res.get("prs") or []
            viewer_login = gh_res.get("viewerLogin")

    reconciled = reconcile_prs_and_worktrees(prs, git_worktrees_list, repos=git_repos)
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
            return None, None, git_repos, rex_state, agy_state, viewer_login, _error_result(
                status="needs_human",
                exit_code=EXIT_NEEDS_HUMAN,
                reason="pr_not_found",
                error=f"PR not found: {pr_spec}",
                warnings=warnings,
            )
        if len(pr_matches) > 1:
            return None, None, git_repos, rex_state, agy_state, viewer_login, _error_result(
                status="error",
                exit_code=EXIT_USAGE,
                reason="ambiguous_pr",
                error=f"Ambiguous PR spec {pr_spec!r}; specify owner/repo#num or --repo",
                warnings=warnings,
            )
        matched_pr = pr_matches[0]
        wt = matched_pr.get("worktree")
        if matched_pr.get("linkMismatch"):
            return matched_pr, wt, git_repos, rex_state, agy_state, viewer_login, _error_result(
                status="needs_human",
                exit_code=EXIT_NEEDS_HUMAN,
                reason="link_mismatch",
                error=matched_pr.get("linkMismatchReason")
                or f"PR {pr_spec} matched worktree by branch but linkedPR is conflicting/ambiguous",
                pr=matched_pr,
                worktree=wt,
                warnings=warnings,
            )
    elif worktree:
        wt, wt_err = _resolve_existing_worktree(worktree, git_worktrees_list, repo_filter=repo)
        if wt_err or wt is None:
            return None, None, git_repos, rex_state, agy_state, viewer_login, _error_result(
                status="error",
                exit_code=EXIT_USAGE,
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
                return matched_pr, wt, git_repos, rex_state, agy_state, viewer_login, _error_result(
                    status="needs_human",
                    exit_code=EXIT_NEEDS_HUMAN,
                    reason="link_mismatch",
                    error=matched_pr.get("linkMismatchReason")
                    or f"Worktree {worktree!r} matched PR with conflicting/ambiguous linkedPR",
                    pr=matched_pr,
                    worktree=wt,
                    warnings=warnings,
                )
            if matched_pr is None and task in _PR_REQUIRED_TASKS:
                return None, wt, git_repos, rex_state, agy_state, viewer_login, _error_result(
                    status="needs_human",
                    exit_code=EXIT_NEEDS_HUMAN,
                    reason="no_linked_pr",
                    error=f"Task {task!r} requires a linked PR for worktree {worktree!r}",
                    worktree=wt,
                    warnings=warnings,
                )

    return matched_pr, wt, git_repos, rex_state, agy_state, viewer_login, None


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
    grants: Mapping[str, Any] | None = None,
    read_only: bool = False,
    edit: bool | None = None,
    commit: bool | None = None,
    push: bool | None = None,
    github_write: bool | None = None,
    queue_if_busy: bool = False,
    wake_rex: bool = False,
    rex_session: str | None = None,
    use_swarm: bool = True,
    runner: Callable[..., tuple[int, str, str]] | None = None,
    rex_collector: Callable[..., dict[str, Any]] | None = None,
    git_collector: Callable[..., dict[str, Any]] | None = None,
    agy_collector: Callable[..., dict[str, Any]] | None = None,
    github_collector: Callable[..., dict[str, Any]] | None = None,
    gh_collector: Callable[..., dict[str, Any]] | None = None,
    rex_launcher: Callable[..., dict[str, Any]] | None = None,
    rex_waker: Callable[..., dict[str, Any]] | None = None,
    worktree_creator: Callable[..., dict[str, Any]] | None = None,
    binary_resolver: Callable[[str], str | None] | None = None,
) -> dict[str, Any]:
    """Plan or execute a Rex + Git Worktree + agy<->agy mailbox employee dispatch."""
    resolved_ctx = _ensure_ctx(ctx)
    cfg = _load_config(resolved_ctx)
    warnings: list[str] = []

    norm_agent = normalize_agent(agent)
    if norm_agent is None:
        return _error_result(
            status="error",
            exit_code=EXIT_USAGE,
            reason="unsupported_agent",
            error=f"Unsupported agent {agent!r}; expected one of {SUPPORTED_AGENTS} (or 'agy')",
        )
    if task not in DISPATCH_TASKS:
        return _error_result(
            status="error",
            exit_code=EXIT_USAGE,
            reason="unsupported_task",
            error=f"Unsupported task {task!r}; expected one of {DISPATCH_TASKS}",
        )
    if task == "create-pr" and pr_spec:
        return _error_result(
            status="error",
            exit_code=EXIT_USAGE,
            reason="create_pr_forbids_pr_spec",
            error="create-pr task cannot be used with --pr",
        )
    if sum(bool(x) for x in (pr_spec, worktree, new_worktree)) > 1:
        return _error_result(
            status="error",
            exit_code=EXIT_USAGE,
            reason="conflicting_target",
            error="--pr, --worktree, and --new-worktree are mutually exclusive",
        )
    if new_worktree and task in _PR_REQUIRED_TASKS:
        return _error_result(
            status="error",
            exit_code=EXIT_USAGE,
            reason="new_worktree_forbids_pr_task",
            error=f"Task {task!r} requires an existing PR and cannot be used with --new-worktree",
        )
    if not new_worktree and not pr_spec and not worktree:
        return _error_result(
            status="error",
            exit_code=EXIT_USAGE,
            reason="missing_target",
            error="Specify --pr, --worktree, or --new-worktree",
        )

    grant_overrides: dict[str, Any] = {}
    if grants is not None:
        if not isinstance(grants, Mapping):
            return _error_result(
                status="error",
                exit_code=EXIT_USAGE,
                reason="invalid_grants",
                error="grants must be a mapping",
            )
        grant_overrides.update(dict(grants))
    if edit is not None:
        grant_overrides["edit"] = edit
    if commit is not None:
        grant_overrides["commit"] = commit
    if push is not None:
        grant_overrides["push"] = push
    if github_write is not None:
        grant_overrides["githubWrite"] = github_write
    if read_only:
        grant_overrides["read_only"] = True

    try:
        effective_grants = default_grants_for_task(
            task,
            grant_overrides if grant_overrides else None,
        )
    except (ValueError, mailbox.MailboxError) as exc:
        return _error_result(
            status="error",
            exit_code=EXIT_USAGE,
            reason="invalid_grants",
            error=str(exc),
        )

    resolved_instruction = instruction
    if instruction_file is not None:
        try:
            resolved_instruction = _read_instruction_file(instruction_file)
        except OSError as exc:
            return _error_result(
                status="error",
                exit_code=EXIT_USAGE,
                reason="invalid_instruction_file",
                error=f"Unable to read instruction file {instruction_file!r}: {exc}",
            )

    if task == "custom" and not (resolved_instruction or "").strip():
        return _error_result(
            status="error",
            exit_code=EXIT_USAGE,
            reason="missing_instruction",
            error="custom task requires non-empty instruction or instruction_file",
        )

    resolved_plugin_root = (
        os.path.abspath(plugin_root.strip())
        if plugin_root and plugin_root.strip()
        else _PLUGIN_ROOT
    )
    effective_gh_collector = github_collector or gh_collector

    matched_pr: dict[str, Any] | None = None
    wt: dict[str, Any] | None = None
    rex_state: dict[str, Any] = {}
    agy_state: dict[str, Any] = {}
    resolved_state: dict[str, Any] = {}
    viewer_login: str | None = None
    comments: list[dict[str, Any]] | None = None
    matched_endpoint: dict[str, Any] | None = None
    planned_worktree_path: str | None = None

    if new_worktree:
        if not repo or not branch:
            return _error_result(
                status="error",
                exit_code=EXIT_USAGE,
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

        repo_obj, repo_err = _resolve_repo_for_new_worktree(
            repo,
            ctx=resolved_ctx,
            cfg=cfg,
            git_collector=git_collector,
            warnings=warnings,
        )
        if repo_err is not None or repo_obj is None:
            return repo_err or _error_result(
                status="needs_human",
                exit_code=EXIT_NEEDS_HUMAN,
                reason="repo_not_found",
                error=f"Unable to resolve repository {repo!r}",
                warnings=warnings,
            )

        repo_path = str(repo_obj["path"])
        try:
            dest_path = git_worktrees.resolve_new_worktree_path(
                repo_path=repo_path,
                branch=branch,
                name=worktree_name,
                workbench_root=resolved_ctx.root if resolved_ctx.has_workbench else None,
                worktree_base_dir=(cfg.get("git") or {}).get("worktreeBaseDir"),
            )
        except ValueError as exc:
            return _error_result(
                status="error",
                exit_code=EXIT_USAGE,
                reason="invalid_worktree_path",
                error=str(exc),
                warnings=warnings,
            )

        planned_worktree_path = str(dest_path)
        if dry_run:
            wt = {
                "id": None,
                "repoId": repo_obj.get("id"),
                "name": dest_path.name,
                "path": planned_worktree_path,
                "branchShort": branch,
                "githubRepo": repo_obj.get("githubRepo"),
                "remotes": list(repo_obj.get("remotes") or []),
                "isMainWorktree": False,
                "isArchived": False,
            }
            route_mode = "rex_launch"
            route_target = f"path:{planned_worktree_path}"
        else:
            creator = worktree_creator or git_worktrees.create_git_worktree
            create_res = _call_injectable(
                creator,
                repo_path=repo_path,
                branch=branch,
                dest_dir=dest_path,
                base_branch=base_branch,
            )
            if not isinstance(create_res, dict) or not create_res.get("ok"):
                err_msg = (
                    (create_res or {}).get("error")
                    if isinstance(create_res, dict)
                    else "git worktree creation failed"
                )
                return _error_result(
                    status="needs_human",
                    exit_code=EXIT_NEEDS_HUMAN,
                    reason="worktree_create_failed",
                    error=str(err_msg),
                    plannedWorktreePath=planned_worktree_path,
                    warnings=warnings,
                )
            wt_real = os.path.realpath(str(create_res["worktreePath"]))
            wt = {
                "id": f"wt_{hashlib.sha256(wt_real.encode('utf-8')).hexdigest()[:12]}",
                "repoId": repo_obj.get("id"),
                "name": os.path.basename(wt_real),
                "path": wt_real,
                "branchShort": create_res.get("branch") or branch,
                "githubRepo": repo_obj.get("githubRepo"),
                "remotes": list(repo_obj.get("remotes") or []),
                "isMainWorktree": False,
                "isArchived": False,
                "directoryIdentity": create_res.get("directoryIdentity") or _directory_identity_safe(wt_real),
            }
            route_mode = "rex_launch"
            route_target = f"id:{wt['id']}"
    else:
        matched_pr, wt, git_repos, rex_state, agy_state, viewer_login, err_res = (
            _resolve_target_from_pr_and_worktree(
                ctx=resolved_ctx,
                cfg=cfg,
                task=task,
                pr_spec=pr_spec,
                worktree=worktree,
                repo=repo,
                scope=scope,
                runner=runner,
                rex_collector=rex_collector,
                git_collector=git_collector,
                agy_collector=agy_collector,
                github_collector=effective_gh_collector,
                warnings=warnings,
            )
        )
        if err_res is not None:
            return err_res

        if task == "create-pr" and wt is not None:
            if _is_main_branch_worktree(wt, git_repos):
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

        endpoints = _load_registered_endpoints(resolved_ctx.state_dir, dry_run=dry_run)
        matched_endpoint = _find_worktree_mailbox_endpoint(wt, endpoints)

        resolved_state = (
            rex_runtime.resolve_worktree_agent_state(
                wt,
                agy_state,
                rex_state,
                mailbox_endpoints=endpoints,
            )
            if wt
            else {}
        )
        route_mode, route_target = select_worktree_dispatch_target(
            wt,
            resolved_state,
            agent=norm_agent,
            mailbox_endpoint=matched_endpoint,
            queue_if_busy=queue_if_busy,
        )
        if route_mode == "needs_human":
            needs_res: dict[str, Any] = {
                "ok": False,
                "status": "needs_human",
                "exitCode": EXIT_NEEDS_HUMAN,
                "reason": route_target,
                "route": {"mode": route_mode, "reason": route_target},
                "pr": matched_pr,
                "worktree": wt,
                "warnings": warnings,
            }
            if route_target == "agent_blocked":
                needs_res["agentStatus"] = resolved_state.get("agentStatus")
                needs_res["blockedKind"] = resolved_state.get("blockedKind")
                needs_res["blockedMsg"] = resolved_state.get("blockedMsg")
            return needs_res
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
                    exit_code=EXIT_USAGE,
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
        plugin_root=resolved_plugin_root,
        workbench_root=resolved_ctx.root if resolved_ctx.has_workbench else None,
        employee_id="<planned>" if resolved_ctx.has_workbench else None,
        state_dir=resolved_ctx.state_dir,
        grants=effective_grants,
        agent=norm_agent,
    )

    secretaryctl_path = os.path.join(resolved_plugin_root, "scripts", "secretaryctl.py")
    employee_skill_path = os.path.join(resolved_plugin_root, EMPLOYEE_PROTOCOL_RELPATH)
    bootstrap_prompt = (
        format_agy_bootstrap_prompt(
            secretaryctl_path,
            state_dir=resolved_ctx.state_dir,
            skill_path=employee_skill_path,
            use_swarm=use_swarm,
        )
        if norm_agent == "antigravity"
        else None
    )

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
    if planned_worktree_path is not None:
        extra["plannedWorktreePath"] = planned_worktree_path

    if dry_run:
        if norm_agent == "antigravity":
            if route_mode == "rex_launch":
                planned_delivery = "rex_launch_mailbox"
            else:
                planned_delivery = "mailbox_watcher_or_queued"
        else:
            planned_delivery = "rex_launch_pull"

        return {
            "ok": True,
            "status": "dry_run",
            "dryRun": True,
            "exitCode": EXIT_OK,
            "deliveryMode": planned_delivery,
            "route": {"mode": route_mode, "target": route_target},
            "grants": effective_grants,
            "target": {
                "agent": norm_agent,
                "worktreeId": (wt or {}).get("id"),
                "worktreePath": (wt or {}).get("path"),
                "branch": branch
                or (matched_pr or {}).get("headRefName")
                or (wt or {}).get("branchShort")
                or (wt or {}).get("branch"),
                "prUrl": (matched_pr or {}).get("url") if matched_pr else None,
            },
            "preview": {
                "title": resolved_title,
                "briefExcerpt": preview_brief[:400],
                "bootstrapPrompt": bootstrap_prompt,
            },
            "brief": preview_brief,
            "warnings": warnings,
            **extra,
        }

    assert wt is not None and wt.get("path")
    wt_path = str(wt["path"])

    emp_id: str | None = None
    full_brief = preview_brief
    if resolved_ctx.has_workbench and resolved_ctx.root:
        combined_links = list(links or [])
        pr_url = (matched_pr or {}).get("url")
        if pr_url and pr_url not in combined_links:
            combined_links.append(str(pr_url))
        emp = upsert_employee(
            resolved_ctx.root,
            title=resolved_title,
            agent=norm_agent,
            repo=repo
            or str((matched_pr or {}).get("repository") or (matched_pr or {}).get("repo") or "")
            or str((wt or {}).get("githubRepo") or (wt or {}).get("repoId") or ""),
            worktree_id=str(wt["id"]) if wt.get("id") else None,
            worktree_path=wt_path,
            branch=branch
            or (matched_pr or {}).get("headRefName")
            or wt.get("branchShort")
            or wt.get("branch"),
            mail_address=str(matched_endpoint["address"]) if matched_endpoint else None,
            rex_block_id=(matched_endpoint or {}).get("rexBlockId"),
            rex_session=(matched_endpoint or {}).get("rexSession"),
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
            plugin_root=resolved_plugin_root,
            workbench_root=resolved_ctx.root,
            employee_id=emp_id,
            state_dir=resolved_ctx.state_dir,
            grants=effective_grants,
            agent=norm_agent,
        )
        extra["title"] = resolved_title

    effective_session = rex_session or (cfg.get("rex") or {}).get("defaultSession")
    agy_args = list((cfg.get("rex") or {}).get("agyArgs") or [])
    launcher = rex_launcher or rex_runtime.launch_rex_process
    waker = rex_waker or rex_runtime.wake_idle_rex_block
    collector_runner = _compat_collector_runner(runner) if runner is not None else None

    mail_meta: dict[str, Any] = {
        "title": resolved_title,
        "worktreePath": wt_path,
    }
    if emp_id:
        mail_meta["employeeId"] = emp_id
    if matched_pr and matched_pr.get("url"):
        mail_meta["prUrl"] = str(matched_pr["url"])

    # Branch 1: Antigravity reuse via bidirectional mailbox (mailbox_send / mailbox_queue)
    if norm_agent == "antigravity" and route_mode in ("mailbox_send", "mailbox_queue"):
        address = route_target
        try:
            send_res = mailbox.send_message(
                resolved_ctx.state_dir,
                to=address,
                text=full_brief,
                task=task,
                grants=effective_grants,
                meta=mail_meta,
            )
        except mailbox.MailboxError as exc:
            canceled = (
                upsert_employee(
                    resolved_ctx.root,
                    emp_id=emp_id,
                    status="canceled",
                    last_progress=f"mailbox send failed: {exc}",
                    last_checked_at=utc_now_iso(),
                )
                if resolved_ctx.has_workbench and resolved_ctx.root and emp_id
                else None
            )
            return _error_result(
                status="error",
                exit_code=EXIT_ERROR,
                reason="mailbox_send_failed",
                error=str(exc),
                employee=_sanitize_employee_for_output(canceled),
                route={"mode": route_mode, "target": address},
                grants=effective_grants,
                warnings=warnings,
                **extra,
            )

        watcher_info = mailbox.is_watcher_active(resolved_ctx.state_dir, address)
        watcher_active = bool(watcher_info.get("active"))

        raw_ep_block = (matched_endpoint or {}).get("rexBlockId")
        rex_block_id = (
            raw_ep_block.strip()
            if isinstance(raw_ep_block, str) and raw_ep_block.strip()
            else None
        )
        raw_ep_session = (matched_endpoint or {}).get("rexSession")
        ep_rex_session = (
            raw_ep_session.strip()
            if isinstance(raw_ep_session, str) and raw_ep_session.strip()
            else None
        )
        resolved_rex_session = ep_rex_session or effective_session

        if route_mode == "mailbox_send" and (
            emp_id is not None or rex_block_id is not None or resolved_rex_session is not None
        ):
            mailbox.update_endpoint_runtime(
                resolved_ctx.state_dir,
                address,
                employee_id=emp_id,
                rex_block_id=rex_block_id,
                rex_session=resolved_rex_session,
            )

        wake_result: dict[str, Any] | None = None
        if watcher_active:
            delivery_mode = "mailbox_watcher"
        else:
            fallback_wake = bool(wake_rex or (cfg.get("rex") or {}).get("fallbackWakeOnIdle", False))
            if fallback_wake and rex_block_id:
                wake_kwargs: dict[str, Any] = {
                    "expected_worktree_path": wt_path,
                    "agy_state": agy_state,
                }
                if resolved_rex_session is not None:
                    wake_kwargs["session"] = resolved_rex_session
                if collector_runner is not None:
                    wake_kwargs["runner"] = collector_runner
                wake_result = _call_injectable(
                    waker,
                    rex_block_id,
                    FIXED_REX_WAKE_MESSAGE,
                    **wake_kwargs,
                )
                if isinstance(wake_result, dict) and wake_result.get("ok"):
                    delivery_mode = "mailbox_rex_wake"
                else:
                    delivery_mode = "mailbox_queued"
                    warnings.append("no_active_mail_watcher")
                    gate = (wake_result or {}).get("gate") or (wake_result or {}).get("status") or "rejected"
                    reason = (wake_result or {}).get("reason") or "wake rejected"
                    warnings.append(f"rex_wake_rejected:{gate}:{reason}")
            else:
                delivery_mode = "mailbox_queued"
                warnings.append("no_active_mail_watcher")

        updated = (
            upsert_employee(
                resolved_ctx.root,
                emp_id=emp_id,
                rex_block_id=rex_block_id,
                rex_session=resolved_rex_session,
                mail_address=address,
                status="dispatched",
                last_progress=f"dispatched via {delivery_mode} ({address[:12]})",
                last_checked_at=utc_now_iso(),
            )
            if resolved_ctx.has_workbench and resolved_ctx.root and emp_id
            else None
        )
        res_out: dict[str, Any] = {
            "ok": True,
            "status": "dispatched",
            "dryRun": False,
            "exitCode": EXIT_OK,
            "deliveryMode": delivery_mode,
            "employee": _sanitize_employee_for_output(updated),
            "route": {"mode": route_mode, "target": address},
            "grants": effective_grants,
            "mailbox": {
                "address": address,
                "messageId": send_res["message"]["id"],
                "seq": send_res["message"]["seq"],
                "deduplicated": bool(send_res.get("deduplicated")),
                "watcherActive": watcher_active,
            },
            "warnings": warnings,
            **extra,
        }
        if wake_result is not None:
            res_out["wakeResult"] = wake_result
        return res_out

    # Branch 2: Antigravity first launch (register -> send -> rex run)
    if norm_agent == "antigravity":
        try:
            reg = mailbox.register_endpoint(
                resolved_ctx.state_dir,
                worktree_path=wt_path,
                agent="antigravity",
                employee_id=emp_id,
                rex_session=effective_session,
            )
        except mailbox.MailboxError as exc:
            canceled = (
                upsert_employee(
                    resolved_ctx.root,
                    emp_id=emp_id,
                    status="canceled",
                    last_progress=f"mailbox register failed: {exc}",
                    last_checked_at=utc_now_iso(),
                )
                if resolved_ctx.has_workbench and resolved_ctx.root and emp_id
                else None
            )
            return _error_result(
                status="error",
                exit_code=EXIT_ERROR,
                reason="mailbox_register_failed",
                error=str(exc),
                employee=_sanitize_employee_for_output(canceled),
                route={"mode": route_mode, "target": route_target},
                grants=effective_grants,
                warnings=warnings,
                **extra,
            )

        endpoint = reg["endpoint"]
        address = str(endpoint["address"])
        generation = str(endpoint["generation"])
        env_overrides = dict(reg["env"])

        try:
            send_res = mailbox.send_message(
                resolved_ctx.state_dir,
                to=address,
                text=full_brief,
                task=task,
                grants=effective_grants,
                meta=mail_meta,
            )
        except mailbox.MailboxError as exc:
            mailbox.retire_endpoint(resolved_ctx.state_dir, address, reason="initial_send_failed")
            canceled = (
                upsert_employee(
                    resolved_ctx.root,
                    emp_id=emp_id,
                    status="canceled",
                    last_progress=f"initial mailbox send failed: {exc}",
                    last_checked_at=utc_now_iso(),
                )
                if resolved_ctx.has_workbench and resolved_ctx.root and emp_id
                else None
            )
            return _error_result(
                status="error",
                exit_code=EXIT_ERROR,
                reason="mailbox_send_failed",
                error=str(exc),
                employee=_sanitize_employee_for_output(canceled),
                route={"mode": route_mode, "target": route_target},
                grants=effective_grants,
                warnings=warnings,
                **extra,
            )

        assert bootstrap_prompt is not None
        try:
            argv = rex_runtime.build_agent_launch_argv(
                "antigravity",
                bootstrap_prompt,
                env_overrides=env_overrides,
                agy_args=agy_args,
                binary_resolver=binary_resolver,
            )
        except (ValueError, FileNotFoundError) as exc:
            retire_res = mailbox.retire_endpoint(
                resolved_ctx.state_dir,
                address,
                reason="rex_launch_failed",
            )
            canceled = (
                upsert_employee(
                    resolved_ctx.root,
                    emp_id=emp_id,
                    status="canceled",
                    last_progress=f"rex launch failed: {exc}",
                    last_checked_at=utc_now_iso(),
                )
                if resolved_ctx.has_workbench and resolved_ctx.root and emp_id
                else None
            )
            return _error_result(
                status="error",
                exit_code=EXIT_ERROR,
                reason="rex_launch_failed",
                error=str(exc),
                employee=_sanitize_employee_for_output(canceled),
                returnedMessageCount=len(retire_res.get("returnedMessages") or []),
                route={"mode": route_mode, "target": route_target},
                grants=effective_grants,
                warnings=warnings,
                **extra,
            )

        launch_kwargs: dict[str, Any] = {
            "session": effective_session,
            "label": f"agy:{wt.get('name') or os.path.basename(wt_path)}",
        }
        if collector_runner is not None:
            launch_kwargs["runner"] = collector_runner
        launch_res = _call_injectable(launcher, wt_path, argv, **launch_kwargs)

        if not isinstance(launch_res, dict) or not launch_res.get("ok"):
            err_msg = str(
                (launch_res or {}).get("error")
                if isinstance(launch_res, dict)
                else "rex launch failed"
            )[:300]
            retire_res = mailbox.retire_endpoint(
                resolved_ctx.state_dir,
                address,
                reason="rex_launch_failed",
            )
            canceled = (
                upsert_employee(
                    resolved_ctx.root,
                    emp_id=emp_id,
                    status="canceled",
                    last_progress=f"rex launch failed: {err_msg}",
                    last_checked_at=utc_now_iso(),
                )
                if resolved_ctx.has_workbench and resolved_ctx.root and emp_id
                else None
            )
            return _error_result(
                status="error",
                exit_code=EXIT_ERROR,
                reason="rex_launch_failed",
                error=err_msg,
                employee=_sanitize_employee_for_output(canceled),
                returnedMessageCount=len(retire_res.get("returnedMessages") or []),
                route={"mode": route_mode, "target": route_target},
                grants=effective_grants,
                warnings=warnings,
                **extra,
            )

        block_id = launch_res.get("blockId")
        window_id = launch_res.get("windowId")
        mailbox.update_endpoint_runtime(
            resolved_ctx.state_dir,
            address,
            rex_block_id=block_id,
            rex_session=effective_session,
            employee_id=emp_id,
        )
        updated = (
            upsert_employee(
                resolved_ctx.root,
                emp_id=emp_id,
                rex_block_id=block_id,
                rex_session=effective_session,
                rex_window_id=window_id,
                mail_address=address,
                mail_generation=generation,
                status="dispatched",
                last_progress=f"dispatched via rex_launch_mailbox ({block_id})",
                last_checked_at=utc_now_iso(),
            )
            if resolved_ctx.has_workbench and resolved_ctx.root and emp_id
            else None
        )
        return {
            "ok": True,
            "status": "dispatched",
            "dryRun": False,
            "exitCode": EXIT_OK,
            "deliveryMode": "rex_launch_mailbox",
            "employee": _sanitize_employee_for_output(updated),
            "route": {"mode": route_mode, "target": block_id or route_target},
            "grants": effective_grants,
            "mailbox": {
                "address": address,
                "messageId": send_res["message"]["id"],
                "seq": send_res["message"]["seq"],
            },
            "rex": {
                "blockId": block_id,
                "session": effective_session,
                "windowId": window_id,
                "commandRedacted": launch_res.get("commandRedacted"),
            },
            "warnings": warnings,
            **extra,
        }

    # Branch 3: Non-antigravity employee (codex / claude) -> rex_launch_pull
    prompt = format_employee_prompt(
        full_brief,
        agent=norm_agent,
        route_mode=route_mode,
        plugin_root=resolved_plugin_root,
    )
    try:
        argv = rex_runtime.build_agent_launch_argv(
            norm_agent,
            prompt,
            binary_resolver=binary_resolver,
        )
    except (ValueError, FileNotFoundError) as exc:
        canceled = (
            upsert_employee(
                resolved_ctx.root,
                emp_id=emp_id,
                status="canceled",
                last_progress=f"rex launch failed: {exc}",
                last_checked_at=utc_now_iso(),
            )
            if resolved_ctx.has_workbench and resolved_ctx.root and emp_id
            else None
        )
        return _error_result(
            status="error",
            exit_code=EXIT_ERROR,
            reason="rex_launch_failed",
            error=str(exc),
            employee=_sanitize_employee_for_output(canceled),
            route={"mode": route_mode, "target": route_target},
            grants=effective_grants,
            warnings=warnings,
            **extra,
        )

    launch_kwargs = {
        "session": effective_session,
        "label": f"{norm_agent}:{wt.get('name') or os.path.basename(wt_path)}",
    }
    if collector_runner is not None:
        launch_kwargs["runner"] = collector_runner
    launch_res = _call_injectable(launcher, wt_path, argv, **launch_kwargs)

    if not isinstance(launch_res, dict) or not launch_res.get("ok"):
        err_msg = str(
            (launch_res or {}).get("error")
            if isinstance(launch_res, dict)
            else "rex launch failed"
        )[:300]
        canceled = (
            upsert_employee(
                resolved_ctx.root,
                emp_id=emp_id,
                status="canceled",
                last_progress=f"rex launch failed: {err_msg}",
                last_checked_at=utc_now_iso(),
            )
            if resolved_ctx.has_workbench and resolved_ctx.root and emp_id
            else None
        )
        return _error_result(
            status="error",
            exit_code=EXIT_ERROR,
            reason="rex_launch_failed",
            error=err_msg,
            employee=_sanitize_employee_for_output(canceled),
            route={"mode": route_mode, "target": route_target},
            grants=effective_grants,
            warnings=warnings,
            **extra,
        )

    block_id = launch_res.get("blockId")
    window_id = launch_res.get("windowId")
    updated = (
        upsert_employee(
            resolved_ctx.root,
            emp_id=emp_id,
            rex_block_id=block_id,
            rex_session=effective_session,
            rex_window_id=window_id,
            status="dispatched",
            last_progress=f"dispatched via rex_launch_pull ({block_id})",
            last_checked_at=utc_now_iso(),
        )
        if resolved_ctx.has_workbench and resolved_ctx.root and emp_id
        else None
    )
    return {
        "ok": True,
        "status": "dispatched",
        "dryRun": False,
        "exitCode": EXIT_OK,
        "deliveryMode": "rex_launch_pull",
        "employee": _sanitize_employee_for_output(updated),
        "route": {"mode": route_mode, "target": block_id or route_target},
        "grants": effective_grants,
        "rex": {
            "blockId": block_id,
            "session": effective_session,
            "windowId": window_id,
            "commandRedacted": launch_res.get("commandRedacted"),
        },
        "warnings": warnings,
        **extra,
    }


def format_dispatch_markdown(result: dict[str, Any]) -> str:
    """Format a dispatch_employee result dict into concise Markdown."""
    status = str(result.get("status") or ("ok" if result.get("ok") else "error"))
    exit_code = result.get("exitCode")
    title = result.get("title") or status
    lines = [
        f"## Dispatch: {title}",
        f"- Status: `{status}` | Exit: `{exit_code}`"
        + (f" | Task: `{result['task']}`" if result.get("task") else "")
        + (f" | Delivery: `{result['deliveryMode']}`" if result.get("deliveryMode") else ""),
    ]

    route = result.get("route")
    if isinstance(route, dict) and route:
        target = route.get("target") or route.get("reason") or "-"
        lines.append(f"- Route: `{route.get('mode') or '-'}` -> `{target}`")

    grants = result.get("grants")
    if isinstance(grants, dict):
        grants_str = ", ".join(f"{k}={'true' if v else 'false'}" for k, v in grants.items())
        lines.append(f"- Grants: `{grants_str}`")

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
    *,
    rex_block_id: str | None = None,
    mail_address: str | None = None,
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
        rex_block_id=rex_block_id,
        mail_address=mail_address,
        status=mapped_status,
        last_progress=progress if summary or status == "blocked" else None,
        last_checked_at=utc_now_iso(),
    )
