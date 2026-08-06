"""Shared bare-mirror and detached-worktree substrate for PR inspection."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import subprocess
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path

from cao_env import cao_root, work_revision
from review_safety import repository_from_pr

WORK_ROOT_NAME = ".work"
MIRRORS_DIR_NAME = "mirrors"
CHECKOUTS_DIR_NAME = "checkouts"
PIN_REF_PREFIX = "refs/pr-watch/"
PIN_MARKER_NAME = ".pr-watch-pinned"
REMOTE_PATTERN = re.compile(r"(?:git@github\.com:|(?:https|ssh)://(?:git@)?github\.com/)([^/]+)/(.+?)(?:\.git)?/?$")


def run_checked(command: list[str], error: str) -> subprocess.CompletedProcess[str]:
    try:
        result = subprocess.run(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=False)
    except OSError as exc:
        raise RuntimeError(f"{error}: {exc}") from exc
    if result.returncode:
        raise RuntimeError(f"{error}: {result.stderr.strip() or 'command failed'}")
    return result


def work_root() -> Path:
    return cao_root() / WORK_ROOT_NAME


def mirrors_root() -> Path:
    return work_root() / MIRRORS_DIR_NAME


def checkouts_root() -> Path:
    return work_root() / CHECKOUTS_DIR_NAME


def repository_slug(pr_url: str) -> str:
    return repository_from_pr(pr_url).replace("-", "%2D").replace("/", "-")


def mirror_path(pr_url: str) -> Path:
    return mirrors_root() / f"{repository_slug(pr_url)}.git"


def _repository_parts(pr_url: str) -> tuple[str, str]:
    owner, _separator, repository = repository_from_pr(pr_url).partition("/")
    return owner, repository


def _is_bare_mirror(path: Path) -> bool:
    if not path.exists():
        return False
    try:
        result = run_checked(["git", "-C", str(path), "rev-parse", "--is-bare-repository"], "Could not inspect reviewer mirror")
    except RuntimeError:
        return False
    return result.stdout.strip() == "true"


@contextmanager
def mirror_lock(pr_url: str) -> Iterator[None]:
    path = mirror_path(pr_url).with_suffix(".lock")
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a+", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def local_seed(pr_url: str, env: Mapping[str, str] | None = None) -> Path | None:
    values = os.environ if env is None else env
    expected = repository_from_pr(pr_url)
    roots = values.get("PR_WATCH_LOCAL_CLONES", "").split(":")
    for root in roots:
        if not root:
            continue
        try:
            children = tuple(Path(root).expanduser().iterdir())
        except OSError:
            continue
        for child in children:
            if not child.is_dir():
                continue
            try:
                bare = run_checked(
                    ["git", "-C", str(child), "rev-parse", "--is-bare-repository"],
                    "Could not inspect local clone",
                )
                if bare.stdout.strip() == "true":
                    continue
                remote = run_checked(["git", "-C", str(child), "remote", "get-url", "origin"], "Could not inspect local clone")
            except RuntimeError:
                continue
            match = REMOTE_PATTERN.fullmatch(remote.stdout.strip())
            if match and f"{match.group(1)}/{match.group(2)}".lower() == expected:
                return child
    return None


def _remove_partial_mirror(path: Path) -> None:
    if path.is_dir():
        shutil.rmtree(path, ignore_errors=True)
    else:
        try:
            path.unlink()
        except FileNotFoundError:
            pass


def ensure_mirror(pr_url: str, env: Mapping[str, str] | None = None) -> Path:
    mirror = mirror_path(pr_url)
    if _is_bare_mirror(mirror):
        return mirror
    owner, repository = _repository_parts(pr_url)
    with mirror_lock(pr_url):
        if _is_bare_mirror(mirror):
            return mirror
        if mirror.exists():
            _remove_partial_mirror(mirror)
        seed = local_seed(pr_url, env)
        if seed is not None:
            try:
                run_checked(["git", "clone", "--bare", "--local", str(seed), str(mirror)], "Could not seed reviewer mirror")
                run_checked(
                    ["git", "-C", str(mirror), "remote", "set-url", "origin", f"https://github.com/{owner}/{repository}.git"],
                    "Could not configure reviewer mirror",
                )
                return mirror
            except RuntimeError:
                _remove_partial_mirror(mirror)
        run_checked(
            ["git", "clone", "--filter=blob:none", "--bare", f"https://github.com/{owner}/{repository}.git", str(mirror)],
            "Could not clone reviewer mirror",
        )
        return mirror


def prune_worktrees(pr_url: str) -> None:
    mirror = mirror_path(pr_url)
    if not mirror.exists():
        return
    try:
        run_checked(["git", "-C", str(mirror), "worktree", "prune"], "Could not prune reviewer worktrees")
    except RuntimeError:
        pass


def prune_all_mirrors() -> None:
    try:
        mirrors = tuple(mirrors_root().iterdir())
    except OSError:
        return
    for mirror in mirrors:
        if mirror.suffix != ".git" or not mirror.is_dir():
            continue
        try:
            run_checked(["git", "-C", str(mirror), "worktree", "prune"], "Could not prune reviewer worktrees")
        except RuntimeError:
            pass


def _matching_worktree(repo_dir: Path, head_oid: str) -> bool:
    if not repo_dir.exists():
        return False
    if not (repo_dir / ".git").exists():
        raise RuntimeError(f"Reviewer checkout path is not a Git repository: {repo_dir}")
    status = run_checked(["git", "-C", str(repo_dir), "status", "--porcelain"], "Could not inspect reviewer checkout")
    if status.stdout.strip():
        raise RuntimeError("Reviewer checkout is not clean")
    try:
        current = run_checked(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], "Could not read reviewer checkout HEAD")
    except RuntimeError:
        return False
    if current.stdout.strip() != head_oid:
        return False
    branch = run_checked(
        ["git", "-C", str(repo_dir), "rev-parse", "--abbrev-ref", "HEAD"],
        "Could not inspect reviewer checkout branch",
    )
    return branch.stdout.strip() == "HEAD"


def _remove_worktree(mirror: Path, repo_dir: Path) -> None:
    try:
        run_checked(["git", "-C", str(mirror), "worktree", "remove", "--force", str(repo_dir)], "Could not remove reviewer checkout")
    except RuntimeError:
        shutil.rmtree(repo_dir, ignore_errors=True)
        try:
            run_checked(["git", "-C", str(mirror), "worktree", "prune"], "Could not prune reviewer worktrees")
        except RuntimeError:
            pass


def materialize_worktree(pr_url: str, head_oid: str, checkout_dir: Path) -> Path:
    """Create or refresh the detached, head-pinned reviewer worktree."""
    repo_dir = checkout_dir / "repo"
    mirror = ensure_mirror(pr_url)
    with mirror_lock(pr_url):
        if _matching_worktree(repo_dir, head_oid):
            return repo_dir
        if repo_dir.exists():
            _remove_worktree(mirror, repo_dir)
    run_checked(
        ["git", "-C", str(mirror), "fetch", "origin", f"+{head_oid}:{PIN_REF_PREFIX}{head_oid}"],
        "Could not fetch reviewer head",
    )
    with mirror_lock(pr_url):
        if _matching_worktree(repo_dir, head_oid):
            return repo_dir
        if repo_dir.exists():
            _remove_worktree(mirror, repo_dir)
        run_checked(["git", "-C", str(mirror), "worktree", "prune"], "Could not prune reviewer worktrees")
        run_checked(
            ["git", "-C", str(mirror), "worktree", "add", "--detach", str(repo_dir), head_oid],
            "Could not create reviewer checkout",
        )
    current = run_checked(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], "Could not read reviewer checkout HEAD")
    if current.stdout.strip() != head_oid:
        raise RuntimeError("Reviewer checkout did not resolve to the authorized head")
    return repo_dir


def _commit_present(mirror: Path, head_oid: str) -> bool:
    try:
        run_checked(
            ["git", "-C", str(mirror), "cat-file", "-e", f"{head_oid}^{{commit}}"],
            "Could not inspect mirror commit",
        )
    except RuntimeError:
        return False
    return True


def materialize_babysit_worktree(pr_url: str, head_oid: str, checkout_dir: Path) -> Path:
    """Create or reuse a committable babysitter worktree pinned to a PR head."""
    repo_dir = checkout_dir / "repo"
    if (repo_dir / ".git").exists():
        return repo_dir
    if repo_dir.exists():
        raise RuntimeError(f"Babysitter checkout path is not a Git repository: {repo_dir}")
    mirror = ensure_mirror(pr_url)
    if not _commit_present(mirror, head_oid):
        run_checked(
            ["git", "-C", str(mirror), "fetch", "origin", f"+{head_oid}:{PIN_REF_PREFIX}{head_oid}"],
            "Could not fetch babysitter head",
        )
    with mirror_lock(pr_url):
        run_checked(["git", "-C", str(mirror), "worktree", "prune"], "Could not prune reviewer worktrees")
        run_checked(
            ["git", "-C", str(mirror), "worktree", "add", "--detach", str(repo_dir), head_oid],
            "Could not create babysitter checkout",
        )
        run_checked(
            ["git", "-C", str(repo_dir), "checkout", "-b", f"pr-watch/{work_revision(head_oid)}"],
            "Could create babysitter branch",
        )
    current = run_checked(["git", "-C", str(repo_dir), "rev-parse", "HEAD"], "Could not read babysitter checkout HEAD")
    if current.stdout.strip() != head_oid:
        raise RuntimeError("Babysitter checkout did not resolve to the authorized head")
    return repo_dir
