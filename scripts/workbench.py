"""Private secretary workbench storage (v3). Only explicit init can create a ledger."""
from __future__ import annotations

from collections.abc import Iterable, Mapping
from contextlib import ExitStack, contextmanager, suppress
import fcntl
import json
import math
import os
import re
import secrets
import stat
import sys
import time
from typing import Any, Callable

from layout import ENV_GENERATION, ENV_ID, ENV_ROOT, FIXED_DIRS, PR_INDEX, SCHEMA_VERSION


_CONFIG = "workbench.json"
_LEDGER = "ledger.json"
_STALE = "views.stale"
_WATCHERS = "watchers"
_MAPS = {"projects": dict, "prs": dict, "trees": dict, "messages": dict}
_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")


class _Legacy(ValueError):
    """A recognized pre-v3 config; never inspect or modify its state."""


class _SessionDenied(PermissionError):
    """Secretary session mismatch; propagates past _directory's OSError handler."""


def check_secretary_session(state: Mapping[str, Any], conversation_id: str | None = None) -> None:
    """Require an active matching secretarySession when an AGY conversation id is present."""
    cid = os.environ.get("ANTIGRAVITY_CONVERSATION_ID") if conversation_id is None else conversation_id
    if not isinstance(cid, str) or not cid.strip():
        return
    session = state.get("secretarySession")
    if not isinstance(session, dict) or session.get("conversationId") != cid:
        raise _SessionDenied("Secretary session is inactive or superseded by another conversation")


def check_env_is_employee(env: Mapping[str, str] | None = None) -> bool:
    source = os.environ if env is None else env
    return any(name in source for name in (ENV_ROOT, ENV_ID, ENV_GENERATION))


def is_tree_registered(tree: Any) -> bool:
    return isinstance(tree, dict) and tree.get("status") == "registered"


def is_message_deliverable(msg: Any) -> bool:
    return isinstance(msg, dict) and msg.get("claimedAt") is None and msg.get("returnedAt") is None


def _validate_secretary_session(session: Any) -> None:
    if session is None:
        return
    if not isinstance(session, dict) or set(session) != {"conversationId", "generation", "activatedAt"}:
        raise ValueError("Invalid secretarySession")
    cid, gen, ts = session["conversationId"], session["generation"], session["activatedAt"]
    if not isinstance(cid, str) or not cid.strip() or "\0" in cid:
        raise ValueError("Invalid secretarySession.conversationId")
    if not isinstance(gen, str) or _HEX32.fullmatch(gen) is None:
        raise ValueError("Invalid secretarySession.generation")
    if type(ts) not in (int, float) or not math.isfinite(ts):
        raise ValueError("Invalid secretarySession.activatedAt")


def _validate_secretary_paused(paused: Any) -> None:
    if paused is None:
        return
    if not isinstance(paused, dict) or set(paused) != {"conversationId", "pausedAt"}:
        raise ValueError("Invalid secretaryPaused")
    cid, ts = paused["conversationId"], paused["pausedAt"]
    if not isinstance(cid, str) or not cid.strip() or "\0" in cid:
        raise ValueError("Invalid secretaryPaused.conversationId")
    if type(ts) not in (int, float) or not math.isfinite(ts):
        raise ValueError("Invalid secretaryPaused.pausedAt")


def _validate_watcher_identity(actor: str, generation: str) -> str:
    if not isinstance(actor, str) or (actor != "secretary" and _HEX64.fullmatch(actor) is None):
        raise ValueError("Expected actor 'secretary' or a 64-char lowercase hex employee id")
    if not isinstance(generation, str) or _HEX32.fullmatch(generation) is None:
        raise ValueError("Expected a 32-char lowercase hex generation")
    return f"{actor}-{generation}.lock"


def _absolute(path: str) -> str:
    if not isinstance(path, str) or not os.path.isabs(path) or "\0" in path:
        raise ValueError("Expected an absolute path")
    return path

def _component(name: str) -> None:
    if not isinstance(name, str) or name in ("", ".", "..") or "/" in name or "\0" in name:
        raise ValueError("Expected a single path component")

def _exists(parent: int, name: str) -> bool:
    try:
        os.stat(name, dir_fd=parent, follow_symlinks=False)
        return True
    except FileNotFoundError:
        return False

def _private(info: os.stat_result, mode: int) -> None:
    if info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode:
        raise ValueError(f"Expected owned private workbench data (mode {mode:o})")


@contextmanager
def _child(parent: int, name: str, *, create=False, private=True):
    if create:
        try:
            os.mkdir(name, 0o700, dir_fd=parent)
            os.fsync(parent)
        except FileExistsError:
            pass
    fd = os.open(name, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY, dir_fd=parent)
    try:
        if private:
            _private(os.fstat(fd), 0o700)
        yield fd
    finally:
        os.close(fd)


def private_dir(fd: int, name: str):
    """Open one existing, owned mode-700 child directory as a context manager."""
    _component(name)
    return _child(fd, name)


def _reject_git(fd: int) -> None:
    if _exists(fd, ".git") or all(_exists(fd, p) for p in ("HEAD", "objects", "refs")):
        raise ValueError("Workbench must be outside Git repositories")


@contextmanager
def _directory(path: str, *, desk=False):
    """Anchor subsequent operations to descriptors, not re-resolved path names."""
    if ".." in _absolute(path).split("/"):
        raise ValueError("Parent traversal is not allowed")
    parts = os.path.normpath(path).strip("/").split("/")
    # Darwin's system aliases are common in tempfile paths. Still use NOFOLLOW
    # for every user-controlled component, including the workbench itself.
    if sys.platform == "darwin" and parts[0] in ("tmp", "var"):
        parts.insert(0, "private")
    try:
        with ExitStack() as stack:
            fd = os.open("/", os.O_DIRECTORY | os.O_RDONLY)
            stack.callback(os.close, fd)
            for name in parts:
                _component(name)
                if desk:
                    _reject_git(fd)
                fd = stack.enter_context(_child(fd, name, private=False))
            if desk:
                _reject_git(fd)
                if os.fstat(fd).st_uid != os.geteuid():
                    raise ValueError("Workbench must be owned by the current user")
            yield fd, "/" + "/".join(parts)
    except _SessionDenied:
        raise
    except OSError as exc:
        raise ValueError(f"Unsafe or inaccessible workbench data: {exc}") from exc


def _regular(info: os.stat_result) -> None:
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid():
        raise ValueError("Expected an owned regular workbench file with exactly one link")


def _publish(parent: int, name: str, data: bytes, *, replace=True) -> None:
    if _exists(parent, name):
        if not replace:
            raise ValueError(f"Refusing to overwrite {name}")
        _regular(os.stat(name, dir_fd=parent, follow_symlinks=False))
    tmp = f".tmp-{secrets.token_hex(16)}"
    fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=parent)
    try:
        with os.fdopen(fd, "wb") as out:
            out.write(data)
            out.flush()
            os.fsync(fd)
        if replace:
            os.replace(tmp, name, src_dir_fd=parent, dst_dir_fd=parent)
        else:
            # Atomic no-clobber publication for initialization.
            os.link(tmp, name, src_dir_fd=parent, dst_dir_fd=parent, follow_symlinks=False)
            os.unlink(tmp, dir_fd=parent)
    except BaseException:
        if _exists(parent, tmp):
            os.unlink(tmp, dir_fd=parent)
        raise
    os.fsync(parent)


def publish_bytes(parent_fd: int, name: str, data: bytes, replace: bool = True) -> None:
    """Atomically publish one mode-600 document under a trusted directory fd."""
    _component(name)
    _publish(parent_fd, name, data, replace=replace)


def _encode(data: Any) -> bytes:
    try:
        return (json.dumps(data, allow_nan=False, ensure_ascii=False) + "\n").encode("utf-8")
    except (TypeError, RecursionError) as exc:
        raise ValueError("Invalid JSON value") from exc

def _object(pairs: list) -> dict:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate JSON key")
    return result

def _read_file(parent: int, name: str) -> tuple[bytes, os.stat_result]:
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent)
    try:
        info = os.fstat(fd)
        _regular(info)
        with os.fdopen(fd, "rb", closefd=False) as file:
            return file.read(), info
    finally:
        os.close(fd)

def read_bytes(parent_fd: int, name: str) -> bytes:
    _component(name)
    return _read_file(parent_fd, name)[0]


def _read(parent: int, name: str) -> tuple[dict, bytes]:
    raw, info = _read_file(parent, name)
    try:
        data = json.loads(raw.decode("utf-8"), object_pairs_hook=_object)
        encoded = _encode(data)  # Reject nonfinite numbers, overflow and lone surrogates.
    except (ValueError, RecursionError) as exc:
        raise ValueError(f"Corrupt {name}") from exc
    if not isinstance(data, dict) or type(data.get("schemaVersion")) is not int:
        raise ValueError(f"Invalid {name} schema")
    if name == _CONFIG and data["schemaVersion"] in (1, 2):
        raise _Legacy("Legacy workbench; create a new workbench in a different empty directory")
    if data["schemaVersion"] != SCHEMA_VERSION:
        raise ValueError(f"Unsupported {name} schema version: found {data['schemaVersion']}, expected {SCHEMA_VERSION}")
    _private(info, 0o600)
    return data, encoded


def _validate_messages(messages: dict) -> None:
    for key, msg in messages.items():
        for req_str in ("id", "sender", "to", "generation", "text"):
            val = msg.get(req_str)
            if not isinstance(val, str) or not val.strip() or "\0" in val:
                raise ValueError(f"Invalid ledger message field: {req_str}")
        if msg["id"] != key:
            raise ValueError("Invalid ledger message: key does not match id")
        seq = msg.get("seq")
        if type(seq) is not int or seq < 1:
            raise ValueError("Invalid ledger message field: seq")
        if type(msg.get("createdAt")) not in (int, float):
            raise ValueError("Invalid ledger message field: createdAt")
        for opt_nullable_str in ("idempotencyKey",):
            if opt_nullable_str in msg:
                val = msg[opt_nullable_str]
                if val is not None and (not isinstance(val, str) or "\0" in val):
                    raise ValueError(f"Invalid ledger message field: {opt_nullable_str}")
        for ts_field in ("notifiedAt", "claimedAt", "returnedAt"):
            if ts_field in msg:
                val = msg[ts_field]
                if val is not None and type(val) not in (int, float):
                    raise ValueError(f"Invalid ledger message field: {ts_field}")


def _validate_ledger(state: dict) -> None:
    if type(state.get("schemaVersion")) is not int or state["schemaVersion"] != SCHEMA_VERSION:
        raise ValueError(f"Invalid ledger version: found {state.get('schemaVersion')!r}, expected {SCHEMA_VERSION}")
    for field, record_type in _MAPS.items():
        records = state.get(field)
        if not isinstance(records, dict) or not all(
            isinstance(k, str) and k and isinstance(v, record_type) for k, v in records.items()
        ):
            raise ValueError(f"Invalid ledger field: {field}")
    _validate_messages(state["messages"])
    if "secretarySession" not in state:
        raise ValueError("Missing ledger field: secretarySession")
    _validate_secretary_session(state["secretarySession"])
    _validate_secretary_paused(state.get("secretaryPaused"))


def _snapshot(sec: int) -> tuple[dict, dict, bytes]:
    cfg, _ = _read(sec, _CONFIG)
    _private(os.fstat(sec), 0o700)
    roots = cfg.get("roots")
    if (not isinstance(roots, list) or any(os.path.normpath(_absolute(p)) != p for p in roots)
            or len(set(roots)) != len(roots)):
        raise ValueError("Invalid workbench roots")
    with _child(sec, "state") as folder:
        state, encoded = _read(folder, _LEDGER)
    _validate_ledger(state)
    return cfg, state, encoded


@contextmanager
def _locked(root: str, *, write=False):
    # The existing directory inode is stable across config/ledger replacements.
    # Read-only probe needs no lock file and creates nothing on a missing desk.
    with _directory(root, desk=True) as (fd, _):
        fcntl.flock(fd, fcntl.LOCK_EX if write else fcntl.LOCK_SH)
        yield fd


@contextmanager
def inspect_desk(root: str):
    """Hold one shared desk lock and inspect status plus optional config/state."""
    with _locked(root) as desk:
        if not _exists(desk, ".secretary"):
            yield "missing", desk, None, None
            return
        with _child(desk, ".secretary", private=False) as sec:
            try:
                cfg, state, _ = _snapshot(sec)
            except _Legacy:
                yield "legacy", desk, None, None
                return
        yield "ready", desk, cfg, state


def probe(root: str) -> str:
    with inspect_desk(root) as (status, _, _, _):
        return status


def _code_dir(path: str) -> str:
    if not os.path.isdir(_absolute(path)):
        raise ValueError(f"Not a code directory: {path}")
    return os.path.realpath(path)


def init(root: str, roots: list[str] | None = None, *, activate_conversation_id: str | None = None) -> dict:
    """Initialize an empty desk. An existing v3 desk is a read-only no-op."""
    if roots is None:
        roots = []
    if not isinstance(roots, list):
        raise ValueError("Expected a list of code directories")
    if activate_conversation_id is not None and (
        not isinstance(activate_conversation_id, str)
        or not activate_conversation_id.strip()
        or activate_conversation_id != activate_conversation_id.strip()
        or "\0" in activate_conversation_id
    ):
        raise ValueError("Invalid activate_conversation_id")
    with _locked(root, write=True) as desk:
        if _exists(desk, ".secretary"):
            with _child(desk, ".secretary", private=False) as sec:
                current, _, _ = _snapshot(sec)
                return current
        if set(os.listdir(desk)) - {".DS_Store"}:
            raise ValueError("Initialize in an empty dedicated directory")
        cfg = {"schemaVersion": SCHEMA_VERSION, "roots": list(dict.fromkeys(map(_code_dir, roots)))}
        encoded = _encode(cfg)
        for name in (".secretary", *FIXED_DIRS):
            os.mkdir(name, 0o700, dir_fd=desk)
        os.fsync(desk)
        with _child(desk, ".secretary") as sec:
            session = (
                {
                    "conversationId": activate_conversation_id,
                    "generation": secrets.token_hex(16),
                    "activatedAt": time.time(),
                }
                if activate_conversation_id is not None
                else None
            )
            empty = {"schemaVersion": SCHEMA_VERSION, **{k: {} for k in _MAPS}, "secretarySession": session}
            with _child(sec, "state", create=True) as folder:
                _publish(folder, _LEDGER, _encode(empty), replace=False)
            with _child(sec, _WATCHERS, create=True):
                pass
            publish_views(desk, cfg, empty, initial=True)
            _publish(sec, _CONFIG, encoded, replace=False)
            return cfg


@contextmanager
def _ready(root: str, *, write=False):
    with _locked(root, write=write) as desk, _child(desk, ".secretary", private=False) as sec:
        yield desk, sec, *_snapshot(sec)


@contextmanager
def documents(root: str, write: bool = False):
    """Hold one desk lock for document I/O. Config and state are snapshots only."""
    with _ready(root, write=write) as (desk, _, cfg, state, _):
        yield desk, cfg, state


def _page(parent: int, name: str, text: str) -> None:
    import pages

    _component(name)
    data = text.encode("utf-8")
    try:
        current, info = _read_file(parent, name)
    except FileNotFoundError:
        _publish(parent, name, data, replace=False)
        return
    if not current.startswith((pages.MARKER + "\n").encode("utf-8")):
        raise ValueError("Refusing to replace a handwritten page")
    if current != data or stat.S_IMODE(info.st_mode) != 0o600:
        _publish(parent, name, data)


def _write_views(desk: int, cfg: dict, state: dict) -> None:
    # Import the projections here: both desk_ops and notes use workbench storage.
    import desk_ops
    import notes
    import pages

    output = pages.render(desk_ops.summary(cfg, state), notes.inventory(desk))
    top = {name: output.pop(name) for name in ("EMPLOYEES.md", "TASKS.md", "DASHBOARD.md")}
    directory, index = PR_INDEX.split("/")
    listing = output.pop(PR_INDEX)
    # Publish details before their index and the landing page last.
    with private_dir(desk, directory) as prs:
        for path, text in output.items():
            folder, name = os.path.split(path)
            if folder != directory or name.startswith(".") or not name.endswith(".md"):
                raise ValueError("Invalid PR detail path")
            _page(prs, name, text)
        _page(prs, index, listing)
    for name, text in top.items():
        _page(desk, name, text)


def views_stale(desk_fd: int) -> bool:
    with private_dir(desk_fd, ".secretary") as sec:
        return _exists(sec, _STALE)


def publish_views(desk_fd: int, cfg: dict, state: dict, *, initial: bool = False) -> bool:
    """Refresh under the caller's exclusive lock. Only init has not yet committed."""
    try:
        _write_views(desk_fd, cfg, state)
        with private_dir(desk_fd, ".secretary") as sec:
            if _exists(sec, _STALE):
                if read_bytes(sec, _STALE) != b"stale\n":
                    raise ValueError("Unexpected view status file")
                os.unlink(_STALE, dir_fd=sec)
                os.fsync(sec)
    except Exception:
        if initial:
            raise
        # Never invite a retry of committed mail, notes or ledger changes, even
        # if the disk is too full to record the warning. Keep it out of state/.
        with suppress(Exception), private_dir(desk_fd, ".secretary") as sec:
            if not _exists(sec, _STALE):
                _publish(sec, _STALE, b"stale\n", replace=False)
        return False
    return True


def render(root: str) -> dict:
    with documents(root, write=True) as (desk, cfg, state):
        if not publish_views(desk, cfg, state):
            raise ValueError("Could not refresh pages; check source Markdown and generated page paths")
        return {"rendered": True}


def config(root: str) -> dict:
    """Read stored metadata without resolving old code paths."""
    with documents(root) as (_, cfg, _):
        return cfg


def _save_changes(sec: int, state: dict, before: bytes) -> bool:
    _validate_ledger(state)
    encoded = _encode(state)
    # Empty transactions must not replace ledger.json or trigger kqueue events.
    if encoded == before:
        return False
    with _child(sec, "state") as folder:
        _publish(folder, _LEDGER, encoded)
    return True


def load(root: str) -> dict:
    with documents(root) as (_, _, state):
        return state


def _mutate_locked(
    root: str,
    fn: Callable[[int, dict, dict], Any],
    *,
    publish: bool = True,
) -> Any:
    with _ready(root, write=True) as (desk, sec, cfg, state, before):
        result = fn(desk, cfg, state)
        if _save_changes(sec, state, before) and publish:
            publish_views(desk, cfg, state)
        return result


def mutate(root: str, fn: Callable[[dict], Any], *, publish: bool = True) -> Any:
    """Run a short in-place ledger mutation. No external work or nested transactions."""
    return _mutate_locked(root, lambda _desk, _cfg, state: fn(state), publish=publish)


def mutate_with_desk(
    root: str,
    fn: Callable[[int, dict, dict], Any],
    *,
    publish: bool = True,
) -> Any:
    """Run an in-place ledger mutation with access to the locked desk fd and config."""
    return _mutate_locked(root, fn, publish=publish)


def watcher_lock_path(root: str, actor: str, generation: str) -> str:
    filename = _validate_watcher_identity(actor, generation)
    with _directory(root, desk=True) as (desk, path), _child(desk, ".secretary") as sec, _child(sec, _WATCHERS):
        return os.path.join(path, ".secretary", _WATCHERS, filename)


def _is_watcher_active_in(watchers: int, actor: str, generation: str) -> bool:
    filename = _validate_watcher_identity(actor, generation)
    try:
        fd = os.open(filename, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=watchers)
    except FileNotFoundError:
        return False
    try:
        _regular(os.fstat(fd))
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def is_watcher_active(root: str, actor: str, generation: str) -> bool:
    _validate_watcher_identity(actor, generation)
    with _directory(root, desk=True) as (desk, _), _child(desk, ".secretary") as sec, _child(sec, _WATCHERS) as watchers:
        return _is_watcher_active_in(watchers, actor, generation)


def watcher_active_map(desk_fd: int, targets: Iterable[tuple[str, str]]) -> dict[str, bool | None]:
    """Batch-check watcher liveness under a caller-held desk_fd; returns {actor: bool | None}."""
    items = list(targets)
    if not items:
        return {}
    with _child(desk_fd, ".secretary") as sec, _child(sec, _WATCHERS) as watchers:
        result: dict[str, bool | None] = {}
        for actor, generation in items:
            try:
                result[actor] = _is_watcher_active_in(watchers, actor, generation)
            except (OSError, ValueError):
                result[actor] = None
        return result
