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


def apply_activate_secretary(state: dict[str, Any], conversation_id: str) -> dict[str, Any]:
    """Bind the single active secretary session in-place, rotating generation on takeover."""
    _require(_nonempty(conversation_id), "Expected a non-empty conversation_id")
    state.pop("secretaryPaused", None)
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


def activate_secretary(root: str, conversation_id: str) -> dict[str, Any]:
    """Bind the single active secretary session, rotating generation on takeover."""
    _require(_nonempty(conversation_id), "Expected a non-empty conversation_id")
    return wb.mutate(root, lambda state: apply_activate_secretary(state, conversation_id), publish=False)


def deactivate_secretary(root: str, conversation_id: str | None = None, *, paused: bool = False) -> dict[str, Any]:
    """Clear the active secretary session if it matches conversation_id (when given)."""
    if conversation_id is not None:
        _require(_nonempty(conversation_id), "Expected a non-empty conversation_id")

    def deactivate(state: dict[str, Any]) -> dict[str, Any]:
        current = state["secretarySession"]
        if paused:
            if current is None:
                return {"deactivated": False}
            if conversation_id is not None and current["conversationId"] != conversation_id:
                return {"deactivated": False}
            state["secretarySession"] = None
            state["secretaryPaused"] = {
                "conversationId": current["conversationId"],
                "pausedAt": time.time(),
            }
            return {"deactivated": True, "paused": True, "conversationId": current["conversationId"]}

        if current is not None and conversation_id is not None and current["conversationId"] != conversation_id:
            return {"deactivated": False}
        had_paused = state.pop("secretaryPaused", None) is not None
        if current is None:
            return {"deactivated": False, "clearedPaused": True} if had_paused else {"deactivated": False}
        state["secretarySession"] = None
        return {"deactivated": True, "conversationId": current["conversationId"]}

    return wb.mutate(root, deactivate, publish=False)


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


def expand_agy_args(agy_args: list[str] | tuple[str, ...] | None, *, auto: bool = False) -> list[str]:
    """Validate extra agy arguments and optionally append `--mode auto`."""
    extra = list(agy_args or ())
    _require(all(_nonempty(arg) for arg in extra), "Expected non-empty agy_args without NUL")
    if auto:
        if any(arg == "--mode" or arg.startswith("--mode=") for arg in extra):
            raise ValueError("Cannot combine --auto with an explicit --mode argument")
        extra.extend(("--mode", "auto"))
    return extra


def _merge_settings_args(worktree_path: str, extra_agy_args: list[str]) -> list[str]:
    trusted_paths: list[str] = [os.path.realpath(worktree_path)]
    normalized: list[str] = []
    settings_index: int | None = None
    settings_obj: dict[str, Any] | None = None

    i = 0
    while i < len(extra_agy_args):
        arg = extra_agy_args[i]
        _require(arg != "--", "Standalone '--' is not allowed in agy_args")
        if arg == "--add-dir":
            _require(i + 1 < len(extra_agy_args), "Expected a path after --add-dir")
            add_path = extra_agy_args[i + 1]
            trusted_paths.append(os.path.realpath(os.path.join(worktree_path, add_path)))
            normalized.extend((arg, add_path))
            i += 2
        elif arg.startswith("--add-dir="):
            add_path = arg[len("--add-dir="):]
            _require(_nonempty(add_path), "Expected a non-empty path for --add-dir=")
            trusted_paths.append(os.path.realpath(os.path.join(worktree_path, add_path)))
            normalized.append(arg)
            i += 1
        elif arg == "--settings" or arg.startswith("--settings="):
            _require(settings_index is None, "Duplicate --settings argument")
            if arg == "--settings":
                _require(i + 1 < len(extra_agy_args), "Expected a JSON object after --settings")
                raw_settings = extra_agy_args[i + 1]
                i += 2
            else:
                raw_settings = arg[len("--settings="):]
                i += 1
            try:
                parsed = json.loads(raw_settings)
            except json.JSONDecodeError as exc:
                raise ValueError("Expected inline JSON object for --settings (file paths are not supported)") from exc
            _require(isinstance(parsed, dict), "Expected a JSON object for --settings")
            settings_index = len(normalized)
            settings_obj = dict(parsed)
            normalized.extend(("--settings", ""))
        else:
            normalized.append(arg)
            i += 1

    if settings_obj is None:
        existing_trusted: list[str] = []
        settings_obj = {}
    elif "trustedWorkspaces" in settings_obj:
        raw_trusted = settings_obj["trustedWorkspaces"]
        _require(
            isinstance(raw_trusted, list) and all(isinstance(item, str) for item in raw_trusted),
            "Expected trustedWorkspaces in --settings to be a list of strings",
        )
        existing_trusted = list(raw_trusted)
    else:
        existing_trusted = []

    settings_obj["trustedWorkspaces"] = list(dict.fromkeys((*existing_trusted, *trusted_paths)))
    compact = json.dumps(settings_obj, separators=(",", ":"))
    if settings_index is not None:
        normalized[settings_index + 1] = compact
        return normalized
    return ["--settings", compact, *normalized]


def _build_argv(canonical_root: str, worktree_path: str, emp_id: str, generation: str,
                abs_agy_bin: str, extra_agy_args: list[str]) -> list[str]:
    plugin_root = Path(__file__).resolve().parents[1]
    employee_doc = plugin_root / "skills" / "secretary" / "references" / "employee.md"
    ctl_script = plugin_root / "scripts" / "secretaryctl.py"
    _require(employee_doc.is_file(), "Missing employee reference document")
    _require(ctl_script.is_file(), "Missing secretaryctl.py")
    home = Path.home()
    native_swarm_skill = (
        home / ".gemini" / "antigravity-cli" / "builtin" / "skills" / "native_swarm" / "SKILL.md"
    )
    swarm_addon = (
        home / ".gemini" / "config" / "plugins" / "agy-fleet" / "rules" / "swarm-addon.md"
    )
    merged_agy_args = _merge_settings_args(worktree_path, extra_agy_args)
    prompt = (
        "请显式进入 /swarm 协调模式（`agy -i` 会吞掉裸开头的 `/swarm`，故本提示词不得以 `/` 开头）："
        "若上下文已包含 Hook 预注入块 `[AGY_SECRETARY_EMPLOYEE_BOOTSTRAP]`，请直接跳过重读其中已预加载的规程文档，"
        f"首轮立即并行运行 `python3 -B {shlex.quote(str(ctl_script))} mail claim` 领取你的初始任务"
        "（若需要角色摘要且上下文缺少 `[AGY_FLEET_SWARM_BOOTSTRAP]`，则在同轮并行查询角色摘要）；"
        f"仅在缺少该预注入块时，再按路径回退阅读 {json.dumps(str(employee_doc))}（员工信箱规程）、"
        f"{json.dumps(str(native_swarm_skill))}"
        f"（若 {json.dumps(str(swarm_addon))} 存在也请一并阅读），并立即执行上述 `mail claim` 命令。"
        "领信后不必等任务结束，立即使用 `run_command(WaitMsBeforeAsync=500, IsDaemon=false)` 后台挂起一次性 "
        f"`python3 -B {shlex.quote(str(ctl_script))} mail watch`（收到 `mail_arrived` / `pending_unclaimed` 唤醒后先 `mail claim` 再重挂，`timeout` 直接重挂；若返回 `endpoint_retired`，或 `mail claim` / `mail watch` 因地址已注销或代际不符失败，均视为已退场：立即停止新派工、通知并确认在跑 Swarm 成员停写、保留现场后退出，不再重挂），"
        "以便派发与等待 Swarm 成员期间也能随时接收秘书来信。"
        "请严格作为 Swarm Coordinator，使用 `swarm` 工具（`title`、`add` 等）将所有技术调查、代码修改、测试与核验派发给 Swarm 成员执行，"
        "绝不退化为单 Agent 直接代劳；在当前工作目录 / worktree 内自由完成调研、改码与测试；未经秘书明确要求，不得执行 `git push` 或外部平台写操作。"
    )
    argv = ["/usr/bin/env"]
    for name in _UNSET_ENV:
        argv.extend(("-u", name))
    argv.extend((
        f"{layout.ENV_ROOT}={canonical_root}",
        f"{layout.ENV_ID}={emp_id}",
        f"{layout.ENV_GENERATION}={generation}",
        abs_agy_bin,
        *merged_agy_args,
        "-i",
        prompt,
    ))
    return argv


def _retire_in_state(state: dict[str, Any], emp_id: str, *, now: float | None = None) -> dict[str, Any]:
    tree = state["trees"].get(emp_id)
    _require(registered(tree) and tree.get("id") == emp_id and _is_hex32(tree.get("generation")),
             "Unknown or invalid employee registration")
    ts = time.time() if now is None else now
    returned = []
    for msg in state["messages"].values():
        if (msg.get("to") == emp_id and msg.get("generation") == tree["generation"]
                and wb.is_message_deliverable(msg)):
            msg["returnedAt"] = ts
            returned.append({"id": msg.get("id"), "text": msg.get("text")})
    tree.update(status="retired", retiredAt=ts)
    return {"id": emp_id, "retired": True, "returned": returned}


def apply_register(
    state: dict[str, Any],
    root: str,
    path: str,
    *,
    source_repo: str | None = None,
    ref: str | None = None,
    sha: str | None = None,
    replace: str | None = None,
    agy_args: list[str] | tuple[str, ...] | None = None,
    agy_bin: str | None = None,
    auto: bool = False,
    now: float | None = None,
) -> dict[str, Any]:
    """Validate and register an employee worktree in-place within an active workbench state."""
    labels = {k: v for k, v in (("sourceRepo", source_repo), ("ref", ref), ("sha", sha)) if v is not None}
    _require(all(_nonempty(v) for v in labels.values()), "Expected nonblank employee labels")
    _require(replace is None or _is_hex64(replace), "Expected a 64-hex employee id for replace")
    extra_agy_args = expand_agy_args(agy_args, auto=auto)
    abs_agy_bin = _resolve_agy_bin(agy_bin)
    croot = _canonical_root(root)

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
        _retire_in_state(state, replace, now=now)
    emp_id, generation = secrets.token_hex(32), secrets.token_hex(16)
    _require(emp_id not in trees, "Duplicate generated employee id")
    argv = _build_argv(croot, canonical, emp_id, generation, abs_agy_bin, extra_agy_args)
    _require(_inspect_dir(root, canonical) == (canonical, rel, dev, ino),
             "Employee directory changed during registration")
    ts = time.time() if now is None else now
    trees[emp_id] = {
        "id": emp_id,
        "generation": generation,
        "path": canonical,
        "relPath": rel,
        "dev": dev,
        "ino": ino,
        "status": "registered",
        "registeredAt": ts,
        "coordinatorConversationId": None,
        **labels,
    }
    return {"id": emp_id, "cwd": canonical, "argv": argv}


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
    auto: bool = False,
) -> dict[str, Any]:
    """Register an employee worktree and return direct-exec launch arguments."""
    require_secretary(root)
    labels = {k: v for k, v in (("sourceRepo", source_repo), ("ref", ref), ("sha", sha)) if v is not None}
    _require(all(_nonempty(v) for v in labels.values()), "Expected nonblank employee labels")
    _require(replace is None or _is_hex64(replace), "Expected a 64-hex employee id for replace")
    extra_agy_args = expand_agy_args(agy_args, auto=auto)
    abs_agy_bin = _resolve_agy_bin(agy_bin)
    _canonical_root(root)

    def issue(state: dict[str, Any]) -> dict[str, Any]:
        wb.check_secretary_session(state)
        return apply_register(
            state,
            root,
            path,
            source_repo=source_repo,
            ref=ref,
            sha=sha,
            replace=replace,
            agy_args=extra_agy_args,
            agy_bin=abs_agy_bin,
            auto=False,
        )

    return wb.mutate(root, issue)


def retire(root: str, emp_id: str) -> dict[str, Any]:
    """Revoke an employee registration even if its directory has already been removed."""
    require_secretary(root)
    _require(_is_hex64(emp_id), "Expected a 64-hex employee id")
    return wb.mutate(root, lambda state: (wb.check_secretary_session(state), _retire_in_state(state, emp_id))[1])


def check_bind_target(
    root: str,
    state: dict[str, Any],
    emp_id: str,
    generation: str,
    cwd: str,
    conversation_id: str,
) -> tuple[dict[str, Any], str | None]:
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
    if existing is not None and existing != conversation_id:
        raise PermissionError("Employee coordinator conversation is already bound to another session")
    return tree, existing


_check_bind_target = check_bind_target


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

    try:
        with wb.documents(root) as (_, _, state):
            try:
                _, existing = check_bind_target(root, state, emp_id, generation, cwd, conversation_id)
            except PermissionError as exc:
                raise _Denied(exc) from None
            if existing == conversation_id:
                return {"id": emp_id, "conversationId": conversation_id, "bound": False}
    except _Denied as exc:
        raise exc.args[0] from None

    def bind(state: dict[str, Any]) -> dict[str, Any]:
        tree, existing = check_bind_target(root, state, emp_id, generation, cwd, conversation_id)
        if existing is None:
            tree["coordinatorConversationId"] = conversation_id
            return {"id": emp_id, "conversationId": conversation_id, "bound": True}
        return {"id": emp_id, "conversationId": conversation_id, "bound": False}

    return _mutate(root, bind, publish=False)


def _valid_rex_id(value: Any, label: str) -> str:
    _require(
        isinstance(value, str) and "\0" not in value,
        f"Expected a non-empty {label} without NUL or leading '-'",
    )
    cleaned = value.strip()
    _require(
        bool(cleaned) and not cleaned.startswith("-"),
        f"Expected a non-empty {label} without NUL or leading '-'",
    )
    return cleaned


def bind_block(
    root: str,
    emp_id: str,
    generation: str,
    block_id: str,
    *,
    session_id: str | None = None,
    window_id: str | None = None,
) -> dict[str, Any]:
    """Persist rex blockId (and optional sessionId/windowId) without republishing views."""
    require_secretary(root)
    _require(_is_hex64(emp_id), "Expected a 64-hex employee id")
    _require(_is_hex32(generation), "Expected a 32-hex employee generation")
    blk = _valid_rex_id(block_id, "block_id")
    sid = _valid_rex_id(session_id, "session_id") if session_id is not None else None
    wid = _valid_rex_id(window_id, "window_id") if window_id is not None else None

    def _check(state: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        tree = state["trees"].get(emp_id)
        _require(
            isinstance(tree, dict) and tree.get("id") == emp_id and tree.get("generation") == generation,
            "Unknown employee or generation mismatch",
        )
        existing_blk = tree.get("blockId")
        if existing_blk is not None and existing_blk != blk:
            raise ValueError("Employee blockId is already bound to another value")
        existing_sid = tree.get("sessionId")
        if sid is not None and existing_sid is not None and existing_sid != sid:
            raise ValueError("Employee sessionId is already bound to another value")
        existing_wid = tree.get("windowId")
        if wid is not None and existing_wid is not None and existing_wid != wid:
            raise ValueError("Employee windowId is already bound to another value")
        needs_write = (
            existing_blk != blk
            or (sid is not None and existing_sid != sid)
            or (wid is not None and existing_wid != wid)
        )
        return tree, needs_write

    def _result(tree: dict[str, Any], bound: bool) -> dict[str, Any]:
        out: dict[str, Any] = {"id": emp_id, "blockId": blk, "bound": bound}
        if isinstance(tree.get("sessionId"), str) and tree["sessionId"]:
            out["sessionId"] = tree["sessionId"]
        if isinstance(tree.get("windowId"), str) and tree["windowId"]:
            out["windowId"] = tree["windowId"]
        return out

    with wb.documents(root) as (_, _, state):
        tree, needs_write = _check(state)
        if not needs_write:
            return _result(tree, False)

    def bind(state: dict[str, Any]) -> dict[str, Any]:
        tree, needs_write = _check(state)
        if not needs_write:
            return _result(tree, False)
        tree["blockId"] = blk
        if sid is not None:
            tree["sessionId"] = sid
        if wid is not None:
            tree["windowId"] = wid
        return _result(tree, True)

    return _mutate(root, bind, publish=False)
