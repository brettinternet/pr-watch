"""Shared instruction composition for review and babysit dispatches."""

from pathlib import Path


DEFAULT_VOICE_INSTRUCTIONS_FILE = Path(__file__).resolve().parent.parent / "instructions" / "voice.md"


def read_voice_instructions(path: str | Path) -> str:
    return Path(path).read_text(encoding="utf-8").strip()


def compose_instructions(task_instructions: str, voice_instructions_file: str | Path) -> str:
    voice_instructions = read_voice_instructions(voice_instructions_file)
    return f"{task_instructions.rstrip()}\n\n{voice_instructions}"
