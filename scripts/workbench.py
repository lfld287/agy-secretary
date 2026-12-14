from __future__ import annotations

import errno
import os
import shutil
import tempfile
from dataclasses import dataclass
from typing import Any

try:
    from state_store import (
        atomic_write_json,
        load_json_safe,
        parse_iso_ts,
        resolve_default_state_dir,
        update_state_locked,
        utc_now_iso,
    )
except ImportError:  # pragma: no cover
    from .state_store import (
        atomic_write_json,
        load_json_safe,
        parse_iso_ts,
        resolve_default_state_dir,
        update_state_locked,
        utc_now_iso,
    )

SECRETARY_DIR = ".secretary"
WORKBENCH_CONFIG = "workbench.json"
LEDGER_FILE = "ledger.json"
RADAR_CACHE_FILE = "radar_cache.json"
PR_COMMENTS_FILE = "pr_comments.json"
LOCK_FILE = ".lock"
RENDERED_VIEWS = ("DASHBOARD.md", "TASKS.md", "EMPLOYEES.md")

WORKBENCH_SUBDIRS = ("inbox", "notes", "recipes", "archive", SECRETARY_DIR)

ITEM_KIND_PREFIX = {
    "todo": "T",
    "reminder": "R",
    "followup": "F",
    "decision": "D",
}
ITEM_TERMINAL_STATUSES = frozenset({"done", "canceled"})
ITEM_ACTIVE_STATUSES = frozenset({"open", "snoozed"})
ITEM_PRIORITIES = ("urgent", "normal", "low")
_PRIORITY_RANK = {p: idx for idx, p in enumerate(ITEM_PRIORITIES)}

EMPLOYEE_TERMINAL_STATUSES = frozenset({"done", "canceled"})
EMPLOYEE_ACTIVE_STATUSES = frozenset(
    {"planned", "dispatched", "working", "waiting_review", "needs_human"}
)

_UNSET = object()


class WorkbenchValidationError(ValueError):
    """Raised when a directory fails D1 workbench validation."""

    def __init__(self, message: str, code: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.details = details or {}


@dataclass(frozen=True)
class WorkbenchContext:
    """Resolved workbench and state-directory context for a command or hook."""

    root: str | None
    has_workbench: bool
    state_dir: str
    cwd: str


def resolve_workbench(
    workbench_arg: str | None = None, cwd: str | None = None
) -> WorkbenchContext:
    """Resolve whether target has an initialized workbench without triggering D1 or creating files."""
    raw_target = workbench_arg if workbench_arg else (cwd or os.getcwd())
    target = os.path.abspath(os.path.expanduser(str(raw_target)))
    cfg_path = os.path.join(target, SECRETARY_DIR, WORKBENCH_CONFIG)
    if os.path.isfile(cfg_path):
        return WorkbenchContext(
            root=target,
            has_workbench=True,
            state_dir=os.path.join(target, SECRETARY_DIR),
            cwd=target,
        )
    return WorkbenchContext(
        root=None,
        has_workbench=False,
        state_dir=resolve_default_state_dir(),
        cwd=target,
    )


def require_workbench(ctx: WorkbenchContext) -> str:
    """Return initialized workbench root or raise WorkbenchValidationError."""
    if ctx.has_workbench and ctx.root:
        return ctx.root
    raise WorkbenchValidationError(
        f"No initialized secretary workbench at {ctx.cwd}",
        code="workbench_not_initialized",
        details={"cwd": ctx.cwd, "stateDir": ctx.state_dir},
    )


def default_workbench_config() -> dict[str, Any]:
    """Return the default workbench.json configuration (schemaVersion 2)."""
    return {
        "schemaVersion": 2,
        "capabilities": {
            "rex": True,
            "github": True,
            "linear": True,
            "prComments": True,
            "mailbox": True,
        },
        "rex": {
            "defaultSession": None,
            "fallbackWakeOnIdle": False,
            "agyArgs": [],
        },
        "git": {
            "repoRoots": [],
            "repos": [],
            "worktreeBaseDir": None,
        },
        "cooldowns": {
            "urgentReminderMinutes": 60,
        },
        "archiveAfterDays": 14,
        "linear": {
            "team": None,
            "project": None,
            "limit": 20,
        },
    }


_VALID_CAPABILITIES = frozenset({"rex", "github", "linear", "prComments", "mailbox"})


def _canonical_path(path: str) -> str:
    return os.path.realpath(os.path.abspath(os.path.expanduser(str(path).strip())))


def _dedupe_canonical_paths(paths: list[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for raw in paths:
        if not isinstance(raw, str) or not raw.strip():
            continue
        canon = _canonical_path(raw)
        if canon not in seen:
            seen.add(canon)
            result.append(canon)
    return result


def _coerce_path_list(value: str | list[str] | tuple[str, ...] | None) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value.strip() else []
    return [str(v) for v in value if isinstance(v, str) and v.strip()]


def _normalize_workbench_config(raw: Any) -> dict[str, Any]:
    """Normalize a workbench.json dict (v1 or v2) in memory without dropping custom fields."""
    defaults = default_workbench_config()
    if not isinstance(raw, dict):
        return defaults

    cfg: dict[str, Any] = dict(raw)
    cfg.setdefault("schemaVersion", defaults["schemaVersion"])

    raw_caps = raw.get("capabilities")
    caps: dict[str, Any] = dict(defaults["capabilities"])
    if isinstance(raw_caps, dict):
        for k, v in raw_caps.items():
            caps[k] = v
        if "rex" not in raw_caps and "orca" in raw_caps:
            caps["rex"] = bool(raw_caps["orca"])
        elif "rex" in raw_caps:
            caps["rex"] = bool(raw_caps["rex"])
        for k in ("github", "linear", "prComments", "mailbox"):
            if k in raw_caps:
                caps[k] = bool(raw_caps[k])
    cfg["capabilities"] = caps

    raw_rex = raw.get("rex")
    rex_cfg: dict[str, Any] = dict(defaults["rex"])
    if isinstance(raw_rex, dict):
        rex_cfg.update(raw_rex)
        if rex_cfg.get("defaultSession") == "":
            rex_cfg["defaultSession"] = None
        rex_cfg["fallbackWakeOnIdle"] = bool(rex_cfg.get("fallbackWakeOnIdle", False))
        agy_args = rex_cfg.get("agyArgs")
        rex_cfg["agyArgs"] = [str(a) for a in agy_args] if isinstance(agy_args, list) else []
    cfg["rex"] = rex_cfg

    raw_git = raw.get("git")
    git_cfg: dict[str, Any] = dict(defaults["git"])
    if isinstance(raw_git, dict):
        git_cfg.update(raw_git)
        raw_roots = git_cfg.get("repoRoots")
        git_cfg["repoRoots"] = [str(p) for p in raw_roots] if isinstance(raw_roots, list) else []
        raw_repos = git_cfg.get("repos")
        git_cfg["repos"] = [str(p) for p in raw_repos] if isinstance(raw_repos, list) else []
        if git_cfg.get("worktreeBaseDir") == "":
            git_cfg["worktreeBaseDir"] = None
    cfg["git"] = git_cfg

    raw_cooldowns = raw.get("cooldowns")
    cooldowns: dict[str, Any] = dict(defaults["cooldowns"])
    if isinstance(raw_cooldowns, dict):
        cooldowns.update(raw_cooldowns)
    cfg["cooldowns"] = cooldowns

    if "archiveAfterDays" not in cfg:
        cfg["archiveAfterDays"] = defaults["archiveAfterDays"]

    raw_linear = raw.get("linear")
    linear_cfg: dict[str, Any] = dict(defaults["linear"])
    if isinstance(raw_linear, dict):
        linear_cfg.update(raw_linear)
    cfg["linear"] = linear_cfg

    return cfg


def load_workbench_config(root: str) -> dict[str, Any]:
    """Load and normalize .secretary/workbench.json with smooth v1 compatibility."""
    raw, _ = load_json_safe(
        _sec_path(root, WORKBENCH_CONFIG), default_workbench_config
    )
    return _normalize_workbench_config(raw)


def _default_ledger() -> dict[str, Any]:
    return {
        "schemaVersion": 1,
        "items": [],
        "employees": [],
        "nextIds": {"T": 1, "R": 1, "F": 1, "D": 1, "E": 1},
        "lastTidyAt": None,
    }


def _sec_path(root: str, filename: str) -> str:
    return os.path.join(os.path.abspath(root), SECRETARY_DIR, filename)


def _lock_path(root: str) -> str:
    return _sec_path(root, LOCK_FILE)


def _atomic_write_text(path: str, content: str) -> None:
    abs_path = os.path.abspath(path)
    parent = os.path.dirname(abs_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=".view.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            tmp.write(content)
            tmp.flush()
            os.fsync(tmp.fileno())
        os.replace(tmp_path, abs_path)
        tmp_path = None
    finally:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _find_enclosing_git(start_dir: str) -> str | None:
    cur = start_dir
    while True:
        git_path = os.path.join(cur, ".git")
        if os.path.exists(git_path):
            return git_path
        parent = os.path.dirname(cur)
        if parent == cur:
            return None
        cur = parent


def _is_within_dir(target_real: str, base_real: str) -> bool:
    try:
        return os.path.commonpath([target_real, base_real]) == base_real
    except ValueError:
        return False


def validate_workbench_dir(cwd: str, allow_force: bool = False) -> dict[str, Any]:
    """D1 guard: allow empty dirs or existing workbenches; reject business .git repos unless forced."""
    root = os.path.abspath(os.path.expanduser(str(cwd)))
    if os.path.exists(root) and not os.path.isdir(root):
        return {
            "ok": False,
            "code": "not_a_directory",
            "root": root,
            "reason": f"Path exists and is not a directory: {root}",
        }

    cfg_path = os.path.join(root, SECRETARY_DIR, WORKBENCH_CONFIG)
    if os.path.isfile(cfg_path):
        return {
            "ok": True,
            "code": "existing_workbench",
            "root": root,
            "reason": "Existing secretary workbench detected",
        }

    enclosing_git = _find_enclosing_git(root)
    if enclosing_git is None:
        real_root = os.path.realpath(root)
        if real_root != root:
            enclosing_git = _find_enclosing_git(real_root)
    if enclosing_git is not None:
        if allow_force:
            return {
                "ok": True,
                "code": "forced_git_repo",
                "root": root,
                "reason": "Git repository allowed via allow_force=True",
            }
        return {
            "ok": False,
            "code": "business_repo_rejected",
            "root": root,
            "reason": (
                f"Detected .git ({enclosing_git}) without .secretary/workbench.json; "
                "refusing to initialize workbench inside a business repository"
            ),
        }

    if not os.path.exists(root):
        return {
            "ok": True,
            "code": "new_dir",
            "root": root,
            "reason": "New dedicated workbench directory",
        }

    entries = [name for name in os.listdir(root) if name != ".DS_Store"]
    if not entries:
        return {
            "ok": True,
            "code": "empty_dir",
            "root": root,
            "reason": "Empty directory",
        }

    if allow_force:
        return {
            "ok": True,
            "code": "forced_non_empty",
            "root": root,
            "reason": "Non-empty directory allowed via allow_force=True",
        }
    return {
        "ok": False,
        "code": "non_empty_dir_rejected",
        "root": root,
        "reason": "Directory is not empty and does not contain .secretary/workbench.json",
    }


def init_workbench(root: str, allow_force: bool = False) -> dict[str, Any]:
    """Validate and initialize workbench directories, config, and ledger."""
    check = validate_workbench_dir(root, allow_force=allow_force)
    if not check["ok"]:
        raise WorkbenchValidationError(check["reason"], code=check["code"], details=check)

    abs_root = check["root"]
    for sub in WORKBENCH_SUBDIRS:
        os.makedirs(os.path.join(abs_root, sub), exist_ok=True)

    warnings: list[str] = []
    cfg_path = _sec_path(abs_root, WORKBENCH_CONFIG)
    if not os.path.exists(cfg_path):
        atomic_write_json(cfg_path, default_workbench_config())

    ledger_path = _sec_path(abs_root, LEDGER_FILE)
    _, ledger_warns = update_state_locked(
        ledger_path, _lock_path(abs_root), _default_ledger, lambda s: s
    )
    warnings.extend(ledger_warns)

    return {
        "ok": True,
        "root": abs_root,
        "validation": check,
        "views": [],
        "warnings": warnings,
    }


def _allocate_id(ledger: dict[str, Any], prefix: str, existing_ids: set[str]) -> str:
    next_ids = ledger.setdefault("nextIds", {"T": 1, "R": 1, "F": 1, "D": 1, "E": 1})
    seq = int(next_ids.get(prefix, 1))
    while f"{prefix}-{seq:03d}" in existing_ids:
        seq += 1
    next_ids[prefix] = seq + 1
    return f"{prefix}-{seq:03d}"


def add_item(
    root: str,
    kind: str,
    title: str,
    detail: str = "",
    status: str = "open",
    priority: str = "normal",
    due_at: str | None = None,
    snooze_until: str | None = None,
    tags: list[str] | None = None,
    links: list[str] | None = None,
    item_id: str | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Add a new todo/reminder/followup/decision item to ledger.json under lock."""
    if kind not in ITEM_KIND_PREFIX:
        raise ValueError(f"Unsupported item kind: {kind!r}")
    if status not in ITEM_ACTIVE_STATUSES | ITEM_TERMINAL_STATUSES:
        raise ValueError(f"Unsupported item status: {status!r}")
    if priority not in ITEM_PRIORITIES:
        raise ValueError(f"Unsupported item priority: {priority!r}")

    ts = now_iso or utc_now_iso()
    prefix = ITEM_KIND_PREFIX[kind]
    created_box: list[dict[str, Any]] = []

    def _mutate(ledger: dict[str, Any]) -> None:
        items: list[dict[str, Any]] = ledger.setdefault("items", [])
        existing_ids = {str(it.get("id")) for it in items}
        resolved_id = item_id or _allocate_id(ledger, prefix, existing_ids)
        if resolved_id in existing_ids:
            raise ValueError(f"Item ID already exists: {resolved_id}")
        rec: dict[str, Any] = {
            "id": resolved_id,
            "kind": kind,
            "title": title,
            "detail": detail,
            "status": status,
            "priority": priority,
            "dueAt": due_at,
            "snoozeUntil": snooze_until,
            "tags": list(tags or []),
            "links": list(links or []),
            "createdAt": ts,
            "updatedAt": ts,
            "closedAt": ts if status in ITEM_TERMINAL_STATUSES else None,
        }
        items.append(rec)
        created_box.append(dict(rec))

    update_state_locked(
        _sec_path(root, LEDGER_FILE), _lock_path(root), _default_ledger, _mutate
    )
    return created_box[0]


def update_item(
    root: str,
    item_id: str,
    *,
    title: Any = _UNSET,
    detail: Any = _UNSET,
    status: Any = _UNSET,
    priority: Any = _UNSET,
    due_at: Any = _UNSET,
    snooze_until: Any = _UNSET,
    tags: Any = _UNSET,
    links: Any = _UNSET,
    force_reopen: bool = False,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Update an existing ledger item under lock with terminal-state-wins merge."""
    if status is not _UNSET and status not in ITEM_ACTIVE_STATUSES | ITEM_TERMINAL_STATUSES:
        raise ValueError(f"Unsupported item status: {status!r}")
    if priority is not _UNSET and priority not in ITEM_PRIORITIES:
        raise ValueError(f"Unsupported item priority: {priority!r}")

    ts = now_iso or utc_now_iso()
    updated_box: list[dict[str, Any]] = []

    def _mutate(ledger: dict[str, Any]) -> None:
        items: list[dict[str, Any]] = ledger.setdefault("items", [])
        target = next((it for it in items if it.get("id") == item_id), None)
        if target is None:
            raise KeyError(f"Item not found: {item_id}")

        if title is not _UNSET:
            target["title"] = title
        if detail is not _UNSET:
            target["detail"] = detail
        if priority is not _UNSET:
            target["priority"] = priority
        if due_at is not _UNSET:
            target["dueAt"] = due_at
        if snooze_until is not _UNSET:
            target["snoozeUntil"] = snooze_until
        if tags is not _UNSET:
            target["tags"] = list(tags or [])
        if links is not _UNSET:
            target["links"] = list(links or [])

        if status is not _UNSET:
            prev_status = target.get("status")
            is_prev_terminal = prev_status in ITEM_TERMINAL_STATUSES
            is_next_terminal = status in ITEM_TERMINAL_STATUSES
            if is_prev_terminal and not is_next_terminal and not force_reopen:
                pass
            else:
                target["status"] = status
                if is_next_terminal:
                    target["closedAt"] = target.get("closedAt") or ts
                else:
                    target["closedAt"] = None

        target["updatedAt"] = ts
        updated_box.append(dict(target))

    update_state_locked(
        _sec_path(root, LEDGER_FILE), _lock_path(root), _default_ledger, _mutate
    )
    return updated_box[0]


def list_items(
    root: str,
    *,
    kind: str | None = None,
    status: str | None = None,
    include_closed: bool = True,
) -> list[dict[str, Any]]:
    """List items from ledger.json with optional kind/status filters."""
    ledger, _ = load_json_safe(_sec_path(root, LEDGER_FILE), _default_ledger)
    result: list[dict[str, Any]] = []
    for it in ledger.get("items") or []:
        if kind is not None and it.get("kind") != kind:
            continue
        if status is not None and it.get("status") != status:
            continue
        if not include_closed and it.get("status") in ITEM_TERMINAL_STATUSES:
            continue
        result.append(it)
    return result


def upsert_employee(
    root: str,
    *,
    emp_id: str | None = None,
    title: str | None = None,
    agent: str | None = None,
    repo: str | None = None,
    worktree_id: str | None = None,
    worktree_path: str | None = None,
    branch: str | None = None,
    orca_address: str | None = None,
    rex_block_id: str | None = None,
    rex_session: str | None = None,
    rex_window_id: str | None = None,
    mail_address: str | None = None,
    mail_generation: str | None = None,
    conversation_id: str | None = None,
    status: str | None = None,
    brief_summary: str | None = None,
    last_progress: str | None = None,
    last_checked_at: str | None = None,
    links: list[str] | None = None,
    force_reopen: bool = False,
    create_new: bool = False,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Create or update an EmployeeAssignment under lock with terminal-state-wins merge."""
    valid_statuses = EMPLOYEE_ACTIVE_STATUSES | EMPLOYEE_TERMINAL_STATUSES
    if status is not None and status not in valid_statuses:
        raise ValueError(f"Unsupported employee status: {status!r}")

    ts = now_iso or utc_now_iso()
    result_box: list[dict[str, Any]] = []

    def _mutate(ledger: dict[str, Any]) -> None:
        employees: list[dict[str, Any]] = ledger.setdefault("employees", [])
        existing: dict[str, Any] | None = None
        if emp_id:
            existing = next((e for e in employees if e.get("id") == emp_id), None)
        elif not create_new:
            match_keys = (
                ("mailAddress", mail_address),
                ("rexBlockId", rex_block_id),
                ("worktreePath", worktree_path),
                ("worktreeId", worktree_id),
                ("orcaAddress", orca_address),
            )
            for field_name, field_val in match_keys:
                if field_val:
                    existing = next(
                        (
                            e
                            for e in employees
                            if e.get(field_name) == field_val
                            and e.get("status") not in EMPLOYEE_TERMINAL_STATUSES
                        ),
                        None,
                    )
                    if existing is not None:
                        break

        if existing is None:
            existing_ids = {str(e.get("id")) for e in employees}
            resolved_id = emp_id or _allocate_id(ledger, "E", existing_ids)
            rec: dict[str, Any] = {
                "id": resolved_id,
                "title": title or resolved_id,
                "agent": agent or "",
                "repo": repo or "",
                "worktreeId": worktree_id,
                "worktreePath": worktree_path,
                "branch": branch,
                "orcaAddress": orca_address,
                "rexBlockId": rex_block_id,
                "rexSession": rex_session,
                "rexWindowId": rex_window_id,
                "mailAddress": mail_address,
                "mailGeneration": mail_generation,
                "conversationId": conversation_id,
                "status": status or "planned",
                "briefSummary": brief_summary or "",
                "lastProgress": last_progress or "",
                "lastCheckedAt": last_checked_at or ts,
                "links": list(links or []),
                "createdAt": ts,
                "updatedAt": ts,
            }
            employees.append(rec)
            result_box.append(dict(rec))
            return

        updates = {
            "title": title,
            "agent": agent,
            "repo": repo,
            "worktreeId": worktree_id,
            "worktreePath": worktree_path,
            "branch": branch,
            "orcaAddress": orca_address,
            "rexBlockId": rex_block_id,
            "rexSession": rex_session,
            "rexWindowId": rex_window_id,
            "mailAddress": mail_address,
            "mailGeneration": mail_generation,
            "conversationId": conversation_id,
            "briefSummary": brief_summary,
            "lastProgress": last_progress,
            "lastCheckedAt": last_checked_at,
        }
        for key, val in updates.items():
            if val is not None:
                existing[key] = val
        if links is not None:
            existing["links"] = list(links)
        if status is not None:
            prev_status = existing.get("status")
            is_prev_terminal = prev_status in EMPLOYEE_TERMINAL_STATUSES
            is_next_terminal = status in EMPLOYEE_TERMINAL_STATUSES
            if not (is_prev_terminal and not is_next_terminal and not force_reopen):
                existing["status"] = status
        existing["updatedAt"] = ts
        result_box.append(dict(existing))

    update_state_locked(
        _sec_path(root, LEDGER_FILE), _lock_path(root), _default_ledger, _mutate
    )
    return result_box[0]


def list_employees(
    root: str,
    *,
    status: str | None = None,
    include_closed: bool = True,
) -> list[dict[str, Any]]:
    """List employee assignments from ledger.json."""
    ledger, _ = load_json_safe(_sec_path(root, LEDGER_FILE), _default_ledger)
    result: list[dict[str, Any]] = []
    for emp in ledger.get("employees") or []:
        if status is not None and emp.get("status") != status:
            continue
        if not include_closed and emp.get("status") in EMPLOYEE_TERMINAL_STATUSES:
            continue
        result.append(emp)
    return result


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    for key, val in patch.items():
        if isinstance(val, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], val)
        else:
            base[key] = val
    return base


def update_workbench_config(
    root: str,
    patch: dict[str, Any] | None = None,
    *,
    capabilities: dict[str, bool] | None = None,
    rex_session: Any = _UNSET,
    rex_fallback_wake: bool | None = None,
    agy_args: list[str] | None = None,
    add_repo_root: str | list[str] | tuple[str, ...] | None = None,
    remove_repo_root: str | list[str] | tuple[str, ...] | None = None,
    add_repo: str | list[str] | tuple[str, ...] | None = None,
    remove_repo: str | list[str] | tuple[str, ...] | None = None,
    worktree_base_dir: Any = _UNSET,
) -> dict[str, Any]:
    """Update .secretary/workbench.json under lock, upgrading schemaVersion to 2."""
    warnings: list[str] = []

    def _apply_capabilities(target_caps: dict[str, Any], incoming: dict[str, Any]) -> None:
        for key in incoming:
            if key != "orca" and key not in _VALID_CAPABILITIES:
                raise ValueError(f"Unsupported capability: {key!r}")
        if "orca" in incoming:
            warn_msg = "Capability 'orca' is a deprecated alias for 'rex'; mapped to 'capabilities.rex'."
            if warn_msg not in warnings:
                warnings.append(warn_msg)
            if "rex" not in incoming:
                target_caps["rex"] = bool(incoming["orca"])
        for key, val in incoming.items():
            if key == "orca":
                continue
            target_caps[key] = bool(val)

    def _mutate(c: dict[str, Any]) -> None:
        normalized = _normalize_workbench_config(c)
        c.clear()
        c.update(normalized)

        if patch:
            patch_copy = {k: v for k, v in patch.items() if k != "capabilities"}
            if patch_copy:
                _deep_merge(c, patch_copy)
            patch_caps = patch.get("capabilities")
            if isinstance(patch_caps, dict):
                _apply_capabilities(c["capabilities"], patch_caps)

        if capabilities is not None:
            _apply_capabilities(c["capabilities"], capabilities)

        rex_cfg = c.setdefault("rex", dict(default_workbench_config()["rex"]))
        if rex_session is not _UNSET:
            if rex_session is None or (isinstance(rex_session, str) and not rex_session.strip()):
                rex_cfg["defaultSession"] = None
            else:
                rex_cfg["defaultSession"] = str(rex_session).strip()
        if rex_fallback_wake is not None:
            rex_cfg["fallbackWakeOnIdle"] = bool(rex_fallback_wake)
        if agy_args is not None:
            rex_cfg["agyArgs"] = [str(a) for a in agy_args]

        git_cfg = c.setdefault("git", dict(default_workbench_config()["git"]))
        roots = _dedupe_canonical_paths(
            git_cfg.get("repoRoots") if isinstance(git_cfg.get("repoRoots"), list) else []
        )
        add_roots = _coerce_path_list(add_repo_root)
        if add_roots:
            roots = _dedupe_canonical_paths(roots + add_roots)
        rem_roots = {_canonical_path(p) for p in _coerce_path_list(remove_repo_root)}
        if rem_roots:
            roots = [p for p in roots if p not in rem_roots]
        git_cfg["repoRoots"] = roots

        repos = _dedupe_canonical_paths(
            git_cfg.get("repos") if isinstance(git_cfg.get("repos"), list) else []
        )
        add_repos = _coerce_path_list(add_repo)
        if add_repos:
            repos = _dedupe_canonical_paths(repos + add_repos)
        rem_repos = {_canonical_path(p) for p in _coerce_path_list(remove_repo)}
        if rem_repos:
            repos = [p for p in repos if p not in rem_repos]
        git_cfg["repos"] = repos

        if worktree_base_dir is not _UNSET:
            if worktree_base_dir is None or (
                isinstance(worktree_base_dir, str) and not worktree_base_dir.strip()
            ):
                git_cfg["worktreeBaseDir"] = None
            else:
                git_cfg["worktreeBaseDir"] = _canonical_path(str(worktree_base_dir))
        else:
            existing_base = git_cfg.get("worktreeBaseDir")
            if isinstance(existing_base, str):
                git_cfg["worktreeBaseDir"] = (
                    _canonical_path(existing_base) if existing_base.strip() else None
                )

        c["schemaVersion"] = 2
        c["capabilities"].pop("orca", None)

    cfg, lock_warns = update_state_locked(
        _sec_path(root, WORKBENCH_CONFIG),
        _lock_path(root),
        default_workbench_config,
        _mutate,
    )
    result = dict(cfg)
    result["warnings"] = list(lock_warns) + warnings
    return result


def archive_inbox_file(
    root: str, filename: str, dest_subdir: str = "archive"
) -> dict[str, Any]:
    """Move an inbox file into archive/, notes/, or recipes/ safely."""
    if dest_subdir not in ("archive", "notes", "recipes"):
        raise ValueError(f"Unsupported destination subdir: {dest_subdir!r}")
    abs_root = os.path.abspath(root)
    wb_real = os.path.realpath(abs_root)
    inbox_dir = os.path.join(abs_root, "inbox")
    inbox_real = os.path.realpath(inbox_dir)
    if not _is_within_dir(inbox_real, wb_real) or inbox_real == wb_real:
        raise ValueError("Inbox directory escapes workbench root")

    src = os.path.abspath(os.path.join(inbox_dir, filename))
    if not _is_within_dir(src, inbox_dir) or src == inbox_dir or not os.path.lexists(src):
        raise FileNotFoundError(f"Inbox file not found: {filename}")
    src_real = os.path.realpath(src)
    if (
        not _is_within_dir(src_real, wb_real)
        or not _is_within_dir(src_real, inbox_real)
        or src_real == inbox_real
    ):
        raise ValueError(f"Inbox file escapes workbench root: {filename}")
    if not os.path.isfile(src_real):
        raise FileNotFoundError(f"Inbox file not found: {filename}")

    dest_dir = os.path.join(abs_root, dest_subdir)
    dest_dir_real = os.path.realpath(dest_dir)
    if not _is_within_dir(dest_dir_real, wb_real) or dest_dir_real == wb_real:
        raise ValueError(f"Destination directory escapes workbench root: {dest_subdir}")
    os.makedirs(dest_dir_real, exist_ok=True)

    dest_name = os.path.basename(src)
    dest = os.path.join(dest_dir, dest_name)
    dest_real = os.path.realpath(dest)
    if (
        not _is_within_dir(dest_real, wb_real)
        or not _is_within_dir(dest_real, dest_dir_real)
        or dest_real == dest_dir_real
    ):
        raise ValueError(f"Destination path escapes workbench root: {dest_name}")
    if os.path.lexists(dest) or os.path.lexists(dest_real):
        raise FileExistsError(f"Destination file already exists: {dest}")

    if not os.path.islink(src):
        try:
            os.link(src, dest_real)
            os.unlink(src)
            return {"ok": True, "source": src, "destination": dest}
        except FileExistsError:
            raise
        except OSError as exc:
            if exc.errno not in (errno.EXDEV, errno.EPERM, errno.ENOTSUP, errno.EOPNOTSUPP):
                raise
            if os.path.lexists(dest_real):
                raise FileExistsError(f"Destination file already exists: {dest}") from exc

    shutil.move(src, dest_real)
    return {"ok": True, "source": src, "destination": dest}


def _list_inbox_files(root: str) -> list[str]:
    inbox_dir = os.path.join(os.path.abspath(root), "inbox")
    if not os.path.isdir(inbox_dir):
        return []
    return sorted(
        name
        for name in os.listdir(inbox_dir)
        if not name.startswith(".") and os.path.isfile(os.path.join(inbox_dir, name))
    )


def _find_due_reminders(items: list[dict[str, Any]], now_epoch: float) -> list[dict[str, Any]]:
    due: list[dict[str, Any]] = []
    for it in items:
        status = it.get("status")
        if status in ITEM_TERMINAL_STATUSES:
            continue
        if status == "snoozed":
            snooze_ts = parse_iso_ts(it.get("snoozeUntil"))
            if snooze_ts is not None and snooze_ts <= now_epoch:
                due.append(it)
            continue
        due_ts = parse_iso_ts(it.get("dueAt"))
        if due_ts is not None and due_ts <= now_epoch:
            due.append(it)
    due.sort(key=lambda x: (_PRIORITY_RANK.get(x.get("priority", "normal"), 1), x.get("dueAt") or "", x.get("id") or ""))
    return due


def _append_archive_markdown(root: str, archived_items: list[dict[str, Any]], now_iso: str) -> str | None:
    if not archived_items:
        return None
    ym = now_iso[:7]
    rel_path = os.path.join("archive", ym, "ledger-archive.md")
    abs_path = os.path.join(os.path.abspath(root), rel_path)
    os.makedirs(os.path.dirname(abs_path), exist_ok=True)
    is_new = not os.path.exists(abs_path)
    lines: list[str] = []
    if is_new:
        lines.append(f"# Ledger Archive ({ym})\n\n")
    for it in sorted(archived_items, key=lambda x: str(x.get("id") or "")):
        closed_at = it.get("closedAt") or it.get("updatedAt") or ""
        lines.append(
            f"- [{it.get('id')}] ({it.get('kind')}/{it.get('status')}) "
            f"**{it.get('title')}** — closedAt: `{closed_at}` | priority: `{it.get('priority')}`\n"
        )
    with open(abs_path, "a", encoding="utf-8") as fh:
        fh.writelines(lines)
        fh.flush()
        os.fsync(fh.fileno())
    return rel_path


def _load_radar_summary(root: str) -> dict[str, Any]:
    radar_path = _sec_path(root, RADAR_CACHE_FILE)
    pr_path = _sec_path(root, PR_COMMENTS_FILE)
    radar, _ = load_json_safe(radar_path, dict) if os.path.exists(radar_path) else ({}, [])
    pr_comments, _ = load_json_safe(pr_path, dict) if os.path.exists(pr_path) else ({}, [])
    return {"radar": radar, "prComments": pr_comments}


def _format_employee_identity(emp: dict[str, Any]) -> str:
    parts: list[str] = []
    endpoint = emp.get("rexBlockId") or emp.get("orcaAddress")
    if endpoint:
        parts.append(f"`{endpoint}`")
    mail_addr = emp.get("mailAddress")
    if isinstance(mail_addr, str) and mail_addr:
        parts.append(f"mail:`{mail_addr[:12]}`")
    return f" [{' | '.join(parts)}]" if parts else ""


def render_employees_markdown(employees: list[dict[str, Any]]) -> str:
    """Deterministically render EMPLOYEES.md content."""
    active_emps = sorted(
        [e for e in employees if e.get("status") not in EMPLOYEE_TERMINAL_STATUSES],
        key=lambda e: str(e.get("id") or ""),
    )
    closed_emps = sorted(
        [e for e in employees if e.get("status") in EMPLOYEE_TERMINAL_STATUSES],
        key=lambda e: str(e.get("id") or ""),
    )

    emp_lines = ["# Employees\n", "\n## Active\n"]
    if active_emps:
        for e in active_emps:
            branch = f" (`{e['branch']}`)" if e.get("branch") else ""
            ident = _format_employee_identity(e)
            prog = f" — {e['lastProgress']}" if e.get("lastProgress") else ""
            emp_lines.append(
                f"- [{e['id']}] `{e['status']}` **{e['title']}** ({e.get('agent') or 'agent'}){branch}{ident}{prog}\n"
            )
    else:
        emp_lines.append("- _None_\n")

    emp_lines.append("\n## Closed\n")
    if closed_emps:
        for e in closed_emps:
            emp_lines.append(f"- [{e['id']}] `{e['status']}` {e['title']}\n")
    else:
        emp_lines.append("- _None_\n")
    return "".join(emp_lines)


def render_dashboard_markdown(
    *,
    due_items: list[dict[str, Any]] | None = None,
    inbox_files: list[str] | None = None,
    employees: list[dict[str, Any]] | None = None,
    open_items: list[dict[str, Any]] | None = None,
    radar_summary: dict[str, Any] | None = None,
) -> str:
    """Deterministically render DASHBOARD.md content."""
    due_list = list(due_items or [])
    inbox_list = list(inbox_files or [])
    emp_list = list(employees or [])
    open_list = list(open_items or [])
    ext = radar_summary or {"radar": {}, "prComments": {}}

    active_emps = sorted(
        [e for e in emp_list if e.get("status") not in EMPLOYEE_TERMINAL_STATUSES],
        key=lambda e: str(e.get("id") or ""),
    )

    dash_lines = ["# Secretary Dashboard\n", "\n## Due Reminders & Tasks\n"]
    if due_list:
        for it in due_list:
            dash_lines.append(
                f"- [{it['id']}] [{it['priority']}] **{it['title']}** (due `{it.get('dueAt') or it.get('snoozeUntil')}`)\n"
            )
    else:
        dash_lines.append("- _No due items_\n")

    dash_lines.append("\n## Inbox Backlog\n")
    if inbox_list:
        for name in inbox_list:
            dash_lines.append(f"- `inbox/{name}`\n")
    else:
        dash_lines.append("- _Empty_\n")

    dash_lines.append("\n## Active Employees\n")
    if active_emps:
        for e in active_emps:
            ident = _format_employee_identity(e)
            dash_lines.append(f"- [{e['id']}] `{e['status']}` **{e['title']}**{ident}\n")
    else:
        dash_lines.append("- _No active employees_\n")

    dash_lines.append("\n## External Radar\n")
    radar_data = ext.get("radar") or {}
    pr_data = ext.get("prComments") or {}
    if radar_data or pr_data:
        if radar_data:
            prs = radar_data.get("prs") or []
            issues = radar_data.get("linearIssues") or []
            dash_lines.append(
                f"- Radar cache: {len(prs)} PR(s), {len(issues)} Linear issue(s)\n"
            )
        if pr_data:
            threads = pr_data.get("items") or pr_data.get("threads") or []
            dash_lines.append(f"- PR comments cache: {len(threads)} item(s)\n")
    else:
        dash_lines.append("- _No radar cache_\n")

    # Needs Human unified at the bottom
    needs_human_lines: list[str] = []
    for e in active_emps:
        if e.get("status") == "needs_human":
            needs_human_lines.append(
                f"- [{e['id']}] Employee `{e['title']}`: {e.get('lastProgress') or 'needs human'}\n"
            )
    for it in open_list:
        if it.get("kind") == "decision":
            needs_human_lines.append(f"- [{it['id']}] Decision: **{it['title']}**\n")
    for item in (pr_data.get("needsHuman") or []):
        if isinstance(item, dict):
            needs_human_lines.append(
                f"- [PR] {item.get('summary') or item.get('key') or 'PR item'}\n"
            )

    dash_lines.append("\n## Needs Human\n")
    if needs_human_lines:
        dash_lines.extend(needs_human_lines)
    else:
        dash_lines.append("- _None_\n")
    return "".join(dash_lines)


def render_views(
    root: str,
    *,
    ledger: dict[str, Any] | None = None,
    now_iso: str | None = None,
) -> dict[str, str]:
    """Deterministically render DASHBOARD.md, TASKS.md, and EMPLOYEES.md."""
    abs_root = os.path.abspath(root)
    if ledger is None:
        ledger, _ = load_json_safe(_sec_path(abs_root, LEDGER_FILE), _default_ledger)
    ts_iso = now_iso or ledger.get("lastTidyAt") or utc_now_iso()
    now_epoch = parse_iso_ts(ts_iso) or 0.0

    items = list(ledger.get("items") or [])
    employees = list(ledger.get("employees") or [])
    inbox_files = _list_inbox_files(abs_root)
    due_items = _find_due_reminders(items, now_epoch)
    ext = _load_radar_summary(abs_root)

    # --- TASKS.md ---
    def _item_sort_key(it: dict[str, Any]) -> tuple[int, str, str]:
        return (
            _PRIORITY_RANK.get(it.get("priority", "normal"), 1),
            str(it.get("dueAt") or "9999"),
            str(it.get("id") or ""),
        )

    open_items = sorted([i for i in items if i.get("status") == "open"], key=_item_sort_key)
    snoozed_items = sorted([i for i in items if i.get("status") == "snoozed"], key=_item_sort_key)
    closed_items = sorted(
        [i for i in items if i.get("status") in ITEM_TERMINAL_STATUSES],
        key=lambda i: str(i.get("id") or ""),
    )

    task_lines = ["# Tasks\n", "\n## Open\n"]
    if open_items:
        for it in open_items:
            due = f" (due `{it['dueAt']}`)" if it.get("dueAt") else ""
            task_lines.append(
                f"- [{it['id']}] [{it['priority']}] ({it['kind']}) **{it['title']}**{due}\n"
            )
    else:
        task_lines.append("- _None_\n")

    task_lines.append("\n## Snoozed\n")
    if snoozed_items:
        for it in snoozed_items:
            until = f" (until `{it['snoozeUntil']}`)" if it.get("snoozeUntil") else ""
            task_lines.append(f"- [{it['id']}] ({it['kind']}) **{it['title']}**{until}\n")
    else:
        task_lines.append("- _None_\n")

    task_lines.append("\n## Closed\n")
    if closed_items:
        for it in closed_items:
            task_lines.append(f"- [{it['id']}] ({it['status']}) {it['title']}\n")
    else:
        task_lines.append("- _None_\n")

    rendered = {
        "DASHBOARD.md": render_dashboard_markdown(
            due_items=due_items,
            inbox_files=inbox_files,
            employees=employees,
            open_items=open_items,
            radar_summary=ext,
        ),
        "TASKS.md": "".join(task_lines),
        "EMPLOYEES.md": render_employees_markdown(employees),
    }
    for filename, content in rendered.items():
        _atomic_write_text(os.path.join(abs_root, filename), content)
    return rendered


def tidy_workbench(
    root: str, now_iso: str | None = None
) -> dict[str, Any]:
    """Run workbench tidy: check due items/inbox, archive aged closed items, render views."""
    abs_root = os.path.abspath(root)
    ts_iso = now_iso or utc_now_iso()
    now_epoch = parse_iso_ts(ts_iso)
    if now_epoch is None:
        raise ValueError(f"Invalid now_iso: {now_iso!r}")

    raw_cfg, cfg_warns = load_json_safe(
        _sec_path(abs_root, WORKBENCH_CONFIG), default_workbench_config
    )
    cfg = _normalize_workbench_config(raw_cfg)
    archive_days = int(cfg.get("archiveAfterDays", 14))
    archive_cutoff = now_epoch - archive_days * 86400

    archived_box: list[dict[str, Any]] = []
    archive_file_box: list[str | None] = [None]

    def _mutate(ledger: dict[str, Any]) -> None:
        items = ledger.get("items") or []
        to_archive: list[dict[str, Any]] = []
        kept: list[dict[str, Any]] = []
        for it in items:
            if it.get("status") in ITEM_TERMINAL_STATUSES:
                ref_ts = parse_iso_ts(it.get("closedAt") or it.get("updatedAt"))
                if ref_ts is not None and ref_ts <= archive_cutoff:
                    to_archive.append(it)
                    continue
            kept.append(it)
        archive_file_box[0] = _append_archive_markdown(abs_root, to_archive, ts_iso)
        archived_box[:] = to_archive
        ledger["items"] = kept
        ledger["lastTidyAt"] = ts_iso

    ledger, ledger_warns = update_state_locked(
        _sec_path(abs_root, LEDGER_FILE), _lock_path(abs_root), _default_ledger, _mutate
    )
    archive_file = archive_file_box[0]
    render_views(abs_root, ledger=ledger, now_iso=ts_iso)

    due_items = _find_due_reminders(ledger.get("items") or [], now_epoch)
    inbox_files = _list_inbox_files(abs_root)
    needs_human_count = sum(
        1 for e in (ledger.get("employees") or []) if e.get("status") == "needs_human"
    ) + sum(
        1
        for i in (ledger.get("items") or [])
        if i.get("kind") == "decision" and i.get("status") == "open"
    )

    return {
        "ok": True,
        "root": abs_root,
        "dueReminders": [i["id"] for i in due_items],
        "unprocessedInbox": inbox_files,
        "archivedCount": len(archived_box),
        "archiveFile": archive_file,
        "needsHumanCount": needs_human_count,
        "views": list(RENDERED_VIEWS),
        "lastTidyAt": ts_iso,
        "warnings": cfg_warns + ledger_warns,
    }
