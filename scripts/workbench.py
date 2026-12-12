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
    """Return the default workbench.json configuration."""
    return {
        "schemaVersion": 1,
        "capabilities": {
            "orca": True,
            "github": True,
            "linear": True,
            "prComments": True,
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
            if worktree_id:
                existing = next(
                    (
                        e
                        for e in employees
                        if e.get("worktreeId") == worktree_id
                        and e.get("status") not in EMPLOYEE_TERMINAL_STATUSES
                    ),
                    None,
                )
            if existing is None and orca_address:
                existing = next(
                    (
                        e
                        for e in employees
                        if e.get("orcaAddress") == orca_address
                        and e.get("status") not in EMPLOYEE_TERMINAL_STATUSES
                    ),
                    None,
                )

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


def update_workbench_config(root: str, patch: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge a patch into .secretary/workbench.json under lock."""
    cfg, _ = update_state_locked(
        _sec_path(root, WORKBENCH_CONFIG),
        _lock_path(root),
        default_workbench_config,
        lambda c: _deep_merge(c, patch),
    )
    return cfg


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

    # --- EMPLOYEES.md ---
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
            prog = f" — {e['lastProgress']}" if e.get("lastProgress") else ""
            emp_lines.append(
                f"- [{e['id']}] `{e['status']}` **{e['title']}** ({e.get('agent') or 'agent'}){branch}{prog}\n"
            )
    else:
        emp_lines.append("- _None_\n")

    emp_lines.append("\n## Closed\n")
    if closed_emps:
        for e in closed_emps:
            emp_lines.append(f"- [{e['id']}] `{e['status']}` {e['title']}\n")
    else:
        emp_lines.append("- _None_\n")

    # --- DASHBOARD.md ---
    dash_lines = ["# Secretary Dashboard\n", "\n## Due Reminders & Tasks\n"]
    if due_items:
        for it in due_items:
            dash_lines.append(
                f"- [{it['id']}] [{it['priority']}] **{it['title']}** (due `{it.get('dueAt') or it.get('snoozeUntil')}`)\n"
            )
    else:
        dash_lines.append("- _No due items_\n")

    dash_lines.append("\n## Inbox Backlog\n")
    if inbox_files:
        for name in inbox_files:
            dash_lines.append(f"- `inbox/{name}`\n")
    else:
        dash_lines.append("- _Empty_\n")

    dash_lines.append("\n## Active Employees\n")
    if active_emps:
        for e in active_emps:
            dash_lines.append(f"- [{e['id']}] `{e['status']}` **{e['title']}**\n")
    else:
        dash_lines.append("- _No active employees_\n")

    dash_lines.append("\n## External Radar\n")
    radar_data = ext["radar"]
    pr_data = ext["prComments"]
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
            needs_human_lines.append(f"- [{e['id']}] Employee `{e['title']}`: {e.get('lastProgress') or 'needs human'}\n")
    for it in open_items:
        if it.get("kind") == "decision":
            needs_human_lines.append(f"- [{it['id']}] Decision: **{it['title']}**\n")
    for item in (pr_data.get("needsHuman") or []):
        if isinstance(item, dict):
            needs_human_lines.append(f"- [PR] {item.get('summary') or item.get('key') or 'PR item'}\n")

    dash_lines.append("\n## Needs Human\n")
    if needs_human_lines:
        dash_lines.extend(needs_human_lines)
    else:
        dash_lines.append("- _None_\n")

    rendered = {
        "DASHBOARD.md": "".join(dash_lines),
        "TASKS.md": "".join(task_lines),
        "EMPLOYEES.md": "".join(emp_lines),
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

    cfg, cfg_warns = load_json_safe(
        _sec_path(abs_root, WORKBENCH_CONFIG), default_workbench_config
    )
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
