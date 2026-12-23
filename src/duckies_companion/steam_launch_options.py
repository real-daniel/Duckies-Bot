"""One-time edits to Deadlock's per-account Steam launch options."""

from __future__ import annotations

from collections.abc import Iterator
import csv
import os
from pathlib import Path
import re
import subprocess
from tempfile import NamedTemporaryFile

from .steam import DEADLOCK_APP_ID, find_steam_executable


_OPTION_PATH = (
    "UserLocalConfigStore", "Software", "Valve", "Steam", "apps",
    DEADLOCK_APP_ID, "LaunchOptions",
)
_OPTION_PATH_FOLDED = tuple(part.casefold() for part in _OPTION_PATH)
_TOKEN = re.compile(r'//[^\r\n]*|\s+|"(?:\\.|[^"\\])*"|[{}]|[^\s{}"]+')


def enable_condebug(
    steam_root: Path | None = None, account_id: str | None = None
) -> tuple[str, ...]:
    """Ensure the flag is set for all profiles or one explicitly selected profile."""

    if account_id is not None and not re.fullmatch(r"[0-9]+", account_id):
        raise ValueError("--steam-account-id must be a numeric Steam userdata folder name.")
    if steam_root is None:
        executable = find_steam_executable()
        if executable is None:
            raise ValueError("Steam was not found. Provide --steam-root.")
        steam_root = executable.parent
    userdata = steam_root.expanduser().resolve() / "userdata"
    profiles = {
        path.parents[1].name: path
        for path in userdata.glob("*/config/localconfig.vdf")
        if re.fullmatch(r"[0-9]+", path.parents[1].name) and path.is_file()
    }
    if account_id is not None and account_id not in profiles:
        raise ValueError(f"No Steam account config found for userdata ID {account_id}.")
    if not profiles:
        raise ValueError("No Steam account config found. Sign into Steam once and exit it.")

    selected = (account_id,) if account_id is not None else tuple(sorted(profiles))
    _require_steam_closed()
    changes = []
    for selected_id in selected:
        path = profiles[selected_id]
        try:
            original = path.read_bytes()
            updated = _add_condebug(original.decode("utf-8")).encode("utf-8")
        except (OSError, ValueError) as exc:
            raise RuntimeError(f"Could not read launch options for userdata ID {selected_id}: {exc}") from exc
        if updated != original:
            changes.append((selected_id, path, original, updated))

    for selected_id, path, original, updated in changes:
        try:
            _replace_config(path, original, updated)
        except (OSError, RuntimeError) as exc:
            raise RuntimeError(f"Could not update userdata ID {selected_id}: {exc}") from exc
    return selected


def _replace_config(path: Path, original: bytes, updated: bytes) -> None:
    temporary = None
    try:
        with NamedTemporaryFile(dir=path.parent, delete=False) as output:
            temporary = Path(output.name)
            output.write(updated)
        _require_steam_closed()
        if path.read_bytes() != original:
            raise RuntimeError("Steam's configuration changed during setup. Try again.")
        temporary.replace(path)
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


def _require_steam_closed() -> None:
    tasklist = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / "tasklist.exe"
    try:
        result = subprocess.run(
            [str(tasklist), "/FI", "IMAGENAME eq steam.exe", "/FO", "CSV", "/NH"],
            capture_output=True,
            check=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise RuntimeError("Could not check whether Steam is running.") from exc
    rows = csv.reader(result.stdout.decode("ascii", errors="replace").splitlines())
    if any(row and row[0].casefold() == "steam.exe" for row in rows):
        raise RuntimeError("Exit Steam fully using Steam > Exit before changing launch options.")


def _add_condebug(content: str) -> str:
    """Edit the exact VDF value in place, preserving unrelated bytes."""

    tokens = iter(_tokens(content))
    missing = None
    option = None

    def read_object(path: tuple[str, ...], *, nested: bool = False) -> None:
        nonlocal missing, option
        matched = False
        for key in tokens:
            if key[0] == "}" and nested:
                if not matched and _OPTION_PATH_FOLDED[:len(path)] == path:
                    missing = (key[1], len(path))
                return
            value = next(tokens, None)
            if key[0] in ("{", "}") or value is None or value[0] == "}":
                raise ValueError("Steam configuration has invalid VDF structure.")
            child = (*path, key[0].strip('"').casefold())
            on_path = _OPTION_PATH_FOLDED[:len(child)] == child
            if on_path:
                if matched or (value[0] == "{") == (len(child) == len(_OPTION_PATH)):
                    raise ValueError("Steam configuration has an ambiguous launch options path.")
                matched = True
                if len(child) == len(_OPTION_PATH):
                    option = value
            if value[0] == "{":
                read_object(child, nested=True)
        if nested:
            raise ValueError("Steam configuration has an unclosed VDF object.")

    read_object(())
    if option is not None:
        from win32api import CommandLineToArgv

        raw, start, end = option
        quoted = raw.startswith('"')
        existing = raw[1:-1] if quoted else raw
        decoded = re.sub(r'\\(["\\])', r'\1', existing) if quoted else existing
        arguments = CommandLineToArgv("Deadlock.exe " + decoded)[1:]
        if any(arg.casefold() == "-condebug" for arg in arguments):
            return content
        if CommandLineToArgv("Deadlock.exe " + decoded + " -condebug")[1:] != [
            *arguments, "-condebug"
        ]:
            raise ValueError("Existing Steam launch options have unmatched quotes.")
        separator = " " if existing and not existing[-1].isspace() else ""
        if not quoted:
            existing = existing.replace("\\", "\\\\")
        return content[:start] + f'"{existing}{separator}-condebug"' + content[end:]
    if missing is None:
        raise ValueError("Steam configuration has no UserLocalConfigStore object.")
    position, depth = missing
    newline = "\r\n" if "\r\n" in content else "\n"
    indent = "\t" * depth
    insertion = f'{indent}"LaunchOptions"\t\t"-condebug"{newline}'
    for name in reversed(_OPTION_PATH[depth:-1]):
        insertion = "".join("\t" + line for line in insertion.splitlines(keepends=True))
        insertion = f'{indent}"{name}"{newline}{indent}{{{newline}{insertion}{indent}}}{newline}'
    line_start = content.rfind("\n", 0, position) + 1
    if content[line_start:position].strip():
        insertion = newline + insertion
    else:
        position = line_start
    return content[:position] + insertion + content[position:]


def _tokens(content: str) -> Iterator[tuple[str, int, int]]:
    position = int(content.startswith("\ufeff"))
    while position < len(content):
        match = _TOKEN.match(content, position)
        if match is None:
            raise ValueError("Steam configuration has an invalid VDF token.")
        raw = match[0]
        if not (raw.isspace() or raw.startswith("//")):
            yield raw, position, match.end()
        position = match.end()
