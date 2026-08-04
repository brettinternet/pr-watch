"""Shared instruction composition and policy hashing for CAO dispatches."""

from __future__ import annotations

import hashlib
from pathlib import Path


DEFAULT_VOICE_INSTRUCTIONS_FILE = Path(__file__).resolve().parents[2] / "gascity" / "instructions" / "voice.md"


def read_voice_instructions(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8").strip()


def compose_instruction_text(task_instructions: str, voice_instructions: str) -> str:
    return f"{task_instructions.rstrip()}\n\n{voice_instructions.strip()}"


def compose_instructions(task_instructions: str, voice_instructions_file: str | Path) -> str:
    return compose_instruction_text(task_instructions, read_voice_instructions(voice_instructions_file))


def policy_hash(
    *,
    profile: str,
    instructions: str,
    provider: str,
    reviewer: str = "",
    post_mode: str = "",
    inline_comments: str = "",
    notification_hook: str = "",
) -> str:
    """Hash every dispatch policy input that affects watcher deduplication."""
    values = (
        profile,
        instructions,
        provider,
        reviewer,
        post_mode,
        inline_comments,
        notification_hook,
    )
    return hashlib.sha256("\0".join(values).encode()).hexdigest()
