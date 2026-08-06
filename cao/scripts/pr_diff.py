"""GitHub pull-request patch helpers.

Numbered-hunk format follows Qodo PR-Agent (MIT),
pr_agent/algo/git_patch_processing.py.
"""

from __future__ import annotations

import json
import re
import subprocess
from typing import Any

from review_safety import SafetyError, canonicalize_pr_url

HUNK_HEADER = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")


def _files_endpoint(pr_url: str) -> str:
    path = canonicalize_pr_url(pr_url).removeprefix("https://github.com/")
    repository, number = path.split("/pull/", 1)
    return f"repos/{repository}/pulls/{number}/files"


def changed_files(pr_url: str) -> list[dict[str, Any]]:
    """Return changed files from GitHub's PR-files endpoint."""
    try:
        result = subprocess.run(
            ["gh", "api", "--paginate", "--slurp", _files_endpoint(pr_url)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise SafetyError(f"Could not read changed pull-request files: {exc}") from exc
    if result.returncode:
        raise SafetyError(result.stderr.strip() or "Could not read changed pull-request files")
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise SafetyError("GitHub returned malformed changed pull-request files") from exc
    if not isinstance(value, list) or not all(isinstance(page, list) and all(isinstance(item, dict) for item in page) for page in value):
        raise SafetyError("GitHub returned malformed changed pull-request files")
    return [item for page in value for item in page]


def patch_anchors(patch: str) -> tuple[set[int], set[int]]:
    """Return legal RIGHT and LEFT line anchors for a unified patch."""
    right: set[int] = set()
    left: set[int] = set()
    old_line = new_line = 0
    in_hunk = False
    for line in patch.splitlines():
        header = HUNK_HEADER.match(line)
        if header:
            old_line = int(header.group(1))
            new_line = int(header.group(2))
            in_hunk = True
            continue
        if not in_hunk:
            continue
        if line.startswith("+"):
            right.add(new_line)
            new_line += 1
        elif line.startswith("-"):
            left.add(old_line)
            old_line += 1
        elif line.startswith(" "):
            left.add(old_line)
            right.add(new_line)
            old_line += 1
            new_line += 1
    return right, left


def pull_request_anchors(pr_url: str) -> dict[str, tuple[set[int], set[int]]]:
    """Map every changed path to its legal RIGHT and LEFT line anchors."""
    anchors: dict[str, tuple[set[int], set[int]]] = {}
    for changed in changed_files(pr_url):
        path = changed.get("filename")
        if not isinstance(path, str) or not path:
            raise SafetyError("GitHub returned a changed file without a filename")
        patch = changed.get("patch")
        anchors[path] = patch_anchors(patch) if isinstance(patch, str) else (set(), set())
    return anchors


def render_numbered_patch(path: str, patch: str) -> str:
    """Render a unified patch with absolute RIGHT-side line numbers."""
    output = [f"## File: '{path}'"]
    header = ""
    old_line = new_line = 0
    new_hunk: list[str] = []
    old_hunk: list[str] = []
    has_deletion = False

    def flush() -> None:
        if not header or not (new_hunk or old_hunk):
            return
        output.append(header)
        output.append("__new hunk__")
        output.extend(new_hunk)
        if has_deletion:
            output.append("__old hunk__")
            output.extend(old_hunk)

    for line in patch.splitlines():
        match = HUNK_HEADER.match(line)
        if match:
            flush()
            header = line
            old_line = int(match.group(1))
            new_line = int(match.group(2))
            new_hunk = []
            has_deletion = False
            old_hunk = []
            continue
        if not header:
            continue
        if line.startswith("+"):
            new_hunk.append(f"{new_line} {line}")
            new_line += 1
        elif line.startswith("-"):
            old_hunk.append(line)
            has_deletion = True
            old_line += 1
        elif line.startswith(" "):
            new_hunk.append(f"{new_line} {line}")
            old_hunk.append(line)
            old_line += 1
            new_line += 1
    flush()
    return "\n".join(output) + "\n"
