"""One-shot blocking mailbox watcher backed by kqueue (with polling fallback)."""
from __future__ import annotations

from collections.abc import Mapping
import fcntl
import json
import math
import os
import select
import stat
import time
from typing import Any

import employees
import letters
import workbench as wb


_CID_ENV = "ANTIGRAVITY_CONVERSATION_ID"
_SECRETARY = "secretary"


def _validate_timing(timeout: Any, poll_interval: Any, force_poll: Any) -> tuple[float, float, bool]:
    if type(timeout) not in (int, float) or not math.isfinite(timeout) or timeout < 0:
        raise ValueError("Expected timeout to be a finite non-negative number")
    if type(poll_interval) not in (int, float) or not math.isfinite(poll_interval) or poll_interval <= 0:
        raise ValueError("Expected poll_interval to be a finite positive number")
    if not isinstance(force_poll, bool):
        raise ValueError("Expected force_poll to be a boolean")
    return float(timeout), float(poll_interval), force_poll


def _resolve_cid(env: Mapping[str, str] | None, conversation_id: str | None) -> str | None:
    if conversation_id is not None:
        return conversation_id
    source = os.environ if env is None else env
    return source.get(_CID_ENV)


def _resolve_actor(
    root: str,
    *,
    env: Mapping[str, str] | None,
    cwd: str | None,
    conversation_id: str | None,
) -> tuple[dict[str, str], str, str, str]:
    caller = letters.detect_caller_env(env)
    cid = _resolve_cid(env, conversation_id)

    if caller["role"] == "employee":
        state = wb.load(root)
        letters.verify_employee(root, state, caller, cwd=cwd, conversation_id=cid)
        assert isinstance(cid, str)
        return caller, caller["id"], caller["generation"], cid

    session = employees.current_secretary_session(root)
    if session is None:
        raise PermissionError("No active secretary session")
    if conversation_id is not None:
        if not isinstance(conversation_id, str) or not conversation_id.strip():
            raise PermissionError("Invalid secretary conversationId")
        if session["conversationId"] != conversation_id:
            raise PermissionError("Secretary session conversationId mismatch")
    elif isinstance(cid, str) and cid.strip() and session["conversationId"] != cid:
        raise PermissionError("Secretary session conversationId mismatch")
    return caller, _SECRETARY, session["generation"], session["conversationId"]


def _acquire_lock(lock_path: str, actor: str) -> int | None:
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise ValueError("Expected an owned regular watcher lock file")
        for attempt in range(4):
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if attempt == 3:
                    os.close(fd)
                    return None
                time.sleep(0.015)
        meta = json.dumps({"pid": os.getpid(), "actor": actor, "startedAt": time.time()}) + "\n"
        os.ftruncate(fd, 0)
        os.lseek(fd, 0, os.SEEK_SET)
        os.write(fd, meta.encode("utf-8"))
        return fd
    except BaseException:
        os.close(fd)
        raise


def _open_kqueue(root: str, *, force_poll: bool) -> tuple[Any | None, int | None]:
    if force_poll or not hasattr(select, "kqueue"):
        return None, None
    state_dir = os.path.join(os.path.realpath(root), ".secretary", "state")
    state_fd = os.open(state_dir, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        kq = select.kqueue()
        try:
            fflags = (
                select.KQ_NOTE_WRITE | select.KQ_NOTE_RENAME | select.KQ_NOTE_DELETE
                | select.KQ_NOTE_EXTEND | select.KQ_NOTE_ATTRIB
            )
            ev = select.kevent(state_fd, filter=select.KQ_FILTER_VNODE, flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR, fflags=fflags)
            kq.control([ev], 0, 0)
            return kq, state_fd
        except BaseException:
            kq.close()
            raise
    except BaseException:
        os.close(state_fd)
        raise


def _pending_count(state: dict[str, Any], role: str, actor: str, generation: str) -> int:
    if role == "employee":
        return len(letters.pending_messages(state, actor, generation=generation))
    return len(letters.pending_messages(state, _SECRETARY))


def _check_state(
    root: str,
    caller: dict[str, str],
    actor: str,
    generation: str,
    expected_cid: str,
    cwd: str | None,
    *,
    initial: bool,
) -> dict[str, Any] | None:
    state = wb.load(root)
    if caller["role"] == "employee":
        try:
            letters.verify_employee(root, state, caller, cwd=cwd, conversation_id=expected_cid)
        except PermissionError:
            return {"status": "endpoint_retired", "actor": actor, "pendingCount": 0}
    else:
        session = state.get("secretarySession")
        if (
            session is None
            or session.get("generation") != generation
            or session.get("conversationId") != expected_cid
        ):
            return {"status": "session_changed", "actor": actor, "pendingCount": 0}

    count = _pending_count(state, caller["role"], actor, generation)
    if count > 0:
        return {"status": "pending_unclaimed" if initial else "mail_arrived", "actor": actor, "pendingCount": count}
    return None


def watch(
    root: str,
    *,
    timeout: float = 1800.0,
    poll_interval: float = 1.0,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    conversation_id: str | None = None,
    force_poll: bool = False,
) -> dict[str, Any]:
    """Block until mail arrives, endpoint/session changes, or timeout elapses."""
    timeout_s, poll_s, use_poll = _validate_timing(timeout, poll_interval, force_poll)
    caller, actor, generation, expected_cid = _resolve_actor(
        root, env=env, cwd=cwd, conversation_id=conversation_id
    )

    lock_path = wb.watcher_lock_path(root, actor, generation)
    lock_fd = _acquire_lock(lock_path, actor)
    if lock_fd is None:
        count = _pending_count(wb.load(root), caller["role"], actor, generation)
        return {"status": "already_watching", "actor": actor, "pendingCount": count}

    kq = None
    state_fd = None
    try:
        # Register kqueue on .secretary/state/ BEFORE the first authoritative check
        # so an update racing with the initial read cannot be missed.
        kq, state_fd = _open_kqueue(root, force_poll=use_poll)

        deadline = time.monotonic() + timeout_s
        initial = _check_state(root, caller, actor, generation, expected_cid, cwd, initial=True)
        if initial is not None:
            return initial

        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {"status": "timeout", "actor": actor, "pendingCount": 0}
            wait_s = min(poll_s, remaining)
            if kq is not None:
                kq.control(None, 8, wait_s)
            else:
                time.sleep(wait_s)

            outcome = _check_state(root, caller, actor, generation, expected_cid, cwd, initial=False)
            if outcome is not None:
                return outcome
    finally:
        if kq is not None:
            kq.close()
        if state_fd is not None:
            os.close(state_fd)
        # Never unlink the lock file; closing the fd releases flock cleanly.
        os.close(lock_fd)
