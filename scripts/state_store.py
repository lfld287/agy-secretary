from __future__ import annotations

import errno
import fcntl
import json
import os
import secrets
import stat
import tempfile
import time
from datetime import datetime, timezone
from typing import Any, Callable


class LockBusyError(Exception):
    """Raised when a non-blocking singleton lock is already held."""


class PatrolSingletonLock:
    """Non-blocking exclusive lock preventing overlapping patrol runs."""

    def __init__(self, lock_path: str, raise_on_busy: bool = True) -> None:
        self.lock_path = os.path.abspath(lock_path)
        self.raise_on_busy = raise_on_busy
        self.acquired = False
        self._fd: int | None = None

    def __enter__(self) -> PatrolSingletonLock:
        parent = os.path.dirname(self.lock_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        fd = os.open(self.lock_path, os.O_CREAT | os.O_RDWR, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            self._fd = fd
            self.acquired = True
        except OSError as exc:
            os.close(fd)
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            self.acquired = False
            if self.raise_on_busy:
                raise LockBusyError(f"Lock busy: {self.lock_path}") from exc
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None
                self.acquired = False


def utc_now_iso(now_ts: float | None = None) -> str:
    """Format a UTC timestamp as ISO-8601 (YYYY-MM-DDTHH:MM:SSZ)."""
    ts = time.time() if now_ts is None else float(now_ts)
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_default_state_dir() -> str:
    """Resolve the lightweight default state directory without creating it.

    Priority:
    1. $AGY_SECRETARY_STATE_DIR (if non-empty)
    2. $PLUGIN_DATA/state (if $PLUGIN_DATA is non-empty)
    3. ~/.local/state/agy-secretary
    """
    sec_dir = os.environ.get("AGY_SECRETARY_STATE_DIR", "").strip()
    if sec_dir:
        return os.path.abspath(os.path.expanduser(sec_dir))
    plugin_data = os.environ.get("PLUGIN_DATA", "").strip()
    if plugin_data:
        return os.path.abspath(os.path.join(os.path.expanduser(plugin_data), "state"))
    return os.path.abspath(os.path.expanduser("~/.local/state/agy-secretary"))


def parse_iso_ts(value: str | None) -> float | None:
    """Parse an ISO-8601 timestamp string into epoch seconds, or None if invalid."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    try:
        norm = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(norm)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        return None


def atomic_write_json(path: str, data: Any) -> None:
    """Atomically persist JSON via same-directory temp file + fsync + os.replace."""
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
            prefix=".state.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = tmp.name
            json.dump(data, tmp, indent=2, sort_keys=True, ensure_ascii=False)
            tmp.write("\n")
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


def load_json_safe(
    path: str,
    default_factory: Callable[[], Any],
    *,
    backup_on_corrupt: bool = False,
) -> tuple[Any, list[str]]:
    """Load JSON safely; optionally backup corrupt files to <path>.corrupt.<ts> and return default."""
    abs_path = os.path.abspath(path)
    if not os.path.exists(abs_path):
        return default_factory(), []
    default_val = default_factory()
    try:
        with open(abs_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if not isinstance(data, type(default_val)):
            raise ValueError(
                f"Expected {type(default_val).__name__}, got {type(data).__name__}"
            )
        return data, []
    except OSError as exc:
        return default_val, [f"Failed to read JSON ({exc})"]
    except (json.JSONDecodeError, ValueError) as exc:
        if not backup_on_corrupt:
            return default_val, [f"Corrupt JSON ({exc})"]
        backup_path = f"{abs_path}.corrupt.{int(time.time())}"
        if os.path.exists(backup_path):
            backup_path = f"{abs_path}.corrupt.{time.time_ns()}"
        try:
            os.replace(abs_path, backup_path)
            warn = f"Corrupt JSON ({exc}); backed up to {backup_path}"
        except OSError as move_exc:
            warn = f"Corrupt JSON ({exc}); backup failed: {move_exc}"
        return default_val, [warn]


def update_state_locked(
    path: str,
    lock_path: str,
    default_factory: Callable[[], Any],
    mutator: Callable[[Any], Any],
) -> tuple[Any, list[str]]:
    """Acquire blocking exclusive lock, reload JSON, apply mutator, and write atomically."""
    abs_lock = os.path.abspath(lock_path)
    parent = os.path.dirname(abs_lock)
    if parent:
        os.makedirs(parent, exist_ok=True)
    fd = os.open(abs_lock, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        state, warnings = load_json_safe(path, default_factory, backup_on_corrupt=True)
        res = mutator(state)
        if res is not None:
            state = res
        atomic_write_json(path, state)
        return state, warnings
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def fsync_dir(path: str | os.PathLike[str]) -> None:
    """Fsync a directory descriptor to make renames/creations durable."""
    dir_path = os.fspath(path)
    flags = os.O_RDONLY
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(dir_path, flags)
    try:
        try:
            os.fsync(fd)
        except OSError as exc:
            if exc.errno not in (errno.EINVAL, errno.EROFS, errno.EBADF):
                raise
    finally:
        os.close(fd)


def ensure_private_dir(path: str | os.PathLike[str], mode: int = 0o700) -> str:
    """Create or validate a private directory, rejecting symlinks and foreign owners."""
    abs_path = os.path.abspath(os.fspath(path))
    if os.path.lexists(abs_path):
        info = os.lstat(abs_path)
        if stat.S_ISLNK(info.st_mode):
            raise OSError(errno.ELOOP, f"Refusing symlink directory: {abs_path}")
        if not stat.S_ISDIR(info.st_mode):
            raise OSError(errno.ENOTDIR, f"Not a directory: {abs_path}")
        if info.st_uid != os.geteuid():
            raise PermissionError(f"Directory not owned by current user: {abs_path}")
    else:
        parent = os.path.dirname(abs_path)
        if parent and not os.path.exists(parent):
            os.makedirs(parent, exist_ok=True)
        try:
            os.mkdir(abs_path, mode)
        except FileExistsError:
            pass
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    if hasattr(os, "O_DIRECTORY"):
        flags |= os.O_DIRECTORY
    fd = os.open(abs_path, flags)
    try:
        finfo = os.fstat(fd)
        if not stat.S_ISDIR(finfo.st_mode):
            raise OSError(errno.ENOTDIR, f"Not a directory: {abs_path}")
        if finfo.st_uid != os.geteuid():
            raise PermissionError(f"Directory not owned by current user: {abs_path}")
        if stat.S_IMODE(finfo.st_mode) != mode:
            os.fchmod(fd, mode)
    finally:
        os.close(fd)
    return abs_path


def read_json_strict(path: str | os.PathLike[str]) -> Any:
    """Strictly read a regular, owned, non-symlink, single-link JSON file."""
    abs_path = os.path.abspath(os.fspath(path))
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(abs_path, flags)
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Expected regular file: {abs_path}")
        if info.st_nlink != 1:
            raise ValueError(f"Refusing hard-linked file (st_nlink={info.st_nlink}): {abs_path}")
        if info.st_uid != os.geteuid():
            raise PermissionError(f"File not owned by current user: {abs_path}")
        with os.fdopen(fd, "r", encoding="utf-8") as fh:
            fd = -1
            return json.load(fh)
    finally:
        if fd >= 0:
            os.close(fd)


def atomic_write_json_private(
    path: str | os.PathLike[str],
    data: Any,
    *,
    mode: int = 0o600,
) -> None:
    """Atomically write JSON with strict mode (0o600), O_NOFOLLOW, fsync, and parent dir fsync."""
    abs_path = os.path.abspath(os.fspath(path))
    if os.path.lexists(abs_path):
        info = os.lstat(abs_path)
        if stat.S_ISLNK(info.st_mode):
            raise OSError(errno.ELOOP, f"Refusing to overwrite symlink: {abs_path}")
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"Target is not a regular file: {abs_path}")
        if info.st_uid != os.geteuid():
            raise PermissionError(f"Target not owned by current user: {abs_path}")
    parent = os.path.dirname(abs_path)
    tmp_path = os.path.join(parent, f".{os.path.basename(abs_path)}.{secrets.token_hex(8)}.tmp")
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(tmp_path, flags, mode)
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fd = -1
            json.dump(data, fh, indent=2, sort_keys=True, ensure_ascii=False)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, abs_path)
        tmp_path = ""
        fsync_dir(parent)
    finally:
        if fd >= 0:
            os.close(fd)
        if tmp_path and os.path.lexists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
