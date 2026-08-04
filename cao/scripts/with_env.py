from __future__ import annotations

import os
import re
import sys
from pathlib import Path
from typing import Mapping, NoReturn

_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_.-]*)[ \t\v\f\r]*(=|:)(.*)$")
_VARIABLE = re.compile(r"(\\)?\$(?:\{([A-Z0-9_]+)\}|([A-Z0-9_]+))")
_ESCAPE = re.compile(r"\\.")
_UNESCAPE = re.compile(r"\\([^$])")


class DotenvError(ValueError):
    """A malformed CAO dotenv assignment."""


def _expand_variables(value: str, variables: Mapping[str, str]) -> str:
    def replace(match: re.Match[str]) -> str:
        if match.group(1) == "\\":
            return match.group(0)[1:]
        name = match.group(2) or match.group(3)
        return variables.get(name, os.environ.get(name, "")) if name else match.group(0)

    return _VARIABLE.sub(replace, value)


def _expand_escapes(value: str) -> str:
    def expand(match: re.Match[str]) -> str:
        escaped = match.group(0)[1:]
        if escaped == "n":
            return "\n"
        if escaped == "r":
            return "\r"
        return match.group(0)

    value = _ESCAPE.sub(expand, value)
    return _UNESCAPE.sub(lambda match: match.group(1), value)


def _closing_quote(value: str) -> int:
    quote = value[0]
    for index in range(1, len(value)):
        if value[index] != quote:
            continue
        backslashes = 0
        for previous in range(index - 1, -1, -1):
            if value[previous] != "\\":
                break
            backslashes += 1
        if backslashes % 2 == 0:
            return index
    return -1


def _quoted_value(value: str, line_number: int, variables: Mapping[str, str]) -> str:
    closing = _closing_quote(value)
    if closing < 0:
        raise DotenvError(f"unterminated quote on line {line_number}")

    trailing = value[closing + 1 :].strip(" \t\v\f\r")
    if trailing and not trailing.startswith("#"):
        raise DotenvError(f"unexpected characters after quoted value on line {line_number}")

    parsed = value[1:closing]
    if value[0] == '"':
        return _expand_variables(_expand_escapes(parsed), variables)
    return parsed

def parse_dotenv(content: str) -> dict[str, str]:
    variables: dict[str, str] = {}
    lines = content.replace("\r\n", "\n").split("\n")
    line_index = 0
    while line_index < len(lines):
        line_number = line_index + 1
        line = lines[line_index].lstrip(" \t\v\f\r")
        if not line or line.startswith("#"):
            line_index += 1
            continue
        if line.startswith("export") and len(line) > len("export") and line[len("export")] in " \t\v\f\r":
            line = line[len("export") :].lstrip(" \t\v\f\r")

        assignment = _ASSIGNMENT.match(line)
        if assignment is None:
            raise DotenvError(f"invalid assignment on line {line_number}")
        key, separator, raw_value = assignment.groups()
        if separator == ":" and raw_value and not raw_value[0].isspace():
            raise DotenvError(f"invalid colon assignment on line {line_number}")

        value = raw_value.lstrip(" \t\v\f\r")
        if value.startswith(("'", '"')):
            quoted = value
            while _closing_quote(quoted) < 0:
                line_index += 1
                if line_index >= len(lines):
                    raise DotenvError(f"unterminated quote on line {line_number}")
                quoted += "\n" + lines[line_index]
            parsed = _quoted_value(quoted, line_number, variables)
        else:
            comment = next(
                (
                    index
                    for index, character in enumerate(value)
                    if character == "#" and index > 0 and value[index - 1].isspace()
                ),
                len(value),
            )
            parsed = _expand_variables(value[:comment].rstrip(" \t\v\f\r"), variables)
        variables[key] = parsed
        line_index += 1
    return variables


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    try:
        values = parse_dotenv(path.read_text())
        for key, value in values.items():
            os.environ[key] = value
    except (OSError, UnicodeError, DotenvError) as exc:
        raise SystemExit(f"with-env: {path}: {exc}") from exc


def main(argv: list[str]) -> NoReturn:
    if len(argv) < 2:
        raise SystemExit("usage: with-env.sh COMMAND [ARGS...]")
    for key in list(os.environ):
        if key.startswith("PR_WATCH_"):
            del os.environ[key]
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    os.execvpe(argv[1], argv[1:], os.environ)


if __name__ == "__main__":

    main(sys.argv)
