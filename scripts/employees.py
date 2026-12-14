"""Employee registration, single-active secretary session, and launch argv."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import stat
import sys
import time
from typing import Any

import layout
from notes import require_secretary
import workbench as wb


_HEX32 = re.compile(r"[0-9a-f]{32}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_UNSET_ENV = (
    "ANTIGRAVITY_CONVERSATION_ID",
    "ANTIGRAVITY_ROOT_CONVERSATION_ID",
    "ANTIGRAVITY_TRAJECTORY_ID",
    "ANTIGRAVITY_SOURCE_METADATA",
    "ANTIGRAVITY_AGENT",
    "AGY_SECRETARY_ROLE",
)


class _Denied(Exception):
    """Carry PermissionError past workbench._directory's `except OSError` handler."""


def _mutate(root: str, fn: Any) -> Any:
    def wrapped(state: dict[str, Any]) -> Any:
        try:
            return fn(state)
        except PermissionError as exc:
            raise _Denied(exc) from None
    try:
        return wb.mutate(root, wrapped)
    except _Denied as exc:
        raise exc.args[0] from None


def _require(condition: Any, message: str, exc_type: type[Exception] = ValueError) -> None:
    if not condition:
        raise exc_type(message)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _is_hex32(value: Any) -> bool:
    return isinstance(value, str) and _HEX32.fullmatch(value) is not None


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and _HEX64.fullmatch(value) is not None


def registered(tree: Any) -> bool:
    return wb.is_tree_registered(tree)


def _canonical_root(root: str) -> str:
    _require(isinstance(root, str) and os.path.isabs(root) and "\0" not in root, "Expected an absolute root path")
    return os.path.realpath(root)


def _inspect_dir(root: str, path: str) -> tuple[str, str, int, int]:
    """Validate an existing real directory strictly under <desk>/worktrees/."""
    _require(isinstance(path, str) and os.path.isabs(path) and "\0" not in path,
             "Expected an absolute path under worktrees/")
    _require(".." not in path.split("/") and os.path.normpath(path) == path,
             "Expected a normalized path without traversal")
    croot = _canonical_root(root)
    base = os.path.join(croot, "worktrees")
    candidate = path
    if path.startswith(root + os.sep) and root != croot:
        candidate = croot + path[len(root):]
    elif sys.platform == "darwin" and path.startswith(("/var/", "/tmp/")) and croot.startswith("/private/"):
        alt = "/private" + path
        if alt.startswith(base + os.sep):
            candidate = alt
    _require(candidate.startswith(base + os.sep), "Employee directory must be inside worktrees/")
    _require(os.path.realpath(candidate) == candidate, "Employee path must not traverse symlinks")

    rel = candidate[len(croot) + 1:]
    cur = croot
    for part in rel.split("/"):
        cur = os.path.join(cur, part)
        try:
            info = os.lstat(cur)
        except OSError as exc:
            raise ValueError("Missing or inaccessible employee directory") from exc
        _require(stat.S_ISDIR(info.st_mode), "Expected an existing real directory under worktrees/")
    _require(info.st_uid == os.geteuid(), "Employee directory must be owned by the current user")
    return candidate, rel, info.st_dev, info.st_ino


def check_location(root: str, tree: Any) -> None:
    """Verify an active registration still points to its original worktree inode."""
    _require(registered(tree) and _is_hex64(tree.get("id")) and _is_hex32(tree.get("generation")),
             "Invalid employee registration")
    canonical, rel, dev, ino = _inspect_dir(root, tree.get("path"))
    _require(tree.get("path") == canonical, "Employee directory path mismatch")
    if "relPath" in tree:
        _require(tree.get("relPath") == rel, "Employee relative path mismatch")
    _require(tree.get("dev") == dev and tree.get("ino") == ino, "Employee directory replaced")


def activate_secretary(root: str, conversation_id: str) -> dict[str, Any]:
    """Bind the single active secretary session, rotating generation on takeover."""
    _require(_nonempty(conversation_id), "Expected a non-empty conversation_id")

    def activate(state: dict[str, Any]) -> dict[str, Any]:
        current = state["secretarySession"]
        if current is not None and current["conversationId"] == conversation_id:
            return dict(current)
        prev_gen = current["generation"] if current is not None else None
        generation = secrets.token_hex(16)
        while generation == prev_gen:
            generation = secrets.token_hex(16)
        session = {
            "conversationId": conversation_id,
            "generation": generation,
            "activatedAt": time.time(),
        }
        state["secretarySession"] = session
        return dict(session)

    return wb.mutate(root, activate)


def deactivate_secretary(root: str, conversation_id: str | None = None) -> dict[str, Any]:
    """Clear the active secretary session if it matches conversation_id (when given)."""
    if conversation_id is not None:
        _require(_nonempty(conversation_id), "Expected a non-empty conversation_id")

    def deactivate(state: dict[str, Any]) -> dict[str, Any]:
        current = state["secretarySession"]
        if current is None:
            return {"deactivated": False}
        if conversation_id is not None and current["conversationId"] != conversation_id:
            return {"deactivated": False}
        state["secretarySession"] = None
        return {"deactivated": True, "conversationId": current["conversationId"]}

    return wb.mutate(root, deactivate)


def current_secretary_session(root: str) -> dict[str, Any] | None:
    """Read the current secretary session under a shared desk lock."""
    session = wb.load(root)["secretarySession"]
    return dict(session) if session is not None else None


def _resolve_agy_bin(agy_bin: str | None) -> str:
    if agy_bin is not None:
        _require(_nonempty(agy_bin), "Expected a non-empty agy_bin")
        resolved = agy_bin if os.path.isabs(agy_bin) else shutil.which(agy_bin)
    else:
        search = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
        resolved = shutil.which("agy", path=search)
    _require(resolved and os.path.isabs(resolved) and os.path.isfile(resolved) and os.access(resolved, os.X_OK),
             "Executable agy binary not found")
    return resolved


def _build_argv(canonical_root: str, emp_id: str, generation: str, abs_agy_bin: str,
                extra_agy_args: list[str]) -> list[str]:
    plugin_root = Path(__file__).resolve().parents[1]
    employee_doc = plugin_root / "skills" / "secretary" / "references" / "employee.md"
    ctl_script = plugin_root / "scripts" / "secretaryctl.py"
    _require(employee_doc.is_file(), "Missing employee reference document")
    _require(ctl_script.is_file(), "Missing secretaryctl.py")
    prompt = (
        f"Read {json.dumps(str(employee_doc))} for your employee role instructions, "
        f"then immediately run `python3 {shlex.quote(str(ctl_script))} mail claim` "
        "to claim your initial task."
    )
    argv = ["/usr/bin/env"]
    for name in _UNSET_ENV:
        argv.extend(("-u", name))
    argv.extend((
        f"{layout.ENV_ROOT}={canonical_root}",
        f"{layout.ENV_ID}={emp_id}",
        f"{layout.ENV_GENERATION}={generation}",
        abs_agy_bin,
        *extra_agy_args,
        "-i",
        prompt,
    ))
    return argv


def _retire_in_state(state: dict[str, Any], emp_id: str) -> dict[str, Any]:
    tree = state["trees"].get(emp_id)
    _require(registered(tree) and tree.get("id") == emp_id and _is_hex32(tree.get("generation")),
             "Unknown or invalid employee registration")
    now = time.time()
    returned = []
    for msg in state["messages"].values():
        if (msg.get("to") == emp_id and msg.get("generation") == tree["generation"]
                and wb.is_message_deliverable(msg)):
            msg["returnedAt"] = now
            returned.append({"id": msg.get("id"), "text": msg.get("text")})
    tree.update(status="retired", retiredAt=now)
    return {"id": emp_id, "retired": True, "returned": returned}


def register(
    root: str,
    path: str,
    *,
    source_repo: str | None = None,
    ref: str | None = None,
    sha: str | None = None,
    replace: str | None = None,
    agy_args: list[str] | tuple[str, ...] | None = None,
    agy_bin: str | None = None,
) -> dict[str, Any]:
    """Register an employee worktree and return direct-exec launch arguments."""
    require_secretary(root)
    labels = {k: v for k, v in (("sourceRepo", source_repo), ("ref", ref), ("sha", sha)) if v is not None}
    _require(all(_nonempty(v) for v in labels.values()), "Expected nonblank employee labels")
    _require(replace is None or _is_hex64(replace), "Expected a 64-hex employee id for replace")
    extra_agy_args = list(agy_args or ())
    _require(all(_nonempty(arg) for arg in extra_agy_args), "Expected non-empty agy_args without NUL")
    abs_agy_bin = _resolve_agy_bin(agy_bin)
    croot = _canonical_root(root)

    def issue(state: dict[str, Any]) -> dict[str, Any]:
        wb.check_secretary_session(state)
        canonical, rel, dev, ino = _inspect_dir(root, path)
        trees = state["trees"]
        current: list[str] = []
        for key, tree in trees.items():
            if not registered(tree):
                continue
            if tree.get("path") == canonical:
                current.append(key)
            elif tree.get("dev") == dev and tree.get("ino") == ino:
                raise ValueError("Directory already registered under another path")
            elif isinstance(tree.get("path"), str) and os.path.isdir(tree["path"]):
                _require(not os.path.samefile(tree["path"], canonical),
                         "Directory already registered under another path")
        _require(current == ([] if replace is None else [replace]),
                 "Registration changed; replace must match the current id at this directory")
        if replace is not None:
            check_location(root, trees[replace])
            _retire_in_state(state, replace)
        emp_id, generation = secrets.token_hex(32), secrets.token_hex(16)
        _require(emp_id not in trees, "Duplicate generated employee id")
        argv = _build_argv(croot, emp_id, generation, abs_agy_bin, extra_agy_args)
        _require(_inspect_dir(root, canonical) == (canonical, rel, dev, ino),
                 "Employee directory changed during registration")
        trees[emp_id] = {
            "id": emp_id,
            "generation": generation,
            "path": canonical,
            "relPath": rel,
            "dev": dev,
            "ino": ino,
            "status": "registered",
            "registeredAt": time.time(),
            "coordinatorConversationId": None,
            **labels,
        }
        return {"id": emp_id, "cwd": canonical, "argv": argv}

    return wb.mutate(root, issue)


def retire(root: str, emp_id: str) -> dict[str, Any]:
    """Revoke an employee registration even if its directory has already been removed."""
    require_secretary(root)
    _require(_is_hex64(emp_id), "Expected a 64-hex employee id")
    return wb.mutate(root, lambda state: (wb.check_secretary_session(state), _retire_in_state(state, emp_id))[1])


def bind_coordinator(
    root: str,
    emp_id: str,
    generation: str,
    cwd: str,
    conversation_id: str,
) -> dict[str, Any]:
    """Verify employee identity and directory before single-binding its coordinator CID."""
    _require(_is_hex64(emp_id), "Expected a 64-hex employee id")
    _require(_is_hex32(generation), "Expected a 32-hex employee generation")
    _require(_nonempty(cwd) and os.path.isabs(cwd), "Expected an absolute cwd")
    _require(_nonempty(conversation_id), "Expected a non-empty conversation_id")

    def bind(state: dict[str, Any]) -> dict[str, Any]:
        tree = state["trees"].get(emp_id)
        _require(registered(tree) and tree.get("id") == emp_id and tree.get("generation") == generation,
                 "Unknown employee or generation mismatch", PermissionError)
        try:
            check_location(root, tree)
            same = os.path.samefile(cwd, tree["path"])
            info = os.stat(cwd)
        except (OSError, ValueError) as exc:
            raise PermissionError("Cannot verify employee directory") from exc
        _require(same and info.st_dev == tree.get("dev") and info.st_ino == tree.get("ino"),
                 "Employee cwd does not match registered directory", PermissionError)
        existing = tree.get("coordinatorConversationId")
        if existing is None:
            tree["coordinatorConversationId"] = conversation_id
            return {"id": emp_id, "conversationId": conversation_id, "bound": True}
        if existing == conversation_id:
            return {"id": emp_id, "conversationId": conversation_id, "bound": False}
        raise PermissionError("Employee coordinator conversation is already bound to another session")

    return _mutate(root, bind)
