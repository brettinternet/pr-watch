#!/usr/bin/env python3
"""Local, filesystem-backed safety gates for CAO review dispatch and publication."""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import os
import re
import secrets
import subprocess
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping

from cao_env import cao_root as _cao_root
from cao_env import control_dir as _cao_control_dir

RATE_LIMIT_SECONDS = 3600
AUTHORIZATION_TTL_SECONDS = 4 * 3600
GATE_TTL_SECONDS = 0  # approval records deliberately do not use publication TTL
RATE_LIMIT_EXIT_CODE = 75
SAFETY_EXIT_CODE = 77
PR_PATTERN = re.compile(r"^https://github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)/pull/([0-9]+)$")
SCOPE_VARS = ("PR_WATCH_REPOSITORY", "PR_WATCH_ORGANIZATION", "PR_WATCH_USER")
OWNER_PATTERN = re.compile(r"^[A-Za-z0-9_.-]+$")
DEDUP_MARKER = re.compile(r"<!-- pr-watch-dedup: ([a-f0-9]{12}) -->")


class SafetyError(RuntimeError):
    """A request cannot be authorized safely."""


class RateLimitError(SafetyError):
    pass


def cao_root() -> Path:
    """Return the self-contained CAO implementation directory."""
    return _cao_root()


def control_dir(env: Mapping[str, str] | None = None) -> Path:
    """Return CAO's shared control directory, honoring test overrides."""
    configured = env.get("PR_WATCH_CONTROL_DIR") if env is not None else None
    if configured:
        return Path(configured).expanduser()
    return _cao_control_dir()


def emergency_marker(env: Mapping[str, str] | None = None) -> Path:
    return control_dir(env) / "emergency-stop.json"


def emergency_active(env: Mapping[str, str] | None = None) -> bool:
    directory = control_dir(env)
    marker = directory / "emergency-stop.json"
    if marker.exists():
        try:
            value = json.loads(marker.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return True
        if not isinstance(value, dict) or value.get("stopped") is True or "activated_at" in value:
            return True
    # Accept simple touch-file latches as well for emergency response tooling.
    return any((directory / name).exists() for name in ("emergency-stop", "emergency"))


def canonicalize_pr_url(url: str) -> str:
    match = PR_PATTERN.fullmatch(url)
    if not match:
        raise SafetyError("PR URL must be exactly https://github.com/OWNER/REPO/pull/NUMBER")
    owner, repo, number = match.groups()
    if not owner or not repo or int(number) < 1:
        raise SafetyError("PR URL must contain a valid owner, repository, and positive PR number")
    return f"https://github.com/{owner.lower()}/{repo.lower()}/pull/{int(number)}"


def repository_from_pr(pr_url: str) -> str:
    return canonicalize_pr_url(pr_url).removeprefix("https://github.com/").split("/pull/", 1)[0]


def requested_reviewers_endpoint(pr_url: str) -> str:
    path = canonicalize_pr_url(pr_url).removeprefix("https://github.com/")
    repository, number = path.split("/pull/", 1)
    return f"repos/{repository}/pulls/{number}/requested_reviewers"


def authenticated_login(response_text: str) -> str:
    try:
        response = json.loads(response_text)
    except (TypeError, json.JSONDecodeError):
        response = None
    login = response.get("login") if isinstance(response, dict) else None
    if not isinstance(login, str) or not OWNER_PATTERN.fullmatch(login):
        raise SafetyError("GitHub returned an invalid authenticated login")
    return login


def direct_reviewer_requested(response_text: str, login: str) -> bool:
    if not OWNER_PATTERN.fullmatch(login):
        raise SafetyError("Direct reviewer must be a valid GitHub login")
    try:
        response = json.loads(response_text)
    except (TypeError, json.JSONDecodeError):
        response = None
    users = response.get("users") if isinstance(response, dict) else None
    if not isinstance(users, list) or not all(
        isinstance(user, dict) and isinstance(user.get("login"), str) for user in users
    ):
        raise SafetyError("GitHub returned malformed requested reviewers")
    return any(str(user.get("login", "")).lower() == login.lower() for user in users)


def configured_scope(env: Mapping[str, str] | None = None) -> tuple[str, str]:
    values = os.environ if env is None else env
    configured = [(name, values.get(name, "").strip()) for name in SCOPE_VARS]
    configured = [(name, value) for name, value in configured if value]
    if len(configured) != 1:
        raise SafetyError("Configure exactly one of PR_WATCH_REPOSITORY, PR_WATCH_ORGANIZATION, or PR_WATCH_USER")
    name, value = configured[0]
    if name == "PR_WATCH_REPOSITORY":
        parts = value.split("/")
        if len(parts) != 2 or not all(OWNER_PATTERN.fullmatch(part) for part in parts):
            raise SafetyError("PR_WATCH_REPOSITORY must be OWNER/REPO")
        return "repository", f"{parts[0].lower()}/{parts[1].lower()}"
    if not OWNER_PATTERN.fullmatch(value):
        raise SafetyError(f"{name} must be a GitHub owner name")
    return ("organization" if name.endswith("ORGANIZATION") else "user"), value.lower()


def publication_environment(env: Mapping[str, str] | None = None) -> dict[str, str]:
    """Resolve live publication scope, with the project cao/.env taking precedence."""
    values = dict(os.environ if env is None else env)
    dotenv = cao_root() / ".env"
    try:
        lines = dotenv.read_text(encoding="utf-8").splitlines()
    except (FileNotFoundError, OSError):
        return values
    # The runtime process can retain an old scope after .env changes. Once a
    # persistent file exists, it is authoritative—including omitted keys.
    for name in SCOPE_VARS:
        values[name] = ""
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or "=" not in stripped:
            continue
        name, raw_value = stripped.split("=", 1)
        if name not in SCOPE_VARS:
            continue
        value = raw_value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[name] = value
    return values


def resolve_scope(pr_url: str, *, all_repositories: bool = False, env: Mapping[str, str] | None = None) -> str:
    repository = repository_from_pr(pr_url)
    values = os.environ if env is None else env
    configured = [name for name in SCOPE_VARS if values.get(name, "").strip()]
    if all_repositories:
        if configured:
            raise SafetyError("--all-repositories conflicts with configured PR_WATCH_* scope")
        return "all"
    scope_kind, scope_value = configured_scope(values)
    if scope_kind == "repository" and repository != scope_value:
        raise SafetyError(f"PR does not match configured repository scope {scope_value}")
    owner = repository.split("/", 1)[0]
    if scope_kind in {"organization", "user"} and owner != scope_value:
        raise SafetyError(f"PR does not match configured {scope_kind} scope {scope_value}")
    return f"{scope_kind}:{scope_value}"


def _atomic_write(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    finally:
        try:
            os.unlink(temporary)
        except FileNotFoundError:
            pass


@contextmanager
def safety_lock(env: Mapping[str, str] | None = None) -> Iterator[Path]:
    directory = control_dir(env)
    directory.mkdir(parents=True, exist_ok=True)
    lock_path = directory / "review-dispatch.lock"
    with lock_path.open("a+", encoding="utf-8") as stream:
        fcntl.flock(stream.fileno(), fcntl.LOCK_EX)
        try:
            yield directory
        finally:
            fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


def reserve_dispatch_and_issue_authorization(
    pr_url: str,
    scope: str,
    *,
    direct_reviewer: str = "",
    post_mode: str = "auto",
    inline_comments: bool = True,
    head_oid: str = "",
    session_name: str = "",
    now: float | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    canonical = canonicalize_pr_url(pr_url)
    if direct_reviewer and not OWNER_PATTERN.fullmatch(direct_reviewer):
        raise SafetyError("Direct reviewer must be a valid GitHub login")
    if post_mode not in {"auto", "approval"}:
        raise SafetyError("post_mode must be auto or approval")
    if not isinstance(inline_comments, bool):
        raise SafetyError("inline_comments must be a boolean")
    if post_mode == "approval" and not head_oid.strip():
        raise SafetyError("Approval-gated authorization requires a PR head SHA")
    current = time.time() if now is None else now
    with safety_lock(env) as directory:
        if emergency_active(env):
            raise SafetyError("Emergency stop is active")
        budget_path = directory / "review-dispatch-budget.json"
        try:
            budget = json.loads(budget_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            budget = {"last_reserved_at": current - RATE_LIMIT_SECONDS}
        except json.JSONDecodeError as exc:
            raise SafetyError("Review dispatch budget is malformed") from exc
        except OSError as exc:
            raise SafetyError("Review dispatch budget could not be read") from exc
        if not isinstance(budget, dict):
            raise SafetyError("Review dispatch budget must be an object")
        if "last_reserved_at" not in budget:
            raise SafetyError("Review dispatch budget has no timestamp")
        previous = budget["last_reserved_at"]
        if isinstance(previous, bool) or not isinstance(previous, (int, float)) or not math.isfinite(previous):
            raise SafetyError("Review dispatch budget has an invalid timestamp")
        elapsed = current - float(previous)
        if elapsed < RATE_LIMIT_SECONDS:
            raise RateLimitError("Review dispatch rate limit: at most one attempt per rolling hour")
        _atomic_write(budget_path, {"last_reserved_at": current})
        token = secrets.token_urlsafe(32)
        auth_path = directory / "review-authorizations.json"
        try:
            authorizations = json.loads(auth_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            authorizations = {}
        if not isinstance(authorizations, dict):
            authorizations = {}
        authorizations[token] = {
            "pr_url": canonical,
            "scope": scope,
            "direct_reviewer": direct_reviewer.lower(),
            "issued_at": current,
            "expires_at": current + AUTHORIZATION_TTL_SECONDS,
            "consumed": False,
            "post_mode": post_mode,
            "inline_comments": inline_comments,
            "head_oid": head_oid.strip(),
            "session_name": session_name.strip(),
        }
        if post_mode == "approval":
            authorizations[token]["expires_at"] = None
        _atomic_write(auth_path, authorizations)
        return token


def canonical_review(value: object, *, inline_comments: bool | None = None) -> dict[str, Any]:
    """Validate and deterministically normalize a GitHub review payload."""
    if not isinstance(value, dict) or set(value) != {"event", "body", "commit_id", "comments"}:
        raise SafetyError("Review payload must contain exactly event, body, commit_id, and comments")
    event = value["event"]
    body = value["body"]
    commit_id = value["commit_id"]
    comments = value["comments"]
    if event not in {"APPROVE", "COMMENT"}:
        raise SafetyError("Review event must be APPROVE or COMMENT")
    if not isinstance(body, str) or not isinstance(commit_id, str) or not commit_id.strip():
        raise SafetyError("Review body and commit_id must be strings, and commit_id must not be empty")
    if not isinstance(comments, list):
        raise SafetyError("Review comments must be an array")
    normalized_comments: list[dict[str, Any]] = []
    anchors: set[tuple[str, int, str]] = set()
    for comment in comments:
        if not isinstance(comment, dict) or set(comment) != {"path", "line", "side", "body"}:
            raise SafetyError("Each review comment must contain exactly path, line, side, and body")
        path = comment["path"]
        line = comment["line"]
        side = comment["side"]
        comment_body = comment["body"]
        if not isinstance(path, str) or not path or path.startswith("/") or any(part in {"", ".", ".."} for part in path.split("/")):
            raise SafetyError("Review comment path must be a relative repository path")
        if not isinstance(line, int) or isinstance(line, bool) or line < 1:
            raise SafetyError("Review comment line must be a positive integer")
        if side not in {"LEFT", "RIGHT"} or not isinstance(comment_body, str) or not comment_body.rstrip("\n"):
            raise SafetyError("Review comment side must be LEFT or RIGHT and body must not be empty")
        anchor = (path, line, side)
        if anchor in anchors:
            raise SafetyError("Review comments must not share an anchor")
        anchors.add(anchor)
        normalized_comments.append({"path": path, "line": line, "side": side, "body": comment_body.rstrip("\n")})
    normalized_body = body.rstrip("\n")
    if event == "COMMENT" and not normalized_body:
        raise SafetyError("Comment reviews require a body")
    if inline_comments is True and event == "COMMENT" and not normalized_comments:
        raise SafetyError("Inline-enabled comment reviews require inline comments")
    normalized_comments.sort(key=lambda comment: (comment["path"], comment["line"], comment["side"], comment["body"]))
    return {"event": event, "body": normalized_body, "commit_id": commit_id.strip(), "comments": normalized_comments}


def validate_anchors(review: Mapping[str, Any], anchors: Mapping[str, tuple[set[int], set[int]]]) -> None:
    """Reject inline comments that cannot be anchored to the pinned diff."""
    comments = review.get("comments")
    if not isinstance(comments, list):
        raise SafetyError("Review comments must be an array")
    for comment in comments:
        path = str(comment["path"])
        line = int(comment["line"])
        side = str(comment["side"])
        file_anchors = anchors.get(path)
        if file_anchors is None:
            raise SafetyError(f"Review comment path is not changed by this pull request: {path}")
        legal = file_anchors[0] if side == "RIGHT" else file_anchors[1]
        if line not in legal:
            raise SafetyError(f"Review comment anchor is not in the pinned diff: {path}:{line} {side}")



# Marker-based inline dedup follows Qodo PR-Agent (MIT), pr_agent/algo/inline_comment_dedup.py.
def comment_fingerprint(path: str, line: int, body: str) -> str:
    """Hash the stable prefix of an inline finding's location and prose."""
    normalized = re.sub(r"\s+", " ", body).strip().lower()[:80]
    return hashlib.sha256(f"{path}|{line}|{normalized}".encode("utf-8")).hexdigest()[:12]


def posted_fingerprints(pr_url: str) -> set[str]:
    """Read dedup markers embedded in existing PR review comments."""
    canonical = canonicalize_pr_url(pr_url)
    repository, number = canonical.removeprefix("https://github.com/").split("/pull/", 1)
    try:
        result = subprocess.run(
            ["gh", "api", "--paginate", "--slurp", f"repos/{repository}/pulls/{number}/comments"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        )
    except OSError as exc:
        raise SafetyError(f"Could not read posted review comments: {exc}") from exc
    if result.returncode:
        raise SafetyError(result.stderr.strip() or "Could not read posted review comments")
    try:
        pages = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise SafetyError("GitHub returned malformed posted review comments") from exc
    if not isinstance(pages, list) or not all(isinstance(page, list) and all(isinstance(comment, dict) for comment in page) for page in pages):
        raise SafetyError("GitHub returned malformed posted review comments")
    return {
        marker
        for page in pages
        for comment in page
        if isinstance(body := comment.get("body"), str)
        for marker in DEDUP_MARKER.findall(body)
    }


def deduplicate_review_comments(review: Mapping[str, Any], posted: set[str]) -> dict[str, Any]:
    """Drop posted inline findings and mark each new one for future runs."""
    comments = review.get("comments")
    if not isinstance(comments, list):
        raise SafetyError("Review comments must be an array")
    surviving: list[dict[str, Any]] = []
    for comment in comments:
        path = str(comment["path"])
        line = int(comment["line"])
        body = str(comment["body"])
        fingerprint = comment_fingerprint(path, line, body)
        if fingerprint not in posted:
            surviving.append({**comment, "body": f"{body}\n\n<!-- pr-watch-dedup: {fingerprint} -->"})
    return {**review, "comments": surviving}

def review_digest(review: object) -> str:
    canonical = canonical_review(review)
    payload = json.dumps(canonical, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def authorization_inline_comments(record: Mapping[str, Any]) -> bool:
    """Return the immutable inline-comment policy for an authorization."""
    inline_comments = record.get("inline_comments")
    if not isinstance(inline_comments, bool):
        raise SafetyError("Review authorization has an invalid inline comments policy")
    return inline_comments


def read_authorization(token: str, *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    """Read a gate record without changing it."""
    path = control_dir(env) / "review-authorizations.json"
    try:
        authorizations = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        raise SafetyError("Invalid or unknown review authorization")
    record = authorizations.get(token) if isinstance(authorizations, dict) else None
    if not isinstance(record, dict) or record.get("consumed"):
        raise SafetyError("Invalid or already-consumed review authorization")
    return dict(record)


def gate_record(token: str, *, env: Mapping[str, str] | None = None) -> dict[str, Any]:
    record = read_authorization(token, env=env)
    if record.get("post_mode") != "approval":
        raise SafetyError("Review authorization does not require approval")
    return record

def bind_gate_session(
    token: str,
    session_name: str,
    *,
    env: Mapping[str, str] | None = None,
) -> None:
    """Bind an approval gate to the actual session name returned by CAO."""
    if not session_name.strip():
        raise SafetyError("CAO session name is required")
    with safety_lock(env) as directory:
        path = directory / "review-authorizations.json"
        try:
            authorizations = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            raise SafetyError("Invalid or unknown review authorization")
        record = authorizations.get(token) if isinstance(authorizations, dict) else None
        if not isinstance(record, dict) or record.get("consumed"):
            raise SafetyError("Invalid or already-consumed review authorization")
        if record.get("post_mode") != "approval":
            return
        record["session_name"] = session_name.strip()
        _atomic_write(path, authorizations)


def terminate_gate(
    token: str,
    *,
    reason: str,
    now: float | None = None,
    env: Mapping[str, str] | None = None,
) -> None:
    """Close an approval gate that can never publish its draft.

    Approval gates deliberately have no expiry. Consumption is the flag that
    stops a late approval or re-request from resurrecting the draft. Emergency
    stop freezes the store, preserving the gate for forensics.
    """
    current = time.time() if now is None else now
    with safety_lock(env) as directory:
        if emergency_active(env):
            return
        path = directory / "review-authorizations.json"
        try:
            authorizations = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return
        record = authorizations.get(token) if isinstance(authorizations, dict) else None
        if not isinstance(record, dict) or record.get("consumed"):
            return
        record["consumed"] = True
        record["consumed_at"] = current
        record["terminal_reason"] = reason
        _atomic_write(path, authorizations)


def activate_gate_authorization(
    token: str,
    pr_url: str,
    *,
    head_oid: str,
    review: object,
    now: float | None = None,
    direct_reviewer: str = "",
    env: Mapping[str, str] | None = None,
) -> str:
    """Exchange an approved immutable review draft for a short-lived auto token."""
    canonical = canonicalize_pr_url(pr_url)
    current = time.time() if now is None else now
    with safety_lock(env) as directory:
        if emergency_active(env):
            raise SafetyError("Emergency stop is active")
        path = directory / "review-authorizations.json"
        try:
            authorizations = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            raise SafetyError("Invalid or unknown review authorization")
        record = authorizations.get(token) if isinstance(authorizations, dict) else None
        if not isinstance(record, dict) or record.get("consumed"):
            raise SafetyError("Invalid or already-consumed review authorization")
        if record.get("post_mode") != "approval":
            raise SafetyError("Review authorization does not require approval")
        if canonicalize_pr_url(str(record.get("pr_url", ""))) != canonical or str(record.get("head_oid", "")) != head_oid:
            raise SafetyError("Approval is bound to a different PR head")
        inline_comments = authorization_inline_comments(record)
        review = canonical_review(review, inline_comments=inline_comments)
        digest = review_digest(review)
        if review["commit_id"] != head_oid:
            raise SafetyError("Approval review is bound to a different commit")
        if str(record.get("direct_reviewer", "")) != direct_reviewer.lower():
            raise SafetyError("Review authorization is bound to a different direct reviewer")
        revisions = record.get("review_revisions")
        authorized = str(record.get("review_digest", "")) == digest
        if isinstance(revisions, list):
            authorized = authorized or any(
                isinstance(revision, dict)
                and revision.get("digest") == digest
                and revision.get("review") == review
                for revision in revisions
            )
        if not authorized:
            raise SafetyError("Approval does not match an authorized review draft")
        scope = str(record.get("scope", ""))
        values = publication_environment(env)
        configured = [name for name in SCOPE_VARS if values.get(name, "").strip()]
        if scope == "all":
            if configured:
                raise SafetyError("Global authorization conflicts with configured publication scope")
        elif resolve_scope(canonical, env=values) != scope:
            raise SafetyError("Review authorization no longer matches configured scope")
        fresh = secrets.token_urlsafe(32)
        authorizations[fresh] = {
            "pr_url": canonical,
            "scope": scope,
            "direct_reviewer": direct_reviewer.lower(),
            "issued_at": current,
            "expires_at": current + AUTHORIZATION_TTL_SECONDS,
            "consumed": False,
            "post_mode": "auto",
            "head_oid": head_oid,
            "review": review,
            "review_digest": digest,
            "source_gate": token,
            "inline_comments": inline_comments,
        }
        record["consumed"] = True
        record["consumed_at"] = current
        _atomic_write(path, authorizations)
        return fresh


def consume_authorization(
    token: str,
    pr_url: str,
    *,
    direct_reviewer: str = "",
    now: float | None = None,
    env: Mapping[str, str] | None = None,
) -> str:
    canonical = canonicalize_pr_url(pr_url)
    current = time.time() if now is None else now
    with safety_lock(env) as directory:
        if emergency_active(env):
            raise SafetyError("Emergency stop is active")
        path = directory / "review-authorizations.json"
        try:
            authorizations = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            raise SafetyError("Invalid or unknown review authorization")
        record = authorizations.get(token) if isinstance(authorizations, dict) else None
        if not isinstance(record, dict) or record.get("consumed"):
            raise SafetyError("Invalid or already-consumed review authorization")
        if record.get("post_mode") != "auto":
            raise SafetyError("Review authorization is not an automatic publication token")
        try:
            expires_at = float(record.get("expires_at", 0))
        except (TypeError, ValueError):
            raise SafetyError("Invalid review authorization expiry")
        if current >= expires_at:
            raise SafetyError("Review authorization has expired")
        if record.get("pr_url") != canonical:
            raise SafetyError("Review authorization is bound to a different PR")
        if str(record.get("direct_reviewer", "")) != direct_reviewer.lower():
            raise SafetyError("Review authorization is bound to a different direct reviewer")
        scope = str(record.get("scope", ""))
        values = publication_environment(env)
        configured = [name for name in SCOPE_VARS if values.get(name, "").strip()]
        if scope == "all":
            if configured:
                raise SafetyError("Global authorization conflicts with configured publication scope")
        elif resolve_scope(canonical, env=values) != scope:
            raise SafetyError("Review authorization no longer matches configured scope")
        record["consumed"] = True
        record["consumed_at"] = current
        _atomic_write(path, authorizations)
        return scope

def restore_authorization_after_rejected_publication(
    token: str,
    pr_url: str,
    *,
    direct_reviewer: str = "",
    env: Mapping[str, str] | None = None,
) -> None:
    """Restore a token after GitHub definitively rejects its review request."""
    canonical = canonicalize_pr_url(pr_url)
    with safety_lock(env) as directory:
        if emergency_active(env):
            raise SafetyError("Emergency stop is active")
        path = directory / "review-authorizations.json"
        try:
            authorizations = json.loads(path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            raise SafetyError("Invalid or unknown review authorization")
        record = authorizations.get(token) if isinstance(authorizations, dict) else None
        if not isinstance(record, dict) or not record.get("consumed"):
            raise SafetyError("Review authorization is not consumed")
        if record.get("post_mode") != "auto":
            raise SafetyError("Review authorization is not an automatic publication token")
        if record.get("pr_url") != canonical:
            raise SafetyError("Review authorization is bound to a different PR")
        if str(record.get("direct_reviewer", "")) != direct_reviewer.lower():
            raise SafetyError("Review authorization is bound to a different direct reviewer")
        source_gate = record.get("source_gate")
        if source_gate:
            source = authorizations.get(source_gate)
            if not isinstance(source, dict) or not source.get("consumed") or source.get("post_mode") != "approval":
                raise SafetyError("Review authorization has an invalid approval source")
            source["consumed"] = False
            source.pop("consumed_at", None)
            del authorizations[token]
        else:
            record["consumed"] = False
            record.pop("consumed_at", None)
        _atomic_write(path, authorizations)
