"""Multi-source unified radar aggregator with capability pruning and cross-source linking."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import inspect
import json
import os
import re
from typing import Any, Callable

try:
    from github_pr import collect_github_prs
    from orca_runtime import (
        collect_agy_state,
        collect_orca_state,
        read_terminal_screen_tail,
        resolve_worktree_agent_state,
    )
    from pr_comments import list_pr_comments, sync_pr_comments
    from state_store import (
        PatrolSingletonLock,
        load_json_safe,
        parse_iso_ts,
        update_state_locked,
        utc_now_iso,
    )
    from workbench import (
        EMPLOYEE_TERMINAL_STATUSES,
        LEDGER_FILE,
        LOCK_FILE,
        RADAR_CACHE_FILE,
        SECRETARY_DIR,
        WORKBENCH_CONFIG,
        WorkbenchContext,
        _default_ledger,
        _find_due_reminders,
        _list_inbox_files,
        default_workbench_config,
        list_employees,
        resolve_workbench,
    )
except ImportError:  # pragma: no cover
    from .github_pr import collect_github_prs
    from .orca_runtime import (
        collect_agy_state,
        collect_orca_state,
        read_terminal_screen_tail,
        resolve_worktree_agent_state,
    )
    from .pr_comments import list_pr_comments, sync_pr_comments
    from .state_store import (
        PatrolSingletonLock,
        load_json_safe,
        parse_iso_ts,
        update_state_locked,
        utc_now_iso,
    )
    from .workbench import (
        EMPLOYEE_TERMINAL_STATUSES,
        LEDGER_FILE,
        LOCK_FILE,
        RADAR_CACHE_FILE,
        SECRETARY_DIR,
        WORKBENCH_CONFIG,
        WorkbenchContext,
        _default_ledger,
        _find_due_reminders,
        _list_inbox_files,
        default_workbench_config,
        list_employees,
        resolve_workbench,
    )

RADAR_LOCK_FILE = ".radar.lock"
_ISSUE_KEY_RE = re.compile(r"\b([A-Z]{2,10}-\d+)\b")
_LINEAR_FIELDS = ("identifier", "title", "state", "priority", "dueDate", "updatedAt", "url", "labels")
_LINEAR_TERMINAL_STATES = frozenset({"done", "canceled", "cancelled", "completed"})
_GH_PR_URL_RE = re.compile(r"github\.com/([^/]+/[^/]+)/pull/(\d+)", re.IGNORECASE)
_REPO_REMOTE_RE = re.compile(
    r"^(?:(?:ssh://)?[^@]+@[^:/]+[:/]|https?://[^/]+/)([^/]+/[^/\s]+?)(?:\.git)?$"
)
_CHECK_FAIL_STATES = frozenset(
    {"fail", "failed", "failure", "error", "timed_out", "action_required", "cancelled", "canceled", "startup_failure"}
)
_CHECK_PENDING_STATES = frozenset({"pending", "queued", "in_progress", "expected", "waiting", "requested"})
_CHECK_PASS_STATES = frozenset({"pass", "passed", "success", "neutral", "skipped", "skipping"})
_DEFAULT_MAIN_BRANCHES = frozenset({"main", "master"})


def _ensure_ctx(ctx: WorkbenchContext | str) -> WorkbenchContext:
    if isinstance(ctx, WorkbenchContext):
        return ctx
    return resolve_workbench(ctx)


def _state_path(ctx: WorkbenchContext, name: str) -> str:
    return os.path.join(os.path.abspath(ctx.state_dir), name)


def _sec_path(root: str, name: str) -> str:
    return os.path.join(os.path.abspath(root), SECRETARY_DIR, name)


def _default_radar_cache() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "fetchedAt": None,
        "sources": {"orca": None, "github": None, "linear": None},
        "repos": [],
        "worktrees": [],
        "prs": [],
        "linearIssues": [],
        "unaddressableLiveAgy": [],
        "lastSummarizedFingerprints": {},
        "warnings": [],
    }


def _load_config(ctx: WorkbenchContext) -> dict[str, Any]:
    if ctx.has_workbench and ctx.root:
        cfg, _ = load_json_safe(_sec_path(ctx.root, WORKBENCH_CONFIG), default_workbench_config)
        return cfg
    return default_workbench_config()


def _fp(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "fp1:" + hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def _call_collector(fn: Callable[..., Any], **kwargs: Any) -> Any:
    try:
        sig = inspect.signature(fn)
        params = sig.parameters
        if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
            return fn(**kwargs)
        accepted = {k: v for k, v in kwargs.items() if k in params}
        return fn(**accepted)
    except (TypeError, ValueError):
        return fn()


def _match_worktree(emp: dict[str, Any], worktrees: list[dict[str, Any]]) -> dict[str, Any] | None:
    wt_id = emp.get("worktreeId")
    wt_path = os.path.realpath(emp["worktreePath"]) if emp.get("worktreePath") else None
    branch = emp.get("branch")
    if wt_id:
        for wt in worktrees:
            if wt.get("id") == wt_id:
                return wt
    if wt_path:
        for wt in worktrees:
            if wt.get("path") and os.path.realpath(wt["path"]) == wt_path:
                return wt
    if branch:
        for wt in worktrees:
            if wt.get("branchShort") == branch:
                return wt
    return None


def _strip_refs_heads(branch: str | None) -> str:
    text = str(branch or "").strip()
    return text[11:] if text.startswith("refs/heads/") else text


def _normalize_repo_nwo(raw: Any) -> str | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    m = _REPO_REMOTE_RE.match(text)
    if m:
        return m.group(1).lower()
    if "/" in text and " " not in text and "://" not in text:
        cleaned = text[:-4] if text.endswith(".git") else text
        parts = cleaned.split("/")
        if len(parts) == 2 and all(parts):
            return cleaned.lower()
    return None


def _extract_wt_linked_pr(wt: dict[str, Any]) -> tuple[str | None, int | None, str | None]:
    lp = wt.get("linkedPR")
    if lp is None or isinstance(lp, bool):
        return None, None, None
    if isinstance(lp, int):
        return (None, lp, None) if lp > 0 else (None, None, None)
    if isinstance(lp, str):
        s = lp.strip()
        m = _GH_PR_URL_RE.search(s)
        if m:
            return m.group(1).lower(), int(m.group(2)), s
        num = int(s.lstrip("#")) if s.lstrip("#").isdigit() else 0
        return (None, num, None) if num > 0 else (None, None, None)
    if isinstance(lp, dict):
        url = lp.get("url") if isinstance(lp.get("url"), str) else None
        repo = _normalize_repo_nwo(lp.get("repository") or lp.get("repo"))
        raw_num = lp.get("number") if lp.get("number") is not None else lp.get("prNumber")
        num = raw_num if isinstance(raw_num, int) and not isinstance(raw_num, bool) and raw_num > 0 else (
            int(raw_num.strip()) if isinstance(raw_num, str) and raw_num.strip().isdigit() else None
        )
        m = _GH_PR_URL_RE.search(url) if url else None
        if m:
            repo, num = repo or m.group(1).lower(), num or int(m.group(2))
        return repo, num, url
    return None, None, None


def _wt_repos(wt: dict[str, Any], repos_by_id: dict[str, dict[str, Any]]) -> set[str]:
    candidates: list[Any] = [*(wt.get("remotes") or []), wt.get("repository"), wt.get("repo")]
    repo_meta = repos_by_id.get(str(wt.get("repoId"))) if wt.get("repoId") is not None else None
    if isinstance(repo_meta, dict):
        candidates.extend(repo_meta.get(k) for k in ("nameWithOwner", "fullName", "githubRepo", "repo", "remoteUrl", "originUrl", "url"))
    lp_repo, _, _ = _extract_wt_linked_pr(wt)
    found = {nwo for c in candidates if (nwo := _normalize_repo_nwo(c))}
    if lp_repo:
        found.add(lp_repo)
    return found


def _is_tmp_path(path: Any) -> bool:
    if not isinstance(path, str) or not path.strip():
        return False
    norm = os.path.normpath(path.strip())
    return any(norm == p or norm.startswith(p + "/") for p in ("/tmp", "/private/tmp"))


def _compute_required_checks_state(pr: dict[str, Any]) -> str:
    checks = pr.get("requiredChecks")
    if not isinstance(checks, list):
        return "unknown"
    states = [str(c.get("bucket") or c.get("state") or "").strip().lower() for c in checks if isinstance(c, dict)]
    if not states:
        return "none"
    if any(s in _CHECK_FAIL_STATES for s in states):
        return "failed"
    if any(s in _CHECK_PENDING_STATES for s in states):
        return "pending"
    return "passed" if all(s in _CHECK_PASS_STATES for s in states) else "unknown"


def _compute_unresolved_count(pr: dict[str, Any]) -> int:
    if "reviewThreads" in pr or "unresolvedThreads" in pr:
        threads = pr.get("reviewThreads") or pr.get("unresolvedThreads") or []
        return sum(1 for t in threads if isinstance(t, dict) and not t.get("isResolved"))
    raw = pr.get("unresolvedCount")
    return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) and raw >= 0 else 0


def _compute_pr_action_state(pr: dict[str, Any], checks_state: str, unresolved_count: int) -> str:
    if pr.get("isDraft"):
        return "draft"
    merge_state = str(pr.get("mergeStateStatus") or "").upper()
    review_decision = str(pr.get("reviewDecision") or "").upper()
    if str(pr.get("mergeable") or "").upper() == "CONFLICTING" or merge_state == "DIRTY":
        return "needs_conflict"
    if checks_state == "failed":
        return "needs_ci"
    if unresolved_count > 0 or review_decision == "CHANGES_REQUESTED":
        return "needs_comments"
    if merge_state in ("CLEAN", "HAS_HOOKS") and checks_state in ("passed", "none", "unknown") and review_decision != "REVIEW_REQUIRED":
        return "ready_to_merge"
    if review_decision == "APPROVED" and checks_state in ("passed", "none") and merge_state not in ("BLOCKED", "BEHIND", "DIRTY", "UNSTABLE", "DRAFT"):
        return "ready_to_merge"
    return "review_pending"


def reconcile_prs_and_worktrees(
    prs: list[dict[str, Any]],
    worktrees: list[dict[str, Any]],
    repos: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Reconcile GitHub PRs with Orca worktrees and detect link mismatches & unlinked worktrees."""
    repos_by_id = {str(rid): r for r in (repos or []) if isinstance(r, dict) and (rid := r.get("id") or r.get("repoId")) is not None}
    wt_meta = [
        (wt, _strip_refs_heads(wt.get("branchShort") or wt.get("headBranch") or wt.get("branch")), _wt_repos(wt, repos_by_id), _extract_wt_linked_pr(wt))
        for wt in (worktrees or [])
        if isinstance(wt, dict) and not wt.get("isArchived")
    ]

    matched_wt_objs: set[int] = set()
    reconciled_prs: list[dict[str, Any]] = []
    for pr in prs or []:
        if not isinstance(pr, dict):
            continue
        pr_repo = _normalize_repo_nwo(pr.get("repository") or pr.get("repo")) or str(pr.get("repository") or "").lower()
        pr_num, pr_url, pr_branch = int(pr.get("number") or 0), str(pr.get("url") or ""), _strip_refs_heads(pr.get("headRefName"))
        matched_wt: dict[str, Any] | None = None
        link_mismatch = False

        for wt, _, wt_repos, (lp_repo, lp_num, lp_url) in wt_meta:
            url_ok = bool(pr_url and lp_url and lp_url.rstrip("/") == pr_url.rstrip("/"))
            num_ok = bool(pr_num > 0 and lp_num == pr_num and ((lp_repo and pr_repo and lp_repo == pr_repo) or (not lp_repo and (not wt_repos or not pr_repo or pr_repo in wt_repos))))
            if url_ok or num_ok:
                matched_wt = wt
                break

        if matched_wt is None and pr_branch:
            fallback: tuple[dict[str, Any], tuple[str | None, int | None, str | None]] | None = None
            for wt, wt_branch, wt_repos, lp_info in wt_meta:
                if wt_branch != pr_branch:
                    continue
                if wt_repos and pr_repo:
                    if pr_repo in wt_repos:
                        matched_wt = wt
                        link_mismatch = not (lp_info[1] == pr_num and (not lp_info[0] or lp_info[0] == pr_repo))
                        break
                elif not wt_repos and fallback is None:
                    fallback = (wt, lp_info)
            if matched_wt is None and fallback is not None:
                matched_wt, lp_info = fallback
                link_mismatch = not (lp_info[1] == pr_num and (not lp_info[0] or not pr_repo or lp_info[0] == pr_repo))

        if matched_wt is not None:
            matched_wt_objs.add(id(matched_wt))
        checks_state = _compute_required_checks_state(pr)
        unresolved = _compute_unresolved_count(pr)
        reconciled_prs.append(
            {
                **pr,
                "worktree": dict(matched_wt) if matched_wt is not None else None,
                "linkMismatch": link_mismatch,
                "requiredChecksState": checks_state,
                "unresolvedCount": unresolved,
                "prActionState": _compute_pr_action_state(pr, checks_state, unresolved),
            }
        )

    unlinked: list[dict[str, Any]] = []
    for wt, wt_branch, _, (_, lp_num, lp_url) in wt_meta:
        if id(wt) in matched_wt_objs or lp_num is not None or lp_url or wt.get("isMainWorktree") or _is_tmp_path(wt.get("path")):
            continue
        if "[no-pr]" in f"{wt.get('comment') or ''} {wt.get('name') or ''}".lower():
            continue
        defaults = set(_DEFAULT_MAIN_BRANCHES)
        repo_meta = repos_by_id.get(str(wt.get("repoId"))) if wt.get("repoId") is not None else None
        if isinstance(repo_meta, dict) and (db := _strip_refs_heads(repo_meta.get("defaultBranch") or repo_meta.get("default_branch")).lower()):
            defaults.add(db)
        if wt_branch.lower() not in defaults:
            unlinked.append(dict(wt))

    return {"prs": reconciled_prs, "unlinkedWorktrees": unlinked}


def refresh_radar(
    ctx: WorkbenchContext,
    *,
    scope: str = "involves",
    repo: str | None = None,
    include_screens: bool = False,
    fetch_required_checks: bool = True,
    timeout: int = 20,
    orca_collector: Callable[..., dict[str, Any]] | None = None,
    agy_collector: Callable[..., dict[str, Any]] | None = None,
    gh_collector: Callable[..., dict[str, Any]] | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Concurrently collect enabled radar sources under PatrolSingletonLock and update cache."""
    ctx = _ensure_ctx(ctx)
    os.makedirs(os.path.abspath(ctx.state_dir), exist_ok=True)
    ts = now_iso or utc_now_iso()
    radar_lock = PatrolSingletonLock(_state_path(ctx, RADAR_LOCK_FILE), raise_on_busy=False)
    with radar_lock:
        if not radar_lock.acquired:
            return {"ok": False, "status": "busy", "reason": "radar_refresh_in_progress"}

        cfg = _load_config(ctx)
        caps = cfg.get("capabilities") or {}
        use_orca = bool(caps.get("orca", True))
        use_github = bool(caps.get("github", True))
        use_pr_comments = bool(caps.get("prComments", True))

        orca_res: dict[str, Any] | None = None
        agy_res: dict[str, Any] | None = None
        gh_res: dict[str, Any] | None = None
        warnings: list[str] = []

        with ThreadPoolExecutor(max_workers=3) as pool:
            futs: dict[str, Any] = {}
            if use_orca:
                futs["orca"] = pool.submit(_call_collector, orca_collector or collect_orca_state, timeout=timeout)
                futs["agy"] = pool.submit(_call_collector, agy_collector or collect_agy_state)
            if use_github:
                futs["gh"] = pool.submit(
                    _call_collector,
                    gh_collector or collect_github_prs,
                    scope=scope,
                    repo=repo,
                    fetch_required_checks=fetch_required_checks,
                    timeout=timeout,
                )

            if "orca" in futs:
                orca_res = futs["orca"].result()
                warnings.extend(orca_res.get("warnings") or [])
            if "agy" in futs:
                agy_res = futs["agy"].result()
                warnings.extend(agy_res.get("warnings") or [])
            if "gh" in futs:
                gh_res = futs["gh"].result()
                warnings.extend(gh_res.get("warnings") or [])

        orca_ok = bool(use_orca and isinstance(orca_res, dict) and orca_res.get("ok"))
        repos: list[dict[str, Any]] = []
        worktrees: list[dict[str, Any]] = []
        unaddressable: list[dict[str, Any]] = []
        if orca_ok and isinstance(orca_res, dict):
            repos = [dict(r) for r in (orca_res.get("repos") or []) if isinstance(r, dict)]
            agy_data = agy_res if isinstance(agy_res, dict) else {}
            for wt in orca_res.get("worktrees") or []:
                norm_wt = dict(wt)
                agent_state = resolve_worktree_agent_state(norm_wt, agy_data)
                if include_screens and agent_state.get("addressableTerminals"):
                    term = agent_state["addressableTerminals"][0]["address"]
                    agent_state["screenTail"] = read_terminal_screen_tail(term, timeout=min(10, timeout))
                norm_wt["agentState"] = agent_state
                norm_wt["fingerprint"] = _fp(
                    {
                        "id": norm_wt.get("id"),
                        "branch": norm_wt.get("branchShort"),
                        "agentStatus": agent_state.get("agentStatus"),
                        "dirtyCount": norm_wt.get("dirtyCount", 0),
                    }
                )
                worktrees.append(norm_wt)
                if agent_state.get("unaddressableLiveAgy"):
                    unaddressable.append(
                        {
                            "worktreeId": norm_wt.get("id"),
                            "path": norm_wt.get("path"),
                            "pids": agent_state.get("liveAgyPids") or [],
                        }
                    )

        prs: list[dict[str, Any]] = []
        if use_github and isinstance(gh_res, dict) and gh_res.get("ok"):
            for pr in gh_res.get("prs") or []:
                norm_pr = dict(pr)
                norm_pr["fingerprint"] = _fp(
                    {
                        "repo": norm_pr.get("repository"),
                        "number": norm_pr.get("number"),
                        "updatedAt": norm_pr.get("updatedAt"),
                        "mergeStateStatus": norm_pr.get("mergeStateStatus"),
                        "reviewDecision": norm_pr.get("reviewDecision"),
                        "requiredChecks": norm_pr.get("requiredChecks"),
                    }
                )
                prs.append(norm_pr)

        def _mutate_cache(cache: dict[str, Any]) -> None:
            cache["fetchedAt"] = ts
            sources = cache.setdefault("sources", {})
            if use_orca:
                prev_orca = sources.get("orca") if isinstance(sources.get("orca"), dict) else {}
                if orca_ok:
                    sources["orca"] = {
                        "fetchedAt": ts,
                        "ok": True,
                        "count": len(worktrees),
                        "repos": repos,
                        "worktrees": worktrees,
                    }
                    cache["repos"] = repos
                    cache["worktrees"] = worktrees
                    cache["unaddressableLiveAgy"] = unaddressable
                else:
                    prev_wts = cache.get("worktrees")
                    if not isinstance(prev_wts, list):
                        prev_wts = prev_orca.get("worktrees") if isinstance(prev_orca.get("worktrees"), list) else []
                    prev_repos = cache.get("repos")
                    if not isinstance(prev_repos, list):
                        prev_repos = prev_orca.get("repos") if isinstance(prev_orca.get("repos"), list) else []
                    sources["orca"] = {
                        "fetchedAt": prev_orca.get("fetchedAt") or ts,
                        "lastAttemptAt": ts,
                        "ok": False,
                        "count": len(prev_wts),
                        "repos": prev_repos,
                        "worktrees": prev_wts,
                    }
            if use_github:
                sources["github"] = {"fetchedAt": ts, "ok": bool((gh_res or {}).get("ok")), "count": len(prs)}
                if (gh_res or {}).get("ok"):
                    cache["prs"] = prs
            cache["warnings"] = warnings

        update_state_locked(
            _state_path(ctx, RADAR_CACHE_FILE),
            _state_path(ctx, LOCK_FILE),
            _default_radar_cache,
            _mutate_cache,
        )

        pr_comments_summary = None
        if use_pr_comments and use_github and isinstance(gh_res, dict) and gh_res.get("ok"):
            archive_days = int(cfg.get("archiveAfterDays", 14))
            pr_comments_summary = sync_pr_comments(
                ctx.state_dir,
                prs,
                archive_after_days=archive_days,
                now_iso=ts,
                viewer_login=gh_res.get("viewerLogin"),
            )

        employee_deltas: list[dict[str, Any]] = []
        if ctx.has_workbench and ctx.root and use_orca and orca_ok and worktrees:
            candidates: dict[str, str] = {}
            for emp in list_employees(ctx.root, include_closed=False):
                if emp.get("status") != "working":
                    continue
                wt = _match_worktree(emp, worktrees)
                if not wt:
                    continue
                agent_status = (wt.get("agentState") or {}).get("agentStatus")
                if agent_status in ("idle", "none", "waiting") and emp.get("id"):
                    candidates[str(emp["id"])] = str(agent_status)

            if candidates:
                def _mutate_employees(ledger: dict[str, Any]) -> None:
                    for emp in ledger.get("employees") or []:
                        emp_id = emp.get("id")
                        if emp_id not in candidates:
                            continue
                        if emp.get("status") != "working":
                            continue
                        emp["status"] = "waiting_review"
                        emp["lastCheckedAt"] = ts
                        emp["updatedAt"] = ts
                        employee_deltas.append(
                            {
                                "id": emp_id,
                                "from": "working",
                                "to": "waiting_review",
                                "agentStatus": candidates[emp_id],
                            }
                        )

                update_state_locked(
                    _sec_path(ctx.root, LEDGER_FILE),
                    _sec_path(ctx.root, LOCK_FILE),
                    _default_ledger,
                    _mutate_employees,
                )

        return {
            "ok": True,
            "status": "refreshed",
            "fetchedAt": ts,
            "capabilities": {"orca": use_orca, "github": use_github, "prComments": use_pr_comments},
            "worktreeCount": len(worktrees),
            "prCount": len(prs),
            "prComments": pr_comments_summary,
            "employeeDeltas": employee_deltas,
            "unaddressableLiveAgy": unaddressable,
            "warnings": warnings,
        }


def _normalize_linear_item(raw: dict[str, Any]) -> dict[str, Any]:
    state_val = raw.get("state")
    if isinstance(state_val, dict):
        state_val = state_val.get("name") or state_val.get("type")
    raw_labels = raw.get("labels")
    if isinstance(raw_labels, dict):
        raw_labels = raw_labels.get("nodes") or []
    labels = [
        lb.get("name") if isinstance(lb, dict) else str(lb)
        for lb in (raw_labels or [])
        if (lb.get("name") if isinstance(lb, dict) else lb)
    ]
    norm = {
        "identifier": raw.get("identifier"),
        "title": raw.get("title"),
        "state": state_val,
        "priority": raw.get("priority"),
        "dueDate": raw.get("dueDate"),
        "updatedAt": raw.get("updatedAt"),
        "url": raw.get("url"),
        "labels": labels,
    }
    return {k: norm[k] for k in _LINEAR_FIELDS}


def _is_linear_terminal(raw: dict[str, Any], norm: dict[str, Any]) -> bool:
    state_str = str(norm.get("state") or "").strip().lower()
    if state_str in _LINEAR_TERMINAL_STATES:
        return True
    raw_state = raw.get("state")
    if isinstance(raw_state, dict):
        state_type = str(raw_state.get("type") or "").strip().lower()
        if state_type in _LINEAR_TERMINAL_STATES:
            return True
    return False


def ingest_linear_items(
    ctx: WorkbenchContext,
    raw_items: list[dict[str, Any]] | dict[str, Any],
    *,
    replace: bool = False,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Normalize Linear MCP items and merge/store them under sources.linear in radar_cache.json."""
    ctx = _ensure_ctx(ctx)
    if isinstance(raw_items, dict):
        unwrapped = raw_items.get("items")
        if not isinstance(unwrapped, list):
            raise ValueError("Linear payload dict must contain an 'items' list")
        items_list = unwrapped
    elif isinstance(raw_items, list):
        items_list = raw_items
    else:
        raise ValueError(
            f"Linear payload must be a list of dicts or a dict containing an 'items' list, got {type(raw_items).__name__}"
        )

    for idx, raw in enumerate(items_list):
        if not isinstance(raw, dict):
            raise ValueError(
                f"Linear payload item at index {idx} must be a dict, got {type(raw).__name__}"
            )

    cfg = _load_config(ctx)
    if not (cfg.get("capabilities") or {}).get("linear", True):
        return {"ok": True, "skipped": True, "reason": "linear_capability_disabled", "count": 0}

    ts = now_iso or utc_now_iso()
    incoming: list[tuple[dict[str, Any], bool]] = []
    for raw in items_list:
        norm = _normalize_linear_item(raw)
        norm["fingerprint"] = _fp(norm)
        incoming.append((norm, _is_linear_terminal(raw, norm)))

    result_box: dict[str, Any] = {}

    def _mutate(cache: dict[str, Any]) -> None:
        sources = cache.setdefault("sources", {})
        merged_by_id: dict[str, dict[str, Any]] = {}
        no_id_items: list[dict[str, Any]] = []

        if not replace:
            prev_linear = sources.get("linear") if isinstance(sources.get("linear"), dict) else {}
            prev_items = prev_linear.get("items")
            if not isinstance(prev_items, list):
                prev_items = cache.get("linearIssues") if isinstance(cache.get("linearIssues"), list) else []
            for prev in prev_items:
                if not isinstance(prev, dict):
                    continue
                ident = prev.get("identifier")
                if ident:
                    merged_by_id[str(ident)] = prev
                else:
                    no_id_items.append(prev)

        for norm, is_term in incoming:
            ident = norm.get("identifier")
            if ident:
                ident_str = str(ident)
                if is_term:
                    merged_by_id.pop(ident_str, None)
                else:
                    merged_by_id[ident_str] = norm
            elif not is_term:
                no_id_items.append(norm)

        final_items = list(merged_by_id.values()) + no_id_items
        source_fp = _fp([{"id": x.get("identifier"), "fp": x.get("fingerprint")} for x in final_items])
        sources["linear"] = {
            "fetchedAt": ts,
            "fingerprint": source_fp,
            "count": len(final_items),
            "items": final_items,
        }
        cache["linearIssues"] = final_items
        cache["fetchedAt"] = ts
        result_box["items"] = final_items
        result_box["fingerprint"] = source_fp

    os.makedirs(os.path.abspath(ctx.state_dir), exist_ok=True)
    update_state_locked(
        _state_path(ctx, RADAR_CACHE_FILE),
        _state_path(ctx, LOCK_FILE),
        _default_radar_cache,
        _mutate,
    )
    final_items = result_box.get("items") or []
    return {
        "ok": True,
        "skipped": False,
        "count": len(final_items),
        "fetchedAt": ts,
        "fingerprint": result_box.get("fingerprint"),
        "items": final_items,
    }


def _extract_issue_keys(*texts: Any) -> set[str]:
    keys: set[str] = set()
    for t in texts:
        if isinstance(t, str) and t:
            keys.update(_ISSUE_KEY_RE.findall(t.upper()))
    return keys


def _failed_required_checks(pr: dict[str, Any]) -> list[str]:
    failed: list[str] = []
    for chk in pr.get("requiredChecks") or []:
        if not isinstance(chk, dict):
            continue
        bucket = str(chk.get("bucket") or chk.get("state") or "").strip().lower()
        if bucket in _CHECK_FAIL_STATES:
            failed.append(str(chk.get("name") or "check"))
    return failed


def summarize_radar(
    ctx: WorkbenchContext,
    *,
    mode: str = "delta",
    max_chars: int = 4000,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Correlate Linear/Employee/Worktree/PR sources and build delta Markdown + JSON summary."""
    ctx = _ensure_ctx(ctx)
    cache, _ = load_json_safe(_state_path(ctx, RADAR_CACHE_FILE), _default_radar_cache)
    if ctx.has_workbench and ctx.root:
        ledger, _ = load_json_safe(_sec_path(ctx.root, LEDGER_FILE), lambda: {"items": [], "employees": []})
    else:
        ledger = {"items": [], "employees": []}
    employees = ledger.get("employees") or []
    ledger_links = {
        str(lk)
        for rec in [*(ledger.get("items") or []), *employees]
        for lk in (rec.get("links") or [])
        if lk
    }

    worktrees = cache.get("worktrees") or []
    prs = cache.get("prs") or []
    linear_items = (cache.get("sources") or {}).get("linear", {}) or {}
    linear_list = linear_items.get("items") if isinstance(linear_items, dict) else []
    linear_by_id = {str(it.get("identifier")): it for it in (linear_list or []) if it.get("identifier")}

    correlations: list[dict[str, Any]] = []
    for pr in prs:
        pr_keys = _extract_issue_keys(pr.get("headRefName"), pr.get("title"))
        matched_emp = next(
            (
                e for e in employees
                if (pr.get("url") and pr["url"] in (e.get("links") or []))
                or (pr.get("headRefName") and e.get("branch") == pr.get("headRefName"))
                or bool(pr_keys & set(e.get("links") or []))
                or bool(pr_keys & _extract_issue_keys(e.get("branch"), e.get("title")))
            ),
            None,
        )
        matched_wt = _match_worktree(matched_emp, worktrees) if matched_emp else next(
            (w for w in worktrees if pr.get("headRefName") and w.get("branchShort") == pr.get("headRefName")),
            None,
        )
        matched_linear_id = next((k for k in sorted(pr_keys) if k in linear_by_id or k in ledger_links), None)
        if matched_emp or matched_wt or matched_linear_id:
            correlations.append(
                {
                    "linear": matched_linear_id,
                    "employee": matched_emp.get("id") if matched_emp else None,
                    "worktree": matched_wt.get("id") if matched_wt else None,
                    "pr": f"{pr.get('repository')}#{pr.get('number')}",
                    "prUrl": pr.get("url"),
                }
            )

    prev_fps = cache.get("lastSummarizedFingerprints") or {}
    current_fps: dict[str, str] = {}
    changed_items: list[dict[str, Any]] = []
    stable_counts = {"linear": 0, "worktrees": 0, "prs": 0}

    for kind, records, id_fn, label_fn in (
        ("linear", linear_list or [], lambda x: f"linear:{x.get('identifier')}", lambda x: f"[Linear] {x.get('identifier')} ({x.get('state')}) {x.get('title')}"),
        ("worktrees", worktrees, lambda x: f"wt:{x.get('id')}", lambda x: f"[Worktree] {x.get('branchShort') or x.get('id')} ({(x.get('agentState') or {}).get('agentStatus')})"),
        ("prs", prs, lambda x: f"pr:{x.get('repository')}#{x.get('number')}", lambda x: f"[PR] {x.get('repository')}#{x.get('number')} {x.get('title')}"),
    ):
        for rec in records:
            key = id_fn(rec)
            fp = rec.get("fingerprint") or _fp(rec)
            current_fps[key] = fp
            if mode in ("brief", "full") or prev_fps.get(key) != fp:
                changed_items.append({"key": key, "kind": kind, "label": label_fn(rec), "fingerprint": fp})
            else:
                stable_counts[kind] += 1

    needs_human: list[dict[str, Any]] = []
    for item in cache.get("unaddressableLiveAgy") or []:
        needs_human.append({"type": "unaddressableLiveAgy", "label": f"Unaddressable live AGY in {item.get('worktreeId')} (PIDs {item.get('pids')})"})
    for emp in employees:
        if emp.get("status") == "needs_human":
            needs_human.append({"type": "employee", "label": f"Employee [{emp.get('id')}] {emp.get('title')}: {emp.get('lastProgress') or 'needs_human'}"})
    for c in list_pr_comments(ctx.state_dir, status="needs_human"):
        needs_human.append({"type": "pr_comment", "label": f"PR comment {c.get('key')}: {c.get('note') or c.get('bodySnippet')}"})
    for pr in prs:
        failed = _failed_required_checks(pr)
        if failed:
            needs_human.append({"type": "required_ci", "label": f"PR {pr.get('repository')}#{pr.get('number')} required CI failed: {', '.join(failed)}"})

    highlighted = changed_items if mode in ("brief", "full") else changed_items[:15]
    header = [
        f"# Radar Summary ({mode})",
        f"- Stable unchanged: Linear={stable_counts['linear']}, Worktrees={stable_counts['worktrees']}, PRs={stable_counts['prs']}",
    ]
    if correlations:
        header.append(f"- Correlated chains: {len(correlations)}")
    delta_lines = ["", "## Changes"] + ([f"- {it['label']}" for it in highlighted] or ["- _No changes_"])
    nh_lines = ["", "## Needs Human"] + ([f"- {nh['label']}" for nh in needs_human] or ["- _None_"])

    nh_block = "\n".join(nh_lines)
    top_block = "\n".join(header + delta_lines)
    budget = max(80, int(max_chars))
    if len(top_block) + 1 + len(nh_block) <= budget:
        markdown = top_block + "\n" + nh_block
    else:
        avail = max(0, budget - len(nh_block) - 18)
        markdown = (top_block[:avail].rstrip() + "\n... (truncated)\n" + nh_block)[:budget]

    if mode == "delta" and current_fps != prev_fps:
        os.makedirs(os.path.abspath(ctx.state_dir), exist_ok=True)
        update_state_locked(
            _state_path(ctx, RADAR_CACHE_FILE),
            _state_path(ctx, LOCK_FILE),
            _default_radar_cache,
            lambda c: c.__setitem__("lastSummarizedFingerprints", current_fps),
        )

    return {
        "ok": True,
        "mode": mode,
        "generatedAt": now_iso or utc_now_iso(),
        "changed": highlighted,
        "totalChanged": len(changed_items),
        "stableCounts": stable_counts,
        "correlations": correlations,
        "needsHuman": needs_human,
        "markdown": markdown,
    }


def _md_cell(value: Any, limit: int = 64) -> str:
    text = " ".join(str(value if value is not None else "-").split()).replace("|", "\\|")
    return text if len(text) <= limit else text[: limit - 3] + "..."


def format_brief_markdown(payload: dict[str, Any]) -> str:
    """Format one-step brief payload into compact Markdown with Needs Human always at bottom."""
    has_wb = bool(payload.get("hasWorkbench"))
    warnings = [str(w).strip() for w in (payload.get("warnings") or []) if str(w).strip()]
    if payload.get("status") == "busy":
        reason = payload.get("reason") or "radar_refresh_in_progress"
        lines = [
            "# Secretary Brief",
            f"- Generated: `{payload.get('generatedAt') or ''}` | Mode: `{'workbench' if has_wb else 'lightweight'}` | Status: `busy`",
            "",
            f"Radar refresh is busy (`{reason}`); skipped snapshot rendering. Please retry shortly.",
        ]
        if warnings:
            lines.extend(["", "## Warnings", *[f"- {w}" for w in warnings]])
        return "\n".join(lines)

    prs = payload.get("prs") or []
    unlinked = payload.get("unlinkedWorktrees") or []
    wb = payload.get("workbench") if has_wb and isinstance(payload.get("workbench"), dict) else None
    needs_human = payload.get("needsHuman") or []

    lines: list[str] = [
        "# Secretary Brief",
        f"- Generated: `{payload.get('generatedAt') or ''}` | Mode: `{'workbench' if has_wb else 'lightweight'}` | PRs: {len(prs)} | Unlinked Worktrees: {len(unlinked)}",
        "",
        "## PR Sync",
    ]
    if prs:
        lines.extend(["| PR | Branch | Worktree | Agent | CI | Unresolved | State |", "| --- | --- | --- | --- | --- | --- | --- |"])
        for pr in prs:
            pr_col = _md_cell(f"{pr.get('repository') or ''}#{pr.get('number') or ''} {pr.get('title') or ''}".strip(), 68)
            wt = pr.get("worktree") if isinstance(pr.get("worktree"), dict) else None
            wt_col = f"`{_md_cell(wt.get('id') or wt.get('name') or 'wt', 28)}`{' (mismatch)' if pr.get('linkMismatch') else ''}" if wt else "-"
            agent = ((wt.get("agentState") or {}).get("agentStatus") or "-") if wt else "-"
            lines.append(
                f"| {pr_col} | `{_md_cell(pr.get('headRefName') or '-', 36)}` | {wt_col} | `{_md_cell(agent, 16)}` | "
                f"`{_md_cell(pr.get('requiredChecksState') or 'unknown', 12)}` | {int(pr.get('unresolvedCount') or 0)} | `{_md_cell(pr.get('prActionState') or '-', 18)}` |"
            )
    else:
        lines.append("_No open PRs._")

    lines.extend(["", "## Unlinked Worktrees"])
    if unlinked:
        lines.extend(["| Worktree | Branch | Path | Dirty | Agent |", "| --- | --- | --- | --- | --- |"])
        for wt in unlinked:
            agent = (wt.get("agentState") or {}).get("agentStatus") or "-"
            lines.append(
                f"| `{_md_cell(wt.get('id') or wt.get('name') or '-', 28)}` | `{_md_cell(wt.get('branchShort') or wt.get('headBranch') or '-', 32)}` | "
                f"`{_md_cell(wt.get('path') or '-', 48)}` | {int(wt.get('dirtyCount') or 0)} | `{_md_cell(agent, 16)}` |"
            )
    else:
        lines.append("_No unlinked worktrees._")

    if wb is not None:
        open_items, urgent_items, due_items = wb.get("openItems") or [], wb.get("urgentItems") or [], wb.get("dueItems") or []
        inbox_files, active_emps = wb.get("inboxFiles") or [], wb.get("activeEmployees") or []
        lines.extend(["", "## Workbench Summary", f"- Open items: {len(open_items)} (Urgent: {len(urgent_items)}, Due: {len(due_items)})"])
        lines.extend(f"  - [{it.get('id')}] [urgent] {_md_cell(it.get('title') or '', 72)}" for it in urgent_items[:5])
        sample = ", ".join(f"`{f}`" for f in inbox_files[:5]) + (f" (+{len(inbox_files) - 5} more)" if len(inbox_files) > 5 else "")
        lines.append(f"- Inbox: {len(inbox_files)} file(s)" + (f" ({sample})" if inbox_files else ""))
        lines.append(f"- Active employees: {len(active_emps)}")
        for emp in active_emps[:5]:
            branch = f" (`{emp['branch']}`)" if emp.get("branch") else ""
            lines.append(f"  - [{emp.get('id')}] `{emp.get('status')}` {_md_cell(emp.get('title') or '', 60)}{branch}")

    if warnings:
        lines.extend(["", "## Warnings", *[f"- {w}" for w in warnings]])

    lines.extend(["", "## Needs Human"])
    lines.extend([f"- {nh.get('label') if isinstance(nh, dict) else nh}" for nh in needs_human] or ["- _None_"])
    return "\n".join(lines)


def build_brief(
    ctx: WorkbenchContext,
    *,
    scope: str = "involves",
    repo: str | None = None,
    include_screens: bool = False,
    fetch_required_checks: bool = True,
    timeout: int = 20,
    orca_collector: Callable[..., dict[str, Any]] | None = None,
    agy_collector: Callable[..., dict[str, Any]] | None = None,
    gh_collector: Callable[..., dict[str, Any]] | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """One-step entry brief: refresh radar, reconcile PRs & worktrees, and summarize workbench read-only."""
    ctx = _ensure_ctx(ctx)
    ts = now_iso or utc_now_iso()
    refresh_res = refresh_radar(
        ctx,
        scope=scope,
        repo=repo,
        include_screens=include_screens,
        fetch_required_checks=fetch_required_checks,
        timeout=timeout,
        orca_collector=orca_collector,
        agy_collector=agy_collector,
        gh_collector=gh_collector,
        now_iso=ts,
    )
    if refresh_res.get("status") == "busy":
        return {
            "ok": False,
            "status": "busy",
            "reason": refresh_res.get("reason") or "radar_refresh_in_progress",
            "generatedAt": ts,
            "hasWorkbench": ctx.has_workbench,
            "stateDir": os.path.abspath(ctx.state_dir),
            "warnings": list(refresh_res.get("warnings") or []),
        }

    cache, _ = load_json_safe(_state_path(ctx, RADAR_CACHE_FILE), _default_radar_cache)
    prs = cache.get("prs") or []
    if isinstance(repo, str) and repo.strip():
        repo_low = repo.strip().lower()
        prs = [p for p in prs if str(p.get("repository") or "").lower() == repo_low]
    reconciled = reconcile_prs_and_worktrees(prs, cache.get("worktrees") or [], repos=cache.get("repos") or [])
    reconciled_prs, unlinked_wts = reconciled["prs"], reconciled["unlinkedWorktrees"]

    needs_human: list[dict[str, Any]] = []
    for pr in reconciled_prs:
        pr_ref = f"{pr.get('repository')}#{pr.get('number')}"
        if failed := _failed_required_checks(pr):
            needs_human.append({"type": "required_ci", "label": f"PR {pr_ref} required CI failed: {', '.join(failed)}"})
        if pr.get("prActionState") == "needs_conflict":
            needs_human.append({"type": "pr_conflict", "label": f"PR {pr_ref} has merge conflict"})
        if pr.get("linkMismatch"):
            wt_id = (pr.get("worktree") or {}).get("id") or "worktree"
            needs_human.append({"type": "link_mismatch", "label": f"PR {pr_ref} matched `{wt_id}` by branch `{pr.get('headRefName')}` but linkedPR is missing/mismatched"})
    for c in list_pr_comments(ctx.state_dir, status="needs_human"):
        needs_human.append({"type": "pr_comment", "label": f"PR comment {c.get('key')}: {c.get('note') or c.get('bodySnippet')}"})
    for item in cache.get("unaddressableLiveAgy") or []:
        needs_human.append({"type": "unaddressableLiveAgy", "label": f"Unaddressable live AGY in {item.get('worktreeId')} (PIDs {item.get('pids')})"})

    workbench_summary: dict[str, Any] | None = None
    if ctx.has_workbench and ctx.root:
        ledger, _ = load_json_safe(_sec_path(ctx.root, LEDGER_FILE), _default_ledger)
        items, employees = list(ledger.get("items") or []), list(ledger.get("employees") or [])
        open_items = [it for it in items if it.get("status") == "open"]
        active_emps = [e for e in employees if e.get("status") not in EMPLOYEE_TERMINAL_STATUSES]
        workbench_summary = {
            "openItems": open_items,
            "urgentItems": [it for it in open_items if it.get("priority") == "urgent"],
            "dueItems": _find_due_reminders(items, parse_iso_ts(ts) or 0.0),
            "inboxFiles": _list_inbox_files(ctx.root),
            "activeEmployees": active_emps,
        }
        for emp in active_emps:
            if emp.get("status") == "needs_human":
                needs_human.append({"type": "employee", "label": f"Employee [{emp.get('id')}] {emp.get('title')}: {emp.get('lastProgress') or 'needs_human'}"})
        for it in open_items:
            if it.get("kind") == "decision":
                needs_human.append({"type": "decision", "label": f"Decision [{it.get('id')}] {it.get('title')}"})

    payload: dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "generatedAt": ts,
        "hasWorkbench": ctx.has_workbench,
        "workbenchRoot": ctx.root if ctx.has_workbench else None,
        "stateDir": os.path.abspath(ctx.state_dir),
        "scope": scope,
        "repo": repo,
        "refresh": refresh_res,
        "prs": reconciled_prs,
        "unlinkedWorktrees": unlinked_wts,
        "prComments": refresh_res.get("prComments"),
        "workbench": workbench_summary,
        "needsHuman": needs_human,
        "warnings": list(refresh_res.get("warnings") or []),
    }
    payload["markdown"] = format_brief_markdown(payload)
    return payload
