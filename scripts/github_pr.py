"""GitHub PR, review thread, issue comment, and required CI check helpers."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import subprocess
from typing import Any, Callable

Runner = Callable[..., tuple[int, str, str]]

_PR_SEARCH_QUERY = """
query($q: String!, $after: String) {
  viewer { login }
  search(query: $q, type: ISSUE, first: 50, after: $after) {
    pageInfo { hasNextPage endCursor }
    nodes {
      ... on PullRequest {
        repository { nameWithOwner }
        number
        title
        url
        isDraft
        headRefName
        headRefOid
        headRepository { nameWithOwner }
        baseRefName
        mergeable
        mergeStateStatus
        reviewDecision
        updatedAt
        author { login __typename }
        comments(last: 50) {
          nodes { id url isMinimized createdAt updatedAt body author { login __typename } }
        }
        reviewThreads(first: 50) {
          pageInfo { hasNextPage endCursor }
          nodes {
            id
            isResolved
            isOutdated
            path
            line
            originalLine
            comments(last: 20) {
              nodes { id url body createdAt updatedAt author { login __typename } }
            }
          }
        }
      }
    }
  }
}
"""

_REVIEW_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!, $after: String!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 50, after: $after) {
        pageInfo { hasNextPage endCursor }
        nodes {
          id
          isResolved
          isOutdated
          path
          line
          originalLine
          comments(last: 20) {
            nodes { id url body createdAt updatedAt author { login __typename } }
          }
        }
      }
    }
  }
}
"""

_REPLY_THREAD_MUTATION = """
mutation($threadId: ID!, $body: String!) {
  addPullRequestReviewThreadReply(input: {pullRequestReviewThreadId: $threadId, body: $body}) {
    comment { id url }
  }
}
"""

_RESOLVE_THREAD_MUTATION = """
mutation($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread { id isResolved }
  }
}
"""


def _run_cmd(cmd: list[str], timeout: int = 20) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s: {' '.join(cmd)}"
    except OSError as exc:
        return -1, "", str(exc)


def _run_json(cmd: list[str], runner: Runner, warnings: list[str], label: str, timeout: int) -> Any:
    rc, out, err = runner(cmd, timeout=timeout)
    if rc != 0:
        warnings.append(f"{label} failed (rc={rc}): {(err or out).strip()}")
        return None
    try:
        return json.loads(out)
    except json.JSONDecodeError as exc:
        warnings.append(f"{label} invalid JSON: {exc}")
        return None


def _normalize_thread(raw: dict[str, Any]) -> dict[str, Any]:
    line = raw.get("line") if raw.get("line") is not None else raw.get("originalLine")
    comments_nodes = ((raw.get("comments") or {}).get("nodes")) or []
    return {
        "id": raw.get("id"),
        "isResolved": bool(raw.get("isResolved")),
        "isOutdated": bool(raw.get("isOutdated")),
        "path": raw.get("path"),
        "line": line,
        "originalLine": raw.get("originalLine"),
        "comments": [c for c in comments_nodes if isinstance(c, dict)],
    }


def _fetch_remaining_threads(
    repo_nwo: str,
    number: int,
    cursor: str,
    runner: Runner,
    warnings: list[str],
    timeout: int,
) -> tuple[list[dict[str, Any]], bool]:
    if "/" not in repo_nwo:
        return [], False
    owner, name = repo_nwo.split("/", 1)
    extra: list[dict[str, Any]] = []
    after: str | None = cursor
    while after:
        cmd = [
            "gh", "api", "graphql",
            "-f", f"query={_REVIEW_THREADS_QUERY}",
            "-f", f"owner={owner}",
            "-f", f"name={name}",
            "-F", f"number={number}",
            "-f", f"after={after}",
        ]
        data = _run_json(cmd, runner, warnings, f"gh reviewThreads {repo_nwo}#{number}", timeout)
        if not isinstance(data, dict):
            return extra, False
        rt = (((data.get("data") or {}).get("repository") or {}).get("pullRequest") or {}).get("reviewThreads")
        if not isinstance(rt, dict):
            warnings.append(f"gh reviewThreads {repo_nwo}#{number} missing reviewThreads")
            return extra, False
        for node in rt.get("nodes") or []:
            if isinstance(node, dict):
                extra.append(_normalize_thread(node))
        page = rt.get("pageInfo") or {}
        after = page.get("endCursor") if page.get("hasNextPage") else None
    return extra, True


def _fetch_required_checks(repo_nwo: str, number: int, runner: Runner, timeout: int) -> tuple[list[dict[str, Any]] | None, str | None]:
    cmd = ["gh", "pr", "checks", str(number), "-R", repo_nwo, "--required", "--json", "name,state,bucket"]
    rc, out, err = runner(cmd, timeout=timeout)
    if rc == 0:
        try:
            parsed = json.loads(out)
            return (parsed if isinstance(parsed, list) else []), None
        except json.JSONDecodeError as exc:
            return None, f"gh pr checks {repo_nwo}#{number} invalid JSON: {exc}"
    msg = (err or out).strip()
    if "no required checks reported" in msg.lower():
        return [], None
    return None, f"gh pr checks {repo_nwo}#{number} failed (rc={rc}): {msg}"


def _collect_scope(
    scope_term: str,
    runner: Runner,
    warnings: list[str],
    timeout: int,
) -> tuple[list[dict[str, Any]], bool, str | None]:
    prs: list[dict[str, Any]] = []
    after: str | None = None
    had_success = False
    viewer_login: str | None = None
    while True:
        cmd = ["gh", "api", "graphql", "-f", f"query={_PR_SEARCH_QUERY}", "-f", f"q=is:pr is:open {scope_term}:@me"]
        if after:
            cmd.extend(["-f", f"after={after}"])
        data = _run_json(cmd, runner, warnings, f"gh graphql search ({scope_term})", timeout)
        if not isinstance(data, dict):
            break
        had_success = True
        if data.get("errors"):
            warnings.append(f"gh graphql errors: {data['errors']}")
        data_root = data.get("data") or {}
        if isinstance(data_root, dict) and not viewer_login:
            v_login = (data_root.get("viewer") or {}).get("login")
            if isinstance(v_login, str) and v_login:
                viewer_login = v_login
        search = data_root.get("search") if isinstance(data_root, dict) else None
        if not isinstance(search, dict):
            break

        for node in search.get("nodes") or []:
            if not isinstance(node, dict) or not node.get("number"):
                continue
            repo_nwo = (node.get("repository") or {}).get("nameWithOwner", "")
            rt = node.get("reviewThreads") or {}
            threads = [_normalize_thread(t) for t in (rt.get("nodes") or []) if isinstance(t, dict)]
            page = rt.get("pageInfo") or {}
            incomplete = False
            if page.get("hasNextPage"):
                if page.get("endCursor") and repo_nwo:
                    more, complete = _fetch_remaining_threads(
                        repo_nwo, node["number"], page["endCursor"], runner, warnings, timeout
                    )
                    threads.extend(more)
                    incomplete = not complete
                else:
                    incomplete = True

            prs.append(
                {
                    "repository": repo_nwo,
                    "number": node["number"],
                    "title": node.get("title"),
                    "url": node.get("url"),
                    "isDraft": bool(node.get("isDraft")),
                    "headRefName": node.get("headRefName"),
                    "headRefOid": node.get("headRefOid"),
                    "headRepository": (node.get("headRepository") or {}).get("nameWithOwner"),
                    "baseRefName": node.get("baseRefName"),
                    "mergeable": node.get("mergeable"),
                    "mergeStateStatus": node.get("mergeStateStatus"),
                    "reviewDecision": node.get("reviewDecision"),
                    "updatedAt": node.get("updatedAt"),
                    "author": (node.get("author") or {}).get("login"),
                    "reviewThreads": threads,
                    "reviewThreadsIncomplete": incomplete,
                    "issueComments": [c for c in ((node.get("comments") or {}).get("nodes") or []) if isinstance(c, dict)],
                }
            )

        page_info = search.get("pageInfo") or {}
        if page_info.get("hasNextPage") and page_info.get("endCursor"):
            after = page_info["endCursor"]
        else:
            break
    return prs, had_success, viewer_login


def collect_github_prs(
    scope: str = "involves",
    timeout: int = 20,
    runner: Runner = _run_cmd,
    repo: str | None = None,
    fetch_required_checks: bool = True,
) -> dict[str, Any]:
    """Collect open GitHub PRs, paginated reviewThreads, issueComments, and required checks."""
    if scope not in ("author", "involves", "review-requested"):
        return {"ok": False, "prs": [], "viewerLogin": None, "warnings": [f"unsupported scope: {scope!r}"]}

    scopes = ("author", "involves") if scope == "involves" else (scope,)
    repo_target = repo.strip().lower() if isinstance(repo, str) and repo.strip() else None
    warnings: list[str] = []
    by_key: dict[tuple[str, int], dict[str, Any]] = {}
    any_ok = False
    viewer_login: str | None = None

    for sc in scopes:
        found, ok, v_login = _collect_scope(sc, runner, warnings, timeout)
        any_ok = any_ok or ok
        if v_login and not viewer_login:
            viewer_login = v_login
        for pr in found:
            if repo_target and str(pr.get("repository") or "").lower() != repo_target:
                continue
            key = (str(pr["repository"]), int(pr["number"]))
            by_key.setdefault(key, pr)

    if not any_ok:
        return {"ok": False, "prs": [], "viewerLogin": viewer_login, "warnings": warnings}

    prs = list(by_key.values())
    if prs and fetch_required_checks:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [
                (pr, pool.submit(_fetch_required_checks, pr["repository"], pr["number"], runner, timeout))
                for pr in prs if pr.get("repository") and pr.get("number")
            ]
            for pr, fut in futs:
                checks, warn = fut.result()
                pr["requiredChecks"] = checks
                if warn:
                    warnings.append(warn)
    else:
        for pr in prs:
            pr["requiredChecks"] = None

    return {"ok": True, "prs": prs, "viewerLogin": viewer_login, "warnings": warnings}


def reply_review_thread(
    thread_id: str,
    body: str,
    resolve: bool = False,
    timeout: int = 15,
    runner: Runner = _run_cmd,
) -> dict[str, Any]:
    """Reply to (and optionally resolve) a PRRT_ inline review thread."""
    if not isinstance(thread_id, str) or not thread_id.startswith("PRRT_"):
        return {
            "ok": False,
            "error": "thread_id must start with 'PRRT_' (cannot resolve or reply to IC_ issue comments as review threads)",
        }
    if not isinstance(body, str) or not body.strip():
        return {"ok": False, "error": "body must be a non-empty string"}

    rc, out, err = runner(
        [
            "gh", "api", "graphql",
            "-f", f"query={_REPLY_THREAD_MUTATION}",
            "-f", f"threadId={thread_id}",
            "-f", f"body={body}",
        ],
        timeout=timeout,
    )
    if rc != 0:
        return {"ok": False, "error": f"reply failed (rc={rc}): {(err or out).strip()}"}

    resolved = False
    if resolve:
        rc2, out2, err2 = runner(
            [
                "gh", "api", "graphql",
                "-f", f"query={_RESOLVE_THREAD_MUTATION}",
                "-f", f"threadId={thread_id}",
            ],
            timeout=timeout,
        )
        if rc2 != 0:
            return {"ok": False, "replied": True, "resolved": False, "error": f"resolve failed (rc={rc2}): {(err2 or out2).strip()}"}
        resolved = True

    return {"ok": True, "threadId": thread_id, "replied": True, "resolved": resolved}


def reply_issue_comment(
    repo: str,
    pr_number: int,
    body: str,
    timeout: int = 15,
    runner: Runner = _run_cmd,
) -> dict[str, Any]:
    """Reply to a top-level PR conversation via `gh pr comment`."""
    if not isinstance(repo, str) or "/" not in repo.strip():
        return {"ok": False, "error": "repo must be 'owner/name'"}
    if isinstance(pr_number, bool) or not isinstance(pr_number, int) or pr_number <= 0:
        return {"ok": False, "error": "pr_number must be a positive integer"}
    if not isinstance(body, str) or not body.strip():
        return {"ok": False, "error": "body must be a non-empty string"}

    clean_repo = repo.strip()
    rc, out, err = runner(
        ["gh", "pr", "comment", str(pr_number), "-R", clean_repo, "--body", body],
        timeout=timeout,
    )
    if rc != 0:
        return {"ok": False, "error": f"gh pr comment failed (rc={rc}): {(err or out).strip()}"}
    return {"ok": True, "repo": clean_repo, "prNumber": pr_number}
