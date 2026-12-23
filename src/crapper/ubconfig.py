"""Per-project settings in `.ubmode/unreal.toml`, starting with the project's own macros.

The nearest `.ubmode/unreal.toml` above a source file applies to it. The
tables read here are `[macros]`, `[project]`, `[tests]`, `[coverage]` for
the Unreal coverage runner (`UnrealSettings`), and `[dryer]`; other tables
are left alone.

```toml
[project]
engine = "C:/Epic/UE_5.8"      # else found from the .uproject's EngineAssociation

[tests]
default_filter = "Game.Inventory"   # fallback when no file rule applies
nullrhi = true                 # false for tests that need rendering
timeout_seconds = 3600         # per editor run

[tests.map]
"Source/**/Inventory*.cpp" = "Game.Inventory.Unit"

[coverage]
opencppcoverage = "C:/Program Files/OpenCppCoverage/OpenCppCoverage.exe"

[macros]
erase = ["MY_DIAG_PREFIX"]     # blank NAME, and its (...) when written as a call
stub  = ["MY_DECLARE_THING"]   # NAME(...) becomes an empty declaration
keep  = ["check"]              # never rewrite these, even if a built-in rule would

[macros.rewrite]               # replace the name with C++ that parses
MY_SCOPE_GUARD = "auto _=[&]()"

[dryer]
ignore_functions = ["RegisterConsoleCommands"]  # never compared as duplicates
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
from fnmatch import fnmatchcase
from functools import lru_cache
from pathlib import Path

CONFIG_NAME = Path(".ubmode") / "unreal.toml"
_LISTS = ("erase", "stub", "keep")
_KEYS = frozenset((*_LISTS, "rewrite"))
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_AUTOMATION_FILTER = re.compile(r"[A-Za-z0-9_.-]+")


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
        load_settings(config)
        load_dryer(config)


@dataclass(frozen=True)
class UnrealSettings:
    """How to run the project's automation tests under coverage. All optional."""

    uproject: str | None = None  # relative to the config's folder; else the nearest *.uproject
    engine: str | None = None  # engine root; else from the .uproject's EngineAssociation
    test_filter: str | None = None  # automation test name prefix
    nullrhi: bool = True  # -nullrhi: faster, breaks tests that need rendering
    timeout_seconds: int = 3600  # per editor run
    opencppcoverage: str | None = None  # OpenCppCoverage.exe; else PATH or the default install
    test_map: tuple[tuple[str, str], ...] = ()  # (path pattern, filter), relative to config root


# table -> key -> (UnrealSettings field, type)
_SETTINGS = {
    "project": {"uproject": ("uproject", str), "engine": ("engine", str)},
    "tests": {
        "default_filter": ("test_filter", str),
        "map": ("test_map", dict),
        "nullrhi": ("nullrhi", bool),
        "timeout_seconds": ("timeout_seconds", int),
    },
    "coverage": {"opencppcoverage": ("opencppcoverage", str)},
}


@dataclass(frozen=True)
class DryerSettings:
    """`[dryer]`: function names dryer never compares, on top of its built-in list."""

    ignore_functions: tuple[str, ...] = ()


@lru_cache(maxsize=64)
def load_dryer(config: Path | None) -> DryerSettings:
    if config is None:
        return DryerSettings()
    keys = {"ignore_functions": ("ignore_functions", list)}
    values = _table_values(config, "dryer", _toml(config).get("dryer", {}), keys)
    names = values.get("ignore_functions", [])
    for name in names:
        if not isinstance(name, str) or not _IDENTIFIER.fullmatch(name):
            raise ConfigError(f"{config}: dryer.ignore_functions: {name!r} is not a function name")
    return DryerSettings(ignore_functions=tuple(names))


@lru_cache(maxsize=64)
def load_settings(config: Path | None) -> UnrealSettings:
    if config is None:
        return UnrealSettings()
    data = _toml(config)
    values = {}
    for table, keys in _SETTINGS.items():
        values.update(_table_values(config, table, data.get(table, {}), keys))
    values["test_map"] = _test_map(config, values.get("test_map", {}))
    return UnrealSettings(**values)


def _test_map(config: Path, table: dict) -> tuple[tuple[str, str], ...]:
    for pattern, test_filter in table.items():
        if (
            not pattern.isprintable()
            or pattern != pattern.strip()
            or any(char in pattern for char in "\\:[]")
            or any(part in {"", ".", ".."} or ("**" in part and part != "**") for part in pattern.split("/"))
        ):
            raise ConfigError(f"{config}: tests.map {pattern!r} must be a relative /-separated path or glob")
        if not isinstance(test_filter, str) or not _AUTOMATION_FILTER.fullmatch(test_filter):
            raise ConfigError(f"{config}: tests.map {pattern!r} needs one filter (letters, digits, dot, underscore or hyphen)")
    return tuple(table.items())


def _matches_test_path(path: str, pattern: str) -> bool:
    parts = path.split("/")
    positions = {0}  # offsets where the next glob component can start
    for component in pattern.split("/"):
        if component == "**":
            positions = set(range(min(positions), len(parts) + 1))
        else:
            positions = {i + 1 for i in positions if i < len(parts) and fnmatchcase(parts[i], component)}
        if not positions:
            return False
    return len(parts) in positions


def _mapped_test_filter(file: Path, config: Path, settings: UnrealSettings) -> str | None:
    relative = file.relative_to(config.parent.parent).as_posix()
    rules = settings.test_map
    for pattern, test_filter in rules:
        if pattern == relative:
            return test_filter
    matches = [(pattern, value) for pattern, value in rules if _matches_test_path(relative, pattern)]
    if len({value for _, value in matches}) > 1:
        detail = ", ".join(f"{pattern!r} = {value!r}" for pattern, value in matches)
        raise ConfigError(f"{config}: ambiguous tests.map rules for {relative}: {detail}; add an exact path or pass --test-filter")
    return matches[0][1] if matches else None


def resolve_test_filter(file: str | Path, override: str | None = None) -> str:
    """Use an explicit filter, the nearest config's file rule, or its default."""
    path = Path(file).resolve()
    if override is not None:
        if not override.strip():
            raise ConfigError(f"{path}: --test-filter must not be blank")
        return override
    config = find_config(path.parent)
    settings = load_settings(config)
    if config is not None and settings.test_map:
        if chosen := _mapped_test_filter(path, config, settings):
            return chosen
    if settings.test_filter and settings.test_filter.strip():
        return settings.test_filter
    raise ConfigError(
        f"no automation test filter for {path}: pass --test-filter or set [tests.map] "
        "or [tests] default_filter in .ubmode/unreal.toml"
    )


def _table_values(config: Path, table: str, section, keys: dict) -> dict:
    if not isinstance(section, dict):
        raise ConfigError(f"{config}: [{table}] must be a table")
    unknown = sorted(set(section) - set(keys))
    if unknown:
        raise ConfigError(
            f"{config}: unknown [{table}] key {', '.join(unknown)}; expected {', '.join(sorted(keys))}"
        )
    values = {}
    for key, (field_name, kind) in keys.items():
        if key not in section:
            continue
        if type(section[key]) is not kind:
            raise ConfigError(f"{config}: {table}.{key} must be a {kind.__name__}")
        values[field_name] = section[key]
    return values


def _toml(config: Path) -> dict:
    try:
        return tomllib.loads(config.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"{config}: {exc}") from None


def _macros_table(config: Path) -> dict:
    table = _toml(config).get("macros", {})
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
