"""Bidirectional agy<->agy mailbox state machine, locking, verification, and one-shot watch."""
from __future__ import annotations

import errno
import fcntl
import json
import os
import re
import secrets
import select
import stat
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

import state_store

SCHEMA_VERSION = 1
MAX_MESSAGE_LENGTH = 65536

SECRETARY_ACTOR = "secretary"
ENV_ROOT = "AGY_SECRETARY_ROOT"
ENV_ID = "AGY_SECRETARY_ID"
ENV_GENERATION = "AGY_SECRETARY_GENERATION"

GRANT_KEYS: tuple[str, ...] = ("edit", "commit", "push", "githubWrite")
DEFAULT_GRANTS: dict[str, bool] = {
    "edit": False,
    "commit": False,
    "push": False,
    "githubWrite": False,
}

_ADDRESS_RE = re.compile(r"^[0-9a-f]{64}$")
_GENERATION_RE = re.compile(r"^[0-9a-f]{32}$")
_MAILBOX_FILENAME = "mailbox.json"
_LOCK_FILENAME = ".mailbox.lock"
_NOTIFY_FILENAME = "notify.seq"
_WATCHERS_DIRNAME = "watchers"


class MailboxError(Exception):
    """Base error for mailbox operations."""


class MailboxCorruptError(MailboxError):
    """Raised when mailbox storage is corrupt, tampered with, or has an unknown schema."""


class MailboxAuthError(MailboxError):
    """Raised when caller identity, environment, worktree, or conversation fails verification."""


class MailboxConflictError(MailboxError):
    """Raised on endpoint registration conflict or idempotency key payload mismatch."""


class MailboxNotFoundError(MailboxError):
    """Raised when a referenced endpoint does not exist."""


def _default_state() -> dict[str, Any]:
    return {
        "schemaVersion": SCHEMA_VERSION,
        "endpoints": {},
        "messages": {},
        "nextSeq": 1,
        "notifySeq": 0,
        "dirtyTargets": {},
    }


def normalize_grants(grants: Mapping[str, Any] | None = None) -> dict[str, bool]:
    """Validate and normalize mail grant flags. Rejects unknown keys and non-bool values."""
    if grants is None:
        return dict(DEFAULT_GRANTS)
    if not isinstance(grants, Mapping):
        raise MailboxError("grants must be a mapping")
    unknown = set(grants.keys()) - set(GRANT_KEYS)
    if unknown:
        raise MailboxError(f"Unknown grant keys: {', '.join(sorted(str(k) for k in unknown))}")
    result: dict[str, bool] = {}
    for key in GRANT_KEYS:
        val = grants.get(key, False)
        if type(val) is not bool:
            raise MailboxError(f"Grant {key!r} must be a strict bool, got {type(val).__name__}")
        result[key] = val
    return result


def mailbox_dir(state_dir: Path | str) -> Path:
    """Ensure and return state_dir / 'mailbox' with mode 0o700, rejecting symlinks."""
    base = Path(state_dir)
    target = base / "mailbox"
    try:
        ensured = state_store.ensure_private_dir(target, mode=0o700)
    except OSError as exc:
        raise MailboxError(f"Unsafe or inaccessible mailbox directory {target}: {exc}") from exc
    return Path(ensured)


def _watchers_dir(state_dir: Path | str) -> Path:
    m_dir = mailbox_dir(state_dir)
    target = m_dir / _WATCHERS_DIRNAME
    try:
        ensured = state_store.ensure_private_dir(target, mode=0o700)
    except OSError as exc:
        raise MailboxError(f"Unsafe or inaccessible watchers directory {target}: {exc}") from exc
    return Path(ensured)


def _watcher_lock_filename(actor: str) -> str:
    if actor == SECRETARY_ACTOR:
        return "secretary.lock"
    if not isinstance(actor, str) or not _ADDRESS_RE.fullmatch(actor):
        raise MailboxError(f"Invalid watcher actor: {actor!r}")
    return f"emp_{actor[:16]}.lock"


def _watcher_lock_path(state_dir: Path | str, actor: str) -> Path:
    return _watchers_dir(state_dir) / _watcher_lock_filename(actor)


@contextmanager
def _mailbox_lock(state_dir: Path | str) -> Iterator[Path]:
    """Acquire exclusive blocking lock on mailbox/.mailbox.lock (0o600, O_NOFOLLOW)."""
    m_dir = mailbox_dir(state_dir)
    lock_path = m_dir / _LOCK_FILENAME
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        raise MailboxError(f"Failed to open mailbox lock {lock_path}: {exc}") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise MailboxError(f"Mailbox lock is not a regular file: {lock_path}")
        if info.st_nlink != 1:
            raise MailboxError(f"Mailbox lock must not be hard-linked: {lock_path}")
        if info.st_uid != os.geteuid():
            raise MailboxError(f"Mailbox lock not owned by current user: {lock_path}")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(fd, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield m_dir
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def _validate_state_schema(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise MailboxCorruptError("mailbox.json root must be a JSON object")
    version = data.get("schemaVersion")
    if type(version) is not int or version != SCHEMA_VERSION:
        raise MailboxCorruptError(f"Unsupported mailbox schemaVersion: {version!r}")
    if not isinstance(data.get("endpoints"), dict):
        raise MailboxCorruptError("mailbox.json 'endpoints' must be an object")
    if not isinstance(data.get("messages"), dict):
        raise MailboxCorruptError("mailbox.json 'messages' must be an object")
    next_seq = data.get("nextSeq")
    if type(next_seq) is not int or next_seq < 1:
        raise MailboxCorruptError("mailbox.json 'nextSeq' must be a positive integer")
    notify_seq = data.get("notifySeq")
    if type(notify_seq) is not int or notify_seq < 0:
        raise MailboxCorruptError("mailbox.json 'notifySeq' must be a non-negative integer")
    if not isinstance(data.get("dirtyTargets"), dict):
        raise MailboxCorruptError("mailbox.json 'dirtyTargets' must be an object")
    return data


def _load_mailbox_state(m_dir: Path) -> dict[str, Any]:
    path = m_dir / _MAILBOX_FILENAME
    if not os.path.lexists(path):
        return _default_state()
    try:
        data = state_store.read_json_strict(path)
    except json.JSONDecodeError as exc:
        raise MailboxCorruptError(f"Corrupt mailbox.json: {exc}") from exc
    except (OSError, ValueError) as exc:
        raise MailboxCorruptError(f"Unsafe or unreadable mailbox.json: {exc}") from exc
    return _validate_state_schema(data)


def _save_mailbox_state(m_dir: Path, state: dict[str, Any]) -> None:
    path = m_dir / _MAILBOX_FILENAME
    try:
        state_store.atomic_write_json_private(path, state, mode=0o600)
    except (OSError, ValueError) as exc:
        raise MailboxError(f"Failed to write mailbox.json: {exc}") from exc


def _write_notify_seq(m_dir: Path, state: dict[str, Any]) -> None:
    path = m_dir / _NOTIFY_FILENAME
    payload = {
        "seq": int(state.get("notifySeq", 0)),
        "dirtyTargets": dict(state.get("dirtyTargets", {})),
    }
    try:
        state_store.atomic_write_json_private(path, payload, mode=0o600)
    except (OSError, ValueError) as exc:
        raise MailboxError(f"Failed to write notify.seq: {exc}") from exc


def _bump_notify(state: dict[str, Any], target_actor: str) -> None:
    next_notify = int(state.get("notifySeq", 0)) + 1
    state["notifySeq"] = next_notify
    dirty = state.setdefault("dirtyTargets", {})
    dirty[target_actor] = next_notify


def read_notify_seq(state_dir: Path | str) -> dict[str, Any] | None:
    """Lock-free O(1) read of mailbox/notify.seq. Returns None if file does not exist."""
    base = Path(state_dir)
    m_dir = base / "mailbox"
    path = m_dir / _NOTIFY_FILENAME
    if not os.path.lexists(m_dir):
        return None
    m_info = os.lstat(m_dir)
    if stat.S_ISLNK(m_info.st_mode) or not stat.S_ISDIR(m_info.st_mode):
        raise MailboxError(f"Unsafe mailbox directory: {m_dir}")
    if not os.path.lexists(path):
        return None
    try:
        data = state_store.read_json_strict(path)
    except FileNotFoundError:
        return None
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        raise MailboxCorruptError(f"Unsafe or corrupt notify.seq: {exc}") from exc
    if not isinstance(data, dict) or type(data.get("seq")) is not int or not isinstance(
        data.get("dirtyTargets"), dict
    ):
        raise MailboxCorruptError("Invalid notify.seq structure")
    return {"seq": data["seq"], "dirtyTargets": dict(data["dirtyTargets"])}


def _directory_identity(path: str | Path) -> str:
    try:
        real = os.path.realpath(os.fspath(path))
        info = os.lstat(real)
    except OSError as exc:
        raise MailboxError(f"Missing or inaccessible directory {path}: {exc}") from exc
    if not stat.S_ISDIR(info.st_mode):
        raise MailboxError(f"Path is not a directory: {path}")
    return f"{info.st_dev}:{info.st_ino}"


def detect_caller_env(env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Identify caller role from AGY_SECRETARY_* environment variables.

    - All 3 absent -> {"role": "secretary"}
    - Any 1 present -> must have all 3 valid, else raise MailboxAuthError (never fallback).
    """
    source = os.environ if env is None else env
    root = source.get(ENV_ROOT)
    emp_id = source.get(ENV_ID)
    generation = source.get(ENV_GENERATION)

    if root is None and emp_id is None and generation is None:
        return {"role": "secretary"}

    if not isinstance(root, str) or not root or "\0" in root or not os.path.isabs(root):
        raise MailboxAuthError(f"Invalid or missing {ENV_ROOT}")
    if not isinstance(emp_id, str) or not _ADDRESS_RE.fullmatch(emp_id):
        raise MailboxAuthError(f"Invalid or missing {ENV_ID} (expected 64-char lowercase hex)")
    if not isinstance(generation, str) or not _GENERATION_RE.fullmatch(generation):
        raise MailboxAuthError(
            f"Invalid or missing {ENV_GENERATION} (expected 32-char lowercase hex)"
        )
    return {
        "role": "employee",
        "root": root,
        "id": emp_id,
        "generation": generation,
    }


def _verify_employee(
    state_dir: Path | str,
    state: dict[str, Any],
    caller: Mapping[str, Any],
    *,
    caller_cwd: str | Path | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Verify employee root, registration, generation, directory identity, cwd, and conversation."""
    expected_root = os.path.realpath(os.fspath(state_dir))
    actual_root = os.path.realpath(str(caller["root"]))
    if actual_root != expected_root:
        raise MailboxAuthError("AGY_SECRETARY_ROOT does not match state_dir")

    address = str(caller["id"])
    ep = state["endpoints"].get(address)
    if not isinstance(ep, dict):
        raise MailboxAuthError(f"Unknown employee endpoint: {address}")
    if ep.get("status") != "registered":
        raise MailboxAuthError(f"Employee endpoint is not registered (status={ep.get('status')!r})")
    if ep.get("generation") != caller["generation"]:
        raise MailboxAuthError("Employee generation mismatch")

    wt_path = ep.get("worktreePath")
    if not isinstance(wt_path, str) or not wt_path:
        raise MailboxAuthError("Endpoint missing worktreePath")
    try:
        current_identity = _directory_identity(wt_path)
    except MailboxError as exc:
        raise MailboxAuthError(f"Employee worktree directory unavailable: {exc}") from exc
    if current_identity != ep.get("directoryIdentity"):
        raise MailboxAuthError("Employee worktree directory identity changed (directory replaced)")

    cwd_str = os.getcwd() if caller_cwd is None else os.fspath(caller_cwd)
    try:
        same = os.path.samefile(cwd_str, wt_path)
    except OSError as exc:
        raise MailboxAuthError(f"Cannot verify caller cwd against worktreePath: {exc}") from exc
    if not same:
        raise MailboxAuthError("Caller cwd does not match registered worktreePath")

    bound_cid = ep.get("coordinatorConversationId")
    if bound_cid and conversation_id is not None and conversation_id != bound_cid:
        raise MailboxAuthError(
            "Caller conversation_id does not match bound coordinatorConversationId"
        )
    return ep


def _resolve_caller(
    state_dir: Path | str,
    state: dict[str, Any],
    *,
    caller_env: Mapping[str, str] | None = None,
    caller_cwd: str | Path | None = None,
    conversation_id: str | None = None,
) -> tuple[str, dict[str, Any] | None]:
    caller = detect_caller_env(caller_env)
    if caller["role"] == "secretary":
        return SECRETARY_ACTOR, None
    ep = _verify_employee(
        state_dir,
        state,
        caller,
        caller_cwd=caller_cwd,
        conversation_id=conversation_id,
    )
    return str(ep["address"]), ep


def _find_endpoint_by_ref(
    state: dict[str, Any],
    ref: str,
    *,
    require_registered: bool = False,
) -> dict[str, Any]:
    if not isinstance(ref, str) or not ref.strip():
        raise MailboxNotFoundError("Empty endpoint reference")
    endpoints = state["endpoints"]
    if _ADDRESS_RE.fullmatch(ref):
        ep = endpoints.get(ref)
        if not isinstance(ep, dict):
            raise MailboxNotFoundError(f"Endpoint not found: {ref}")
        if require_registered and ep.get("status") != "registered":
            raise MailboxError(f"Endpoint {ref} is not registered (status={ep.get('status')!r})")
        return ep

    matches = [ep for ep in endpoints.values() if isinstance(ep, dict) and ep.get("employeeId") == ref]
    if not matches:
        raise MailboxNotFoundError(f"No endpoint found for employeeId: {ref}")
    active = [ep for ep in matches if ep.get("status") == "registered"]
    if len(active) == 1:
        return active[0]
    if len(active) > 1:
        raise MailboxConflictError(f"Multiple registered endpoints match employeeId: {ref}")
    if require_registered:
        raise MailboxError(f"No registered endpoint for employeeId: {ref}")
    # Return most recently registered retired endpoint
    matches.sort(key=lambda e: str(e.get("registeredAt") or ""))
    return matches[-1]


def _return_pending_for_endpoint(
    state: dict[str, Any],
    address: str,
    generation: str,
    now_iso: str,
) -> list[dict[str, Any]]:
    returned: list[dict[str, Any]] = []
    messages = sorted(
        state["messages"].values(),
        key=lambda m: int(m.get("seq", 0)),
    )
    for msg in messages:
        if (
            msg.get("sender") == SECRETARY_ACTOR
            and msg.get("to") == address
            and msg.get("generation") == generation
            and msg.get("claimedAt") is None
            and msg.get("returnedAt") is None
        ):
            msg["returnedAt"] = now_iso
            returned.append(dict(msg))
    return returned


def register_endpoint(
    state_dir: Path | str,
    *,
    worktree_path: str | Path,
    agent: str = "antigravity",
    employee_id: str | None = None,
    rex_block_id: str | None = None,
    rex_session: str | None = None,
    replace_address: str | None = None,
) -> dict[str, Any]:
    """Register a worktree mailbox endpoint, optionally replacing an existing one at the same dir."""
    if not worktree_path or not isinstance(worktree_path, (str, os.PathLike)):
        raise MailboxError("worktree_path must be a valid path")
    wt_str = os.fspath(worktree_path)
    if "\0" in wt_str or not os.path.isdir(wt_str):
        raise MailboxError(f"worktree_path must be an existing directory: {wt_str}")
    real_wt = os.path.realpath(wt_str)
    dir_id = _directory_identity(real_wt)

    if replace_address is not None:
        if not isinstance(replace_address, str) or not _ADDRESS_RE.fullmatch(replace_address):
            raise MailboxError("replace_address must be a 64-char lowercase hex address")

    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        now = state_store.utc_now_iso()
        returned_messages: list[dict[str, Any]] = []

        conflicting_active: list[str] = []
        for addr, ep in state["endpoints"].items():
            if not isinstance(ep, dict) or ep.get("status") != "registered":
                continue
            same_dir = ep.get("directoryIdentity") == dir_id or ep.get("worktreePath") == real_wt
            if not same_dir and ep.get("worktreePath") and os.path.isdir(ep["worktreePath"]):
                try:
                    same_dir = os.path.samefile(ep["worktreePath"], real_wt)
                except OSError:
                    same_dir = False
            if same_dir:
                conflicting_active.append(addr)

        if replace_address is None:
            if conflicting_active:
                raise MailboxConflictError(
                    f"Worktree directory already has registered endpoint(s): {', '.join(conflicting_active)}"
                )
        else:
            old_ep = state["endpoints"].get(replace_address)
            if not isinstance(old_ep, dict) or old_ep.get("status") != "registered":
                raise MailboxNotFoundError(
                    f"replace_address is not a currently registered endpoint: {replace_address}"
                )
            if old_ep.get("directoryIdentity") != dir_id:
                raise MailboxConflictError(
                    "Directory identity changed (deleted/recreated); retire old endpoint before registering"
                )
            other_conflicts = [a for a in conflicting_active if a != replace_address]
            if other_conflicts:
                raise MailboxConflictError(
                    f"Conflicting registered endpoint(s) at directory: {', '.join(other_conflicts)}"
                )
            old_ep["status"] = "retired"
            old_ep["retiredAt"] = now
            old_ep["retireReason"] = "replaced"
            returned_messages = _return_pending_for_endpoint(
                state, replace_address, str(old_ep["generation"]), now
            )
            _bump_notify(state, replace_address)

        address = secrets.token_hex(32)
        generation = secrets.token_hex(16)
        if address in state["endpoints"]:
            raise MailboxConflictError("Duplicate generated endpoint address")
        if _directory_identity(real_wt) != dir_id:
            raise MailboxConflictError("Worktree directory changed during registration")

        ep_record: dict[str, Any] = {
            "address": address,
            "generation": generation,
            "worktreePath": real_wt,
            "directoryIdentity": dir_id,
            "agent": agent,
            "employeeId": employee_id,
            "rexBlockId": rex_block_id,
            "rexSession": rex_session,
            "coordinatorConversationId": None,
            "status": "registered",
            "registeredAt": now,
            "retiredAt": None,
            "retireReason": None,
        }
        state["endpoints"][address] = ep_record
        _save_mailbox_state(m_dir, state)
        if replace_address is not None:
            _write_notify_seq(m_dir, state)

        return {
            "endpoint": dict(ep_record),
            "env": {
                ENV_ROOT: os.path.realpath(os.fspath(state_dir)),
                ENV_ID: address,
                ENV_GENERATION: generation,
            },
            "returnedMessages": returned_messages,
        }


def update_endpoint_runtime(
    state_dir: Path | str,
    address: str,
    *,
    rex_block_id: str | None = None,
    rex_session: str | None = None,
    employee_id: str | None = None,
    coordinator_conversation_id: str | None = None,
) -> dict[str, Any]:
    """Update runtime metadata fields for a registered or existing endpoint."""
    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        ep = _find_endpoint_by_ref(state, address, require_registered=False)
        changed = False
        if rex_block_id is not None:
            ep["rexBlockId"] = rex_block_id
            changed = True
        if rex_session is not None:
            ep["rexSession"] = rex_session
            changed = True
        if employee_id is not None:
            ep["employeeId"] = employee_id
            changed = True
        if coordinator_conversation_id is not None:
            ep["coordinatorConversationId"] = coordinator_conversation_id
            changed = True
        if changed:
            _save_mailbox_state(m_dir, state)
        return dict(ep)


def bind_coordinator_conversation(
    state_dir: Path | str,
    address: str,
    generation: str,
    conversation_id: str,
) -> dict[str, Any]:
    """Atomically bind coordinatorConversationId if unset, or verify match if already bound."""
    if not isinstance(conversation_id, str) or not conversation_id.strip():
        raise MailboxError("conversation_id must be a non-empty string")
    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        ep = state["endpoints"].get(address)
        if not isinstance(ep, dict) or ep.get("status") != "registered":
            raise MailboxAuthError(f"Endpoint not registered: {address}")
        if ep.get("generation") != generation:
            raise MailboxAuthError("Generation mismatch")
        existing = ep.get("coordinatorConversationId")
        if not existing:
            ep["coordinatorConversationId"] = conversation_id
            _save_mailbox_state(m_dir, state)
            return {
                "bound": True,
                "isCoordinator": True,
                "coordinatorConversationId": conversation_id,
            }
        return {
            "bound": False,
            "isCoordinator": conversation_id == existing,
            "coordinatorConversationId": existing,
        }


def retire_endpoint(
    state_dir: Path | str,
    address_or_emp_id: str,
    *,
    reason: str = "retired",
) -> dict[str, Any]:
    """Retire an endpoint by 64-hex address or employeeId, returning unclaimed mail and bumping notify.seq."""
    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        ep = _find_endpoint_by_ref(state, address_or_emp_id, require_registered=False)
        if ep.get("status") == "retired":
            return {
                "endpoint": dict(ep),
                "returnedMessages": [],
                "alreadyRetired": True,
            }
        now = state_store.utc_now_iso()
        ep["status"] = "retired"
        ep["retiredAt"] = now
        ep["retireReason"] = reason
        returned = _return_pending_for_endpoint(
            state, str(ep["address"]), str(ep["generation"]), now
        )
        _bump_notify(state, str(ep["address"]))
        _save_mailbox_state(m_dir, state)
        _write_notify_seq(m_dir, state)
        return {
            "endpoint": dict(ep),
            "returnedMessages": returned,
            "alreadyRetired": False,
        }


def list_endpoints(
    state_dir: Path | str,
    *,
    include_retired: bool = False,
) -> list[dict[str, Any]]:
    """List registered (and optionally retired) endpoints."""
    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        result: list[dict[str, Any]] = []
        for ep in state["endpoints"].values():
            if not isinstance(ep, dict):
                continue
            if not include_retired and ep.get("status") != "registered":
                continue
            result.append(dict(ep))
        result.sort(key=lambda e: str(e.get("registeredAt") or ""))
        return result


def _message_payload_tuple(
    sender: str,
    to: str,
    generation: str,
    task: str,
    text: str,
    grants: dict[str, bool],
) -> tuple[Any, ...]:
    return (
        sender,
        to,
        generation,
        task,
        text,
        tuple((k, grants[k]) for k in GRANT_KEYS),
    )


def _record_payload_tuple(msg: Mapping[str, Any]) -> tuple[Any, ...]:
    norm_grants = normalize_grants(msg.get("grants"))
    return _message_payload_tuple(
        str(msg.get("sender")),
        str(msg.get("to")),
        str(msg.get("generation")),
        str(msg.get("task")),
        str(msg.get("text")),
        norm_grants,
    )


def send_message(
    state_dir: Path | str,
    *,
    to: str,
    text: str,
    task: str = "custom",
    grants: Mapping[str, Any] | None = None,
    meta: Mapping[str, Any] | None = None,
    idempotency_key: str | None = None,
    caller_env: Mapping[str, str] | None = None,
    caller_cwd: str | Path | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Send a message with strict identity, grant validation, and explicit/implicit idempotency."""
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_MESSAGE_LENGTH or "\0" in text:
        raise MailboxError(
            f"Message text must be non-empty string <= {MAX_MESSAGE_LENGTH} chars without NUL"
        )
    if not isinstance(task, str) or not task.strip():
        raise MailboxError("task must be a non-empty string")
    norm_grants = normalize_grants(grants)
    if meta is not None and not isinstance(meta, Mapping):
        raise MailboxError("meta must be a mapping or None")
    if idempotency_key is not None:
        if not isinstance(idempotency_key, str) or not idempotency_key.strip():
            raise MailboxError("idempotency_key must be a non-empty string")

    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        sender, caller_ep = _resolve_caller(
            state_dir,
            state,
            caller_env=caller_env,
            caller_cwd=caller_cwd,
            conversation_id=conversation_id,
        )

        if sender != SECRETARY_ACTOR:
            if to != SECRETARY_ACTOR:
                raise MailboxAuthError("Employees can only send messages to 'secretary'")
            if any(norm_grants.values()):
                raise MailboxAuthError("Employees cannot send messages with any grants enabled")
            assert caller_ep is not None
            resolved_to = SECRETARY_ACTOR
            generation = str(caller_ep["generation"])
        else:
            if to == SECRETARY_ACTOR:
                raise MailboxError("Secretary cannot send mail to itself")
            target_ep = _find_endpoint_by_ref(state, to, require_registered=True)
            resolved_to = str(target_ep["address"])
            generation = str(target_ep["generation"])

        want_tuple = _message_payload_tuple(sender, resolved_to, generation, task, text, norm_grants)

        if idempotency_key is not None:
            for existing in state["messages"].values():
                if (
                    existing.get("idempotencyKey") == idempotency_key
                    and existing.get("sender") == sender
                    and existing.get("to") == resolved_to
                ):
                    if _record_payload_tuple(existing) == want_tuple:
                        return {"message": dict(existing), "deduplicated": True}
                    raise MailboxConflictError(
                        f"idempotency_key {idempotency_key!r} already used with a different payload"
                    )
        else:
            for existing in state["messages"].values():
                if (
                    existing.get("claimedAt") is None
                    and existing.get("returnedAt") is None
                    and _record_payload_tuple(existing) == want_tuple
                ):
                    return {"message": dict(existing), "deduplicated": True}

        seq = int(state["nextSeq"])
        state["nextSeq"] = seq + 1
        msg_id = f"M-{seq:06d}-{secrets.token_hex(4)}"
        now = state_store.utc_now_iso()
        msg: dict[str, Any] = {
            "id": msg_id,
            "seq": seq,
            "sender": sender,
            "to": resolved_to,
            "generation": generation,
            "task": task,
            "text": text,
            "grants": dict(norm_grants),
            "meta": dict(meta) if meta is not None else {},
            "idempotencyKey": idempotency_key,
            "createdAt": now,
            "notifiedAt": None,
            "claimedAt": None,
            "returnedAt": None,
        }
        state["messages"][msg_id] = msg
        _bump_notify(state, resolved_to)
        _save_mailbox_state(m_dir, state)
        _write_notify_seq(m_dir, state)
        return {"message": dict(msg), "deduplicated": False}


def _pending_for_actor(
    state: dict[str, Any],
    actor: str,
    ep: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    pending: list[dict[str, Any]] = []
    for msg in state["messages"].values():
        if msg.get("to") != actor:
            continue
        if msg.get("claimedAt") is not None or msg.get("returnedAt") is not None:
            continue
        if actor != SECRETARY_ACTOR:
            if not isinstance(ep, dict) or ep.get("status") != "registered":
                continue
            if msg.get("sender") != SECRETARY_ACTOR:
                continue
            if msg.get("generation") != ep.get("generation"):
                continue
        else:
            sender = msg.get("sender")
            if not isinstance(sender, str) or sender not in state["endpoints"]:
                continue
        pending.append(msg)
    pending.sort(key=lambda m: int(m.get("seq", 0)))
    return pending


def wake_mailbox(
    state_dir: Path | str,
    *,
    actor: str | None = None,
    caller_env: Mapping[str, str] | None = None,
    caller_cwd: str | Path | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Mark unnotified pending messages as notified; returns counts only (never message text)."""
    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        caller = detect_caller_env(caller_env)
        if caller["role"] == "employee":
            if actor is not None and actor != caller["id"]:
                raise MailboxAuthError("Employee cannot wake another actor's mailbox")
            ep = _verify_employee(
                state_dir,
                state,
                caller,
                caller_cwd=caller_cwd,
                conversation_id=conversation_id,
            )
            target_actor = str(ep["address"])
            target_ep: dict[str, Any] | None = ep
            endpoint_status = str(ep["status"])
        else:
            if actor is None or actor == SECRETARY_ACTOR:
                target_actor = SECRETARY_ACTOR
                target_ep = None
                endpoint_status = "active"
            else:
                target_ep = _find_endpoint_by_ref(state, actor, require_registered=False)
                target_actor = str(target_ep["address"])
                endpoint_status = str(target_ep["status"])

        pending = _pending_for_actor(state, target_actor, target_ep)
        unnotified = [m for m in pending if m.get("notifiedAt") is None]
        if unnotified:
            now = state_store.utc_now_iso()
            for msg in unnotified:
                msg["notifiedAt"] = now
            _save_mailbox_state(m_dir, state)

        return {
            "wake": bool(unnotified),
            "newlyNotifiedCount": len(unnotified),
            "pendingCount": len(pending),
            "actor": target_actor,
            "endpointStatus": endpoint_status,
        }


def claim_messages(
    state_dir: Path | str,
    *,
    caller_env: Mapping[str, str] | None = None,
    caller_cwd: str | Path | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Atomically claim all pending messages for the verified caller, sorted by seq ascending."""
    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        actor, ep = _resolve_caller(
            state_dir,
            state,
            caller_env=caller_env,
            caller_cwd=caller_cwd,
            conversation_id=conversation_id,
        )
        pending = _pending_for_actor(state, actor, ep)
        if not pending:
            return {"actor": actor, "messages": [], "count": 0}

        now = state_store.utc_now_iso()
        claimed: list[dict[str, Any]] = []
        for msg in pending:
            msg["claimedAt"] = now
            if msg.get("notifiedAt") is None:
                msg["notifiedAt"] = now
            if actor != SECRETARY_ACTOR and isinstance(ep, dict):
                meta = msg.get("meta")
                if isinstance(meta, dict):
                    raw_emp_id = meta.get("employeeId")
                    if (
                        raw_emp_id is not None
                        and not isinstance(raw_emp_id, (bool, dict, list))
                        and str(raw_emp_id).strip()
                    ):
                        ep["employeeId"] = str(raw_emp_id).strip()
            claimed.append(dict(msg))
        _bump_notify(state, actor)
        _save_mailbox_state(m_dir, state)
        _write_notify_seq(m_dir, state)
        return {"actor": actor, "messages": claimed, "count": len(claimed)}


def list_inbox(
    state_dir: Path | str,
    *,
    with_actor: str | None = None,
    include_claimed: bool = True,
    limit: int = 50,
    caller_env: Mapping[str, str] | None = None,
    caller_cwd: str | Path | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """Read-only inbox/history query. Never exposes active grants; hides returned mail from recipients."""
    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        actor, ep = _resolve_caller(
            state_dir,
            state,
            caller_env=caller_env,
            caller_cwd=caller_cwd,
            conversation_id=conversation_id,
        )

        matched: list[dict[str, Any]] = []
        if actor == SECRETARY_ACTOR:
            if with_actor is not None:
                peer_ep = _find_endpoint_by_ref(state, with_actor, require_registered=False)
                peer_addr = str(peer_ep["address"])
                for msg in state["messages"].values():
                    pair = (msg.get("sender"), msg.get("to"))
                    if pair not in ((SECRETARY_ACTOR, peer_addr), (peer_addr, SECRETARY_ACTOR)):
                        continue
                    if msg.get("returnedAt") is not None:
                        continue
                    if not include_claimed and msg.get("claimedAt") is not None:
                        continue
                    matched.append(msg)
            else:
                for msg in state["messages"].values():
                    if msg.get("to") != SECRETARY_ACTOR:
                        continue
                    if msg.get("returnedAt") is not None:
                        continue
                    if not include_claimed and msg.get("claimedAt") is not None:
                        continue
                    matched.append(msg)
        else:
            assert ep is not None
            if with_actor is not None and with_actor != SECRETARY_ACTOR:
                raise MailboxAuthError("Employees can only inspect inbox with 'secretary'")
            for msg in state["messages"].values():
                if msg.get("to") != actor:
                    continue
                if msg.get("generation") != ep.get("generation"):
                    continue
                if msg.get("returnedAt") is not None:
                    continue
                if not include_claimed and msg.get("claimedAt") is not None:
                    continue
                matched.append(msg)

        matched.sort(key=lambda m: int(m.get("seq", 0)))
        if limit is not None and limit >= 0:
            matched = matched[-limit:] if limit > 0 else []

        sanitized: list[dict[str, Any]] = []
        for msg in matched:
            sanitized.append(
                {
                    "id": msg["id"],
                    "seq": msg["seq"],
                    "sender": msg["sender"],
                    "to": msg["to"],
                    "generation": msg["generation"],
                    "task": msg.get("task"),
                    "text": msg["text"],
                    "grants": None,
                    "historicalOnly": True,
                    "createdAt": msg.get("createdAt"),
                    "notifiedAt": msg.get("notifiedAt"),
                    "claimedAt": msg.get("claimedAt"),
                    "returnedAt": msg.get("returnedAt"),
                }
            )
        return {"actor": actor, "messages": sanitized, "count": len(sanitized)}


def is_watcher_active(state_dir: Path | str, actor: str) -> dict[str, Any]:
    """Probe watchers/<actor>.lock non-blockingly to detect an active watcher process."""
    m_dir = Path(state_dir) / "mailbox"
    w_dir = m_dir / _WATCHERS_DIRNAME
    lock_name = _watcher_lock_filename(actor)
    lock_path = w_dir / lock_name
    if not os.path.lexists(lock_path):
        return {"active": False, "actor": actor, "lockPath": str(lock_path), "metadata": None}

    flags = os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        fd = os.open(str(lock_path), flags)
    except FileNotFoundError:
        return {"active": False, "actor": actor, "lockPath": str(lock_path), "metadata": None}
    except OSError as exc:
        raise MailboxError(f"Unsafe or unreadable watcher lock {lock_path}: {exc}") from exc

    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid():
            raise MailboxError(f"Invalid watcher lock file: {lock_path}")
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            # Active watcher holds the lock; read its metadata.
            metadata: dict[str, Any] | None = None
            try:
                os.lseek(fd, 0, os.SEEK_SET)
                raw = os.read(fd, 8192).decode("utf-8", errors="replace").strip()
                if raw:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        metadata = parsed
            except (OSError, json.JSONDecodeError):
                metadata = None
            return {
                "active": True,
                "actor": actor,
                "lockPath": str(lock_path),
                "metadata": metadata,
            }
        else:
            fcntl.flock(fd, fcntl.LOCK_UN)
            return {
                "active": False,
                "actor": actor,
                "lockPath": str(lock_path),
                "metadata": None,
            }
    finally:
        os.close(fd)


def summarize_mailbox(state_dir: Path | str) -> dict[str, Any]:
    """Read-only summary for brief/radar (counts and watcher liveness only; zero message text)."""
    m_dir = Path(state_dir) / "mailbox"
    if not os.path.lexists(m_dir) or not os.path.lexists(m_dir / _MAILBOX_FILENAME):
        sec_watcher = is_watcher_active(state_dir, SECRETARY_ACTOR)
        return {
            "registeredCount": 0,
            "secretaryPendingCount": 0,
            "secretaryWatcher": sec_watcher,
            "endpoints": [],
        }

    with _mailbox_lock(state_dir) as locked_dir:
        state = _load_mailbox_state(locked_dir)
        sec_pending = len(_pending_for_actor(state, SECRETARY_ACTOR, None))
        sec_watcher = is_watcher_active(state_dir, SECRETARY_ACTOR)
        ep_summaries: list[dict[str, Any]] = []
        for ep in state["endpoints"].values():
            if not isinstance(ep, dict) or ep.get("status") != "registered":
                continue
            addr = str(ep["address"])
            ep_pending = len(_pending_for_actor(state, addr, ep))
            watcher = is_watcher_active(state_dir, addr)
            ep_summaries.append(
                {
                    "address": addr,
                    "employeeId": ep.get("employeeId"),
                    "worktreePath": ep.get("worktreePath"),
                    "agent": ep.get("agent"),
                    "status": ep.get("status"),
                    "pendingCount": ep_pending,
                    "watcherActive": watcher["active"],
                    "rexBlockId": ep.get("rexBlockId"),
                    "rexSession": ep.get("rexSession"),
                    "coordinatorConversationId": ep.get("coordinatorConversationId"),
                }
            )
        ep_summaries.sort(key=lambda e: str(e.get("employeeId") or e.get("address") or ""))
        return {
            "registeredCount": len(ep_summaries),
            "secretaryPendingCount": sec_pending,
            "secretaryWatcher": sec_watcher,
            "endpoints": ep_summaries,
        }


def _check_watch_state(
    state_dir: Path | str,
    caller: Mapping[str, Any],
    *,
    caller_cwd: str | Path | None = None,
    conversation_id: str | None = None,
) -> tuple[dict[str, Any] | None, int]:
    """Under .mailbox.lock, check for retirement, new mail, or unclaimed mail.

    Returns (immediate_result_or_None, current_notify_seq).
    """
    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        notify_seq = int(state.get("notifySeq", 0))
        if caller["role"] == "employee":
            expected_root = os.path.realpath(os.fspath(state_dir))
            actual_root = os.path.realpath(str(caller["root"]))
            if actual_root != expected_root:
                raise MailboxAuthError("AGY_SECRETARY_ROOT does not match state_dir")
            ep = state["endpoints"].get(str(caller["id"]))
            if (
                not isinstance(ep, dict)
                or ep.get("status") != "registered"
                or ep.get("generation") != caller["generation"]
            ):
                return {"ok": True, "status": "endpoint_retired"}, notify_seq
            ep = _verify_employee(
                state_dir,
                state,
                caller,
                caller_cwd=caller_cwd,
                conversation_id=conversation_id,
            )
            actor = str(ep["address"])
        else:
            actor = SECRETARY_ACTOR
            ep = None

        pending = _pending_for_actor(state, actor, ep)
        unnotified = [m for m in pending if m.get("notifiedAt") is None]
        if unnotified:
            now = state_store.utc_now_iso()
            for msg in unnotified:
                msg["notifiedAt"] = now
            _save_mailbox_state(m_dir, state)
            return (
                {
                    "ok": True,
                    "status": "mail_arrived",
                    "pendingCount": len(pending),
                    "newlyNotifiedCount": len(unnotified),
                },
                notify_seq,
            )
        if pending:
            return (
                {
                    "ok": True,
                    "status": "pending_unclaimed",
                    "pendingCount": len(pending),
                },
                notify_seq,
            )
        return None, notify_seq


def watch_mailbox(
    state_dir: Path | str,
    *,
    timeout_seconds: float | None = None,
    poll_interval: float = 1.0,
    caller_env: Mapping[str, str] | None = None,
    caller_cwd: str | Path | None = None,
    conversation_id: str | None = None,
) -> dict[str, Any]:
    """One-shot blocking mailbox watcher with singleton lock and kqueue/poll wakeup.

    Never returns message text, summaries, or sender free text.
    """
    caller = detect_caller_env(caller_env)
    poll_interval = max(0.05, float(poll_interval))

    # Validate caller identity & check for early retirement before acquiring watcher lock.
    with _mailbox_lock(state_dir) as m_dir:
        state = _load_mailbox_state(m_dir)
        if caller["role"] == "employee":
            expected_root = os.path.realpath(os.fspath(state_dir))
            actual_root = os.path.realpath(str(caller["root"]))
            if actual_root != expected_root:
                raise MailboxAuthError("AGY_SECRETARY_ROOT does not match state_dir")
            ep = state["endpoints"].get(str(caller["id"]))
            if (
                not isinstance(ep, dict)
                or ep.get("status") != "registered"
                or ep.get("generation") != caller["generation"]
            ):
                return {"ok": True, "status": "endpoint_retired"}
            _verify_employee(
                state_dir,
                state,
                caller,
                caller_cwd=caller_cwd,
                conversation_id=conversation_id,
            )
            actor = str(ep["address"])
        else:
            actor = SECRETARY_ACTOR

    lock_path = _watcher_lock_path(state_dir, actor)
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0)
    try:
        lock_fd = os.open(str(lock_path), flags, 0o600)
    except OSError as exc:
        raise MailboxError(f"Failed to open watcher lock {lock_path}: {exc}") from exc

    locked = False
    kq = None
    dir_fd = -1
    try:
        info = os.fstat(lock_fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
            raise MailboxError(f"Invalid watcher lock file: {lock_path}")
        if stat.S_IMODE(info.st_mode) != 0o600:
            os.fchmod(lock_fd, 0o600)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            locked = True
        except OSError as exc:
            if exc.errno in (errno.EACCES, errno.EAGAIN):
                return {"ok": True, "status": "already_watching"}
            raise

        meta_bytes = (
            json.dumps(
                {
                    "pid": os.getpid(),
                    "actor": actor,
                    "conversationId": conversation_id,
                    "startedAt": state_store.utc_now_iso(),
                },
                sort_keys=True,
            )
            + "\n"
        ).encode("utf-8")
        os.lseek(lock_fd, 0, os.SEEK_SET)
        os.ftruncate(lock_fd, 0)
        os.write(lock_fd, meta_bytes)
        os.fsync(lock_fd)

        # Register kqueue watcher on mailbox/ directory BEFORE the pre-sleep check
        # so any write racing with the pre-sleep check is never missed.
        m_dir_path = mailbox_dir(state_dir)
        if hasattr(select, "kqueue"):
            open_flags = os.O_RDONLY | getattr(os, "O_EVTONLY", 0)
            dir_fd = os.open(str(m_dir_path), open_flags)
            kq = select.kqueue()
            ev = select.kevent(
                dir_fd,
                filter=select.KQ_FILTER_VNODE,
                flags=select.KQ_EV_ADD | select.KQ_EV_CLEAR,
                fflags=select.KQ_NOTE_WRITE | select.KQ_NOTE_RENAME | select.KQ_NOTE_ATTRIB,
            )
            kq.control([ev], 0, 0)

        # Pre-sleep check
        immediate, last_notify_seq = _check_watch_state(
            state_dir,
            caller,
            caller_cwd=caller_cwd,
            conversation_id=conversation_id,
        )
        if immediate is not None:
            return immediate

        deadline = None if timeout_seconds is None else (time.monotonic() + float(timeout_seconds))

        while True:
            if deadline is not None:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return {"ok": True, "status": "timeout", "pendingCount": 0}
                wait_time = min(poll_interval, remaining)
            else:
                wait_time = poll_interval

            if kq is not None:
                try:
                    kq.control(None, 1, wait_time)
                except InterruptedError:
                    continue
            else:
                time.sleep(wait_time)

            notify = read_notify_seq(state_dir)
            cur_seq = int(notify["seq"]) if isinstance(notify, dict) else 0
            if cur_seq != last_notify_seq or notify is None:
                res, last_notify_seq = _check_watch_state(
                    state_dir,
                    caller,
                    caller_cwd=caller_cwd,
                    conversation_id=conversation_id,
                )
                if res is not None:
                    return res
    finally:
        if kq is not None:
            try:
                kq.close()
            except OSError:
                pass
        if dir_fd >= 0:
            try:
                os.close(dir_fd)
            except OSError:
                pass
        if locked:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(lock_fd)
