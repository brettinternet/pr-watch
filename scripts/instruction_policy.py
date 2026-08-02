"""Shared instruction composition for review and babysit dispatches."""

from pathlib import Path


SHARED_VOICE_INSTRUCTIONS_FILE = Path(__file__).resolve().parent.parent / "instructions" / "voice.md"


def compose_instructions(task_instructions: str) -> str:
    voice_instructions = SHARED_VOICE_INSTRUCTIONS_FILE.read_text(encoding="utf-8").strip()
    return f"{task_instructions.rstrip()}\n\n{voice_instructions}"
