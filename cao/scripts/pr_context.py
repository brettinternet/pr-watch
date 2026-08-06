"""Write untrusted pull-request evidence for CAO agent workdirs."""

from __future__ import annotations

import json
from pathlib import Path

from git_mirror import run_checked
from pr_diff import changed_files, render_numbered_patch


def _repository_parts(pr_url: str) -> tuple[str, str, str]:
    owner, repository, _, number = pr_url.removeprefix("https://github.com/").split("/")
    return owner, repository, number


def _write_json_context(path: Path, command: list[str], error: str) -> None:
    result = run_checked(command, error)
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"{error}: GitHub returned malformed JSON") from exc
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Could not write review context: {exc}") from exc


def write_pr_context(pr_url: str, workdir: Path) -> None:
    """Write untrusted PR intent and resolved review-thread evidence."""
    owner, repository, number = _repository_parts(pr_url)
    context_dir = workdir / "context"
    _write_json_context(
        context_dir / "intent.json",
        ["gh", "pr", "view", pr_url, "--json", "title,body,closingIssuesReferences"],
        "Could not read pull-request intent",
    )
    query = """query ReviewThreads($owner: String!, $repository: String!, $number: Int!) {
  repository(owner: $owner, name: $repository) {
    pullRequest(number: $number) {
      reviewThreads(first: 100) {
        nodes { isResolved comments(first: 100) { nodes { path line author { login } body } } }
      }
    }
  }
}"""
    _write_json_context(
        context_dir / "threads.json",
        ["gh", "api", "graphql", "-f", f"query={query}", "-f", f"owner={owner}", "-f", f"repository={repository}", "-F", f"number={number}"],
        "Could not read pull-request review threads",
    )


def write_numbered_diff(pr_url: str, workdir: Path) -> Path:
    """Write the model-facing numbered rendering of GitHub's changed patches."""
    sections: list[str] = []
    for changed in changed_files(pr_url):
        path = changed.get("filename")
        if not isinstance(path, str) or not path:
            raise RuntimeError("GitHub returned a changed file without a filename")
        patch = changed.get("patch")
        if isinstance(patch, str):
            sections.append(render_numbered_patch(path, patch).rstrip("\n"))
        else:
            sections.append(f"## File: '{path}'\nChanged but not renderable as a text patch.")
    diff_file = workdir / "context" / "diff.txt"
    try:
        diff_file.parent.mkdir(parents=True, exist_ok=True)
        diff_file.write_text("\n\n".join(sections) + ("\n" if sections else ""), encoding="utf-8")
    except OSError as exc:
        raise RuntimeError(f"Could not write numbered pull-request diff: {exc}") from exc
    return diff_file
