"""Unit tests for git_worktrees discovery, creation, links, and github_pr headRepository."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import git_worktrees  # noqa: E402
import github_pr  # noqa: E402


def _git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    env["GIT_AUTHOR_NAME"] = "Test User"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test User"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_repo(repo_dir: Path, *, branch: str = "main", remote_url: str | None = None) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _git(repo_dir, "init", "-b", branch)
    (repo_dir / "README.md").write_text("hello\n", encoding="utf-8")
    _git(repo_dir, "add", "README.md")
    _git(repo_dir, "commit", "-m", "initial commit")
    if remote_url:
        _git(repo_dir, "remote", "add", "origin", remote_url)
    return repo_dir


class TestNormalizeRepoRemote(unittest.TestCase):
    def test_ssh_https_and_invalid_urls(self) -> None:
        self.assertEqual(git_worktrees.normalize_repo_remote("git@github.com:Org/Repo.git"), "org/repo")
        self.assertEqual(git_worktrees.normalize_repo_remote("git@github.com:Org/Repo"), "org/repo")
        self.assertEqual(git_worktrees.normalize_repo_remote("ssh://git@github.com/Org/Repo.git"), "org/repo")
        self.assertEqual(git_worktrees.normalize_repo_remote("ssh://git@github.com:22/Org/Repo.git"), "org/repo")
        self.assertEqual(git_worktrees.normalize_repo_remote("https://github.com/Org/Repo.git"), "org/repo")
        self.assertEqual(git_worktrees.normalize_repo_remote("https://github.com/Org/Repo/"), "org/repo")
        self.assertEqual(git_worktrees.normalize_repo_remote("https://tok:x@github.com/Org/Repo.git"), "org/repo")
        self.assertEqual(git_worktrees.normalize_repo_remote("git://github.com/Org/Repo.git"), "org/repo")
        self.assertIsNone(git_worktrees.normalize_repo_remote("git@gitlab.com:Org/Repo.git"))
        self.assertIsNone(git_worktrees.normalize_repo_remote("https://gitlab.com/Org/Repo.git"))
        self.assertIsNone(git_worktrees.normalize_repo_remote("ssh://git@gitlab.com/Org/Repo.git"))
        self.assertIsNone(git_worktrees.normalize_repo_remote("https://bitbucket.org/Org/Repo.git"))
        self.assertIsNone(git_worktrees.normalize_repo_remote("https://evil-github.com/Org/Repo.git"))
        self.assertIsNone(git_worktrees.normalize_repo_remote("file:///tmp/org/repo.git"))
        self.assertIsNone(git_worktrees.normalize_repo_remote("/tmp/org/repo.git"))
        self.assertIsNone(git_worktrees.normalize_repo_remote("https://github.com/Org/Repo/pull/12"))
        self.assertIsNone(git_worktrees.normalize_repo_remote(""))


class TestResolveNewWorktreePath(unittest.TestCase):
    def test_three_placement_modes_and_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = root / "projects" / "My Repo"
            repo.mkdir(parents=True)
            wb = root / "workbench"
            custom = root / "custom-base"

            # 1. worktree_base_dir takes priority over workbench_root
            p1 = git_worktrees.resolve_new_worktree_path(
                repo_path=repo,
                branch="feat/add-auth",
                workbench_root=wb,
                worktree_base_dir=custom,
            )
            self.assertEqual(p1, (custom / "My-Repo" / "feat-add-auth").resolve())

            # 2. workbench_root fallback
            p2 = git_worktrees.resolve_new_worktree_path(
                repo_path=repo,
                branch="feat/add-auth",
                name="custom_wt",
                workbench_root=wb,
            )
            self.assertEqual(p2, (wb / "worktrees" / "My-Repo" / "custom_wt").resolve())

            # 3. lightweight mode fallback
            p3 = git_worktrees.resolve_new_worktree_path(
                repo_path=repo,
                branch="fix/bug-42",
            )
            self.assertEqual(p3, (repo.parent / ".worktrees" / "My-Repo" / "fix-bug-42").resolve())

            # Traversal rejection
            for bad_name in ("../escape", "a/../b", "/etc/passwd", "sub/dir"):
                with self.assertRaises(ValueError):
                    git_worktrees.resolve_new_worktree_path(
                        repo_path=repo,
                        branch="feat/ok",
                        name=bad_name,
                        worktree_base_dir=custom,
                    )
            with self.assertRaises(ValueError):
                git_worktrees.resolve_new_worktree_path(
                    repo_path=repo,
                    branch="feat/../escape",
                    worktree_base_dir=custom,
                )


class TestDiscoverAndCreateGitWorktrees(unittest.TestCase):
    def test_discover_main_linked_spaces_dirty_and_links(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _init_repo(root / "repos" / "alpha", branch="main", remote_url="git@github.com:Acme/Alpha.git")
            spaced_wt = root / "wt space dir" / "feature one"
            spaced_wt.parent.mkdir(parents=True, exist_ok=True)
            _git(repo, "worktree", "add", "-b", "feat/spaced", str(spaced_wt))

            # Make linked worktree dirty
            (spaced_wt / "untracked.txt").write_text("dirty\n", encoding="utf-8")

            # Add local PR links (test symlink canonicalization too)
            state_dir = root / "state"
            wt_symlink = root / "wt_link_alias"
            os.symlink(spaced_wt, wt_symlink)
            set_res = git_worktrees.set_worktree_link(
                state_dir,
                wt_symlink,
                pr={"repo": "acme/alpha", "number": 123, "url": "https://github.com/acme/alpha/pull/123"},
            )
            self.assertTrue(set_res["ok"])
            self.assertEqual(set_res["path"], os.path.realpath(spaced_wt))

            # Also mark main as no_pr then clear it to verify clear works
            git_worktrees.set_worktree_link(state_dir, repo, no_pr=True)
            links_before = git_worktrees.load_worktree_links(state_dir)
            self.assertTrue(links_before[os.path.realpath(repo)]["noPr"])
            clear_res = git_worktrees.set_worktree_link(state_dir, repo, clear=True)
            self.assertTrue(clear_res["cleared"])
            self.assertNotIn(os.path.realpath(repo), git_worktrees.load_worktree_links(state_dir))

            # Discover via both repo_roots and seed_dirs pointing at the linked wt (should dedup to 1 repo)
            res = git_worktrees.discover_git_worktrees(
                seed_dirs=[spaced_wt],
                repo_roots=[root / "repos"],
                links_state_dir=state_dir,
            )
            self.assertTrue(res["ok"])
            self.assertIsNone(res["error"])
            self.assertEqual(len(res["repos"]), 1)
            self.assertEqual(res["repos"][0]["defaultBranch"], "main")
            self.assertEqual(res["repos"][0]["githubRepo"], "acme/alpha")
            self.assertEqual(len(res["worktrees"]), 2)

            by_path = {w["path"]: w for w in res["worktrees"]}
            main_wt = by_path[os.path.realpath(repo)]
            linked_wt = by_path[os.path.realpath(spaced_wt)]

            self.assertTrue(main_wt["isMainWorktree"])
            self.assertFalse(main_wt["isBare"])
            self.assertFalse(main_wt["isArchived"])
            self.assertEqual(main_wt["branchShort"], "main")
            self.assertEqual(main_wt["dirtyCount"], 0)
            self.assertIsNone(main_wt["linkedPR"])
            self.assertFalse(main_wt["noPr"])
            self.assertIsNotNone(main_wt["directoryIdentity"])
            self.assertTrue(main_wt["id"].startswith("wt_"))
            self.assertTrue(main_wt["repoId"].startswith("repo_"))

            self.assertFalse(linked_wt["isMainWorktree"])
            self.assertEqual(linked_wt["branch"], "refs/heads/feat/spaced")
            self.assertEqual(linked_wt["branchShort"], "feat/spaced")
            self.assertEqual(linked_wt["dirtyCount"], 1)
            self.assertEqual(len(linked_wt["dirtySample"]), 1)
            self.assertEqual(linked_wt["githubRepo"], "acme/alpha")
            self.assertEqual(linked_wt["linkedPR"]["number"], 123)
            self.assertFalse(linked_wt["noPr"])

    def test_multi_clone_dedup_ahead_behind_and_non_main_default_branch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            # Create a bare origin repo with default branch 'develop'
            bare = root / "origin.git"
            bare.mkdir()
            _git(bare, "init", "--bare", "-b", "develop")

            seed = _init_repo(root / "seed", branch="develop")
            _git(seed, "remote", "add", "origin", str(bare))
            _git(seed, "push", "-u", "origin", "develop")

            # Two separate local clones of the same remote
            clone_a = root / "clones" / "clone-a"
            clone_b = root / "clones" / "clone-b"
            subprocess.run(["git", "clone", str(bare), str(clone_a)], check=True, capture_output=True, text=True)
            subprocess.run(["git", "clone", str(bare), str(clone_b)], check=True, capture_output=True, text=True)

            # Advance origin via clone_b, and add a local commit in clone_a -> behind=1, ahead=1
            (clone_b / "remote_change.txt").write_text("from b\n", encoding="utf-8")
            _git(clone_b, "add", "remote_change.txt")
            _git(clone_b, "commit", "-m", "remote commit")
            _git(clone_b, "push", "origin", "develop")

            (clone_a / "local_change.txt").write_text("from a\n", encoding="utf-8")
            _git(clone_a, "add", "local_change.txt")
            _git(clone_a, "commit", "-m", "local commit")
            _git(clone_a, "fetch", "origin")

            # Discover both clones -> must remain 2 distinct repos (distinct commonDir)
            res = git_worktrees.discover_git_worktrees(repo_roots=[root / "clones"])
            self.assertTrue(res["ok"])
            self.assertEqual(len(res["repos"]), 2)
            self.assertEqual(len({r["id"] for r in res["repos"]}), 2)
            for repo_entry in res["repos"]:
                self.assertEqual(repo_entry["defaultBranch"], "develop")

            by_path = {w["path"]: w for w in res["worktrees"]}
            wt_a = by_path[os.path.realpath(clone_a)]
            self.assertEqual(wt_a["aheadBehind"], {"behind": 1, "ahead": 1})

    def test_create_git_worktree_success_and_rejections(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            repo = _init_repo(root / "repo", branch="main")
            _git(repo, "branch", "existing-feat")

            # 1. Create worktree for an existing local branch
            dest_existing = root / "wts" / "existing-feat"
            r1 = git_worktrees.create_git_worktree(
                repo_path=repo,
                branch="existing-feat",
                dest_dir=dest_existing,
            )
            self.assertTrue(r1["ok"], r1)
            self.assertFalse(r1["createdBranch"])
            self.assertEqual(r1["branch"], "existing-feat")
            self.assertEqual(r1["worktreePath"], os.path.realpath(dest_existing))
            self.assertIsNotNone(r1["directoryIdentity"])

            # 2. Reject creating worktree for a branch already checked out
            r_dup = git_worktrees.create_git_worktree(
                repo_path=repo,
                branch="existing-feat",
                dest_dir=root / "wts" / "existing-feat-2",
            )
            self.assertFalse(r_dup["ok"])
            self.assertIn("already checked out", r_dup["error"])

            # 3. Create worktree for a new branch
            dest_new = root / "wts" / "new-feat"
            r2 = git_worktrees.create_git_worktree(
                repo_path=repo,
                branch="feat/brand-new",
                dest_dir=dest_new,
                base_branch="main",
            )
            self.assertTrue(r2["ok"], r2)
            self.assertTrue(r2["createdBranch"])
            self.assertEqual(r2["baseBranch"], "main")
            self.assertTrue(dest_new.is_dir())

            # 4. Reject if destination already exists (directory)
            r_exists = git_worktrees.create_git_worktree(
                repo_path=repo,
                branch="feat/another",
                dest_dir=dest_new,
            )
            self.assertFalse(r_exists["ok"])
            self.assertIn("already exists", r_exists["error"])

            # 5. Reject if destination is a dangling symlink
            dangling = root / "wts" / "dangling-link"
            os.symlink(root / "does-not-exist", dangling)
            r_dangling = git_worktrees.create_git_worktree(
                repo_path=repo,
                branch="feat/dangling",
                dest_dir=dangling,
            )
            self.assertFalse(r_dangling["ok"])
            self.assertIn("already exists", r_dangling["error"])

            # 6. Reject path traversal in dest_dir and invalid branch
            r_trav = git_worktrees.create_git_worktree(
                repo_path=repo,
                branch="feat/ok",
                dest_dir=root / "wts" / ".." / "escaped",
            )
            self.assertFalse(r_trav["ok"])
            self.assertIn("traversal", r_trav["error"])

            r_bad_branch = git_worktrees.create_git_worktree(
                repo_path=repo,
                branch="feat/..bad",
                dest_dir=root / "wts" / "bad-branch",
            )
            self.assertFalse(r_bad_branch["ok"])


class TestGithubPrHeadRepository(unittest.TestCase):
    def test_head_repository_present_and_optional(self) -> None:
        self.assertIn("headRepository { nameWithOwner }", github_pr._PR_SEARCH_QUERY)

        def fake_runner(cmd: list[str], timeout: int = 20) -> tuple[int, str, str]:
            return 0, json.dumps(
                {
                    "data": {
                        "viewer": {"login": "alice"},
                        "search": {
                            "pageInfo": {"hasNextPage": False, "endCursor": None},
                            "nodes": [
                                {
                                    "repository": {"nameWithOwner": "upstream/repo"},
                                    "number": 1,
                                    "title": "Fork PR",
                                    "url": "https://github.com/upstream/repo/pull/1",
                                    "isDraft": False,
                                    "headRefName": "feat/fork",
                                    "headRefOid": "abc123",
                                    "headRepository": {"nameWithOwner": "alice/repo"},
                                    "comments": {"nodes": []},
                                    "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                                },
                                {
                                    "repository": {"nameWithOwner": "upstream/repo"},
                                    "number": 2,
                                    "title": "Deleted fork PR",
                                    "url": "https://github.com/upstream/repo/pull/2",
                                    "isDraft": False,
                                    "headRefName": "feat/deleted",
                                    "headRefOid": "def456",
                                    "comments": {"nodes": []},
                                    "reviewThreads": {"pageInfo": {"hasNextPage": False}, "nodes": []},
                                },
                            ],
                        },
                    }
                }
            ), ""

        res = github_pr.collect_github_prs(scope="author", runner=fake_runner, fetch_required_checks=False)
        self.assertTrue(res["ok"])
        by_num = {pr["number"]: pr for pr in res["prs"]}
        self.assertEqual(by_num[1]["headRepository"], "alice/repo")
        self.assertIsNone(by_num[2]["headRepository"])


if __name__ == "__main__":
    unittest.main()
