"""Single-ledger bidirectional mailbox with explicit wake, claim, and grant rules."""
from __future__ import annotations

from collections.abc import Mapping
import os
import re
import secrets
import time
from typing import Any

import employees
import layout
import workbench as wb


_SECRETARY = "secretary"
_CID_ENV = "ANTIGRAVITY_CONVERSATION_ID"
_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_MAX_TEXT = 65536
_MAX_IDEM = 128


class _Denied(Exception):
    """Carry PermissionError past workbench._directory's `except OSError` handler."""


def _mutate(root: str, fn: Any, *, publish: bool = True) -> Any:
    def wrapped(state: dict[str, Any]) -> Any:
        try:
            return fn(state)
        except PermissionError as exc:
            raise _Denied(exc) from None
    try:
        return wb.mutate(root, wrapped, publish=publish)
    except _Denied as exc:
        raise exc.args[0] from None


def _is_hex32(value: Any) -> bool:
    return isinstance(value, str) and _HEX32.fullmatch(value) is not None


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and _HEX64.fullmatch(value) is not None


def _valid_text(value: Any) -> bool:
    return type(value) is str and len(value) <= _MAX_TEXT and bool(value.strip()) and "\0" not in value


def _valid_idempotency_key(value: Any) -> bool:
    return type(value) is str and 1 <= len(value) <= _MAX_IDEM and bool(value.strip()) and "\0" not in value


def _source_env(env: Mapping[str, str] | None) -> Mapping[str, str]:
    return os.environ if env is None else env


def detect_caller_env(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Strict all-or-nothing check on employee environment variables."""
    source = _source_env(env)
    present = [name for name in (layout.ENV_ROOT, layout.ENV_ID, layout.ENV_GENERATION) if name in source]
    if not present:
        return {"role": _SECRETARY}
    if len(present) != 3:
        raise ValueError("Incomplete employee environment variables")
    root = source[layout.ENV_ROOT]
    emp_id = source[layout.ENV_ID]
    generation = source[layout.ENV_GENERATION]
    if (not isinstance(root, str) or not os.path.isabs(root) or "\0" in root or ".." in root.split("/")
            or not _is_hex64(emp_id) or not _is_hex32(generation)):
        raise ValueError("Invalid employee environment variables")
    return {"role": "employee", "root": root, "id": emp_id, "generation": generation}


def verify_secretary_session(state: dict[str, Any], *, conversation_id: str | None = None) -> None:
    """Reject an inactive or superseded secretary conversation when a CID is present."""
    wb.check_secretary_session(state, conversation_id=conversation_id)


def verify_employee(
    root: str,
    state: dict[str, Any],
    caller: Mapping[str, str],
    *,
    cwd: str | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Verify employee registration, generation, directory inode, and bound coordinator CID."""
    if not isinstance(caller, Mapping) or caller.get("role") != "employee":
        raise PermissionError("Expected an employee caller")
    emp_root = caller.get("root")
    emp_id = caller.get("id")
    generation = caller.get("generation")
    if (not isinstance(emp_root, str) or not os.path.isabs(emp_root)
            or not _is_hex64(emp_id) or not _is_hex32(generation)):
        raise PermissionError("Invalid employee caller identity")
    try:
        if os.path.realpath(emp_root) != os.path.realpath(root):
            raise PermissionError("Employee workbench root mismatch")
    except OSError as exc:
        raise PermissionError("Cannot verify employee workbench root") from exc

    tree = state["trees"].get(emp_id)
    if not (employees.registered(tree) and tree.get("id") == emp_id and tree.get("generation") == generation):
        raise PermissionError("Unknown employee or generation mismatch")
    try:
        employees.check_location(root, tree)
        actual_cwd = os.getcwd() if cwd is None else cwd
        same = os.path.samefile(actual_cwd, tree["path"])
        info = os.stat(actual_cwd)
    except (OSError, ValueError) as exc:
        raise PermissionError("Cannot verify employee directory") from exc
    if not (same and info.st_dev == tree.get("dev") and info.st_ino == tree.get("ino")):
        raise PermissionError("Employee cwd does not match registered directory")

    bound = tree.get("coordinatorConversationId")
    cid = conversation_id if conversation_id is not None else os.environ.get(_CID_ENV)
    if not isinstance(bound, str) or not bound.strip():
        raise PermissionError("Employee coordinator conversation is not bound")
    if not isinstance(cid, str) or cid != bound:
        raise PermissionError("Employee conversationId does not match bound coordinator")
    return tree


def _verify_secretary_cwd(root: str, cwd: str | None) -> None:
    actual_cwd = os.getcwd() if cwd is None else cwd
    try:
        same = os.path.samefile(actual_cwd, root)
    except OSError as exc:
        raise PermissionError("Cannot verify secretary workbench directory") from exc
    if not same:
        raise PermissionError("Secretary must operate from the workbench root directory")


def _resolve_cid(env: Mapping[str, str] | None, conversation_id: str | None) -> str | None:
    if conversation_id is not None:
        return conversation_id
    if env is not None:
        return env.get(_CID_ENV, "")
    return os.environ.get(_CID_ENV)


def _sort_key(msg: dict[str, Any]) -> tuple[int, float, str]:
    seq = msg.get("seq") if type(msg.get("seq")) is int else 0
    created = msg.get("createdAt") if type(msg.get("createdAt")) in (int, float) else 0.0
    return (seq, created, str(msg.get("id", "")))


def pending_messages(
    state: dict[str, Any],
    actor: str,
    *,
    generation: str | None = None,
) -> list[dict[str, Any]]:
    """Pure query for deliverable (unclaimed, unreturned) messages for an actor."""
    if actor == _SECRETARY:
        items = [
            msg for msg in state["messages"].values()
            if (msg.get("to") == _SECRETARY
                and _is_hex64(msg.get("sender"))
                and wb.is_message_deliverable(msg)
                and (generation is None or msg.get("generation") == generation))
        ]
        items.sort(key=_sort_key)
        return items

    if not _is_hex64(actor):
        return []
    expected_gen = generation
    if expected_gen is None:
        tree = state["trees"].get(actor)
        if not employees.registered(tree):
            return []
        expected_gen = tree.get("generation")
    if not _is_hex32(expected_gen):
        return []
    items = [
        msg for msg in state["messages"].values()
        if (msg.get("to") == actor
            and msg.get("sender") == _SECRETARY
            and msg.get("generation") == expected_gen
            and wb.is_message_deliverable(msg))
    ]
    items.sort(key=_sort_key)
    return items


def _project(msg: dict[str, Any], *, include_grant: bool = False) -> dict[str, Any]:
    out = {
        "id": msg["id"],
        "seq": msg["seq"],
        "sender": msg["sender"],
        "to": msg["to"],
        "text": msg["text"],
        "createdAt": msg["createdAt"],
        "notifiedAt": msg.get("notifiedAt"),
        "claimedAt": msg.get("claimedAt"),
        "returnedAt": msg.get("returnedAt"),
    }
    if include_grant and "grant" in msg:
        out["grant"] = msg["grant"]
    return out


def _receipt(msg: dict[str, Any], *, duplicate: bool) -> dict[str, Any]:
    return {
        "id": msg["id"],
        "seq": msg["seq"],
        "sender": msg["sender"],
        "to": msg["to"],
        "createdAt": msg["createdAt"],
        "duplicate": duplicate,
    }


def _next_seq(state: dict[str, Any]) -> int:
    return max((m["seq"] for m in state["messages"].values() if type(m.get("seq")) is int), default=0) + 1


def validate_secretary_send(
    text: str,
    *,
    grant: str | None = None,
    idempotency_key: str | None = None,
) -> None:
    """Validate text, grant, and idempotency_key for a secretary-to-employee letter."""
    if not _valid_text(text):
        raise ValueError("Expected nonblank message text of at most 65536 characters without NUL")
    if grant is not None and not _valid_text(grant):
        raise ValueError("Expected grant to be a nonblank string of at most 65536 characters without NUL")
    if idempotency_key is not None and not _valid_idempotency_key(idempotency_key):
        raise ValueError("Expected nonblank idempotency_key of at most 128 characters without NUL")


def _append_message(
    state: dict[str, Any],
    *,
    sender: str,
    target: str,
    gen: str,
    text: str,
    grant: str | None = None,
    idempotency_key: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    if idempotency_key is not None:
        for existing in state["messages"].values():
            if (existing.get("sender") == sender and existing.get("to") == target
                    and existing.get("generation") == gen
                    and existing.get("idempotencyKey") == idempotency_key):
                if existing.get("text") == text and existing.get("grant") == grant:
                    return _receipt(existing, duplicate=True)
                raise ValueError("Idempotency key conflict with different payload")
    else:
        for existing in state["messages"].values():
            if (wb.is_message_deliverable(existing)
                    and existing.get("sender") == sender and existing.get("to") == target
                    and existing.get("generation") == gen
                    and existing.get("text") == text and existing.get("grant") == grant):
                return _receipt(existing, duplicate=True)

    msg_id = "msg-" + secrets.token_hex(16)
    if msg_id in state["messages"]:
        raise ValueError("Duplicate generated message id")
    ts = time.time() if now is None else now
    record: dict[str, Any] = {
        "id": msg_id,
        "seq": _next_seq(state),
        "sender": sender,
        "to": target,
        "generation": gen,
        "text": text,
        "createdAt": ts,
        "notifiedAt": None,
        "claimedAt": None,
        "returnedAt": None,
    }
    if grant is not None:
        record["grant"] = grant
    if idempotency_key is not None:
        record["idempotencyKey"] = idempotency_key
    state["messages"][msg_id] = record
    return _receipt(record, duplicate=False)


def apply_secretary_send(
    state: dict[str, Any],
    *,
    to: str,
    text: str,
    grant: str | None = None,
    idempotency_key: str | None = None,
    now: float | None = None,
) -> dict[str, Any]:
    """Validate and append a secretary-to-employee letter in-place."""
    validate_secretary_send(text=text, grant=grant, idempotency_key=idempotency_key)
    if not _is_hex64(to):
        raise ValueError("Expected a 64-hex employee id as recipient")
    tree = state["trees"].get(to)
    if not employees.registered(tree):
        raise ValueError("Unknown or inactive employee recipient")
    return _append_message(
        state,
        sender=_SECRETARY,
        target=to,
        gen=tree["generation"],
        text=text,
        grant=grant,
        idempotency_key=idempotency_key,
        now=now,
    )


def send(
    root: str,
    *,
    to: str | None = None,
    text: str,
    grant: str | None = None,
    idempotency_key: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Send a letter between secretary and a registered employee."""
    caller = detect_caller_env(env)
    is_secretary = caller["role"] == _SECRETARY
    if is_secretary:
        validate_secretary_send(text=text, grant=grant, idempotency_key=idempotency_key)
        if not _is_hex64(to):
            raise ValueError("Expected a 64-hex employee id as recipient")
    else:
        if not _valid_text(text):
            raise ValueError("Expected nonblank message text of at most 65536 characters without NUL")
        if idempotency_key is not None and not _valid_idempotency_key(idempotency_key):
            raise ValueError("Expected nonblank idempotency_key of at most 128 characters without NUL")
        if to is not None and to != _SECRETARY:
            raise ValueError("Employees can only send mail to secretary")
        if grant is not None:
            raise ValueError("Employees cannot attach grant to mail")

    cid = _resolve_cid(env, conversation_id)

    def deliver(state: dict[str, Any]) -> dict[str, Any]:
        if is_secretary:
            _verify_secretary_cwd(root, cwd)
            verify_secretary_session(state, conversation_id=cid)
            tree = state["trees"].get(to)
            if not employees.registered(tree):
                raise ValueError("Unknown or inactive employee recipient")
            employees.check_location(root, tree)
            return apply_secretary_send(
                state,
                to=to,
                text=text,
                grant=grant,
                idempotency_key=idempotency_key,
            )
        tree = verify_employee(root, state, caller, cwd=cwd, conversation_id=cid)
        return _append_message(
            state,
            sender=caller["id"],
            target=_SECRETARY,
            gen=tree["generation"],
            text=text,
            grant=None,
            idempotency_key=idempotency_key,
        )

    return _mutate(root, deliver)


def _authorize_mailbox(
    root: str,
    state: dict[str, Any],
    caller: dict[str, str],
    *,
    cwd: str | None,
    cid: str | None,
    actor: str | None = None,
) -> tuple[str, str | None, bool]:
    if caller["role"] == _SECRETARY:
        if actor is not None and actor != _SECRETARY:
            raise PermissionError("Secretary can only access the secretary mailbox")
        _verify_secretary_cwd(root, cwd)
        verify_secretary_session(state, conversation_id=cid)
        return _SECRETARY, None, False
    if actor is not None and actor != caller["id"]:
        raise PermissionError("Employee can only access its own mailbox")
    tree = verify_employee(root, state, caller, cwd=cwd, conversation_id=cid)
    return caller["id"], tree["generation"], True


def _mark_unnotified(
    state: dict[str, Any],
    target_actor: str,
    *,
    generation: str | None = None,
) -> dict[str, Any]:
    fresh = [m for m in pending_messages(state, target_actor, generation=generation) if m.get("notifiedAt") is None]
    if not fresh:
        return {"wake": False, "count": 0}
    now = time.time()
    for msg in fresh:
        msg["notifiedAt"] = now
    return {"wake": True, "count": len(fresh)}


def mark_unnotified_secretary(state: dict[str, Any]) -> dict[str, Any]:
    """Mark all unnotified deliverable messages to secretary as notified."""
    return _mark_unnotified(state, _SECRETARY)


def wake(
    root: str,
    *,
    actor: str | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Mark unnotified pending messages as notified without claiming or exposing content."""
    caller = detect_caller_env(env)
    cid = _resolve_cid(env, conversation_id)

    try:
        with wb.documents(root) as (_, _, state):
            try:
                target_actor, gen, _ = _authorize_mailbox(root, state, caller, cwd=cwd, cid=cid, actor=actor)
            except PermissionError as exc:
                raise _Denied(exc) from None
            if not any(m.get("notifiedAt") is None for m in pending_messages(state, target_actor, generation=gen)):
                return {"wake": False, "count": 0}
    except _Denied as exc:
        raise exc.args[0] from None

    def mark(state: dict[str, Any]) -> dict[str, Any]:
        target_actor, gen, _ = _authorize_mailbox(root, state, caller, cwd=cwd, cid=cid, actor=actor)
        return _mark_unnotified(state, target_actor, generation=gen)

    return _mutate(root, mark, publish=False)


def bind_and_wake(
    root: str,
    emp_id: str,
    generation: str,
    cwd: str,
    conversation_id: str,
) -> dict[str, Any]:
    """Atomically bind an employee coordinator CID (if unbound) and mark unnotified letters."""
    if not _is_hex64(emp_id):
        raise ValueError("Expected a 64-hex employee id")
    if not _is_hex32(generation):
        raise ValueError("Expected a 32-hex employee generation")
    if not (isinstance(cwd, str) and bool(cwd.strip()) and "\0" not in cwd and os.path.isabs(cwd)):
        raise ValueError("Expected an absolute cwd")
    if not (isinstance(conversation_id, str) and bool(conversation_id.strip()) and "\0" not in conversation_id):
        raise ValueError("Expected a non-empty conversation_id")

    try:
        with wb.documents(root) as (_, _, state):
            try:
                _, existing = employees.check_bind_target(
                    root, state, emp_id, generation, cwd, conversation_id
                )
            except PermissionError as exc:
                raise _Denied(exc) from None
            has_unnotified = any(
                m.get("notifiedAt") is None
                for m in pending_messages(state, emp_id, generation=generation)
            )
            if existing == conversation_id and not has_unnotified:
                return {"bound": False, "wake": False, "count": 0}
    except _Denied as exc:
        raise exc.args[0] from None

    def apply(state: dict[str, Any]) -> dict[str, Any]:
        tree, existing = employees.check_bind_target(
            root, state, emp_id, generation, cwd, conversation_id
        )
        bound = False
        if existing is None:
            tree["coordinatorConversationId"] = conversation_id
            bound = True
        wake_res = _mark_unnotified(state, emp_id, generation=generation)
        return {"bound": bound, "wake": wake_res["wake"], "count": wake_res["count"]}

    return _mutate(root, apply, publish=False)


def claim(
    root: str,
    *,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Atomically claim all pending messages for the verified caller."""
    caller = detect_caller_env(env)
    cid = _resolve_cid(env, conversation_id)

    def take(state: dict[str, Any]) -> dict[str, Any]:
        target_actor, gen, is_employee = _authorize_mailbox(root, state, caller, cwd=cwd, cid=cid)
        items = pending_messages(state, target_actor, generation=gen)
        if not items:
            return {"messages": []}
        now = time.time()
        for msg in items:
            msg["claimedAt"] = now
        return {"messages": [_project(m, include_grant=is_employee) for m in items]}

    return _mutate(root, take)


def inbox(
    root: str,
    *,
    with_actor: str | None = None,
    unclaimed_only: bool = False,
    limit: int = 50,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Read-only mailbox history projection. Never exposes grant or generation."""
    caller = detect_caller_env(env)
    if type(limit) is not int or limit < 1:
        raise ValueError("Expected limit to be a positive integer")
    if not isinstance(unclaimed_only, bool):
        raise ValueError("Expected unclaimed_only to be a boolean")
    is_secretary = caller["role"] == _SECRETARY
    if with_actor is not None:
        if is_secretary and not _is_hex64(with_actor):
            raise ValueError("Expected a 64-hex employee id for with_actor")
        if not is_secretary and with_actor != _SECRETARY:
            raise ValueError("Employees can only filter inbox with secretary")
    cid = _resolve_cid(env, conversation_id)

    try:
        with wb.documents(root) as (_, _, state):
            try:
                target_actor, gen, is_employee = _authorize_mailbox(root, state, caller, cwd=cwd, cid=cid)
            except PermissionError as exc:
                raise _Denied(exc) from None
            items: list[dict[str, Any]] = []
            for msg in state["messages"].values():
                sender, to = msg.get("sender"), msg.get("to")
                if is_employee:
                    if msg.get("generation") != gen:
                        continue
                    if with_actor == _SECRETARY:
                        matched = (sender, to) in ((_SECRETARY, target_actor), (target_actor, _SECRETARY))
                    else:
                        matched = to == target_actor and sender == _SECRETARY
                else:
                    if with_actor is not None:
                        matched = (sender, to) in ((_SECRETARY, with_actor), (with_actor, _SECRETARY))
                    else:
                        matched = to == _SECRETARY and _is_hex64(sender)
                if not matched:
                    continue
                if unclaimed_only and not wb.is_message_deliverable(msg):
                    continue
                items.append(msg)
            items.sort(key=_sort_key)
            return {"messages": [_project(m, include_grant=False) for m in items[-limit:]]}
    except _Denied as exc:
        raise exc.args[0] from None
