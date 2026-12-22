"""Per-project settings in `.ubmode/unreal.toml`, starting with the project's own macros.

The nearest `.ubmode/unreal.toml` above a source file applies to it. Only the
`[macros]` table is read here; the other tables belong to later features and
are left alone.

```toml
[macros]
erase = ["MY_DIAG_PREFIX"]     # blank NAME, and its (...) when written as a call
stub  = ["MY_DECLARE_THING"]   # NAME(...) becomes an empty declaration
keep  = ["check"]              # never rewrite these, even if a built-in rule would

[macros.rewrite]               # replace the name with C++ that parses
MY_SCOPE_GUARD = "auto _=[&]()"
```

A rewrite replaces the macro's name only; whatever follows it stays. The
replacement must be no longer, in UTF-8 bytes, than the name, so line and
byte positions stay exact. Every problem in the file is a `ConfigError` that
names the file: a wrong setting must stop the run, not be skipped quietly.
"""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

CONFIG_NAME = Path(".ubmode") / "unreal.toml"
_LISTS = ("erase", "stub", "keep")
_KEYS = frozenset((*_LISTS, "rewrite"))
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


class ConfigError(ValueError):
    """`.ubmode/unreal.toml` cannot be used as written."""


@dataclass(frozen=True)
class MacroConfig:
    erase: tuple[str, ...] = ()
    stub: tuple[str, ...] = ()
    keep: tuple[str, ...] = ()
    rewrite: tuple[tuple[str, str], ...] = ()


NO_MACROS = MacroConfig()


@lru_cache(maxsize=4096)
def find_config(directory: Path) -> Path | None:
    """The nearest `.ubmode/unreal.toml` at or above `directory`."""

    candidate = directory / CONFIG_NAME
    if candidate.is_file():
        return candidate
    if directory.parent == directory:
        return None
    return find_config(directory.parent)


def config_for(file: str | Path) -> Path | None:
    return find_config(Path(file).resolve().parent)


@lru_cache(maxsize=64)
def load_macros(config: Path | None) -> MacroConfig:
    if config is None:
        return NO_MACROS
    table = _macros_table(config)
    lists = {key: _names(config, key, table.get(key, [])) for key in _LISTS}
    rewrite = _rewrites(config, table.get("rewrite", {}))
    _no_overlap(config, {**lists, "rewrite": tuple(name for name, _ in rewrite)})
    return MacroConfig(rewrite=rewrite, **lists)


def check_files(files: list[Path]) -> None:
    """Load every config the files use, so a bad one fails before any work starts."""

    for config in {config_for(file) for file in files}:
        load_macros(config)


def _macros_table(config: Path) -> dict:
    try:
        data = tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{config}: {exc}") from None
    table = data.get("macros", {})
    if not isinstance(table, dict):
        raise ConfigError(f"{config}: [macros] must be a table")
    unknown = sorted(set(table) - _KEYS)
    if unknown:
        raise ConfigError(
            f"{config}: unknown [macros] key {', '.join(unknown)}; "
            f"expected {', '.join(sorted(_KEYS))}"
        )
    return table


def _names(config: Path, key: str, value) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{config}: macros.{key} must be a list of macro names")
    for name in value:
        _check_name(config, f"macros.{key}", name)
    return tuple(value)


def _check_name(config: Path, where: str, name) -> None:
    if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
        raise ConfigError(f"{config}: {where}: {name!r} is not a macro name")


def _rewrites(config: Path, value) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, dict):
        raise ConfigError(f"{config}: [macros.rewrite] must be a table of NAME = \"replacement\"")
    found = []
    for name, replacement in value.items():
        _check_name(config, "macros.rewrite", name)
        _check_replacement(config, name, replacement)
        found.append((name, replacement))
    return tuple(found)


def _check_replacement(config: Path, name: str, replacement) -> None:
    if not isinstance(replacement, str) or "\n" in replacement or "\r" in replacement:
        raise ConfigError(f"{config}: macros.rewrite.{name} must be one line of text")
    size = len(replacement.encode("utf-8"))
    if size > len(name):
        raise ConfigError(
            f"{config}: macros.rewrite.{name} is {size} bytes but {name} is {len(name)}. "
            "The replacement must fit in the name so line and byte positions stay exact."
        )


def _no_overlap(config: Path, groups: dict[str, tuple[str, ...]]) -> None:
    seen: dict[str, str] = {}
    for key, names in groups.items():
        for name in names:
            if name in seen and seen[name] != key:
                raise ConfigError(
                    f"{config}: {name} is in both macros.{seen[name]} and macros.{key}"
                )
            seen[name] = key
