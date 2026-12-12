"""Orca and Antigravity (AGY) three-signal runtime state collectors."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import glob
import json
import os
import re
import sqlite3
import subprocess
from typing import Any, Callable
from urllib.parse import unquote, urlparse

Runner = Callable[..., tuple[int, str, str]]

_WORKING_STATES = {"running", "working", "busy", "in_progress", "active"}
_REMOTE_RE = re.compile(
    r"^(?:(?:ssh://)?[^@]+@[^:/]+[:/]|https?://[^/]+/)([^/]+/[^/\s]+?)(?:\.git)?$"
)


def _run_cmd(
    cmd: list[str],
    cwd: str | None = None,
    timeout: int = 15,
) -> tuple[int, str, str]:
    """Run a subprocess command safely without shell interpolation."""
    env = os.environ.copy()
    if cmd and os.path.basename(cmd[0]) == "git":
        env.setdefault("GIT_OPTIONAL_LOCKS", "0")
    try:
        proc = subprocess.run(
            cmd,
            cwd=cwd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s: {' '.join(cmd)}"
    except OSError as exc:
        return -1, "", str(exc)


def _extract_orca_list(payload: Any, key: str) -> list[dict[str, Any]]:
    if isinstance(payload, list):
        return [x for x in payload if isinstance(x, dict)]
    if isinstance(payload, dict):
        root = payload.get("result") if isinstance(payload.get("result"), dict) else payload
        items = root.get(key)
        if isinstance(items, list):
            return [x for x in items if isinstance(x, dict)]
    return []


def _collect_wt_git_info(path: str, runner: Runner, timeout: int) -> dict[str, Any]:
    info: dict[str, Any] = {
        "headBranch": None,
        "dirtyCount": 0,
        "dirtySample": [],
        "remotes": [],
        "aheadBehind": None,
    }
    rc, out, _ = runner(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=path, timeout=timeout)
    if rc == 0:
        info["headBranch"] = out.strip()

    rc, out, _ = runner(["git", "status", "--porcelain"], cwd=path, timeout=timeout)
    if rc == 0:
        lines = [ln for ln in out.splitlines() if ln.strip()]
        info["dirtyCount"] = len(lines)
        info["dirtySample"] = lines[:5]

    rc, out, _ = runner(["git", "remote", "-v"], cwd=path, timeout=timeout)
    if rc == 0:
        seen: list[str] = []
        for line in out.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                m = _REMOTE_RE.match(parts[1].strip())
                if m and m.group(1) not in seen:
                    seen.append(m.group(1))
        info["remotes"] = seen

    rc, out, _ = runner(["git", "rev-list", "--left-right", "--count", "@{u}...HEAD"], cwd=path, timeout=timeout)
    if rc == 0:
        parts = out.strip().split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            info["aheadBehind"] = {"behind": int(parts[0]), "ahead": int(parts[1])}
    return info


def collect_orca_state(
    timeout: int = 15,
    runner: Runner = _run_cmd,
) -> dict[str, Any]:
    """Concurrently collect Orca repos, worktrees, ps status, and lightweight git state."""
    warnings: list[str] = []
    cmds = {
        "repos": ["orca", "repo", "list", "--json"],
        "list": ["orca", "worktree", "list", "--json"],
        "ps": ["orca", "worktree", "ps", "--json"],
    }
    raw: dict[str, Any] = {}
    with ThreadPoolExecutor(max_workers=3) as pool:
        futs = {k: pool.submit(runner, cmd, timeout=timeout) for k, cmd in cmds.items()}
        for k, fut in futs.items():
            rc, out, err = fut.result()
            if rc != 0:
                warnings.append(f"orca {k} failed (rc={rc}): {(err or out).strip()}")
                raw[k] = None
            else:
                try:
                    raw[k] = json.loads(out)
                except json.JSONDecodeError as exc:
                    warnings.append(f"orca {k} invalid JSON: {exc}")
                    raw[k] = None

    orca_ps_ok = isinstance(raw["ps"], dict) and raw["ps"].get("ok", True) is True
    repos = _extract_orca_list(raw["repos"], "repos")
    list_wts = _extract_orca_list(raw["list"], "worktrees")
    ps_wts = _extract_orca_list(raw["ps"], "worktrees")

    merged: dict[str, dict[str, Any]] = {}
    for src in (list_wts, ps_wts):
        for item in src:
            wt_id = item.get("worktreeId") or item.get("id")
            if not wt_id:
                continue
            entry = merged.setdefault(str(wt_id), {})
            norm = dict(item)
            if isinstance(norm.get("linkedPR"), int):
                norm["linkedPR"] = {"number": norm["linkedPR"]}
            entry.update(norm)

    worktrees: list[dict[str, Any]] = []
    for key, item in merged.items():
        branch = item.get("branch") or ""
        branch_short = branch[len("refs/heads/"):] if branch.startswith("refs/heads/") else branch
        worktrees.append(
            {
                "id": item.get("worktreeId") or item.get("id") or key,
                "name": item.get("displayName") or item.get("name"),
                "path": item.get("path"),
                "branch": branch,
                "branchShort": branch_short,
                "repoId": item.get("repoId"),
                "isMainWorktree": bool(item.get("isMainWorktree")),
                "isArchived": bool(item.get("isArchived")),
                "comment": item.get("comment"),
                "linkedPR": item.get("linkedPR"),
                "childWorktreeIds": item.get("childWorktreeIds") or [],
                "terminalVerdict": item.get("terminalVerdict"),
                "liveTerminalCount": item.get("liveTerminalCount") or 0,
                "agents": item.get("agents") or [],
                "orcaPsOk": orca_ps_ok,
            }
        )

    active_wts = [
        wt for wt in worktrees
        if not wt["isArchived"] and isinstance(wt["path"], str) and os.path.isdir(wt["path"])
    ]
    if active_wts:
        with ThreadPoolExecutor(max_workers=8) as pool:
            git_futs = [(wt, pool.submit(_collect_wt_git_info, wt["path"], runner, timeout)) for wt in active_wts]
            for wt, fut in git_futs:
                wt.update(fut.result())

    return {
        "ok": any(raw[k] is not None for k in cmds),
        "repos": repos,
        "worktrees": worktrees,
        "orcaPsOk": orca_ps_ok,
        "warnings": warnings,
    }


def _parse_workspace_paths(raw: Any) -> list[str]:
    uris: list[str] = []
    if isinstance(raw, list):
        uris = [str(u) for u in raw if u]
    elif isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.startswith("["):
            try:
                parsed = json.loads(s)
                if isinstance(parsed, list):
                    uris = [str(u) for u in parsed if u]
            except json.JSONDecodeError:
                uris = [s]
        else:
            uris = [p.strip() for p in s.split(",") if p.strip()]

    paths: list[str] = []
    for uri in uris:
        if uri.startswith("file://"):
            local = unquote(urlparse(uri).path)
            if local:
                paths.append(os.path.realpath(local))
        elif uri.startswith("/"):
            paths.append(os.path.realpath(uri))
    return paths


def collect_agy_state(
    brain_dir: str | None = None,
    db_path: str | None = None,
    runner: Runner = _run_cmd,
) -> dict[str, Any]:
    """Collect AGY three signals: live lsof cwds, read-only SQLite summaries, and swarm states."""
    warnings: list[str] = []
    agy_home = os.path.expanduser("~/.gemini/antigravity-cli")
    resolved_brain = os.path.expanduser(brain_dir) if brain_dir is not None else os.path.join(agy_home, "brain")
    resolved_db = os.path.expanduser(db_path) if db_path is not None else os.path.join(agy_home, "conversation_summaries.db")

    live_by_cwd: dict[str, list[int]] = {}
    rc, out, err = runner(["lsof", "-a", "-d", "cwd", "-c", "agy", "-F", "pn"], timeout=10)
    if rc == 0:
        cur_pid: int | None = None
        for line in out.splitlines():
            if line.startswith("p") and line[1:].isdigit():
                cur_pid = int(line[1:])
            elif line.startswith("n") and cur_pid is not None:
                cwd_path = os.path.realpath(line[1:])
                pids = live_by_cwd.setdefault(cwd_path, [])
                if cur_pid not in pids:
                    pids.append(cur_pid)
    elif rc != 1 or err.strip():
        warnings.append(f"lsof agy failed (rc={rc}): {err.strip()}")

    conversations: list[dict[str, Any]] = []
    if os.path.isfile(resolved_db):
        try:
            conn = sqlite3.connect(f"file:{resolved_db}?mode=ro", uri=True)
            try:
                rows = conn.execute(
                    "SELECT conversation_id, workspace_uris, status, not_fully_idle, "
                    "killed, parent_conversation_id, last_modified_time "
                    "FROM conversation_summaries"
                ).fetchall()
            finally:
                conn.close()
            for cid, raw_uris, status, not_idle, killed, parent_id, mtime in rows:
                conversations.append(
                    {
                        "conversationId": cid,
                        "workspacePaths": _parse_workspace_paths(raw_uris),
                        "status": status,
                        "notFullyIdle": bool(not_idle),
                        "killed": bool(killed),
                        "parentConversationId": parent_id or "",
                        "lastModifiedTime": mtime,
                    }
                )
        except sqlite3.Error as exc:
            warnings.append(f"sqlite3 read failed ({resolved_db}): {exc}")
    else:
        warnings.append(f"conversation_summaries.db not found at {resolved_db}")

    swarms_by_root: dict[str, dict[str, Any]] = {}
    pattern = os.path.join(resolved_brain, "*", ".system_generated", "swarm", "members.json")
    for members_path in sorted(glob.glob(pattern)):
        swarm_dir = os.path.dirname(members_path)
        root_id = os.path.basename(os.path.dirname(os.path.dirname(swarm_dir)))
        try:
            with open(members_path, encoding="utf-8") as fh:
                members_data = json.load(fh)
        except (OSError, json.JSONDecodeError) as exc:
            warnings.append(f"failed to read {members_path}: {exc}")
            continue

        root_key = root_id
        swarm_json = os.path.join(swarm_dir, "swarm.json")
        if os.path.isfile(swarm_json):
            try:
                with open(swarm_json, encoding="utf-8") as fh:
                    meta = json.load(fh)
                if isinstance(meta, dict) and meta.get("swarm_id"):
                    root_key = str(meta["swarm_id"])
            except (OSError, json.JSONDecodeError):
                pass

        raw_members = members_data.get("members") if isinstance(members_data, dict) else {}
        if not isinstance(raw_members, dict):
            raw_members = {}

        working = 0
        waiting = 0
        member_cids: list[str] = []
        for info in raw_members.values():
            if not isinstance(info, dict) or info.get("killed"):
                continue
            cid = info.get("conversation_id")
            if isinstance(cid, str) and cid:
                member_cids.append(cid)
            if info.get("wake_mode") == "working":
                working += 1
            else:
                waiting += 1

        swarms_by_root[root_key] = {
            "working": working,
            "waiting": waiting,
            "memberConversationIds": member_cids,
        }

    return {
        "liveProcessesByCwd": live_by_cwd,
        "conversations": conversations,
        "swarmsByRootId": swarms_by_root,
        "warnings": warnings,
    }


def _is_conv_active(conv: dict[str, Any] | None) -> bool:
    if not isinstance(conv, dict) or conv.get("killed"):
        return False
    return "RUNNING" in str(conv.get("status") or "").upper() or bool(conv.get("notFullyIdle"))


def resolve_worktree_agent_state(wt: dict[str, Any], agy_state: dict[str, Any]) -> dict[str, Any]:
    """Normalize Orca + AGY three-signal state for a single worktree."""
    raw_path = wt.get("path")
    norm_p = os.path.realpath(raw_path) if isinstance(raw_path, str) and raw_path else ""
    live_pids = list((agy_state.get("liveProcessesByCwd") or {}).get(norm_p, [])) if norm_p else []
    swarms_by_root = agy_state.get("swarmsByRootId") or {}

    convs_by_id: dict[str, dict[str, Any]] = {}
    convs: list[dict[str, Any]] = []
    for conv in agy_state.get("conversations") or []:
        if not isinstance(conv, dict):
            continue
        cid = conv.get("conversationId")
        if cid:
            convs_by_id[str(cid)] = conv
        if not conv.get("killed") and norm_p:
            if any(os.path.realpath(p) == norm_p for p in (conv.get("workspacePaths") or [])):
                convs.append(conv)

    is_swarm = False
    swarm_working = 0
    swarm_waiting = 0
    if live_pids:
        seen_roots: set[str] = set()
        for conv in convs:
            for key in (conv.get("conversationId"), conv.get("parentConversationId")):
                if key and key in swarms_by_root and key not in seen_roots:
                    seen_roots.add(key)
                    sw = swarms_by_root[key]
                    sw_cids = [key, *(sw.get("memberConversationIds") or [])]
                    if any(_is_conv_active(convs_by_id.get(cid)) for cid in sw_cids):
                        is_swarm = True
                        swarm_working = max(swarm_working, int(sw.get("working") or 0))
                        swarm_waiting = max(swarm_waiting, int(sw.get("waiting") or 0))

    orca_agents = wt.get("agents") or []
    orca_working = False
    addressable_terminals: list[dict[str, Any]] = []
    for ag in orca_agents:
        if not isinstance(ag, dict):
            continue
        states = [
            ag.get("state"),
            ag.get("programStatus", {}).get("state") if isinstance(ag.get("programStatus"), dict) else None,
            ag.get("mainAgent", {}).get("state") if isinstance(ag.get("mainAgent"), dict) else None,
        ]
        if any(str(st or "").lower() in _WORKING_STATES for st in states):
            orca_working = True
        addr = ag.get("address")
        has_pty = bool(ag.get("hasLivePty"))
        if isinstance(addr, str) and addr.startswith("term_") and has_pty:
            prompt_text = str(ag.get("prompt") or "")
            conv_name = str(ag.get("conversationName") or "")
            addressable_terminals.append(
                {
                    "address": addr,
                    "hasLivePty": True,
                    "agentType": ag.get("agentType"),
                    "state": ag.get("state"),
                    "isSwarmPrompt": "swarm" in prompt_text.lower() or "swarm" in conv_name.lower(),
                    "updatedAt": ag.get("updatedAt") or ag.get("lastUpdatedAt") or ag.get("lastActiveAt"),
                }
            )

    agy_running = bool(live_pids) and any(_is_conv_active(c) for c in convs)
    has_live_term = int(wt.get("liveTerminalCount") or 0) > 0 or wt.get("terminalVerdict") == "live"
    unverifiable = (not wt.get("orcaPsOk", True)) or (wt.get("terminalVerdict") == "unverifiable")

    if (is_swarm and swarm_working > 0) or agy_running or orca_working:
        agent_status = "working"
    elif live_pids or has_live_term:
        agent_status = "waiting"
    elif unverifiable:
        agent_status = "unknown"
    elif convs or orca_agents:
        agent_status = "idle"
    else:
        agent_status = "none"

    return {
        "agentStatus": agent_status,
        "liveAgyPids": live_pids,
        "isSwarm": is_swarm,
        "swarmWorkingCount": swarm_working,
        "swarmWaitingCount": swarm_waiting,
        "addressableTerminals": addressable_terminals,
        "unaddressableLiveAgy": bool(live_pids) and not addressable_terminals,
    }


def read_terminal_screen_tail(
    terminal_handle: str,
    lines: int = 40,
    timeout: int = 10,
    runner: Runner = _run_cmd,
) -> dict[str, Any]:
    """Read the last N lines of an Orca terminal screen via `orca terminal read --screen --json`."""
    if not terminal_handle or not isinstance(terminal_handle, str):
        return {"ok": False, "terminal": terminal_handle, "lines": [], "error": "invalid terminal handle"}
    rc, out, err = runner(
        ["orca", "terminal", "read", "--terminal", terminal_handle, "--screen", "--json"],
        timeout=timeout,
    )
    if rc != 0:
        return {
            "ok": False,
            "terminal": terminal_handle,
            "lines": [],
            "error": f"orca terminal read failed (rc={rc}): {(err or out).strip()}",
        }
    try:
        data = json.loads(out)
    except json.JSONDecodeError as exc:
        return {"ok": False, "terminal": terminal_handle, "lines": [], "error": f"invalid JSON: {exc}"}

    term = (data.get("result") or {}).get("terminal") if isinstance(data, dict) else None
    tail = term.get("tail") if isinstance(term, dict) else None
    if not isinstance(tail, list):
        return {"ok": False, "terminal": terminal_handle, "lines": [], "error": "missing terminal.tail"}
    n = max(0, int(lines))
    return {"ok": True, "terminal": terminal_handle, "lines": tail[-n:] if n else [], "error": None}
