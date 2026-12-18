"""One-shot employee worktree preparation, atomic registration/mail, and rex launch."""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
from typing import Any

import employees
import layout
import letters
from notes import require_secretary
import workbench as wb


_HEX40 = re.compile(r"[0-9a-f]{40}")
_HEX64 = re.compile(r"[0-9a-f]{64}")
_GIT_STRIP_ENV = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
    "GIT_COMMON_DIR",
    "GIT_PREFIX",
)


class _Denied(Exception):
    """Carry PermissionError past workbench._directory's `except OSError` handler."""


def _require(condition: Any, message: str, exc_type: type[Exception] = ValueError) -> None:
    if not condition:
        raise exc_type(message)


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip()) and "\0" not in value


def _is_git_sha(value: Any) -> bool:
    return isinstance(value, str) and (_HEX40.fullmatch(value) is not None or _HEX64.fullmatch(value) is not None)


def _is_hex64(value: Any) -> bool:
    return isinstance(value, str) and _HEX64.fullmatch(value) is not None


def _resolve_bin(name: str, override: str | None) -> str:
    if override is not None:
        _require(_nonempty(override), f"Expected a non-empty {name}_bin")
        resolved = override if os.path.isabs(override) else shutil.which(override)
    else:
        search = os.pathsep.join(p for p in os.get_exec_path() if os.path.isabs(p))
        resolved = shutil.which(name, path=search)
    _require(
        resolved and os.path.isabs(resolved) and os.path.isfile(resolved) and os.access(resolved, os.X_OK),
        f"Executable {name} binary not found",
    )
    return resolved


def _check_existing_dir(cur: str, part: str) -> None:
    try:
        info = os.lstat(cur)
    except OSError as exc:
        raise ValueError("Inaccessible employee directory component") from exc
    _require(stat.S_ISDIR(info.st_mode), "Employee path must not traverse files or symlinks")
    _require(info.st_uid == os.geteuid(), "Employee directory must be owned by the current user")
    parent = os.path.dirname(cur)
    try:
        entries = os.listdir(parent)
    except OSError as exc:
        raise ValueError("Inaccessible employee parent directory") from exc
    _require(part in entries, "Ambiguous case-folding alias in employee path")


def _normalize_target_path(root: str, path: str) -> tuple[str, str]:
    """Normalize `<desk>/worktrees/...` or `worktrees/...` and reject traversal/symlinks/case aliases."""
    _require(isinstance(path, str) and bool(path.strip()) and "\0" not in path,
             "Expected a non-empty path under worktrees/")
    _require(".." not in path.split("/") and os.path.normpath(path) == path,
             "Expected a normalized path without traversal")
    croot = os.path.realpath(root)
    base = os.path.join(croot, "worktrees")

    if os.path.isabs(path):
        candidate = path
        if path.startswith(root + os.sep) and root != croot:
            candidate = croot + path[len(root):]
        elif sys.platform == "darwin" and path.startswith(("/var/", "/tmp/")) and croot.startswith("/private/"):
            alt = "/private" + path
            if alt.startswith(base + os.sep):
                candidate = alt
        _require(candidate.startswith(base + os.sep), "Employee directory must be inside worktrees/")
        rel = candidate[len(croot) + 1:]
    else:
        _require(path.startswith("worktrees/") and len(path) > len("worktrees/"),
                 "Employee directory must be inside worktrees/")
        rel = path
        candidate = os.path.join(croot, rel)

    cur = croot
    for part in rel.split("/"):
        _require(part not in ("", ".", ".."), "Invalid employee path component")
        cur = os.path.join(cur, part)
        if os.path.lexists(cur):
            _check_existing_dir(cur, part)
        else:
            break
    return candidate, rel


def _mkdir_parents(croot: str, parts: list[str], created_dirs: list[str]) -> None:
    cur = croot
    for part in parts:
        cur = os.path.join(cur, part)
        if os.path.lexists(cur):
            _check_existing_dir(cur, part)
        else:
            os.mkdir(cur, 0o700)
            created_dirs.append(cur)


def _is_directory_registered(croot: str, canonical: str) -> tuple[bool, str | None]:
    """Check under shared lock whether canonical is currently registered."""
    try:
        with wb.documents(croot) as (_, _, state):
            for tree in state.get("trees", {}).values():
                if not employees.registered(tree):
                    continue
                tree_path = tree.get("path")
                if tree_path == canonical:
                    return True, None
                if isinstance(tree_path, str) and os.path.exists(canonical) and os.path.exists(tree_path):
                    if os.path.samefile(tree_path, canonical):
                        return True, None
        return False, None
    except Exception as exc:
        return True, str(exc)


def _rollback_stage1(
    repo: str | None,
    target: str,
    git_bin: str | None,
    git_env: dict[str, str] | None,
    created_worktree: bool,
    created_dirs: list[str],
) -> list[str]:
    notes: list[str] = []
    if created_worktree and repo is not None and git_bin is not None:
        try:
            proc = subprocess.run(
                [git_bin, "-C", repo, "worktree", "remove", "--force", target],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=git_env,
            )
            if proc.returncode != 0:
                notes.append(f"git worktree remove failed (exit {proc.returncode})")
        except OSError as exc:
            notes.append(f"git worktree remove failed ({exc})")
    for directory in reversed(created_dirs):
        try:
            os.rmdir(directory)
        except OSError as exc:
            notes.append(f"rmdir {directory} failed ({exc})")
    return notes


_BLOCK_CLOSE_TIMEOUT = 15.0
_ERROR_MAX_CHARS = 512


def _sanitize_error(
    message: str,
    *,
    generation: str | None,
    text: str | None,
) -> str:
    out = message
    for secret in (generation, text):
        if isinstance(secret, str) and secret:
            out = out.replace(secret, "[redacted]")
    return out


def _truncate_error(message: str, limit: int = _ERROR_MAX_CHARS) -> str:
    if len(message) <= limit:
        return message
    return message[:limit - 1] + "…"


def _extract_generation(argv: list[str]) -> str | None:
    prefix = f"{layout.ENV_GENERATION}="
    for item in argv:
        if item.startswith(prefix):
            return item[len(prefix):]
    return None


def launch(
    root: str,
    path: str,
    *,
    text: str,
    repo: str | None = None,
    sha: str | None = None,
    source_repo: str | None = None,
    ref: str | None = None,
    replace: str | None = None,
    agy_args: list[str] | tuple[str, ...] | None = None,
    auto: bool = False,
    rex_session: str | None = None,
    idempotency_key: str | None = None,
    agy_bin: str | None = None,
    rex_bin: str | None = None,
    git_bin: str | None = None,
    rex_timeout: float = 30.0,
    now: float | None = None,
) -> dict[str, Any]:
    """Prepare worktree, atomically register + send initial mail, and launch rex run."""
    # Stage 0: Read-only preflight (zero side effects).
    require_secretary(root)
    croot = os.path.realpath(root)

    _require(not (repo is not None and replace is not None),
             "Cannot combine --repo with --replace")
    if repo is not None:
        _require(_nonempty(repo), "Expected a non-empty repo path")
        _require(_is_git_sha(sha), "Expected a 40 or 64 lowercase hex sha when --repo is specified")
    elif sha is not None:
        _require(_nonempty(sha), "Expected nonblank employee labels")

    if source_repo is not None:
        _require(_nonempty(source_repo), "Expected nonblank employee labels")
    if ref is not None:
        _require(_nonempty(ref), "Expected nonblank employee labels")
    _require(replace is None or _is_hex64(replace), "Expected a 64-hex employee id for replace")

    if rex_session is not None:
        _require(_nonempty(rex_session) and not rex_session.startswith("-"),
                 "Expected a non-empty rex_session without NUL or leading '-'")

    _require(
        isinstance(rex_timeout, (int, float))
        and not isinstance(rex_timeout, bool)
        and math.isfinite(rex_timeout)
        and rex_timeout > 0,
        "Expected a positive finite rex_timeout",
    )

    extra_agy_args = employees.expand_agy_args(agy_args, auto=auto)
    employees._merge_settings_args(croot, extra_agy_args)
    letters.validate_secretary_send(text=text, idempotency_key=idempotency_key)

    abs_agy_bin = _resolve_bin("agy", agy_bin)
    abs_rex_bin = _resolve_bin("rex", rex_bin)
    abs_git_bin = _resolve_bin("git", git_bin) if repo is not None else None

    canonical, rel = _normalize_target_path(root, path)
    if repo is not None:
        _require(os.path.isdir(repo), "Git repo directory does not exist")
        _require(not os.path.lexists(canonical), "Target worktree path already exists")

    try:
        with wb.documents(croot) as (_, _, state):
            try:
                wb.check_secretary_session(state)
            except PermissionError as exc:
                raise _Denied(exc) from None

            trees = state["trees"]
            current: list[str] = []
            for key, tree in trees.items():
                if not employees.registered(tree):
                    continue
                tree_path = tree.get("path")
                if tree_path == canonical:
                    current.append(key)
                elif isinstance(tree_path, str) and os.path.exists(canonical) and os.path.isdir(tree_path):
                    if os.path.samefile(tree_path, canonical):
                        raise ValueError("Directory already registered under another path")
            _require(
                current == ([] if replace is None else [replace]),
                "Registration changed; replace must match the current id at this directory",
            )
            if replace is not None:
                employees.check_location(croot, trees[replace])
    except _Denied as exc:
        raise exc.args[0] from None

    # Stage 1: Directory / git worktree preparation.
    created_dirs: list[str] = []
    created_worktree = False
    git_env = {k: v for k, v in os.environ.items() if k not in _GIT_STRIP_ENV} if repo is not None else None
    rel_parts = rel.split("/")

    try:
        if repo is None:
            if os.path.lexists(canonical):
                _check_existing_dir(canonical, rel_parts[-1])
            else:
                _mkdir_parents(croot, rel_parts, created_dirs)
        else:
            assert abs_git_bin is not None and sha is not None
            _require(not os.path.lexists(canonical), "Target worktree path already exists")
            _mkdir_parents(croot, rel_parts[:-1], created_dirs)
            proc = subprocess.run(
                [abs_git_bin, "-C", repo, "worktree", "add", "--detach", "-q", canonical, sha],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=git_env,
            )
            if proc.returncode != 0:
                detail = (proc.stderr or proc.stdout or "").strip()
                raise OSError(f"git worktree add failed (exit {proc.returncode})" + (f": {detail}" if detail else ""))
            created_worktree = True
            head_proc = subprocess.run(
                [abs_git_bin, "-C", canonical, "rev-parse", "--verify", "HEAD"],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                env=git_env,
            )
            if head_proc.returncode != 0 or head_proc.stdout.strip() != sha:
                raise ValueError("Git worktree HEAD does not match expected sha")
    except Exception as exc:
        cleanup_notes = _rollback_stage1(repo, canonical, abs_git_bin, git_env, created_worktree, created_dirs)
        if cleanup_notes:
            raise type(exc)(f"{exc} (cleanup: {'; '.join(cleanup_notes)})") from exc
        raise

    # Stage 2: Single LOCK_EX atomic transaction (register + send).
    def _txn(state: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        try:
            wb.check_secretary_session(state)
        except PermissionError as exc:
            raise _Denied(exc) from None
        reg = employees.apply_register(
            state,
            croot,
            canonical,
            source_repo=source_repo,
            ref=ref,
            sha=sha,
            replace=replace,
            agy_args=extra_agy_args,
            agy_bin=abs_agy_bin,
            auto=False,
            now=now,
        )
        mail_meta = letters.apply_secretary_send(
            state,
            to=reg["id"],
            text=text,
            idempotency_key=idempotency_key,
            now=now,
        )
        return reg, mail_meta

    def _safe_rollback_stage2() -> list[str]:
        registered, check_err = _is_directory_registered(croot, canonical)
        if check_err is not None:
            return [f"worktree preserved because registration check failed: {check_err}"]
        if registered:
            return ["worktree preserved because directory is already registered"]
        return _rollback_stage1(repo, canonical, abs_git_bin, git_env, created_worktree, created_dirs)

    try:
        reg, mail_meta = wb.mutate(croot, _txn)
    except _Denied as exc:
        primary = exc.args[0]
        cleanup_notes = _safe_rollback_stage2()
        if cleanup_notes:
            raise PermissionError(f"{primary} (cleanup: {'; '.join(cleanup_notes)})") from primary
        raise primary from None
    except Exception as exc:
        cleanup_notes = _safe_rollback_stage2()
        if cleanup_notes:
            raise type(exc)(f"{exc} (cleanup: {'; '.join(cleanup_notes)})") from exc
        raise

    # Stage 3: Launch via rex run.
    emp_id = reg["id"]
    cwd = reg["cwd"]
    argv = reg["argv"]
    generation = _extract_generation(argv)
    rex_cmd = [
        abs_rex_bin,
        "run",
        "-c",
        cwd,
        "--focus=false",
        "--json",
        "--shell=none",
        *(("-s", rex_session) if rex_session is not None else ()),
        "--",
        *argv,
    ]

    def _handle_rex_failure(
        reason: str,
        *,
        preserve_worktree: bool,
        preserve_reason: str | None = None,
    ) -> OSError:
        retired_ok = False
        try:
            employees.retire(croot, emp_id)
            retired_ok = True
            retire_note = "retired"
        except Exception as retire_exc:
            retire_note = f"retire failed: {retire_exc}"

        if preserve_worktree:
            cleanup_note = preserve_reason or "worktree preserved"
        elif not retired_ok:
            cleanup_note = "worktree preserved because retire failed"
        else:
            registered, check_err = _is_directory_registered(croot, canonical)
            if check_err is not None:
                cleanup_note = f"worktree preserved because registration check failed: {check_err}"
            elif registered:
                cleanup_note = "worktree preserved because directory is registered"
            else:
                notes = _rollback_stage1(repo, canonical, abs_git_bin, git_env, created_worktree, created_dirs)
                cleanup_note = f"cleanup issues: {'; '.join(notes)}" if notes else "cleaned"

        sanitized = _sanitize_error(
            f"{reason} (employee={emp_id}; {retire_note}; {cleanup_note})",
            generation=generation,
            text=text,
        )
        return OSError(sanitized)

    try:
        proc = subprocess.run(
            rex_cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=rex_timeout,
        )
    except subprocess.TimeoutExpired as exc:
        raise _handle_rex_failure(
            f"rex run timed out after {rex_timeout}s",
            preserve_worktree=True,
            preserve_reason="worktree preserved after timeout",
        ) from exc
    except OSError as exc:
        raise _handle_rex_failure(f"rex run failed to execute: {exc}", preserve_worktree=False) from exc

    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip()
        msg = f"rex run exited with code {proc.returncode}" + (f": {detail}" if detail else "")
        raise _handle_rex_failure(msg, preserve_worktree=False)

    try:
        parsed = json.loads(proc.stdout)
    except ValueError as exc:
        raise _handle_rex_failure(
            "rex run returned invalid JSON output",
            preserve_worktree=True,
            preserve_reason="worktree preserved because rex exited 0",
        ) from exc

    block_ids = parsed.get("block_ids") if isinstance(parsed, dict) else None
    if not (isinstance(block_ids, list) and block_ids and isinstance(block_ids[0], str) and block_ids[0].strip()):
        raise _handle_rex_failure(
            "rex run JSON output missing block_ids[0]",
            preserve_worktree=True,
            preserve_reason="worktree preserved because rex exited 0",
        )

    block_id = block_ids[0].strip()
    raw_sid = parsed.get("session_id")
    session_id = raw_sid.strip() if isinstance(raw_sid, str) and raw_sid.strip() else rex_session
    raw_wid = parsed.get("window_id")
    window_id = raw_wid.strip() if isinstance(raw_wid, str) and raw_wid.strip() else None

    result: dict[str, Any] = {
        "id": emp_id,
        "cwd": cwd,
        "blockId": block_id,
        "mail": mail_meta,
    }
    try:
        assert generation is not None
        employees.bind_block(
            croot,
            emp_id,
            generation,
            block_id,
            session_id=session_id,
            window_id=window_id,
        )
    except Exception as exc:
        warn = _sanitize_error(
            f"failed to persist blockId: {exc}",
            generation=generation,
            text=text,
        )
        print(f"warning: {warn}", file=sys.stderr)
    return result


def close_block(
    block_id: str | None,
    *,
    session_id: str | None = None,
    rex_bin: str | None = None,
    timeout: float = _BLOCK_CLOSE_TIMEOUT,
    generation: str | None = None,
) -> dict[str, Any]:
    """Close a rex block outside workbench locks with structured, non-throwing degradation."""
    _require(
        isinstance(timeout, (int, float))
        and not isinstance(timeout, bool)
        and math.isfinite(timeout)
        and timeout > 0,
        "Expected a positive finite timeout",
    )

    clean_sid: str | None = None
    if isinstance(session_id, str) and "\0" not in session_id:
        stripped_sid = session_id.strip()
        if stripped_sid and not stripped_sid.startswith("-"):
            clean_sid = stripped_sid

    def _with_sid(payload: dict[str, Any]) -> dict[str, Any]:
        if clean_sid is not None and not payload.get("closed"):
            payload["sessionId"] = clean_sid
        return payload

    if block_id is None or (isinstance(block_id, str) and not block_id.strip()):
        return _with_sid({"attempted": False, "closed": False, "reason": "missing_block_id"})
    if not isinstance(block_id, str) or "\0" in block_id or block_id.strip().startswith("-"):
        return _with_sid({"attempted": False, "closed": False, "reason": "invalid_block_id"})
    clean_bid = block_id.strip()

    try:
        abs_rex_bin = _resolve_bin("rex", rex_bin)
    except ValueError as exc:
        err = _truncate_error(_sanitize_error(str(exc), generation=generation, text=None))
        return _with_sid({
            "attempted": False,
            "closed": False,
            "blockId": clean_bid,
            "reason": "rex_not_found",
            "error": err,
        })

    cmd = [
        abs_rex_bin,
        "block",
        "close",
        *(("-s", clean_sid) if clean_sid is not None else ()),
        "--",
        clean_bid,
    ]
    try:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return _with_sid({
            "attempted": True,
            "closed": False,
            "blockId": clean_bid,
            "reason": "timeout",
            "error": f"rex block close timed out after {timeout}s",
        })
    except OSError as exc:
        err = _truncate_error(_sanitize_error(str(exc), generation=generation, text=None))
        return _with_sid({
            "attempted": True,
            "closed": False,
            "blockId": clean_bid,
            "reason": "exec_error",
            "error": err,
        })

    if proc.returncode == 0:
        return {
            "attempted": True,
            "closed": True,
            "blockId": clean_bid,
            "reason": "closed",
        }

    raw_detail = proc.stderr or proc.stdout or b""
    detail = raw_detail.decode("utf-8", errors="replace").strip()
    sanitized = _sanitize_error(detail, generation=generation, text=None)
    err = _truncate_error(sanitized) if sanitized else f"rex block close exited with code {proc.returncode}"
    return _with_sid({
        "attempted": True,
        "closed": False,
        "blockId": clean_bid,
        "reason": "failed",
        "exitCode": proc.returncode,
        "error": err,
    })


def retire_and_close(
    root: str,
    emp_id: str,
    *,
    rex_bin: str | None = None,
    timeout: float = _BLOCK_CLOSE_TIMEOUT,
) -> dict[str, Any]:
    """Retire an employee first, then close its recorded rex block outside the lock."""
    res = employees.retire(root, emp_id)
    croot = os.path.realpath(root)
    try:
        with wb.documents(croot) as (_, _, state):
            tree = state.get("trees", {}).get(emp_id)
    except Exception as exc:
        err = _truncate_error(_sanitize_error(str(exc), generation=None, text=None))
        res["blockClose"] = {
            "attempted": False,
            "closed": False,
            "reason": "ledger_read_failed",
            "error": err,
        }
        return res

    block_id = tree.get("blockId") if isinstance(tree, dict) else None
    session_id = tree.get("sessionId") if isinstance(tree, dict) else None
    generation = tree.get("generation") if isinstance(tree, dict) else None
    res["blockClose"] = close_block(
        block_id,
        session_id=session_id,
        rex_bin=rex_bin,
        timeout=timeout,
        generation=generation if isinstance(generation, str) else None,
    )
    return res


def close_retired_block(
    root: str,
    emp_id: str,
    *,
    rex_bin: str | None = None,
    timeout: float = _BLOCK_CLOSE_TIMEOUT,
) -> dict[str, Any]:
    """Close the recorded rex block for an already-retired employee."""
    require_secretary(root)
    _require(_is_hex64(emp_id), "Expected a 64-hex employee id")
    _require(
        isinstance(timeout, (int, float))
        and not isinstance(timeout, bool)
        and math.isfinite(timeout)
        and timeout > 0,
        "Expected a positive finite timeout",
    )
    croot = os.path.realpath(root)
    try:
        with wb.documents(croot) as (_, _, state):
            try:
                wb.check_secretary_session(state)
            except PermissionError as exc:
                raise _Denied(exc) from None
            tree = state.get("trees", {}).get(emp_id)
            _require(isinstance(tree, dict), "Unknown employee")
            _require(
                not employees.registered(tree) and tree.get("status") == "retired",
                "Employee must be retired before closing its block",
            )
            block_id = tree.get("blockId")
            session_id = tree.get("sessionId")
            generation = tree.get("generation")
    except _Denied as exc:
        raise exc.args[0] from None

    block_close = close_block(
        block_id,
        session_id=session_id,
        rex_bin=rex_bin,
        timeout=timeout,
        generation=generation if isinstance(generation, str) else None,
    )
    return {
        "id": emp_id,
        "blockClose": block_close,
    }
