"""PR comment state machine absorbed from pr-helper with fingerprint & terminal-state protection."""

from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any

try:
    from state_store import load_json_safe, parse_iso_ts, update_state_locked, utc_now_iso
except ImportError:  # pragma: no cover
    from .state_store import load_json_safe, parse_iso_ts, update_state_locked, utc_now_iso

PR_COMMENTS_FILE = "pr_comments.json"
LOCK_FILE = ".lock"

COMMENT_STATUSES = frozenset(
    {
        "pending",
        "dispatched",
        "awaiting_reviewer",
        "needs_human",
        "auto_fixed",
        "resolved",
        "ignored",
    }
)
COMMENT_TERMINAL_STATUSES = frozenset({"resolved", "auto_fixed", "ignored"})

_KNOWN_CI_BOTS = frozenset(
    {
        "codecov",
        "github-actions",
        "dependabot",
        "renovate",
        "vercel",
        "netlify",
        "sonarcloud",
        "claassistant",
        "mergify",
        "graphite-app",
        "linear",
        "changeset-bot",
        "pre-commit-ci",
        "circleci",
        "travis-ci",
        "buildkite",
    }
)
_PLEASANTRY_PHRASES = frozenset(
    {
        "lgtm",
        "looks good",
        "looks good to me",
        "approved",
        "approve",
        "ack",
        "sgtm",
        "ship it",
        "nice",
        "thanks",
        "thank you",
        "thx",
        "ty",
        "done",
        "fixed",
        "+1",
        "ok",
        "okay",
    }
)
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.S)
_QUOTE_LINE_RE = re.compile(r"(?m)^\s*>.*$")
_VISIBLE_CHAR_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]")


def _state_path(state_dir: str) -> str:
    return os.path.join(os.path.abspath(state_dir), PR_COMMENTS_FILE)


def _lock_path(state_dir: str) -> str:
    return os.path.join(os.path.abspath(state_dir), LOCK_FILE)


def _default_state() -> dict[str, Any]:
    return {"schemaVersion": 1, "items": {}, "needsHuman": [], "updatedAt": None}


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_body(body: str | None) -> str:
    text = _HTML_COMMENT_RE.sub("", str(body or ""))
    return text.replace("\r\n", "\n").strip()


def _snippet(text: str | None, limit: int = 120) -> str:
    collapsed = " ".join(str(text or "").split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 3] + "..."


def _extract_author(obj: Any) -> tuple[str, bool]:
    if isinstance(obj, dict):
        login = str(obj.get("login") or "")
        is_bot = obj.get("__typename") == "Bot" or login.lower().endswith("[bot]")
        return login, is_bot
    login = str(obj or "")
    return login, login.lower().endswith("[bot]")


def comment_fingerprint(comment: dict[str, Any]) -> str:
    """Compute stable fp1:<16hex> fingerprint excluding volatile PR/line/outdated fields."""
    kind = str(comment.get("kind") or "issue_comment")
    if kind == "review_thread":
        comments = comment.get("comments") or []
        last = comments[-1] if isinstance(comments, list) and comments else {}
        last_body = comment.get("lastBody") if "lastBody" in comment else comment.get("body")
        if last_body is None and isinstance(last, dict):
            last_body = last.get("body")
        total_count = comment.get("commentCount")
        if total_count is None:
            total_count = len(comments) if isinstance(comments, list) else (comment.get("totalCount") or 0)
        last_author = comment.get("lastAuthor") or comment.get("author")
        if not last_author and isinstance(last, dict):
            last_author, _ = _extract_author(last.get("author"))
        payload = {
            "v": 1,
            "kind": "review_thread",
            "id": str(comment.get("id") or ""),
            "totalCount": int(total_count),
            "lastCommentId": str(comment.get("lastCommentId") or (last.get("id") if isinstance(last, dict) else "") or ""),
            "lastAuthor_lower": str(last_author or "").lower(),
            "lastUpdatedAt": str(comment.get("lastUpdatedAt") or comment.get("updatedAt") or (last.get("updatedAt") if isinstance(last, dict) else "") or ""),
            "lastBodySha256": _sha256_hex(_normalize_body(last_body)),
        }
    elif kind == "issue_comment":
        author = comment.get("author")
        if isinstance(author, dict):
            author, _ = _extract_author(author)
        payload = {
            "v": 1,
            "kind": "issue_comment",
            "id": str(comment.get("id") or ""),
            "author_lower": str(author or "").lower(),
            "updatedAt": str(comment.get("updatedAt") or comment.get("createdAt") or ""),
            "bodySha256": _sha256_hex(_normalize_body(comment.get("body"))),
        }
    else:
        raise ValueError(f"Unsupported comment kind for fingerprint: {kind!r}")
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return "fp1:" + _sha256_hex(canonical)[:16]


def _is_noise_issue_comment(
    body: str,
    author: str,
    is_bot: bool,
    pr_author: str,
    viewer_login: str | None = None,
) -> bool:
    author_lower = author.lower()
    if pr_author and author_lower == pr_author.lower():
        return True
    if viewer_login and author_lower == viewer_login.lower():
        return True
    base_login = author_lower[:-5] if author_lower.endswith("[bot]") else author_lower
    if is_bot and base_login in _KNOWN_CI_BOTS:
        return True
    effective = _QUOTE_LINE_RE.sub("", _HTML_COMMENT_RE.sub("", body)).strip()
    cleaned = " ".join(effective.lower().rstrip(".!?,~:;").split())
    if cleaned in _PLEASANTRY_PHRASES:
        return True
    return len(_VISIBLE_CHAR_RE.findall(effective)) < 4


def normalize_pr_items(pr: dict[str, Any], viewer_login: str | None = None) -> list[dict[str, Any]]:
    """Normalize a PR's unresolved reviewThreads and non-noise issueComments into state items."""
    repo = str(pr.get("repository") or pr.get("repo") or "")
    pr_num = int(pr.get("number") or 0)
    pr_url = pr.get("url")
    pr_author = str(pr.get("author") or "")
    self_logins = {s.lower() for s in (pr_author, viewer_login or "") if s}
    items: list[dict[str, Any]] = []

    raw_threads = pr.get("reviewThreads") or pr.get("unresolvedThreads") or []
    for t in raw_threads:
        if not isinstance(t, dict) or t.get("isResolved"):
            continue
        raw_comments = t.get("comments")
        comments = raw_comments.get("nodes") or [] if isinstance(raw_comments, dict) else (raw_comments or [])
        if not comments:
            continue
        last = comments[-1] if isinstance(comments[-1], dict) else {}
        body = str(last.get("body") or "")
        if not body.strip():
            continue
        tid = str(t.get("id") or "")
        author, is_bot = _extract_author(last.get("author"))
        awaiting = bool(author and author.lower() in self_logins)
        item: dict[str, Any] = {
            "key": f"{repo}#{pr_num}:thread:{tid}",
            "kind": "review_thread",
            "repo": repo,
            "prNumber": pr_num,
            "prUrl": pr_url,
            "id": tid,
            "url": t.get("url") or last.get("url"),
            "path": t.get("path"),
            "line": t.get("line") if t.get("line") is not None else t.get("originalLine"),
            "author": author,
            "authorIsBot": is_bot,
            "commentCount": len(comments),
            "lastCommentId": str(last.get("id") or ""),
            "updatedAt": str(last.get("updatedAt") or last.get("createdAt") or ""),
            "body": body,
            "bodySnippet": _snippet(body),
            "awaitingReviewer": awaiting,
        }
        item["fingerprint"] = comment_fingerprint(item)
        items.append(item)

    for ic in pr.get("issueComments") or []:
        if not isinstance(ic, dict) or ic.get("isMinimized"):
            continue
        body = str(ic.get("body") or "")
        author, is_bot = _extract_author(ic.get("author"))
        if _is_noise_issue_comment(body, author, is_bot, pr_author, viewer_login=viewer_login):
            continue
        cid = str(ic.get("id") or "")
        item = {
            "key": f"{repo}#{pr_num}:issue_comment:{cid}",
            "kind": "issue_comment",
            "repo": repo,
            "prNumber": pr_num,
            "prUrl": pr_url,
            "id": cid,
            "url": ic.get("url"),
            "path": None,
            "line": None,
            "author": author,
            "authorIsBot": is_bot,
            "commentCount": 1,
            "lastCommentId": cid,
            "updatedAt": str(ic.get("updatedAt") or ic.get("createdAt") or ""),
            "body": body,
            "bodySnippet": _snippet(body),
            "awaitingReviewer": False,
        }
        item["fingerprint"] = comment_fingerprint(item)
        items.append(item)

    return items


def _rebuild_needs_human(items: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for key in sorted(items):
        rec = items[key]
        if rec.get("status") == "needs_human":
            result.append(
                {
                    "key": key,
                    "prUrl": rec.get("prUrl"),
                    "summary": rec.get("note") or rec.get("bodySnippet") or key,
                }
            )
    return result


def sync_pr_comments(
    state_dir: str,
    prs: list[dict[str, Any]],
    *,
    archive_after_days: int = 14,
    now_iso: str | None = None,
    viewer_login: str | None = None,
) -> dict[str, Any]:
    """Sync latest PR comments into <state_dir>/pr_comments.json under lock."""
    ts = now_iso or utc_now_iso()
    now_epoch = parse_iso_ts(ts) or 0.0
    prune_cutoff = now_epoch - max(0, int(archive_after_days)) * 86400

    summary: dict[str, Any] = {
        "ok": True,
        "added": [],
        "changed": [],
        "resolved": [],
        "pruned": [],
        "needsHuman": [],
        "updatedAt": ts,
    }

    def _mutate(state: dict[str, Any]) -> None:
        items: dict[str, dict[str, Any]] = state.setdefault("items", {})
        seen_keys: set[str] = set()
        synced_prs: set[str] = set()
        incomplete_threads_prs: set[str] = set()
        minimized_issue_comment_keys: set[str] = set()

        for pr in prs or []:
            if not isinstance(pr, dict):
                continue
            repo = str(pr.get("repository") or pr.get("repo") or "")
            pr_num = int(pr.get("number") or 0)
            pr_key_lower = f"{repo}#{pr_num}".lower()
            if repo and pr_num > 0:
                synced_prs.add(pr_key_lower)
            has_threads_field = "reviewThreads" in pr or "unresolvedThreads" in pr
            if pr.get("reviewThreadsIncomplete") or not has_threads_field:
                incomplete_threads_prs.add(pr_key_lower)
            for ic in pr.get("issueComments") or []:
                if isinstance(ic, dict) and ic.get("isMinimized") and ic.get("id"):
                    minimized_issue_comment_keys.add(f"{repo}#{pr_num}:issue_comment:{ic['id']}")

            for item in normalize_pr_items(pr, viewer_login=viewer_login or pr.get("viewerLogin")):
                key = item["key"]
                seen_keys.add(key)
                fp = item["fingerprint"]
                prev = items.get(key)
                same_fp = bool(prev and prev.get("fingerprint") == fp)
                prev_status = prev.get("status") if isinstance(prev, dict) else None

                rec = dict(prev or {})
                if not same_fp and isinstance(prev, dict) and prev.get("fingerprint"):
                    old_fp = str(prev["fingerprint"])
                    hist = [
                        h for h in (rec.get("previousFingerprints") or [])
                        if isinstance(h, str) and h not in (old_fp, fp)
                    ]
                    hist.append(old_fp)
                    rec["previousFingerprints"] = hist[-10:]
                    rec.pop("resolvedAt", None)

                rec.setdefault("firstSeenAt", ts)
                rec.update(
                    {
                        "key": key,
                        "kind": item["kind"],
                        "repo": item["repo"],
                        "prNumber": item["prNumber"],
                        "prUrl": item["prUrl"],
                        "id": item["id"],
                        "url": item["url"],
                        "path": item["path"],
                        "line": item["line"],
                        "author": item["author"],
                        "bodySnippet": item["bodySnippet"],
                        "fingerprint": fp,
                        "updatedAt": ts,
                    }
                )

                if prev is None:
                    rec["status"] = "awaiting_reviewer" if item["awaitingReviewer"] else "pending"
                    summary["added"].append(key)
                elif not same_fp:
                    rec["status"] = "awaiting_reviewer" if item["awaitingReviewer"] else "pending"
                    summary["changed"].append(key)
                else:
                    if prev_status in COMMENT_TERMINAL_STATUSES:
                        rec["status"] = prev_status
                    elif item["awaitingReviewer"] and prev_status == "pending":
                        rec["status"] = "awaiting_reviewer"
                    else:
                        rec["status"] = prev_status or "pending"

                items[key] = rec

        for key in list(items.keys()):
            if key in seen_keys:
                continue
            rec = items[key]
            status = rec.get("status")
            if status in COMMENT_TERMINAL_STATUSES:
                ref_ts = parse_iso_ts(rec.get("resolvedAt") or rec.get("updatedAt"))
                if archive_after_days > 0 and ref_ts is not None and ref_ts <= prune_cutoff:
                    del items[key]
                    summary["pruned"].append(key)
                continue

            pr_key_lower = f"{rec.get('repo', '')}#{rec.get('prNumber', 0)}".lower()
            if pr_key_lower not in synced_prs:
                continue

            kind = rec.get("kind")
            if kind == "review_thread":
                if pr_key_lower in incomplete_threads_prs:
                    continue
            elif kind == "issue_comment":
                if key not in minimized_issue_comment_keys:
                    continue
            else:
                continue

            rec["status"] = "resolved"
            rec["resolvedAt"] = ts
            rec["updatedAt"] = ts
            summary["resolved"].append(key)

        state["needsHuman"] = _rebuild_needs_human(items)
        state["updatedAt"] = ts
        summary["needsHuman"] = list(state["needsHuman"])
        summary["total"] = len(items)

    os.makedirs(os.path.abspath(state_dir), exist_ok=True)
    update_state_locked(_state_path(state_dir), _lock_path(state_dir), _default_state, _mutate)
    return summary


def mark_comment_state(
    state_dir: str,
    comment_id: str,
    new_state: str,
    *,
    note: str = "",
    expected_fingerprint: str | None = None,
    now_iso: str | None = None,
) -> dict[str, Any]:
    """Atomically update a single PR comment state with fingerprint & terminal-state protection."""
    if new_state not in COMMENT_STATUSES:
        raise ValueError(f"Unsupported comment status: {new_state!r}")
    ts = now_iso or utc_now_iso()
    result_box: list[dict[str, Any]] = []

    def _mutate(state: dict[str, Any]) -> None:
        items: dict[str, dict[str, Any]] = state.setdefault("items", {})
        rec = items.get(comment_id)
        if not isinstance(rec, dict):
            raise KeyError(f"Comment not found: {comment_id}")

        current_fp = rec.get("fingerprint")
        prev_fps = rec.get("previousFingerprints") or []
        if expected_fingerprint is not None and current_fp and expected_fingerprint != current_fp:
            reason = "stale_fingerprint" if expected_fingerprint in prev_fps else "fingerprint_mismatch"
            result_box.append({"ok": False, "staleIgnored": True, "reason": reason, "comment": dict(rec)})
            return

        prev_status = rec.get("status")
        if prev_status in COMMENT_TERMINAL_STATUSES and new_state not in COMMENT_TERMINAL_STATUSES:
            result_box.append(
                {
                    "ok": False,
                    "terminalProtected": True,
                    "reason": "terminal_state_protected",
                    "comment": dict(rec),
                }
            )
            return

        rec["status"] = new_state
        rec["updatedAt"] = ts
        if note:
            rec["note"] = note
        if new_state in COMMENT_TERMINAL_STATUSES:
            rec["resolvedAt"] = rec.get("resolvedAt") or ts

        state["needsHuman"] = _rebuild_needs_human(items)
        state["updatedAt"] = ts
        result_box.append({"ok": True, "comment": dict(rec)})

    os.makedirs(os.path.abspath(state_dir), exist_ok=True)
    update_state_locked(_state_path(state_dir), _lock_path(state_dir), _default_state, _mutate)
    return result_box[0]


def list_pr_comments(
    state_dir: str,
    *,
    status: str | None = None,
    pr_url: str | None = None,
) -> list[dict[str, Any]]:
    """List PR comments from <state_dir>/pr_comments.json with optional status/pr_url filters."""
    if status is not None and status not in COMMENT_STATUSES:
        raise ValueError(f"Unsupported comment status: {status!r}")
    state, _ = load_json_safe(_state_path(state_dir), _default_state)
    items = state.get("items") or {}
    out: list[dict[str, Any]] = []
    for key in sorted(items):
        rec = items[key]
        if not isinstance(rec, dict):
            continue
        if status is not None and rec.get("status") != status:
            continue
        if pr_url is not None and rec.get("prUrl") != pr_url:
            continue
        out.append(dict(rec))
    return out
