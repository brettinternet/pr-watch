from __future__ import annotations

import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import nullcontext
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import git_mirror  # noqa: E402

PR = "https://github.com/acme/widgets/pull/7"


class GitMirrorTests(unittest.TestCase):
    def test_materialize_worktree_pins_authorized_head_and_reuses_matching_head(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout_dir = Path(directory)
            mirror = checkout_dir / "mirror.git"
            head = subprocess.CompletedProcess([], 0, "head-seven\n", "")
            with mock.patch.object(git_mirror, "ensure_mirror", return_value=mirror), mock.patch.object(
                git_mirror, "mirror_lock", return_value=nullcontext()
            ), mock.patch.object(git_mirror, "run_checked", side_effect=[head, head, head, head]) as run:
                repo_dir = git_mirror.materialize_worktree(PR, "head-seven", checkout_dir)

            self.assertEqual(repo_dir, checkout_dir / "repo")
            self.assertEqual(
                run.call_args_list[0].args[0],
                ["git", "-C", str(mirror), "fetch", "origin", "+head-seven:refs/pr-watch/head-seven"],
            )
            self.assertEqual(
                run.call_args_list[2].args[0],
                ["git", "-C", str(mirror), "worktree", "add", "--detach", str(checkout_dir / "repo"), "head-seven"],
            )

            (checkout_dir / "repo" / ".git").mkdir(parents=True)
            clean = subprocess.CompletedProcess([], 0, "", "")
            detached = subprocess.CompletedProcess([], 0, "HEAD\n", "")
            with mock.patch.object(git_mirror, "ensure_mirror", return_value=mirror), mock.patch.object(
                git_mirror, "mirror_lock", return_value=nullcontext()
            ), mock.patch.object(git_mirror, "run_checked", side_effect=[clean, head, detached]) as reuse:
                self.assertEqual(git_mirror.materialize_worktree(PR, "head-seven", checkout_dir), checkout_dir / "repo")
            self.assertEqual(reuse.call_args_list[0].args[0], ["git", "-C", str(checkout_dir / "repo"), "status", "--porcelain"])
            self.assertEqual(reuse.call_args_list[-1].args[0], ["git", "-C", str(checkout_dir / "repo"), "rev-parse", "--abbrev-ref", "HEAD"])

    def test_materialize_worktree_refreshes_attached_head_and_rejects_dirty_reuse(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout_dir = Path(directory)
            repo_dir = checkout_dir / "repo"
            mirror = checkout_dir / "mirror.git"
            (repo_dir / ".git").mkdir(parents=True)
            clean = subprocess.CompletedProcess([], 0, "", "")
            head = subprocess.CompletedProcess([], 0, "head-seven\n", "")
            attached = subprocess.CompletedProcess([], 0, "main\n", "")
            responses = iter([clean, head, attached, clean, clean, clean, clean, head])

            def run(command: list[str], _error: str) -> subprocess.CompletedProcess[str]:
                if command[3:5] == ["worktree", "remove"]:
                    shutil.rmtree(repo_dir)
                return next(responses)

            with mock.patch.object(git_mirror, "ensure_mirror", return_value=mirror), mock.patch.object(
                git_mirror, "mirror_lock", return_value=nullcontext()
            ), mock.patch.object(git_mirror, "run_checked", side_effect=run) as run_checked:
                git_mirror.materialize_worktree(PR, "head-seven", checkout_dir)
            self.assertEqual(
                run_checked.call_args_list[3].args[0],
                ["git", "-C", str(mirror), "worktree", "remove", "--force", str(repo_dir)],
            )
            self.assertEqual(run_checked.call_args_list[4].args[0], ["git", "-C", str(mirror), "fetch", "origin", "+head-seven:refs/pr-watch/head-seven"])
            (repo_dir / ".git").mkdir(parents=True)
            dirty = subprocess.CompletedProcess([], 0, " M file.py\n", "")
            with mock.patch.object(git_mirror, "ensure_mirror", return_value=mirror), mock.patch.object(
                git_mirror, "mirror_lock", return_value=nullcontext()
            ), mock.patch.object(git_mirror, "run_checked", return_value=dirty):
                with self.assertRaisesRegex(RuntimeError, "not clean"):
                    git_mirror.materialize_worktree(PR, "head-seven", checkout_dir)

    def test_babysit_worktree_creates_unique_branch_and_skips_present_commit(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout_dir = Path(directory)
            mirror = checkout_dir / "mirror.git"
            head = subprocess.CompletedProcess([], 0, "head-seven\n", "")
            with mock.patch.object(git_mirror, "ensure_mirror", return_value=mirror), mock.patch.object(
                git_mirror, "mirror_lock", return_value=nullcontext()
            ), mock.patch.object(git_mirror, "run_checked", return_value=head) as run:
                repo_dir = git_mirror.materialize_babysit_worktree(PR, "head-seven", checkout_dir)

        self.assertEqual(repo_dir, checkout_dir / "repo")
        commands = [call.args[0] for call in run.call_args_list]
        self.assertNotIn(["git", "-C", str(mirror), "fetch", "origin", "+head-seven:refs/pr-watch/head-seven"], commands)
        self.assertEqual(
            commands[-2],
            ["git", "-C", str(checkout_dir / "repo"), "checkout", "-b", "pr-watch/head-seven"],
        )

    def test_babysit_worktree_reuses_dirty_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            checkout_dir = Path(directory)
            repo_dir = checkout_dir / "repo"
            (repo_dir / ".git").mkdir(parents=True)
            with mock.patch.object(git_mirror, "run_checked") as run:
                self.assertEqual(git_mirror.materialize_babysit_worktree(PR, "head-seven", checkout_dir), repo_dir)
            run.assert_not_called()

    def test_repository_slug_escapes_hyphens_without_colliding(self) -> None:
        self.assertNotEqual(
            git_mirror.repository_slug("https://github.com/foo-bar/baz/pull/1"),
            git_mirror.repository_slug("https://github.com/foo/bar-baz/pull/1"),
        )

    def test_local_seed_normalizes_supported_github_remotes(self) -> None:
        remotes = (
            "git@github.com:pdq/houston.git",
            "https://github.com/pdq/houston.git",
            "ssh://git@github.com/pdq/houston",
        )
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            clone = root / "houston"
            clone.mkdir()
            for remote_url in remotes:
                def run(command: list[str], _error: str) -> subprocess.CompletedProcess[str]:
                    if command[-1:] == ["--is-bare-repository"]:
                        return subprocess.CompletedProcess(command, 0, "false\n", "")
                    return subprocess.CompletedProcess(command, 0, f"{remote_url}\n", "")

                with mock.patch.object(git_mirror, "run_checked", side_effect=run):
                    self.assertEqual(
                        git_mirror.local_seed("https://github.com/pdq/houston/pull/1", {"PR_WATCH_LOCAL_CLONES": str(root)}),
                        clone,
                    )

    def test_local_seed_ignores_unrelated_remote(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "other").mkdir()

            def run(command: list[str], _error: str) -> subprocess.CompletedProcess[str]:
                if command[-1:] == ["--is-bare-repository"]:
                    return subprocess.CompletedProcess(command, 0, "false\n", "")
                return subprocess.CompletedProcess(command, 0, "https://github.com/pdq/other.git\n", "")

            with mock.patch.object(git_mirror, "run_checked", side_effect=run):
                self.assertIsNone(
                    git_mirror.local_seed("https://github.com/pdq/houston/pull/1", {"PR_WATCH_LOCAL_CLONES": str(root)})
                )
