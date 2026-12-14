"""Rex v1.0.1 (API rev 31) and Antigravity (AGY) runtime collectors and controls."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
import glob
import json
import os
import shutil
import sqlite3
import subprocess
from typing import Any, Callable
from urllib.parse import unquote, urlparse

Runner = Callable[..., tuple[int, str, str]]

REX_IDLE_STATES: tuple[str, ...] = ("idle",)
REX_BLOCKED_STATES: tuple[str, ...] = ("blocked", "error")

_TERMINAL_CREATOR = "com.superlogical.terminal"
_VALID_PROGRAM_STATES = frozenset({"idle", "working", "done", "blocked", "error"})
_AGENT_NAME_MAP = {
    "agy": "antigravity",
    "antigravity": "antigravity",
    "codex": "codex",
    "claude": "claude",
}
_AGENT_BINARY_MAP = {
    "antigravity": ("antigravity", "agy"),
    "agy": ("antigravity", "agy"),
    "codex": ("codex", "codex"),
    "claude": ("claude", "claude"),
}
_UNSET_LAUNCH_ENV_VARS = (
    "ANTIGRAVITY_CONVERSATION_ID",
    "AGY_SECRETARY_ROLE",
)


def _run_cmd(
    cmd: list[str],
    cwd: str | None = None,
    timeout: float = 15.0,
    input_text: str | None = None,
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
            input=input_text,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s: {cmd[0] if cmd else ''}"
    except OSError as exc:
        return -1, "", str(exc)


def _invoke_runner(
    runner: Runner | None,
    cmd: list[str],
    *,
    cwd: str | None = None,
    timeout: float = 8.0,
    input_text: str | None = None,
) -> tuple[int, str, str]:
    """Invoke a runner callback while tolerating simpler fake-runner signatures."""
    fn = runner or _run_cmd
    kwargs: dict[str, Any] = {"timeout": timeout}
    if cwd is not None:
        kwargs["cwd"] = cwd
    if input_text is not None:
        kwargs["input_text"] = input_text
    try:
        return fn(cmd, **kwargs)
    except TypeError:
        if input_text is not None:
            alt_kwargs = {k: v for k, v in kwargs.items() if k != "input_text"}
            alt_kwargs["input"] = input_text
            try:
                return fn(cmd, **alt_kwargs)
            except TypeError:
                pass
        if cwd is not None:
            no_cwd = {k: v for k, v in kwargs.items() if k != "cwd"}
            return fn(cmd, **no_cwd)
        raise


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
    rc, out, err = _invoke_runner(runner, ["lsof", "-a", "-d", "cwd", "-c", "agy", "-F", "pn"], timeout=10)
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


def _canonical_path(path: Any) -> str | None:
    if isinstance(path, str) and path.strip():
        return os.path.realpath(path.strip())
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


def _detect_agent_name(value: Any) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    base = os.path.basename(value.strip()).lower()
    if base in _AGENT_NAME_MAP:
        return _AGENT_NAME_MAP[base]
    return None


def _detect_agent_from_proc(proc: Any) -> str | None:
    if not isinstance(proc, dict):
        return None
    for field in ("name", "argv0", "path"):
        agent = _detect_agent_name(proc.get(field))
        if agent:
            return agent
    return None


def _parse_iso_timestamp(ts: Any) -> float | None:
    if not isinstance(ts, str) or not ts.strip():
        return None
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s).timestamp()
    except ValueError:
        return None


def _pick_latest_record(records: list[dict[str, Any]]) -> dict[str, Any] | None:
    if not records:
        return None
    best_idx = 0
    best_ts: float | None = _parse_iso_timestamp(records[0].get("updated_at"))
    for idx in range(1, len(records)):
        rec_ts = _parse_iso_timestamp(records[idx].get("updated_at"))
        if rec_ts is not None and (best_ts is None or rec_ts >= best_ts):
            best_idx = idx
            best_ts = rec_ts
        elif rec_ts is None and best_ts is None:
            best_idx = idx
    return records[best_idx]


def _normalize_rex_block(
    meta: dict[str, Any],
    process_data: dict[str, Any] | None,
    process_ok: bool,
    status_data: dict[str, Any] | None,
    status_ok: bool,
) -> dict[str, Any]:
    block_id = str(meta.get("block_id") or "")
    session_id = meta.get("session_id")
    window_id = meta.get("window_id")
    label = meta.get("label")

    last_exit = process_data.get("last_exit") if isinstance(process_data, dict) else None
    foreground = process_data.get("foreground") if isinstance(process_data, dict) and isinstance(process_data.get("foreground"), dict) else None
    child = process_data.get("child") if isinstance(process_data, dict) and isinstance(process_data.get("child"), dict) else None
    raw_ancestors = process_data.get("ancestors") if isinstance(process_data, dict) else None
    ancestors = [a for a in raw_ancestors if isinstance(a, dict)] if isinstance(raw_ancestors, list) else []

    alive = bool(process_ok and last_exit is None)

    raw_records = status_data.get("records") if isinstance(status_data, dict) else None
    status_records = [r for r in raw_records if isinstance(r, dict)] if isinstance(raw_records, list) else []

    # Identify agent process across foreground -> ancestors -> child
    agent_type: str | None = None
    agent_pid: int | None = None
    agent_cwd: str | None = None

    proc_candidates: list[dict[str, Any]] = []
    if foreground is not None:
        proc_candidates.append(foreground)
    proc_candidates.extend(ancestors)
    if child is not None:
        proc_candidates.append(child)

    for proc in proc_candidates:
        detected = _detect_agent_from_proc(proc)
        if detected:
            agent_type = detected
            pid_val = proc.get("pid")
            agent_pid = pid_val if isinstance(pid_val, int) and not isinstance(pid_val, bool) else None
            agent_cwd = _canonical_path(proc.get("cwd"))
            break

    # Select relevant program_status record (prefer owner.pid matching agent/foreground pid)
    fg_pid = (
        foreground.get("pid")
        if foreground is not None and isinstance(foreground.get("pid"), int) and not isinstance(foreground.get("pid"), bool)
        else None
    )
    preferred_pid = agent_pid if agent_pid is not None else fg_pid
    matched_records = (
        [
            r
            for r in status_records
            if isinstance(r.get("owner"), dict) and r["owner"].get("pid") == preferred_pid
        ]
        if preferred_pid is not None
        else []
    )
    selected_record = _pick_latest_record(matched_records) if matched_records else _pick_latest_record(status_records)

    if agent_type is None and selected_record is not None:
        owner = selected_record.get("owner")
        if isinstance(owner, dict):
            agent_type = _detect_agent_name(owner.get("name"))
            if agent_type and agent_pid is None:
                opid = owner.get("pid")
                if isinstance(opid, int) and not isinstance(opid, bool):
                    agent_pid = opid
        if agent_type is None:
            for field in ("effective_app", "app"):
                agent_type = _detect_agent_name(selected_record.get(field))
                if agent_type:
                    break

    if agent_cwd is None:
        for proc in proc_candidates:
            cwd = _canonical_path(proc.get("cwd"))
            if cwd:
                agent_cwd = cwd
                break

    program_state = "unknown"
    blocked_kind: str | None = None
    blocked_msg: str | None = None
    status_owner_pid: int | None = None
    status_updated_at: str | None = None

    if selected_record is not None:
        raw_state = str(selected_record.get("state") or "").strip().lower()
        if raw_state in _VALID_PROGRAM_STATES:
            program_state = raw_state
        if program_state in REX_BLOCKED_STATES:
            raw_kind = selected_record.get("kind")
            blocked_kind = str(raw_kind) if isinstance(raw_kind, str) and raw_kind else None
            raw_msg = selected_record.get("msg")
            blocked_msg = str(raw_msg) if isinstance(raw_msg, str) and raw_msg else None
        owner = selected_record.get("owner")
        if isinstance(owner, dict):
            opid = owner.get("pid")
            if isinstance(opid, int) and not isinstance(opid, bool):
                status_owner_pid = opid
        updated = selected_record.get("updated_at")
        if isinstance(updated, str) and updated:
            status_updated_at = updated

    return {
        "blockId": block_id,
        "sessionId": session_id,
        "windowId": window_id,
        "label": label,
        "alive": alive,
        "lastExit": last_exit,
        "processOk": process_ok,
        "statusOk": status_ok,
        "foreground": foreground,
        "child": child,
        "ancestors": ancestors,
        "agentType": agent_type,
        "agentPid": agent_pid,
        "agentCwd": agent_cwd,
        "programState": program_state,
        "blockedKind": blocked_kind,
        "blockedMsg": blocked_msg,
        "statusOwnerPid": status_owner_pid,
        "statusUpdatedAt": status_updated_at,
        "statusRecords": status_records,
    }


def _call_rex_json(
    cmd: list[str],
    *,
    runner: Runner | None,
    timeout: float,
) -> tuple[bool, Any, str | None]:
    rc, out, err = _invoke_runner(runner, cmd, timeout=timeout)
    if rc != 0:
        detail = (err or out).strip()
        return False, None, f"{' '.join(cmd[:3])} failed (rc={rc}): {detail}"
    try:
        return True, json.loads(out), None
    except json.JSONDecodeError as exc:
        return False, None, f"{' '.join(cmd[:3])} invalid JSON: {exc}"


def _is_terminal_block(blk: dict[str, Any]) -> bool:
    if blk.get("creator_name") == _TERMINAL_CREATOR:
        return True
    flavor = blk.get("flavor")
    return isinstance(flavor, str) and flavor.startswith(_TERMINAL_CREATOR)


def inspect_rex_block(
    block_id: str,
    *,
    session: str | None = None,
    runner: Runner | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Query live `process` and `program_status` for a single Rex block."""
    if not isinstance(block_id, str) or not block_id.strip():
        return {
            "ok": False,
            "blockId": block_id,
            "alive": False,
            "processOk": False,
            "statusOk": False,
            "warnings": ["invalid block_id"],
            "error": "invalid block_id",
        }
    sess_str = session.strip() if isinstance(session, str) and session.strip() else None
    sess_args = ["-s", sess_str] if sess_str else []
    warnings: list[str] = []
    proc_ok, proc_data, proc_err = _call_rex_json(
        ["rex", "block", "call", *sess_args, "-b", block_id, "process"],
        runner=runner,
        timeout=timeout,
    )
    if not proc_ok or not isinstance(proc_data, dict):
        proc_ok = False
        proc_data = None
        warnings.append(proc_err or f"process returned non-object for {block_id}")

    status_ok, status_data, status_err = _call_rex_json(
        ["rex", "block", "call", *sess_args, "-b", block_id, "program_status"],
        runner=runner,
        timeout=timeout,
    )
    if not status_ok or not isinstance(status_data, dict):
        status_ok = False
        status_data = None
        warnings.append(status_err or f"program_status returned non-object for {block_id}")

    norm = _normalize_rex_block(
        {"block_id": block_id, "session_id": sess_str},
        proc_data,
        proc_ok,
        status_data,
        status_ok,
    )
    norm["ok"] = bool(proc_ok and status_ok)
    norm["warnings"] = warnings
    norm["error"] = "; ".join(warnings) if warnings else None
    return norm


def collect_rex_state(
    *,
    runner: Runner | None = None,
    timeout: float = 8.0,
    max_workers: int = 8,
) -> dict[str, Any]:
    """Two-step concurrent Rex terminal collector: `rex ls` -> `rex block ls -s` -> block calls."""
    warnings: list[str] = []
    failed_sessions: list[str] = []
    partial_failure = False

    ls_ok, ls_data, ls_err = _call_rex_json(["rex", "ls", "--json"], runner=runner, timeout=timeout)
    if not ls_ok or not isinstance(ls_data, dict) or not isinstance(ls_data.get("sessions"), list):
        warnings.append(ls_err or "rex ls --json missing sessions list")
        return {
            "ok": False,
            "sessions": [],
            "blocks": [],
            "failedSessions": [],
            "partialFailure": False,
            "warnings": warnings,
        }

    sessions: list[dict[str, Any]] = []
    session_ids: list[str] = []
    for item in ls_data["sessions"]:
        if not isinstance(item, dict):
            continue
        sid = item.get("session_id")
        if isinstance(sid, str) and sid:
            session_ids.append(sid)
            sessions.append({"sessionId": sid, "label": item.get("label")})

    workers = max(1, int(max_workers))
    terminal_metas: list[dict[str, Any]] = []

    def _list_session_blocks(sid: str) -> tuple[str, bool, list[dict[str, Any]], str | None]:
        ok, data, err = _call_rex_json(
            ["rex", "block", "ls", "-s", sid, "--json"],
            runner=runner,
            timeout=timeout,
        )
        if not ok or not isinstance(data, dict) or not isinstance(data.get("blocks"), list):
            return sid, False, [], err or f"rex block ls -s {sid} missing blocks list"
        blocks_out: list[dict[str, Any]] = []
        for blk in data["blocks"]:
            if not isinstance(blk, dict):
                continue
            bid = blk.get("block_id")
            if not isinstance(bid, str) or not bid:
                continue
            if not _is_terminal_block(blk):
                continue
            enriched = dict(blk)
            enriched["session_id"] = sid
            blocks_out.append(enriched)
        return sid, True, blocks_out, None

    if session_ids:
        with ThreadPoolExecutor(max_workers=min(workers, len(session_ids))) as pool:
            futs = [pool.submit(_list_session_blocks, sid) for sid in session_ids]
            for fut in futs:
                sid, ok, blks, err = fut.result()
                if not ok:
                    partial_failure = True
                    failed_sessions.append(sid)
                    warnings.append(err or f"failed to list blocks for session {sid}")
                else:
                    terminal_metas.extend(blks)

    def _query_block(meta: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        bid = str(meta["block_id"])
        sid = meta.get("session_id")
        sess_args = ["-s", sid.strip()] if isinstance(sid, str) and sid.strip() else []
        blk_warnings: list[str] = []

        p_ok, p_data, p_err = _call_rex_json(
            ["rex", "block", "call", *sess_args, "-b", bid, "process"],
            runner=runner,
            timeout=timeout,
        )
        if not p_ok or not isinstance(p_data, dict):
            p_ok = False
            p_data = None
            blk_warnings.append(p_err or f"process call failed for {bid}")

        s_ok, s_data, s_err = _call_rex_json(
            ["rex", "block", "call", *sess_args, "-b", bid, "program_status"],
            runner=runner,
            timeout=timeout,
        )
        if not s_ok or not isinstance(s_data, dict):
            s_ok = False
            s_data = None
            blk_warnings.append(s_err or f"program_status call failed for {bid}")

        norm = _normalize_rex_block(meta, p_data, p_ok, s_data, s_ok)
        return norm, blk_warnings

    normalized_blocks: list[dict[str, Any]] = []
    if terminal_metas:
        with ThreadPoolExecutor(max_workers=min(workers, len(terminal_metas))) as pool:
            futs = [pool.submit(_query_block, meta) for meta in terminal_metas]
            for fut in futs:
                norm, blk_warnings = fut.result()
                if blk_warnings:
                    partial_failure = True
                    warnings.extend(blk_warnings)
                normalized_blocks.append(norm)

    return {
        "ok": True,
        "sessions": sessions,
        "blocks": normalized_blocks,
        "failedSessions": failed_sessions,
        "partialFailure": partial_failure,
        "warnings": warnings,
    }


def _match_mailbox_endpoints(
    norm_p: str,
    rex_blocks: list[dict[str, Any]],
    live_pids: list[int],
    mailbox_endpoints: Any,
    wt_dir_identity: str | None = None,
) -> tuple[dict[str, str], bool]:
    """Match optional mailbox endpoint registry entries to worktree blocks and PIDs."""
    mail_by_block: dict[str, str] = {}
    has_valid_wt_mailbox = False
    if not mailbox_endpoints:
        return mail_by_block, False

    block_ids = {str(b.get("blockId")) for b in rex_blocks if b.get("blockId")}
    live_pid_set = set(live_pids)
    norm_wt_dir_id = wt_dir_identity.strip() if isinstance(wt_dir_identity, str) and wt_dir_identity.strip() else None

    def _is_entry_valid(entry: dict[str, Any]) -> bool:
        if str(entry.get("status") or "").strip().lower() == "retired":
            return False
        for flag in ("valid", "alive", "active"):
            if entry.get(flag) is False:
                return False
        ep_dir_id = entry.get("directoryIdentity")
        if (
            norm_wt_dir_id
            and isinstance(ep_dir_id, str)
            and ep_dir_id.strip()
            and ep_dir_id.strip() != norm_wt_dir_id
        ):
            return False
        return True

    def _extract_addr(entry: Any) -> str | None:
        if isinstance(entry, str) and entry.strip():
            return entry.strip()
        if isinstance(entry, dict) and _is_entry_valid(entry):
            for key in ("mailAddress", "address", "endpoint", "mailbox"):
                val = entry.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
        return None

    if isinstance(mailbox_endpoints, dict):
        # Single endpoint dict?
        if any(k in mailbox_endpoints for k in ("mailAddress", "address", "endpoint", "mailbox")):
            entries: list[dict[str, Any]] = [mailbox_endpoints]
        else:
            for key, val in mailbox_endpoints.items():
                addr = _extract_addr(val)
                if not addr:
                    continue
                if key in block_ids:
                    mail_by_block[str(key)] = addr
                    has_valid_wt_mailbox = True
                elif norm_p and isinstance(key, str) and _canonical_path(key) == norm_p:
                    has_valid_wt_mailbox = True
                elif isinstance(val, dict):
                    ep_bid = val.get("rexBlockId") or val.get("blockId") or val.get("block_id")
                    if ep_bid in block_ids:
                        mail_by_block[str(ep_bid)] = addr
                        has_valid_wt_mailbox = True
                    ep_path = val.get("worktreePath") or val.get("worktree_path") or val.get("cwd")
                    if norm_p and _canonical_path(ep_path) == norm_p:
                        has_valid_wt_mailbox = True
                    ep_pid = val.get("pid")
                    if isinstance(ep_pid, int) and ep_pid in live_pid_set:
                        has_valid_wt_mailbox = True
            return mail_by_block, has_valid_wt_mailbox
    elif isinstance(mailbox_endpoints, (list, tuple)):
        entries = [e for e in mailbox_endpoints if isinstance(e, dict)]
    else:
        return mail_by_block, False

    for entry in entries:
        addr = _extract_addr(entry)
        if not addr:
            continue
        ep_bid = entry.get("rexBlockId") or entry.get("blockId") or entry.get("block_id")
        if isinstance(ep_bid, str) and ep_bid in block_ids:
            mail_by_block[ep_bid] = addr
            has_valid_wt_mailbox = True
        ep_path = entry.get("worktreePath") or entry.get("worktree_path") or entry.get("cwd")
        if norm_p and _canonical_path(ep_path) == norm_p:
            has_valid_wt_mailbox = True
        ep_pid = entry.get("pid")
        if isinstance(ep_pid, int) and ep_pid in live_pid_set:
            has_valid_wt_mailbox = True

    return mail_by_block, has_valid_wt_mailbox


def _inspect_agy_worktree_activity(
    norm_p: str,
    agy_state: dict[str, Any] | None,
) -> tuple[list[int], list[dict[str, Any]], bool, int, int, bool]:
    """Compute live PIDs, matching conversations, swarm activity, and active conversation flag."""
    state = agy_state if isinstance(agy_state, dict) else {}
    live_pids = list((state.get("liveProcessesByCwd") or {}).get(norm_p, [])) if norm_p else []
    swarms_by_root = state.get("swarmsByRootId") or {}

    convs_by_id: dict[str, dict[str, Any]] = {}
    convs: list[dict[str, Any]] = []
    for conv in state.get("conversations") or []:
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

    agy_running = bool(live_pids) and any(_is_conv_active(c) for c in convs)
    return live_pids, convs, is_swarm, swarm_working, swarm_waiting, agy_running


def resolve_worktree_agent_state(
    wt: dict[str, Any],
    agy_state: dict[str, Any],
    rex_state: dict[str, Any] | None = None,
    *,
    mailbox_endpoints: Any = None,
) -> dict[str, Any]:
    """Fuse worktree path with Rex live blocks, AGY three-signal state, and mailbox endpoints."""
    raw_path = wt.get("path")
    norm_p = os.path.realpath(raw_path) if isinstance(raw_path, str) and raw_path else ""

    live_pids, convs, is_swarm, swarm_working, swarm_waiting, agy_running = _inspect_agy_worktree_activity(
        norm_p, agy_state
    )

    rex_blocks: list[dict[str, Any]] = []
    if isinstance(rex_state, dict) and norm_p:
        for blk in rex_state.get("blocks") or []:
            if not isinstance(blk, dict) or not blk.get("alive"):
                continue
            blk_cwd = _canonical_path(blk.get("agentCwd"))
            if blk_cwd == norm_p:
                rex_blocks.append(blk)

    wt_dir_identity = wt.get("directoryIdentity") if isinstance(wt, dict) else None
    mail_by_block, has_valid_wt_mailbox = _match_mailbox_endpoints(
        norm_p, rex_blocks, live_pids, mailbox_endpoints, wt_dir_identity=wt_dir_identity
    )

    addressable_terminals: list[dict[str, Any]] = []
    for blk in rex_blocks:
        fg = blk.get("foreground") if isinstance(blk.get("foreground"), dict) else None
        fg_pid = fg.get("pid") if fg and isinstance(fg.get("pid"), int) and not isinstance(fg.get("pid"), bool) else None
        bid = str(blk.get("blockId") or "")
        addressable_terminals.append(
            {
                "blockId": bid,
                "sessionId": blk.get("sessionId"),
                "address": bid,
                "hasLivePty": True,
                "agentType": blk.get("agentType"),
                "programState": blk.get("programState") or "unknown",
                "foregroundPid": fg_pid,
                "mailAddress": mail_by_block.get(bid),
            }
        )

    blocked_blocks = [b for b in rex_blocks if b.get("programState") == "blocked"]
    error_blocks = [b for b in rex_blocks if b.get("programState") == "error"]
    rex_working = any(b.get("programState") == "working" for b in rex_blocks)
    rex_status_failed = any(b.get("processOk") is True and b.get("statusOk") is False for b in rex_blocks)

    rex_unverifiable = isinstance(rex_state, dict) and (
        not rex_state.get("ok", False) or bool(rex_state.get("partialFailure"))
    )

    blocked_kind: str | None = None
    blocked_msg: str | None = None

    if blocked_blocks:
        agent_status = "blocked"
        blocked_kind = blocked_blocks[0].get("blockedKind")
        blocked_msg = blocked_blocks[0].get("blockedMsg")
    elif error_blocks:
        agent_status = "error"
        blocked_kind = error_blocks[0].get("blockedKind")
        blocked_msg = error_blocks[0].get("blockedMsg")
    elif rex_working or (is_swarm and swarm_working > 0) or agy_running:
        agent_status = "working"
    elif rex_status_failed:
        agent_status = "unknown"
    elif live_pids or rex_blocks:
        agent_status = "waiting"
    elif rex_unverifiable and not convs:
        agent_status = "unknown"
    elif convs:
        agent_status = "idle"
    else:
        agent_status = "none"

    has_live_rex_agy = any(b.get("agentType") == "antigravity" for b in rex_blocks)
    has_valid_mailbox = has_valid_wt_mailbox or any(t.get("mailAddress") for t in addressable_terminals)
    unaddressable_live_agy = bool(live_pids) and not has_live_rex_agy and not has_valid_mailbox

    swarm_status: str | None = None
    if is_swarm:
        swarm_status = "working" if swarm_working > 0 else "waiting"

    return {
        "agentStatus": agent_status,
        "blockedKind": blocked_kind,
        "blockedMsg": blocked_msg,
        "rexBlocks": rex_blocks,
        "addressableTerminals": addressable_terminals,
        "unaddressableLiveAgy": unaddressable_live_agy,
        "isSwarm": is_swarm,
        "swarmStatus": swarm_status,
        "swarmWorkingCount": swarm_working,
        "swarmWaitingCount": swarm_waiting,
        "liveAgyPids": live_pids,
    }


def read_terminal_screen_tail(
    block_id: str,
    lines: int = 40,
    *,
    session: str | None = None,
    runner: Runner | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Capture plain-text terminal output via `rex capture -b <block_id> --trim --unwrap`."""
    if not isinstance(block_id, str) or not block_id.strip():
        return {
            "ok": False,
            "blockId": block_id,
            "terminal": block_id,
            "lines": [],
            "lineCount": 0,
            "error": "invalid block_id",
        }
    sess_str = session.strip() if isinstance(session, str) and session.strip() else None
    sess_args = ["-s", sess_str] if sess_str else []
    rc, out, err = _invoke_runner(
        runner,
        ["rex", "capture", *sess_args, "-b", block_id, "--trim", "--unwrap"],
        timeout=timeout,
    )
    if rc != 0:
        return {
            "ok": False,
            "blockId": block_id,
            "terminal": block_id,
            "lines": [],
            "lineCount": 0,
            "error": f"rex capture failed (rc={rc}): {(err or out).strip()}",
        }
    n = int(lines)
    if n <= 0:
        tail: list[str] = []
    else:
        all_lines = out.splitlines()
        tail = all_lines[-n:]
    return {
        "ok": True,
        "blockId": block_id,
        "terminal": block_id,
        "lines": tail,
        "lineCount": len(tail),
        "error": None,
    }


def build_agent_launch_argv(
    agent: str,
    prompt: str,
    *,
    env_overrides: dict[str, str] | None = None,
    agy_args: list[str] | None = None,
    binary_resolver: Callable[[str], str | None] | None = None,
) -> list[str]:
    """Build direct exec argv (no shell) for launching antigravity/codex/claude under Rex."""
    key = (agent or "").strip().lower()
    if key not in _AGENT_BINARY_MAP:
        raise ValueError(f"unsupported agent: {agent!r}")
    canonical_agent, bin_name = _AGENT_BINARY_MAP[key]

    resolver = binary_resolver or shutil.which
    resolved_bin = resolver(bin_name)
    if not resolved_bin:
        raise FileNotFoundError(f"unable to resolve binary {bin_name!r} for agent {canonical_agent!r}")

    if canonical_agent == "antigravity":
        extra = [str(a) for a in (agy_args or [])]
        agent_argv = [resolved_bin, *extra, "-i", str(prompt)]
    else:
        agent_argv = [resolved_bin, str(prompt)]

    if env_overrides:
        env_prefix: list[str] = ["/usr/bin/env"]
        for var_name in _UNSET_LAUNCH_ENV_VARS:
            env_prefix.extend(["-u", var_name])
        for env_key, env_val in env_overrides.items():
            if not isinstance(env_key, str) or not env_key or "=" in env_key:
                raise ValueError(f"invalid env key: {env_key!r}")
            env_prefix.append(f"{env_key}={env_val}")
        return env_prefix + agent_argv

    return agent_argv


def _redact_launch_argv(cmd: list[str]) -> list[str]:
    """Redact env assignment values and prompt payloads before logging or returning."""
    redacted: list[str] = []
    in_env_prefix = False
    expect_unset_name = False
    after_double_dash = False
    next_is_prompt = False
    seen_agent_bin = False

    for token in cmd:
        if token == "--" and not after_double_dash:
            after_double_dash = True
            redacted.append(token)
            continue

        if not after_double_dash:
            redacted.append(token)
            continue

        if not seen_agent_bin and token == "/usr/bin/env":
            in_env_prefix = True
            redacted.append(token)
            continue

        if in_env_prefix:
            if expect_unset_name:
                expect_unset_name = False
                redacted.append(token)
                continue
            if token == "-u":
                expect_unset_name = True
                redacted.append(token)
                continue
            if "=" in token and not token.startswith("/"):
                k, _ = token.split("=", 1)
                redacted.append(f"{k}=<redacted>")
                continue
            in_env_prefix = False
            seen_agent_bin = True
            redacted.append(token)
            continue

        if not seen_agent_bin:
            seen_agent_bin = True
            redacted.append(token)
            continue

        if next_is_prompt:
            next_is_prompt = False
            redacted.append("<redacted-prompt>")
            continue

        if token == "-i":
            next_is_prompt = True
            redacted.append(token)
            continue

        if "=" in token:
            k, _ = token.split("=", 1)
            if k.startswith("AGY_SECRETARY_"):
                redacted.append(f"{k}=<redacted>")
                continue

        if not token.startswith("-") and (len(token) > 40 or "\n" in token):
            redacted.append("<redacted-prompt>")
            continue

        redacted.append(token)

    return redacted


def _redact_error_text(text: str, raw_argv: list[str]) -> str:
    """Ensure sensitive env values or long prompts from raw_argv never leak in error strings."""
    cleaned = text
    for token in raw_argv:
        if "=" in token and not token.startswith("/"):
            k, v = token.split("=", 1)
            if v:
                cleaned = cleaned.replace(f"{k}={v}", f"{k}=<redacted>")
                if len(v) >= 6:
                    cleaned = cleaned.replace(v, "<redacted>")
        elif len(token) > 40 or "\n" in token:
            cleaned = cleaned.replace(token, "<redacted-prompt>")
    return cleaned


def launch_rex_process(
    cwd: str,
    argv: list[str],
    *,
    session: str | None = None,
    label: str | None = None,
    focus: bool = False,
    keep_open: bool = False,
    runner: Runner | None = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    """Launch a process in Rex using `--shell=none` (never `--env` for identity tokens)."""
    if not isinstance(cwd, str) or not cwd.strip():
        return {
            "ok": False,
            "blockId": None,
            "windowId": None,
            "revision": None,
            "cwd": cwd,
            "commandRedacted": [],
            "error": "invalid cwd",
        }
    if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and a for a in argv):
        return {
            "ok": False,
            "blockId": None,
            "windowId": None,
            "revision": None,
            "cwd": os.path.realpath(cwd),
            "commandRedacted": [],
            "error": "invalid argv",
        }

    real_cwd = os.path.realpath(cwd)
    cmd: list[str] = [
        "rex",
        "run",
        "-c",
        real_cwd,
        f"--focus={'true' if focus else 'false'}",
        "--json",
        "--shell=none",
    ]
    if label:
        cmd.extend(["--label", str(label)])
    if session:
        cmd.extend(["-s", str(session)])
    if keep_open:
        cmd.append("--keep-open")
    cmd.append("--")
    cmd.extend(argv)

    redacted_cmd = _redact_launch_argv(cmd)

    rc, out, err = _invoke_runner(runner, cmd, timeout=timeout)
    if rc != 0:
        detail = _redact_error_text((err or out).strip(), argv)
        return {
            "ok": False,
            "blockId": None,
            "windowId": None,
            "revision": None,
            "cwd": real_cwd,
            "commandRedacted": redacted_cmd,
            "error": f"rex run failed (rc={rc}): {detail}",
        }

    try:
        payload = json.loads(out)
    except json.JSONDecodeError as exc:
        return {
            "ok": False,
            "blockId": None,
            "windowId": None,
            "revision": None,
            "cwd": real_cwd,
            "commandRedacted": redacted_cmd,
            "error": f"rex run invalid JSON: {exc}",
        }

    if not isinstance(payload, dict):
        return {
            "ok": False,
            "blockId": None,
            "windowId": None,
            "revision": None,
            "cwd": real_cwd,
            "commandRedacted": redacted_cmd,
            "error": "rex run returned non-object JSON",
        }

    block_ids = payload.get("block_ids")
    if not isinstance(block_ids, list) or not block_ids or not isinstance(block_ids[0], str) or not block_ids[0]:
        return {
            "ok": False,
            "blockId": None,
            "windowId": payload.get("window_id"),
            "revision": payload.get("revision"),
            "cwd": real_cwd,
            "commandRedacted": redacted_cmd,
            "error": "rex run response missing non-empty block_ids[0]",
        }

    return {
        "ok": True,
        "blockId": block_ids[0],
        "blockIds": list(block_ids),
        "windowId": payload.get("window_id"),
        "revision": payload.get("revision"),
        "cwd": real_cwd,
        "commandRedacted": redacted_cmd,
        "error": None,
    }


def wake_idle_rex_block(
    block_id: str,
    fixed_message: str,
    *,
    session: str | None = None,
    expected_worktree_path: str | None = None,
    agy_state: dict[str, Any] | None = None,
    runner: Runner | None = None,
    timeout: float = 8.0,
) -> dict[str, Any]:
    """Strictly gate and wake an idle `agy` Rex block via stdin `rex send` + `rex send-key enter`."""
    if not isinstance(block_id, str) or not block_id.strip():
        return {
            "ok": False,
            "status": "rejected",
            "gate": "input",
            "reason": "invalid block_id",
            "blockId": block_id,
            "sent": False,
            "enterSent": False,
        }
    if not isinstance(fixed_message, str) or not fixed_message:
        return {
            "ok": False,
            "status": "rejected",
            "gate": "input",
            "reason": "empty fixed_message",
            "blockId": block_id,
            "sent": False,
            "enterSent": False,
        }

    sess_str = session.strip() if isinstance(session, str) and session.strip() else None
    sess_args = ["-s", sess_str] if sess_str else []
    info = inspect_rex_block(block_id, session=sess_str, runner=runner, timeout=timeout)

    # Gate 1: live process with foreground.name == "agy"
    fg = info.get("foreground") if isinstance(info.get("foreground"), dict) else None
    fg_pid = fg.get("pid") if fg and isinstance(fg.get("pid"), int) and not isinstance(fg.get("pid"), bool) else None
    fg_name = fg.get("name") if fg else None
    if not info.get("processOk") or not info.get("alive") or fg_name != "agy" or fg_pid is None:
        return {
            "ok": False,
            "status": "rejected",
            "gate": "foreground_process",
            "reason": f"block not running live foreground agy (processOk={info.get('processOk')}, alive={info.get('alive')}, fg={fg_name!r})",
            "blockId": block_id,
            "sent": False,
            "enterSent": False,
        }

    # Gate 2: expected_worktree_path must match foreground.cwd
    fg_cwd = fg.get("cwd") if fg else None
    if expected_worktree_path is not None:
        if not _paths_match(fg_cwd, expected_worktree_path):
            return {
                "ok": False,
                "status": "rejected",
                "gate": "worktree_path",
                "reason": f"foreground cwd {fg_cwd!r} does not match expected worktree {expected_worktree_path!r}",
                "blockId": block_id,
                "sent": False,
                "enterSent": False,
            }

    # Gate 3: program_status latest record owned by foreground.pid must be in REX_IDLE_STATES
    if not info.get("statusOk"):
        return {
            "ok": False,
            "status": "rejected",
            "gate": "program_status",
            "reason": "program_status query failed",
            "blockId": block_id,
            "sent": False,
            "enterSent": False,
        }
    status_records = info.get("statusRecords") or []
    owner_records = [
        r
        for r in status_records
        if isinstance(r, dict) and isinstance(r.get("owner"), dict) and r["owner"].get("pid") == fg_pid
    ]
    latest_owner_rec = _pick_latest_record(owner_records)
    if latest_owner_rec is None:
        return {
            "ok": False,
            "status": "rejected",
            "gate": "program_status",
            "reason": f"no program_status record owned by foreground pid {fg_pid}",
            "blockId": block_id,
            "sent": False,
            "enterSent": False,
        }
    rec_state = str(latest_owner_rec.get("state") or "").strip().lower()
    if rec_state not in REX_IDLE_STATES:
        return {
            "ok": False,
            "status": "rejected",
            "gate": "program_status",
            "reason": f"program_status state {rec_state!r} not in {REX_IDLE_STATES}",
            "blockId": block_id,
            "sent": False,
            "enterSent": False,
        }

    # Gate 4: no RUNNING conversation or working swarm for this worktree in agy_state
    if agy_state is not None:
        if not isinstance(agy_state, dict) or agy_state.get("ok") is False:
            return {
                "ok": False,
                "status": "rejected",
                "gate": "agy_swarm_state",
                "reason": "agy_state_unavailable",
                "blockId": block_id,
                "sent": False,
                "enterSent": False,
            }
        target_path = _canonical_path(expected_worktree_path or fg_cwd)
        if target_path:
            _, convs, is_swarm, swarm_working, _, agy_running = _inspect_agy_worktree_activity(
                target_path, agy_state
            )
            any_active_conv = any(_is_conv_active(c) for c in convs)
            if agy_running or any_active_conv or (is_swarm and swarm_working > 0):
                return {
                    "ok": False,
                    "status": "rejected",
                    "gate": "agy_swarm_state",
                    "reason": f"worktree has active AGY conversation or working swarm (running={agy_running or any_active_conv}, swarmWorking={swarm_working})",
                    "blockId": block_id,
                    "sent": False,
                    "enterSent": False,
                }

    # Send fixed_message via stdin (never in argv)
    rc_send, out_send, err_send = _invoke_runner(
        runner,
        ["rex", "send", *sess_args, "-b", block_id],
        input_text=fixed_message,
        timeout=timeout,
    )
    if rc_send != 0:
        return {
            "ok": False,
            "status": "send_failed",
            "gate": None,
            "reason": f"rex send failed (rc={rc_send}): {(err_send or out_send).strip()}",
            "blockId": block_id,
            "sent": False,
            "enterSent": False,
        }

    # Send Enter key
    rc_enter, out_enter, err_enter = _invoke_runner(
        runner,
        ["rex", "send-key", *sess_args, "-b", block_id, "enter"],
        timeout=timeout,
    )
    if rc_enter != 0:
        return {
            "ok": False,
            "status": "wake_uncertain",
            "gate": None,
            "reason": f"rex send succeeded but send-key enter failed (rc={rc_enter}): {(err_enter or out_enter).strip()}",
            "blockId": block_id,
            "sent": True,
            "enterSent": False,
        }

    return {
        "ok": True,
        "status": "woken",
        "gate": None,
        "reason": None,
        "blockId": block_id,
        "foregroundPid": fg_pid,
        "sent": True,
        "enterSent": True,
    }
