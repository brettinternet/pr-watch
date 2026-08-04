#!/usr/bin/env python3
"""Dispatch one long-lived owned-PR babysitter through Gas City."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dispatch_review import append_jsonl, emit_event, fail, jq_alternative, json_compact, value_as_raw_text
from instruction_policy import DEFAULT_VOICE_INSTRUCTIONS_FILE, compose_instructions


DEFAULT_INSTRUCTIONS = "Keep CI green and address valid review feedback with minimal, tested fixes."
USAGE = """Usage: gascity/scripts/dispatch-babysit.sh --pr URL [options]

Dispatches the Gas City `pr-babysit` formula to a babysitter agent.

Options:
  --pr URL                 Pull-request URL (required)
  --reviewer USER          Reviewer to request and await; omit to skip that phase
  --instructions TEXT      Additional babysitting instructions
  --instructions-file PATH Read additional instructions from a file
  --voice-instructions-file PATH Shared voice instructions (PR_WATCH_VOICE_INSTRUCTIONS_FILE)
  --hook PATH              Executable notification hook
  --provider NAME          claude, codex, or omp (default: codex)
  --target AGENT           Override the provider's babysitter agent
  --state-dir PATH         Local state (default: .pr-watch/owned-prs)
  --head-oid OID           Initial PR head for durable dispatch evidence
  -h, --help               Show this help
"""


def parse_args(argv: list[str]) -> tuple[dict[str, str] | None, int]:
    city = os.environ.get("GC_CITY") or os.getcwd()
    values = {
        "pr_url": os.environ.get("PR_WATCH_PR_URL", ""),
        "reviewer": os.environ.get("PR_WATCH_BABYSIT_REVIEWER", ""),
        "instructions": os.environ.get("PR_WATCH_BABYSIT_INSTRUCTIONS", ""),
        "instructions_file": os.environ.get("PR_WATCH_BABYSIT_INSTRUCTIONS_FILE", ""),
        "voice_instructions_file": os.environ.get("PR_WATCH_VOICE_INSTRUCTIONS_FILE")
        or str(DEFAULT_VOICE_INSTRUCTIONS_FILE),
        "hook": os.environ.get("PR_WATCH_HOOK", ""),
        "provider": os.environ.get("PR_WATCH_PROVIDER") or "codex",
        "target": os.environ.get("PR_WATCH_BABYSIT_TARGET", ""),
        "state_dir": os.environ.get("PR_WATCH_BABYSIT_STATE_DIR") or os.path.join(city, ".pr-watch", "owned-prs"),
        "head_oid": os.environ.get("PR_WATCH_HEAD_OID", ""),
    }
    options = {
        "--pr": "pr_url",
        "--reviewer": "reviewer",
        "--instructions": "instructions",
        "--instructions-file": "instructions_file",
        "--voice-instructions-file": "voice_instructions_file",
        "--hook": "hook",
        "--provider": "provider",
        "--target": "target",
        "--state-dir": "state_dir",
        "--head-oid": "head_oid",
    }
    index = 0
    while index < len(argv):
        option = argv[index]
        if option in ("-h", "--help"):
            print(USAGE, end="")
            return None, 0
        key = options.get(option)
        if key is None:
            print(f"Unknown option: {option}", file=sys.stderr)
            print(USAGE, end="", file=sys.stderr)
            return None, 2
        if index + 1 >= len(argv):
            print(f"missing value for {option}", file=sys.stderr)
            return None, 2
        values[key] = argv[index + 1]
        if key == "instructions":
            values["instructions_file"] = ""
        elif key == "instructions_file":
            values["instructions"] = ""
        index += 2
    return values, 0


def record_failure(state_dir: Path, record: dict[str, Any]) -> None:
    record["event"] = "failed"
    append_jsonl(state_dir / "events.jsonl", record)
    emit_event("babysit.failed", str(record["pr_url"]), json_compact(record))


def main(argv: list[str]) -> int:
    values, code = parse_args(argv)
    if values is None:
        return code
    if not values["pr_url"]:
        return fail("A pull-request URL is required (--pr or PR_WATCH_PR_URL).")
    if values["instructions"] and values["instructions_file"]:
        return fail("--instructions and --instructions-file cannot be used together.")
    if values["instructions_file"]:
        path = Path(values["instructions_file"])
        if not path.is_file() or not os.access(path, os.R_OK):
            return fail(f"Instructions file is not readable: {path}")
        values["instructions"] = path.read_text().rstrip("\n")
    elif not values["instructions"]:
        values["instructions"] = DEFAULT_INSTRUCTIONS
    try:
        values["instructions"] = compose_instructions(values["instructions"], values["voice_instructions_file"])
    except (OSError, UnicodeError):
        return fail(f"Voice instructions file is not readable: {values['voice_instructions_file']}")

    reviewer = values["reviewer"]
    if reviewer.startswith("@"):
        reviewer = reviewer[1:]
    if values["reviewer"] and not reviewer:
        return fail("--reviewer must name a GitHub user.")
    values["reviewer"] = reviewer
    if values["provider"] not in {"claude", "codex", "omp"}:
        return fail(f"Unsupported provider: {values['provider']} (expected claude, codex, or omp).")
    target = values["target"] or f"babysitter-{values['provider']}"
    if values["hook"] and not os.access(values["hook"], os.X_OK):
        return fail(f"Notification hook is not executable: {values['hook']}")
    if values["hook"] and not os.path.isabs(values["hook"]):
        values["hook"] = os.path.abspath(values["hook"])

    state_dir = Path(values["state_dir"])
    try:
        state_dir.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        print(error, file=sys.stderr)
        return 1
    policy = "\0".join((reviewer, values["instructions"], values["provider"], target))
    record: dict[str, Any] = {
        "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "watcher_type": "owned-prs",
        "pr_url": values["pr_url"],
        "head_oid": values["head_oid"],
        "policy_hash": hashlib.sha256(policy.encode()).hexdigest(),
        "reviewer": reviewer,
    }
    command = [
        "gc", "sling", "--json", target, "pr-babysit", "--formula",
        "--var", f"pr_url={values['pr_url']}",
        "--var", f"reviewer={reviewer}",
        "--var", f"babysit_instructions={values['instructions']}",
        "--var", f"provider={values['provider']}",
        "--var", f"notification_hook={values['hook']}",
        "--var", f"state_dir={values['state_dir']}",
    ]
    try:
        completed = subprocess.run(command, text=True, stdout=subprocess.PIPE, check=False)
    except OSError:
        completed = subprocess.CompletedProcess(command, 127, "")
    if completed.returncode:
        record["error"] = "Gas City dispatch failed"
        record_failure(state_dir, record)
        print(f"Gas City dispatch failed for {values['pr_url']}.", file=sys.stderr)
        return 1
    try:
        result: Any = json.loads(completed.stdout)
    except json.JSONDecodeError:
        result = None
    ids = ("bead_id", "molecule_id", "workflow_id")
    if (
        not isinstance(result, dict)
        or result.get("ok") is not True
        or result.get("success") is not True
        or not any(isinstance(result.get(key), str) and result[key] for key in ids)
    ):
        record["error"] = "Gas City returned an invalid dispatch result"
        record_failure(state_dir, record)
        print(f"Gas City returned an invalid dispatch result for {values['pr_url']}.", file=sys.stderr)
        return 1
    record.update(
        {
            "event": "dispatched",
            "bead_id": value_as_raw_text(jq_alternative(result, [("bead_id",), ("beadId",), ("result", "bead_id")])),
            "molecule_id": value_as_raw_text(jq_alternative(result, [("molecule_id",), ("moleculeId",), ("result", "molecule_id")])),
            "workflow_id": value_as_raw_text(jq_alternative(result, [("workflow_id",), ("workflowId",), ("result", "workflow_id")])),
            "dashboard_url": value_as_raw_text(jq_alternative(result, [("dashboard_url",), ("dashboardUrl",), ("url",)])),
            "gc_result": result,
        }
    )
    append_jsonl(state_dir / "dispatches.jsonl", record)
    append_jsonl(state_dir / "events.jsonl", record)
    emit_event("babysit.dispatched", values["pr_url"], json_compact(record))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
