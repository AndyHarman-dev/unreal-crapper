"""Decide which VCS owns a tree, and list the files Perforce has open in it.

git stays with each tool's own `--changed` code. This module only adds the
Perforce path, so crapper, dryer and mutator share one decision:

- `UBMODE_VCS=git` or `UBMODE_VCS=p4` forces the choice.
- Otherwise the nearest marker above the root wins: a `.git` entry, or a
  Perforce config file (the name in `P4CONFIG`, else `p4config.txt` or
  `.p4config`). A tie, both in one directory, is Perforce: a config file next
  to `.git` marks a project moving to Perforce.
- No marker at all is git, which keeps the existing behavior.

p4 only reads a config file when `P4CONFIG` names it. When the variable is
unset, the call sets it to the config file that was found. The call also runs
`p4 -C utf8` with `P4CHARSET=utf8`, so non-ASCII paths come back as UTF-8, and
escapes the four p4 wildcards (`#`, `@`, `*`, `%`) in the filespec. Only
"not opened on this client" is an empty result; every other p4 failure is
raised, because an empty list would read as "nothing changed".

Perforce lists opened files with `p4 -ztag fstat -Ro`. Files have to be
opened (checked out) before they are edited, so opened files are the change.
Deleted files are left out, as git deletions are.
"""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Callable

RunResult = tuple[int, str, str]
Runner = Callable[[list[str], Path, dict[str, str]], RunResult]

_DEFAULT_P4CONFIG = ("p4config.txt", ".p4config")
_DROPPED_ACTIONS = {"delete", "move/delete", "purge", "archive"}
# p4 treats these four as wildcards in a filespec. Escape them so a path that
# contains one is passed through unchanged.
_P4_WILDCARDS = {"#": "%23", "@": "%40", "*": "%2A", "%": "%25"}  # one pass, no re-escaping
_EMPTY_OUTPUT = "not opened on this client"


class P4Error(Exception):
    """Perforce could not list opened files. `code` is p4's exit status."""

    def __init__(self, code: int, message: str) -> None:
        super().__init__(message)
        self.code = code


def _p4config_names() -> tuple[str, ...]:
    configured = os.environ.get("P4CONFIG", "").strip()
    if configured:
        return (configured,)
    return _DEFAULT_P4CONFIG


def _marker_depth(start: Path, has_marker: Callable[[Path], bool]) -> int | None:
    current = start
    depth = 0
    while True:
        if has_marker(current):
            return depth
        if current.parent == current:
            return None
        current = current.parent
        depth += 1


def detect(root: Path) -> str:
    """`p4` or `git` for the tree at `root`."""

    forced = os.environ.get("UBMODE_VCS", "").strip().lower()
    if forced in {"git", "p4"}:
        return forced
    start = Path(root).resolve()
    names = _p4config_names()
    p4_depth = _marker_depth(start, lambda d: any((d / n).is_file() for n in names))
    git_depth = _marker_depth(start, lambda d: (d / ".git").exists())
    if p4_depth is None:
        return "git"
    if git_depth is None or p4_depth <= git_depth:
        return "p4"
    return "git"


def _run(command: list[str], cwd: Path, env: dict[str, str]) -> RunResult:
    result = subprocess.run(
        command,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    return result.returncode, result.stdout, result.stderr


def _records(text: str) -> list[dict[str, str]]:
    records: list[dict[str, str]] = []
    current: dict[str, str] = {}
    for line in text.splitlines():
        if not line.strip():
            if current:
                records.append(current)
                current = {}
            continue
        if not line.startswith("... "):
            continue
        key, _, value = line[4:].partition(" ")
        current[key] = value.strip()
    if current:
        records.append(current)
    return records


def _found_config(start: Path) -> str | None:
    names = _p4config_names()
    current = start
    while True:
        for name in names:
            if (current / name).is_file():
                return name
        if current.parent == current:
            return None
        current = current.parent


def _p4_environment(root: Path) -> dict[str, str]:
    """p4 reads a config file only when P4CONFIG names it. Name the one found."""

    environment = os.environ.copy()
    # p4 takes the current directory from PWD when it is set, so a PWD
    # inherited from the parent shell would send the config search elsewhere.
    environment["PWD"] = str(root)
    # Paths come back as UTF-8 only when p4 is told to speak it.
    environment["P4CHARSET"] = "utf8"
    if not environment.get("P4CONFIG", "").strip():
        found = _found_config(root)
        if found:
            environment["P4CONFIG"] = found
    return environment


def _filespec(resolved: Path) -> str:
    return re.sub("[#@*%]", lambda m: _P4_WILDCARDS[m.group()], str(resolved / "..."))


def _opened_records(resolved: Path, run: Runner) -> str:
    """`p4 fstat` output for the files opened under `resolved`. Empty when none are."""

    command = ["p4", "-C", "utf8", "-ztag", "fstat", "-Ro", "-T", "clientFile,action", _filespec(resolved)]
    try:
        code, stdout, stderr = run(command, resolved, _p4_environment(resolved))
    except FileNotFoundError:
        raise P4Error(127, "p4 was not found on PATH") from None
    if code == 0:
        return stdout
    if _EMPTY_OUTPUT in stderr.lower():
        return ""
    raise P4Error(code, stderr.strip() or "p4 fstat failed")


def _local_file(record: dict[str, str], resolved: Path) -> Path | None:
    """The record's file on disk, or None for a deletion or a record without one."""

    if record.get("action") in _DROPPED_ACTIONS:
        return None
    client = record.get("clientFile")
    if not client:
        return None
    path = Path(client).resolve()
    if path.is_file() and path.is_relative_to(resolved):
        return path
    # A record the local disk does not back: an out-of-sync client, a stale
    # path, or a charset mismatch. Say so instead of dropping it.
    print(f"p4: opened file not found locally: {client}", file=sys.stderr)
    return None


def p4_changed_files(root: Path, run: Runner = _run) -> list[Path]:
    """Files opened for add or edit under `root`, as resolved local paths."""

    resolved = Path(root).resolve()
    found = {_local_file(record, resolved) for record in _records(_opened_records(resolved, run))}
    found.discard(None)
    return sorted(found)
