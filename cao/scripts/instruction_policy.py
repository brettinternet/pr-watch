"""Shared instruction composition and policy hashing for CAO dispatches."""

from __future__ import annotations

import hashlib
from pathlib import Path


DEFAULT_VOICE_INSTRUCTIONS_FILE = Path(__file__).resolve().parent.parent / "instructions" / "voice.md"
INLINE_VOICE_INSTRUCTIONS_HEADER = (
    "Additional voice instructions (take precedence over shared voice instructions):"
)


def read_instruction_file(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8").rstrip("\n")


def read_voice_instructions(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8").strip()


def compose_task_instructions(
    instructions: str, instructions_file: str | Path, default_instructions: str
) -> str:
    parts = []
    if instructions_file:
        parts.append(read_instruction_file(instructions_file))
    if instructions:
        parts.append(instructions.rstrip())
    return "\n\n".join(parts) if parts else default_instructions


def compose_voice_instructions(voice_instructions_file: str | Path, voice_instructions: str) -> str:
    shared_voice_instructions = read_voice_instructions(voice_instructions_file)
    if not voice_instructions:
        return shared_voice_instructions
    return (
        f"{shared_voice_instructions}\n\n{INLINE_VOICE_INSTRUCTIONS_HEADER}\n"
        f"{voice_instructions.strip()}"
    )


def compose_instruction_text(task_instructions: str, voice_instructions: str) -> str:
    return f"{task_instructions.rstrip()}\n\n{voice_instructions.strip()}"


def compose_instructions(
    task_instructions: str, voice_instructions_file: str | Path, voice_instructions: str = ""
) -> str:
    return compose_instruction_text(
        task_instructions, compose_voice_instructions(voice_instructions_file, voice_instructions)
    )


def policy_hash(
    *,
    profile: str,
    instructions: str,
    provider: str,
    model: str = "",
    effort: str = "",
    escalation_model: str = "",
    escalation_effort: str = "",
    reviewer: str = "",
    post_mode: str = "",
    inline_comments: str = "",
    notification_hook: str = "",
    notification_methods: str = "",
) -> str:
    """Hash every dispatch policy input that affects watcher deduplication."""
    values = (
        profile,
        instructions,
        provider,
        model,
        effort,
        escalation_model,
        escalation_effort,
        reviewer,
        post_mode,
        inline_comments,
        notification_hook,
        notification_methods,
    )
    return hashlib.sha256("\0".join(values).encode()).hexdigest()
