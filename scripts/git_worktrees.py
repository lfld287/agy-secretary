"""Native Git worktree discovery, creation, and local PR link store."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import re
import subprocess
from typing import Any, Iterable
from urllib.parse import urlparse

try:
    import state_store
except ImportError:  # pragma: no cover
    from scripts import state_store  # type: ignore[no-redef]


_SKIP_SCAN_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".venv",
        "__pycache__",
        "target",
        "dist",
        "build",
    }
)

_SCP_REMOTE_RE = re.compile(r"^[^@/\s]+@([^:/\s]+):(.+)$")
_SLUG_INVALID_RE = re.compile(r"[^A-Za-z0-9._-]+")
_MULTI_DASH_RE = re.compile(r"-{2,}")

_LINKS_FILENAME = "worktree_links.json"
_LINKS_LOCK_FILENAME = ".worktree_links.lock"


def _run_git(
    args: list[str],
    *,
    repo_dir: str | Path | None = None,
    timeout: int = 10,
    read_only: bool = True,
) -> tuple[int, str, str]:
    """Execute a git command safely without shell interpolation."""
    cmd = ["git"]
    if repo_dir is not None:
        cmd.extend(["-C", str(repo_dir)])
    cmd.extend(args)

    env = os.environ.copy()
    if read_only:
        env["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        return -1, "", f"timeout after {timeout}s: {' '.join(cmd)}"
    except OSError as exc:
        return -1, "", str(exc)


def _sha256_prefix(text: str, length: int = 12) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:length]


def _directory_identity(path: str | Path) -> str | None:
    try:
        st = os.stat(str(path))
        return f"{st.st_dev}:{st.st_ino}"
    except OSError:
        return None


def _strip_refs_heads(ref: str | None) -> str | None:
    if not ref or not isinstance(ref, str):
        return None
    if ref.startswith("refs/heads/"):
        return ref[len("refs/heads/") :]
    return ref


def normalize_repo_remote(url: str) -> str | None:
    """Extract normalized lowercase 'owner/repo' from a GitHub SSH/HTTPS/git remote URL."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw:
        return None

    host: str | None = None
    path_part: str | None = None
    if "://" in raw:
        parsed = urlparse(raw)
        if parsed.scheme.lower() not in ("https", "http", "ssh", "git"):
            return None
        if not parsed.netloc:
            return None
        host = (parsed.hostname or "").lower()
        path_part = parsed.path
    else:
        match = _SCP_REMOTE_RE.match(raw)
        if not match:
            return None
        host = match.group(1).lower()
        path_part = match.group(2)

    if host != "github.com":
        return None

    cleaned = (path_part or "").strip().strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    cleaned = cleaned.strip("/")
    if not cleaned:
        return None

    segments = [seg for seg in cleaned.split("/") if seg]
    if len(segments) != 2:
        return None
    owner, repo = segments
    if owner in (".", "..") or repo in (".", ".."):
        return None
    return f"{owner}/{repo}".lower()


def _links_paths(state_dir: Path | str) -> tuple[str, str]:
    base = Path(state_dir)
    return str(base / _LINKS_FILENAME), str(base / _LINKS_LOCK_FILENAME)


def load_worktree_links(state_dir: Path | str) -> dict[str, dict[str, Any]]:
    """Load canonical-path keyed worktree PR links from state_dir/worktree_links.json."""
    links_path, _ = _links_paths(state_dir)
    data, _ = state_store.load_json_safe(links_path, dict, backup_on_corrupt=False)
    if not isinstance(data, dict):
        return {}
    result: dict[str, dict[str, Any]] = {}
    for key, value in data.items():
        if isinstance(key, str) and isinstance(value, dict):
            result[key] = dict(value)
    return result


def _normalize_pr_link(pr: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    repo = pr.get("repo") or pr.get("repository")
    if isinstance(repo, str) and repo.strip():
        out["repo"] = repo.strip()
    number = pr.get("number")
    if isinstance(number, int) and not isinstance(number, bool) and number > 0:
        out["number"] = number
    elif isinstance(number, str) and number.strip().isdigit():
        num_int = int(number.strip())
        if num_int > 0:
            out["number"] = num_int
    url = pr.get("url")
    if isinstance(url, str) and url.strip():
        out["url"] = url.strip()
    for k, v in pr.items():
        if k not in out and k not in ("repository",):
            out[k] = v
    return out


def set_worktree_link(
    state_dir: Path | str,
    worktree_path: str | Path,
    *,
    pr: dict[str, Any] | None = None,
    no_pr: bool | None = None,
    clear: bool = False,
) -> dict[str, Any]:
    """Atomically update or clear a worktree's local PR link in worktree_links.json."""
    canon = os.path.realpath(str(worktree_path))
    links_path, lock_path = _links_paths(state_dir)

    def _mutate(state: dict[str, Any]) -> dict[str, Any]:
        if clear:
            state.pop(canon, None)
            return state
        entry = dict(state.get(canon) or {}) if isinstance(state.get(canon), dict) else {}
        if pr is not None:
            entry["pr"] = _normalize_pr_link(pr)
            if no_pr is None:
                entry["noPr"] = False
        if no_pr is not None:
            entry["noPr"] = bool(no_pr)
            if bool(no_pr) and pr is None:
                entry["pr"] = None
        if pr is not None or no_pr is not None:
            entry["updatedAt"] = state_store.utc_now_iso()
            state[canon] = entry
        return state

    updated, warnings = state_store.update_state_locked(links_path, lock_path, dict, _mutate)
    entry = updated.get(canon) if isinstance(updated, dict) else None
    return {
        "ok": True,
        "path": canon,
        "entry": dict(entry) if isinstance(entry, dict) else None,
        "cleared": bool(clear),
        "links": updated if isinstance(updated, dict) else {},
        "warnings": warnings,
    }


def _looks_like_bare_git_dir(path: str) -> bool:
    return (
        os.path.isfile(os.path.join(path, "HEAD"))
        and os.path.isdir(os.path.join(path, "objects"))
        and os.path.isdir(os.path.join(path, "refs"))
    )


def _scan_dir_for_repos(root_dir: str, max_depth: int, include_self_as_candidate: bool) -> list[str]:
    candidates: list[str] = []
    if not os.path.isdir(root_dir):
        return candidates

    visited_real: set[str] = set()
    stack: list[tuple[str, int]] = [(root_dir, 0)]

    while stack:
        current, depth = stack.pop()
        real_current = os.path.realpath(current)
        if real_current in visited_real:
            continue
        visited_real.add(real_current)

        has_dot_git = os.path.lexists(os.path.join(current, ".git"))
        if has_dot_git or _looks_like_bare_git_dir(current):
            candidates.append(current)
            continue

        if depth == 0 and include_self_as_candidate:
            candidates.append(current)

        if depth >= max_depth:
            continue

        try:
            with os.scandir(current) as it:
                for entry in it:
                    if entry.name in _SKIP_SCAN_DIRS:
                        continue
                    try:
                        if not entry.is_dir(follow_symlinks=False):
                            continue
                    except OSError:
                        continue
                    stack.append((entry.path, depth + 1))
        except OSError:
            continue

    return candidates


def _parse_worktree_porcelain_z(raw: str) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    current: dict[str, Any] = {}

    def _flush() -> None:
        nonlocal current
        if current.get("path"):
            records.append(current)
        current = {}

    for token in raw.split("\0"):
        if token == "":
            _flush()
            continue
        if token.startswith("worktree "):
            current["path"] = token[len("worktree ") :]
        elif token.startswith("HEAD "):
            current["head"] = token[len("HEAD ") :]
        elif token.startswith("branch "):
            current["branch"] = token[len("branch ") :]
        elif token == "detached":
            current["isDetached"] = True
        elif token == "bare":
            current["isBare"] = True
        elif token == "locked" or token.startswith("locked "):
            current["isLocked"] = True
        elif token == "prunable" or token.startswith("prunable "):
            current["isPrunable"] = True
    _flush()
    return records


def _detect_default_branch(repo_dir: str, main_branch_short: str | None, timeout: int) -> str | None:
    rc, out, _ = _run_git(["symbolic-ref", "refs/remotes/origin/HEAD"], repo_dir=repo_dir, timeout=timeout)
    if rc == 0:
        ref = out.strip()
        prefix = "refs/remotes/origin/"
        if ref.startswith(prefix) and len(ref) > len(prefix):
            return ref[len(prefix) :]
        short = _strip_refs_heads(ref)
        if short:
            return short

    for candidate in ("main", "master"):
        rc_ref, _, _ = _run_git(
            ["show-ref", "--verify", "--quiet", f"refs/heads/{candidate}"],
            repo_dir=repo_dir,
            timeout=timeout,
        )
        if rc_ref == 0:
            return candidate

    return main_branch_short


def _collect_remotes(wt_path: str, timeout: int) -> tuple[list[str], str | None]:
    rc, out, _ = _run_git(["remote", "-v"], repo_dir=wt_path, timeout=timeout)
    if rc != 0:
        return [], None

    origin_repo: str | None = None
    seen: list[str] = []
    for line in out.splitlines():
        parts = line.split()
        if len(parts) < 2:
            continue
        remote_name, remote_url = parts[0].strip(), parts[1].strip()
        nwo = normalize_repo_remote(remote_url)
        if not nwo:
            continue
        if remote_name == "origin" and origin_repo is None:
            origin_repo = nwo
        if nwo not in seen:
            seen.append(nwo)

    if origin_repo and origin_repo in seen:
        seen.remove(origin_repo)
        seen.insert(0, origin_repo)
    github_repo = origin_repo or (seen[0] if seen else None)
    return seen, github_repo


def _collect_worktree_git_metrics(wt_path: str, timeout: int) -> dict[str, Any]:
    dirty_count: int | None = None
    dirty_sample: list[str] | None = None
    ahead_behind: dict[str, int] | None = None

    rc_st, out_st, _ = _run_git(["status", "--porcelain"], repo_dir=wt_path, timeout=timeout)
    if rc_st == 0:
        lines = [ln for ln in out_st.splitlines() if ln.strip()]
        dirty_count = len(lines)
        dirty_sample = lines[:5]

    remotes, github_repo = _collect_remotes(wt_path, timeout)

    rc_ab, out_ab, _ = _run_git(
        ["rev-list", "--left-right", "--count", "@{u}...HEAD"],
        repo_dir=wt_path,
        timeout=timeout,
    )
    if rc_ab == 0:
        parts = out_ab.strip().split()
        if len(parts) == 2 and parts[0].isdigit() and parts[1].isdigit():
            ahead_behind = {"behind": int(parts[0]), "ahead": int(parts[1])}

    return {
        "dirtyCount": dirty_count,
        "dirtySample": dirty_sample,
        "remotes": remotes,
        "githubRepo": github_repo,
        "aheadBehind": ahead_behind,
    }


def _resolve_common_dir(candidate_dir: str, timeout: int) -> tuple[str | None, str]:
    rc, out, _ = _run_git(["rev-parse", "--git-common-dir"], repo_dir=candidate_dir, timeout=timeout)
    if rc != 0:
        return None, candidate_dir
    raw_common = out.strip()
    if not raw_common:
        return None, candidate_dir
    common_abs = raw_common if os.path.isabs(raw_common) else os.path.join(candidate_dir, raw_common)
    return os.path.realpath(common_abs), candidate_dir


def discover_git_worktrees(
    *,
    seed_dirs: Iterable[str | Path] | None = None,
    repo_roots: Iterable[str | Path] | None = None,
    explicit_repos: Iterable[str | Path] | None = None,
    links_state_dir: str | Path | None = None,
    max_depth: int = 2,
    timeout: int = 10,
) -> dict[str, Any]:
    """Discover local Git repositories and worktrees across multiple roots without Orca."""
    warnings: list[str] = []
    candidates: list[str] = []
    seen_candidates: set[str] = set()

    def _add_candidate(path_str: str) -> None:
        norm = os.path.abspath(os.path.expanduser(path_str))
        if norm not in seen_candidates and os.path.isdir(norm):
            seen_candidates.add(norm)
            candidates.append(norm)

    for p in explicit_repos or []:
        if p:
            _add_candidate(str(p))

    depth_limit = max(0, int(max_depth))
    for p in seed_dirs or []:
        if p:
            root = os.path.abspath(os.path.expanduser(str(p)))
            for found in _scan_dir_for_repos(root, depth_limit, include_self_as_candidate=True):
                _add_candidate(found)

    for p in repo_roots or []:
        if p:
            root = os.path.abspath(os.path.expanduser(str(p)))
            for found in _scan_dir_for_repos(root, depth_limit, include_self_as_candidate=False):
                _add_candidate(found)

    if not candidates:
        return {"ok": True, "repos": [], "worktrees": [], "warnings": warnings, "error": None}

    # Deduplicate repos by canonical git-common-dir
    repos_by_common: dict[str, str] = {}
    worker_count = min(8, max(1, len(candidates)))
    with ThreadPoolExecutor(max_workers=worker_count) as pool:
        futs = [pool.submit(_resolve_common_dir, c, timeout) for c in candidates]
        for fut in futs:
            common_real, cand_dir = fut.result()
            if common_real and common_real not in repos_by_common:
                repos_by_common[common_real] = cand_dir

    if not repos_by_common:
        return {"ok": True, "repos": [], "worktrees": [], "warnings": warnings, "error": None}

    links: dict[str, dict[str, Any]] = {}
    if links_state_dir is not None:
        links = load_worktree_links(links_state_dir)

    # List worktrees concurrently per deduplicated repo
    def _inspect_repo(common_real: str, sample_dir: str) -> tuple[str, str, list[dict[str, Any]], str | None]:
        rc, out, err = _run_git(["worktree", "list", "--porcelain", "-z"], repo_dir=sample_dir, timeout=timeout)
        if rc != 0:
            return common_real, sample_dir, [], f"git worktree list failed for {sample_dir}: {(err or out).strip()}"
        return common_real, sample_dir, _parse_worktree_porcelain_z(out), None

    repo_records: list[tuple[str, str, list[dict[str, Any]]]] = []
    with ThreadPoolExecutor(max_workers=min(8, len(repos_by_common))) as pool:
        futs = [
            pool.submit(_inspect_repo, common_real, sample_dir)
            for common_real, sample_dir in sorted(repos_by_common.items())
        ]
        for fut in futs:
            common_real, sample_dir, records, warn = fut.result()
            if warn:
                warnings.append(warn)
                continue
            repo_records.append((common_real, sample_dir, records))

    # Concurrently collect per-worktree git metrics for all non-bare existing worktrees
    metric_targets: list[str] = []
    seen_wt_paths: set[str] = set()
    for _, _, records in repo_records:
        for rec in records:
            if rec.get("isBare"):
                continue
            wt_path = rec["path"]
            wt_real = os.path.realpath(wt_path)
            if wt_real not in seen_wt_paths and os.path.isdir(wt_real):
                seen_wt_paths.add(wt_real)
                metric_targets.append(wt_real)

    metrics_by_path: dict[str, dict[str, Any]] = {}
    if metric_targets:
        with ThreadPoolExecutor(max_workers=min(8, len(metric_targets))) as pool:
            futs = {wt_real: pool.submit(_collect_worktree_git_metrics, wt_real, timeout) for wt_real in metric_targets}
            for wt_real, fut in futs.items():
                metrics_by_path[wt_real] = fut.result()

    repos_out: list[dict[str, Any]] = []
    worktrees_out: list[dict[str, Any]] = []

    for common_real, sample_dir, records in repo_records:
        repo_id = f"repo_{_sha256_prefix(common_real)}"

        # Determine main worktree: `.git` is a directory, else first non-bare record
        non_bare_indices = [i for i, r in enumerate(records) if not r.get("isBare")]
        main_idx: int | None = None
        for idx in non_bare_indices:
            if os.path.isdir(os.path.join(records[idx]["path"], ".git")):
                main_idx = idx
                break
        if main_idx is None and non_bare_indices:
            main_idx = non_bare_indices[0]

        main_wt_path: str | None = None
        main_branch_short: str | None = None
        if main_idx is not None:
            main_wt_path = os.path.realpath(records[main_idx]["path"])
            main_branch_short = _strip_refs_heads(records[main_idx].get("branch"))

        default_branch = _detect_default_branch(main_wt_path or sample_dir, main_branch_short, timeout)

        repo_remotes: list[str] = []
        repo_github: str | None = None
        if main_wt_path and main_wt_path in metrics_by_path:
            repo_remotes = list(metrics_by_path[main_wt_path]["remotes"])
            repo_github = metrics_by_path[main_wt_path]["githubRepo"]
        else:
            repo_remotes, repo_github = _collect_remotes(sample_dir, timeout)

        repo_display_path = main_wt_path or os.path.realpath(sample_dir)
        repo_name = os.path.basename(repo_display_path) or repo_display_path
        if repo_name == ".git":
            repo_name = os.path.basename(os.path.dirname(repo_display_path)) or repo_name

        repo_wt_count = 0
        for idx, rec in enumerate(records):
            raw_path = rec["path"]
            wt_real = os.path.realpath(raw_path)
            is_bare = bool(rec.get("isBare", False))
            is_main = idx == main_idx and not is_bare
            branch_ref = rec.get("branch")
            branch_short = _strip_refs_heads(branch_ref)
            metrics = metrics_by_path.get(wt_real)

            link_entry = links.get(wt_real) or {}
            linked_pr = link_entry.get("pr") if isinstance(link_entry.get("pr"), dict) else None
            no_pr = bool(link_entry.get("noPr", False))

            wt_remotes = list(metrics["remotes"]) if metrics else list(repo_remotes)
            wt_github = metrics["githubRepo"] if metrics else repo_github

            worktrees_out.append(
                {
                    "id": f"wt_{_sha256_prefix(wt_real)}",
                    "repoId": repo_id,
                    "name": os.path.basename(wt_real) or wt_real,
                    "path": wt_real,
                    "branch": branch_ref,
                    "branchShort": branch_short,
                    "head": rec.get("head"),
                    "isMainWorktree": is_main,
                    "isBare": is_bare,
                    "isDetached": bool(rec.get("isDetached", False)),
                    "isLocked": bool(rec.get("isLocked", False)),
                    "isPrunable": bool(rec.get("isPrunable", False)),
                    "isArchived": False,
                    "dirtyCount": metrics["dirtyCount"] if metrics else None,
                    "dirtySample": metrics["dirtySample"] if metrics else None,
                    "aheadBehind": metrics["aheadBehind"] if metrics else None,
                    "remotes": wt_remotes,
                    "githubRepo": wt_github,
                    "linkedPR": linked_pr,
                    "noPr": no_pr,
                    "comment": None,
                    "directoryIdentity": _directory_identity(wt_real),
                }
            )
            repo_wt_count += 1

        repos_out.append(
            {
                "id": repo_id,
                "name": repo_name,
                "path": repo_display_path,
                "commonDir": common_real,
                "defaultBranch": default_branch,
                "remotes": repo_remotes,
                "githubRepo": repo_github,
                "worktreeCount": repo_wt_count,
            }
        )

    repos_out.sort(key=lambda r: (r["path"], r["id"]))
    worktrees_out.sort(key=lambda w: (w["repoId"], not w["isMainWorktree"], w["path"]))
    return {
        "ok": True,
        "repos": repos_out,
        "worktrees": worktrees_out,
        "warnings": warnings,
        "error": None,
    }


def _safe_slug(value: str, *, allow_slash_as_dash: bool = False, label: str = "name") -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{label} must be a non-empty string")
    raw = value.strip()
    if raw.startswith(("/", "\\")) or ".." in raw or "\0" in raw:
        raise ValueError(f"invalid {label}: path traversal is not allowed")
    if not allow_slash_as_dash and ("/" in raw or "\\" in raw):
        raise ValueError(f"invalid {label}: path separators are not allowed")

    normalized = raw.replace("/", "-").replace("\\", "-")
    slug = _SLUG_INVALID_RE.sub("-", normalized)
    slug = _MULTI_DASH_RE.sub("-", slug).strip(".-")
    if not slug or slug in (".", ".."):
        raise ValueError(f"invalid {label}: empty after sanitization")
    return slug


def resolve_new_worktree_path(
    *,
    repo_path: str | Path,
    branch: str,
    name: str | None = None,
    workbench_root: Path | str | None = None,
    worktree_base_dir: str | Path | None = None,
) -> Path:
    """Resolve destination path for a new Git worktree following D1 placement rules."""
    resolved_repo = Path(repo_path).expanduser().resolve()
    repo_slug = _safe_slug(resolved_repo.name, allow_slash_as_dash=False, label="repo_slug")

    if name is not None and str(name).strip():
        wt_name = _safe_slug(str(name), allow_slash_as_dash=False, label="name")
    else:
        wt_name = _safe_slug(branch, allow_slash_as_dash=True, label="branch")

    if worktree_base_dir is not None and str(worktree_base_dir).strip():
        base = Path(worktree_base_dir).expanduser().resolve()
    elif workbench_root is not None and str(workbench_root).strip():
        base = Path(workbench_root).expanduser().resolve() / "worktrees"
    else:
        base = resolved_repo.parent / ".worktrees"

    target = (base / repo_slug / wt_name).resolve()
    expected_parent = (base / repo_slug).resolve()
    if target.parent != expected_parent or not target.is_relative_to(base.resolve()):
        raise ValueError("resolved worktree path escapes base directory")
    return target


def create_git_worktree(
    *,
    repo_path: str | Path,
    branch: str,
    dest_dir: str | Path,
    base_branch: str | None = None,
    timeout: int = 20,
) -> dict[str, Any]:
    """Safely create a new Git worktree for an existing or new branch."""

    def _fail(msg: str, *, used_base: str | None = base_branch) -> dict[str, Any]:
        return {
            "ok": False,
            "worktreePath": str(dest_dir),
            "branch": branch,
            "baseBranch": used_base,
            "createdBranch": False,
            "directoryIdentity": None,
            "error": msg,
        }

    if not isinstance(branch, str) or not branch.strip():
        return _fail("branch must be a non-empty string")
    branch_clean = branch.strip()
    if branch_clean.startswith("-") or ".." in branch_clean or "\0" in branch_clean:
        return _fail(f"invalid branch name: {branch_clean!r}")

    if dest_dir is None or not str(dest_dir).strip():
        return _fail("dest_dir must be a non-empty path")
    raw_dest_str = str(dest_dir).strip()
    if "\0" in raw_dest_str:
        return _fail("invalid dest_dir: NUL byte not allowed")
    raw_dest_path = Path(raw_dest_str).expanduser()
    if ".." in raw_dest_path.parts:
        return _fail("dest_dir must not contain path traversal ('..')")

    repo_dir = Path(repo_path).expanduser().resolve()
    if not repo_dir.is_dir():
        return _fail(f"repo_path is not an existing directory: {repo_path}")

    common_real, _ = _resolve_common_dir(str(repo_dir), timeout)
    if not common_real:
        return _fail(f"repo_path is not a valid git repository: {repo_path}")

    # Reject if dest_dir exists (including dangling symlinks)
    if os.path.lexists(str(raw_dest_path)):
        return _fail(f"destination path already exists: {raw_dest_path}")

    # Validate branch ref format via git check-ref-format --branch
    rc_fmt, _, err_fmt = _run_git(
        ["check-ref-format", "--branch", branch_clean],
        repo_dir=repo_dir,
        timeout=timeout,
    )
    if rc_fmt != 0:
        return _fail(f"invalid branch name {branch_clean!r}: {err_fmt.strip() or 'check-ref-format failed'}")

    # Ensure branch is not already checked out in any worktree
    rc_wt, out_wt, err_wt = _run_git(
        ["worktree", "list", "--porcelain", "-z"],
        repo_dir=repo_dir,
        timeout=timeout,
    )
    if rc_wt != 0:
        return _fail(f"failed to list existing worktrees: {(err_wt or out_wt).strip()}")
    existing_records = _parse_worktree_porcelain_z(out_wt)
    target_ref = f"refs/heads/{branch_clean}"
    for rec in existing_records:
        if rec.get("branch") == target_ref:
            return _fail(f"branch {branch_clean!r} is already checked out at {rec.get('path')}")

    dest_abs = raw_dest_path if raw_dest_path.is_absolute() else raw_dest_path.resolve()
    if os.path.lexists(str(dest_abs)):
        return _fail(f"destination path already exists: {dest_abs}")

    # Check if local branch already exists
    rc_local, _, _ = _run_git(
        ["show-ref", "--verify", "--quiet", target_ref],
        repo_dir=repo_dir,
        timeout=timeout,
    )

    try:
        dest_abs.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return _fail(f"failed to create parent directory {dest_abs.parent}: {exc}")

    if rc_local == 0:
        created_branch = False
        used_base: str | None = None
        rc_add, out_add, err_add = _run_git(
            ["worktree", "add", "--", str(dest_abs), branch_clean],
            repo_dir=repo_dir,
            timeout=timeout,
            read_only=False,
        )
    else:
        created_branch = True
        start_point: str | None = None
        if base_branch is not None and str(base_branch).strip():
            clean_base = str(base_branch).strip()
            if clean_base.startswith("-") or "\0" in clean_base:
                return _fail(f"invalid base_branch: {clean_base!r}", used_base=clean_base)
            rc_base, _, _ = _run_git(
                ["rev-parse", "--verify", "--quiet", f"{clean_base}^{{commit}}"],
                repo_dir=repo_dir,
                timeout=timeout,
            )
            if rc_base != 0:
                return _fail(f"base_branch does not resolve to a commit: {clean_base!r}", used_base=clean_base)
            start_point = clean_base
        else:
            remote_ref = f"refs/remotes/origin/{branch_clean}"
            rc_rem, _, _ = _run_git(
                ["show-ref", "--verify", "--quiet", remote_ref],
                repo_dir=repo_dir,
                timeout=timeout,
            )
            if rc_rem == 0:
                start_point = remote_ref
            else:
                default_br = _detect_default_branch(str(repo_dir), None, timeout)
                if default_br:
                    for ref_cand in (f"refs/heads/{default_br}", f"refs/remotes/origin/{default_br}"):
                        rc_def, _, _ = _run_git(
                            ["show-ref", "--verify", "--quiet", ref_cand],
                            repo_dir=repo_dir,
                            timeout=timeout,
                        )
                        if rc_def == 0:
                            start_point = default_br if ref_cand.startswith("refs/heads/") else ref_cand
                            break
                if not start_point:
                    start_point = "HEAD"

        used_base = start_point
        rc_add, out_add, err_add = _run_git(
            ["worktree", "add", "-b", branch_clean, "--", str(dest_abs), start_point],
            repo_dir=repo_dir,
            timeout=timeout,
            read_only=False,
        )

    if rc_add != 0:
        return _fail(
            f"git worktree add failed (rc={rc_add}): {(err_add or out_add).strip()}",
            used_base=used_base,
        )

    wt_real = os.path.realpath(str(dest_abs))
    return {
        "ok": True,
        "worktreePath": wt_real,
        "branch": branch_clean,
        "baseBranch": used_base,
        "createdBranch": created_branch,
        "directoryIdentity": _directory_identity(wt_real),
        "error": None,
    }
