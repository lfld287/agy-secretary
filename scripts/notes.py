"""Secretary-only Markdown topics. The file bytes are the entire saved note."""
from __future__ import annotations

import hashlib
import os
import re
import unicodedata

from layout import TOPIC_DIRS
import workbench as wb


_TEXT_LIMIT = 4096
_REVISION = re.compile(r"[0-9a-f]{64}")


def require_secretary(root: str) -> None:
    """Allow only the secretary process running directly inside its workbench."""
    try:
        same = isinstance(root, str) and os.path.samefile(root, os.getcwd())
    except (OSError, ValueError):
        same = False
    if (not same or wb.check_env_is_employee()
            or any(name.startswith("AGY_SECRETARY_") for name in os.environ)):
        raise ValueError("Expected the current workbench directory and secretary role")


def _check_request(root: str, kind: str) -> None:
    require_secretary(root)
    if not isinstance(kind, str) or kind not in TOPIC_DIRS:
        raise ValueError("Expected note kind project, user or followup")


def _check_key(key: str) -> None:
    if (not isinstance(key, str) or not 1 <= len(key) <= 160
            or not key.isprintable() or key != key.strip() or key.startswith(".")
            or any(c in key for c in "/\\:") or unicodedata.normalize("NFC", key) != key
            or len((key + ".md").encode("utf-8")) > 255):
        raise ValueError("Expected a safe NFC topic name of 1–160 characters, at most 252 UTF-8 bytes")


def _check_text(text: str) -> None:
    if not isinstance(text, str) or len(text) > _TEXT_LIMIT or not text.strip() or "\0" in text:
        raise ValueError("Expected nonblank note text of at most 4096 characters without NUL")


def _names(folder: int, requested: str | None = None) -> dict[str, str]:
    # Some macOS volumes return decomposed names. Keep the actual spelling for
    # I/O but expose one NFC key and never silently open a case-folded alias.
    names: dict[str, str] = {}
    seen: set[str] = set()
    for name in os.listdir(folder):
        if name.startswith(".") or not name.lower().endswith(".md"):
            continue
        key = unicodedata.normalize("NFC", name[:-3])
        _check_key(key)
        folded = key.casefold()
        if (not name.endswith(".md") or folded in seen
                or (requested is not None and requested != key and requested.casefold() == folded)):
            raise ValueError("Ambiguous topic name or non-lowercase .md extension")
        seen.add(folded)
        names[key] = name
    return names


def _topic(folder: int, name: str) -> tuple[str, str, int]:
    info = os.stat(name, dir_fd=folder, follow_symlinks=False)
    if info.st_size > 4 * _TEXT_LIMIT:
        raise ValueError("Note exceeds text limit")
    raw = wb.read_bytes(folder, name)
    text = raw.decode("utf-8")
    _check_text(text)
    return text, hashlib.sha256(raw).hexdigest(), info.st_mtime_ns


def inventory(desk_fd: int) -> list[dict]:
    """Collect source documents for generated pages under the caller's desk lock."""
    result = []
    for kind, directory in TOPIC_DIRS.items():
        with wb.private_dir(desk_fd, directory) as folder:
            for key, name in sorted(_names(folder).items()):
                text, _, stamp = _topic(folder, name)
                result.append(dict(kind=kind, key=key, path=f"{directory}/{name}", mtime_ns=stamp, text=text))
    return result


def read(root: str, kind: str, key: str | None = None):
    _check_request(root, kind)
    if key is not None:
        _check_key(key)
    with wb.documents(root) as (desk, _, _), wb.private_dir(desk, TOPIC_DIRS[kind]) as folder:
        names = _names(folder, key)
        if key is None:
            return [dict(key=k, revision=_topic(folder, name)[1]) for k, name in sorted(names.items())]
        if key not in names:
            return None
        text, revision, _ = _topic(folder, names[key])
        return dict(key=key, revision=revision, text=text)


def write(root: str, kind: str, key: str, text: str, expected_revision: str) -> dict:
    _check_request(root, kind)
    _check_key(key)
    _check_text(text)
    if not (isinstance(expected_revision, str)
            and (expected_revision == "0" or _REVISION.fullmatch(expected_revision) is not None)):
        raise ValueError('Expected "0" to create a note or its lowercase SHA-256 revision to update it')

    raw = text.encode("utf-8")
    with wb.documents(root, write=True) as (desk, cfg, state):
        wb.check_secretary_session(state)
        with wb.private_dir(desk, TOPIC_DIRS[kind]) as folder:
            name = _names(folder, key).get(key)
            current, revision, _ = _topic(folder, name) if name else (None, "0", None)
            if expected_revision != revision:
                raise ValueError("Note revision conflict; reread the topic and merge before retrying")
            if current == text:
                return dict(key=key, revision=revision, changed=False)
            wb.publish_bytes(folder, name or key + ".md", raw, replace=name is not None)
        wb.publish_views(desk, cfg, state)
        return dict(key=key, revision=hashlib.sha256(raw).hexdigest(), changed=True)
