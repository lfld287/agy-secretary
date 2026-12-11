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
        _default_ledger,
        default_workbench_config,
        list_employees,
        upsert_employee,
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
        _default_ledger,
        default_workbench_config,
        list_employees,
        upsert_employee,
    )

RADAR_LOCK_FILE = ".radar.lock"
_ISSUE_KEY_RE = re.compile(r"\b([A-Z]{2,10}-\d+)\b")
_LINEAR_FIELDS = ("identifier", "title", "state", "priority", "dueDate", "updatedAt", "url", "labels")
_LINEAR_TERMINAL_STATES = frozenset({"done", "canceled", "cancelled", "completed"})


def _sec_path(root: str, name: str) -> str:
    return os.path.join(os.path.abspath(root), SECRETARY_DIR, name)


def _default_radar_cache() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "fetchedAt": None,
        "sources": {"orca": None, "github": None, "linear": None},
        "worktrees": [],
        "prs": [],
        "linearIssues": [],
        "unaddressableLiveAgy": [],
        "lastSummarizedFingerprints": {},
        "warnings": [],
    }


def _load_config(root: str) -> dict[str, Any]:
    cfg, _ = load_json_safe(_sec_path(root, WORKBENCH_CONFIG), default_workbench_config)
    return cfg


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


def refresh_radar(
    workbench_root: str,
    *,
    scope: str = "involves",
    include_screens: bool = False,
    timeout: int = 20,
    orca_collector: Callable[..., dict[str, Any]] | None = None,
    agy_collector: Callable[..., dict[str, Any]] | None = None,
    gh_collector: Callable[..., dict[str, Any]] | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Concurrently collect enabled radar sources under PatrolSingletonLock and update cache."""
    ts = now_iso or utc_now_iso()
    radar_lock = PatrolSingletonLock(_sec_path(workbench_root, RADAR_LOCK_FILE), raise_on_busy=False)
    with radar_lock:
        if not radar_lock.acquired:
            return {"ok": False, "status": "busy", "reason": "radar_refresh_in_progress"}

        cfg = _load_config(workbench_root)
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
                futs["gh"] = pool.submit(_call_collector, gh_collector or collect_github_prs, scope=scope, timeout=timeout)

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
        worktrees: list[dict[str, Any]] = []
        unaddressable: list[dict[str, Any]] = []
        if orca_ok and isinstance(orca_res, dict):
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
                        "worktrees": worktrees,
                    }
                    cache["worktrees"] = worktrees
                    cache["unaddressableLiveAgy"] = unaddressable
                else:
                    prev_wts = cache.get("worktrees")
                    if not isinstance(prev_wts, list):
                        prev_wts = prev_orca.get("worktrees") if isinstance(prev_orca.get("worktrees"), list) else []
                    sources["orca"] = {
                        "fetchedAt": prev_orca.get("fetchedAt") or ts,
                        "lastAttemptAt": ts,
                        "ok": False,
                        "count": len(prev_wts),
                        "worktrees": prev_wts,
                    }
            if use_github:
                sources["github"] = {"fetchedAt": ts, "ok": bool((gh_res or {}).get("ok")), "count": len(prs)}
                if (gh_res or {}).get("ok"):
                    cache["prs"] = prs
            cache["warnings"] = warnings

        update_state_locked(
            _sec_path(workbench_root, RADAR_CACHE_FILE),
            _sec_path(workbench_root, LOCK_FILE),
            _default_radar_cache,
            _mutate_cache,
        )

        pr_comments_summary = None
        if use_pr_comments and use_github and isinstance(gh_res, dict) and gh_res.get("ok"):
            archive_days = int(cfg.get("archiveAfterDays", 14))
            pr_comments_summary = sync_pr_comments(
                workbench_root, prs, archive_after_days=archive_days, now_iso=ts
            )

        employee_deltas: list[dict[str, Any]] = []
        if use_orca and orca_ok and worktrees:
            candidates: dict[str, str] = {}
            for emp in list_employees(workbench_root, include_closed=False):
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
                    _sec_path(workbench_root, LEDGER_FILE),
                    _sec_path(workbench_root, LOCK_FILE),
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
    workbench_root: str,
    raw_items: list[dict[str, Any]] | dict[str, Any],
    *,
    replace: bool = False,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Normalize Linear MCP items and merge/store them under sources.linear in radar_cache.json."""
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

    cfg = _load_config(workbench_root)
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

    update_state_locked(
        _sec_path(workbench_root, RADAR_CACHE_FILE),
        _sec_path(workbench_root, LOCK_FILE),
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
        bucket = str(chk.get("bucket") or chk.get("state") or "").lower()
        if bucket in ("fail", "failed", "error", "failure"):
            failed.append(str(chk.get("name") or "check"))
    return failed


def summarize_radar(
    workbench_root: str,
    *,
    mode: str = "delta",
    max_chars: int = 4000,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Correlate Linear/Employee/Worktree/PR sources and build delta Markdown + JSON summary."""
    cache, _ = load_json_safe(_sec_path(workbench_root, RADAR_CACHE_FILE), _default_radar_cache)
    ledger, _ = load_json_safe(_sec_path(workbench_root, LEDGER_FILE), lambda: {"items": [], "employees": []})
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
    for c in list_pr_comments(workbench_root, status="needs_human"):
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
        update_state_locked(
            _sec_path(workbench_root, RADAR_CACHE_FILE),
            _sec_path(workbench_root, LOCK_FILE),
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
