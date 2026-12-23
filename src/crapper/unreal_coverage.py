"""Measure the C++ coverage of an Unreal project's automation tests with OpenCppCoverage.

One measurement, for the modules that own the C++ files being scored:

1. Freshness. Every such module must be built: listed in its project's or
   plugin's `Binaries/Win64/UnrealEditor.modules`, with a DLL no older than the
   module's newest source. Otherwise the run stops with "build stale: rebuild
   first". A stale build makes the editor quit at startup, which would read
   as 0% coverage.
2. Startup baseline. One editor run under coverage that runs no test, cached
   per build (DLL sizes and times) in `<Project>/Saved/ubmode/coverage/`.
3. Test run. The editor runs the automation filter under coverage. The
   result comes from `index.json`, never from the exit code: under the
   coverage tool an `ensure` ends the editor with 0x80000003. A failed test
   is reported, and its coverage still counts.

Reports go to `<root>/target/coverage/cpp/` as `tests.cobertura.xml` and
`startup.cobertura.xml`, which `crapper.cobertura` subtracts. Any problem
raises `CoverageBlocked`: crapper stops instead of scoring C++ at 0%. One
measurement per Unreal project runs at a time (`<Project>/Saved/ubmode/`).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from crapper import ubconfig, unreal
from crapper.cobertura import STARTUP_REPORT, TESTS_REPORT
from crapper.concurrency import exclusive

_DEFAULT_TOOL = Path(r"C:\Program Files\OpenCppCoverage\OpenCppCoverage.exe")
_SOURCE_SUFFIXES = frozenset({".cpp", ".cc", ".cxx", ".h", ".hh", ".hpp", ".hxx", ".inl", ".cs"})
_NO_TEST = "__ubmode_startup_only__"


class CoverageBlocked(Exception):
    """C++ coverage cannot be measured; the message says what to do."""


@dataclass(frozen=True)
class Module:
    name: str
    directory: Path
    manifest: Path | None  # UnrealEditor.modules of the project or plugin
    dll: Path | None


@dataclass(frozen=True)
class Setup:
    uproject: Path
    editor: Path
    tool: Path
    modules: tuple[Module, ...]
    test_filter: str
    nullrhi: bool
    timeout: int


@dataclass(frozen=True)
class TestResults:
    succeeded: int
    failed: int
    not_run: int
    failures: tuple[str, ...]

    @property
    def ran(self) -> int:
        return self.succeeded + self.failed


# --- modules and freshness ------------------------------------------------------


@lru_cache(maxsize=256)
def _manifest_modules(manifest: Path) -> dict[str, str]:
    try:
        data = json.loads(manifest.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    modules = data.get("Modules") if isinstance(data, dict) else None
    return modules if isinstance(modules, dict) else {}


def _module(directory: Path) -> Module:
    name = unreal.module_name(directory)
    owner = unreal.owner_dir(directory)
    manifest = None if owner is None else owner / "Binaries" / "Win64" / "UnrealEditor.modules"
    if manifest is None or not manifest.is_file():
        return Module(name, directory, None, None)
    dll_name = _manifest_modules(manifest).get(name)
    return Module(name, directory, manifest, None if dll_name is None else manifest.parent / dll_name)


def modules_for(files: list[Path]) -> tuple[Module, ...]:
    directories = {unreal.module_dir(file) for file in files}
    return tuple(_module(directory) for directory in sorted(d for d in directories if d is not None))


def _newest_source(directory: Path) -> tuple[float, Path] | None:
    newest: tuple[float, Path] | None = None
    for folder, _dirs, names in os.walk(directory):
        for name in names:
            path = Path(folder) / name
            if path.suffix in _SOURCE_SUFFIXES:
                stamp = path.stat().st_mtime
                if newest is None or stamp > newest[0]:
                    newest = (stamp, path)
    return newest


def _stale_reason(module: Module) -> str | None:
    if module.manifest is None:
        return f"{module.name}: no Binaries/Win64/UnrealEditor.modules for {module.directory}; build the editor target"
    if module.dll is None:
        return f"{module.name}: not in {module.manifest}; the module was added after the last build"
    if not module.dll.is_file():
        return f"{module.name}: {module.dll} is missing"
    newest = _newest_source(module.directory)
    if newest is not None and newest[0] > module.dll.stat().st_mtime:
        return f"{module.name}: {newest[1]} changed after {module.dll.name} was built"
    return None


def stale_reasons(modules: tuple[Module, ...]) -> list[str]:
    return [reason for reason in map(_stale_reason, modules) if reason is not None]


def build_key(modules: tuple[Module, ...]) -> str:
    """Identifies the binaries under test: same key, same startup baseline."""

    parts = []
    for module in modules:
        stat = module.dll.stat()
        parts.append(f"{os.path.normcase(str(module.dll))}|{stat.st_size}|{stat.st_mtime_ns}")
    return hashlib.sha1("\n".join(sorted(parts)).encode("utf-8")).hexdigest()[:16]


# --- engine, tool, settings -----------------------------------------------------


def _association(uproject: Path) -> str:
    try:
        data = json.loads(uproject.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return ""
    value = data.get("EngineAssociation", "") if isinstance(data, dict) else ""
    return value if isinstance(value, str) else ""


def _registry_value(hive, key: str, name: str) -> str | None:
    import winreg

    try:
        with winreg.OpenKey(hive, key) as handle:
            return winreg.QueryValueEx(handle, name)[0]
    except OSError:
        return None


def registered_engine(association: str) -> Path | None:
    """A source build registers under HKCU Builds; a launcher install under HKLM."""

    if os.name != "nt" or not association:
        return None
    import winreg

    found = _registry_value(winreg.HKEY_CURRENT_USER, r"Software\Epic Games\Unreal Engine\Builds", association)
    if found is None:
        key = rf"SOFTWARE\EpicGames\Unreal Engine\{association}"
        found = _registry_value(winreg.HKEY_LOCAL_MACHINE, key, "InstalledDirectory")
    return None if found is None else Path(found)


def engine_root(uproject: Path, settings: ubconfig.UnrealSettings) -> Path:
    if settings.engine:
        return Path(settings.engine)
    association = _association(uproject)
    found = registered_engine(association)
    if found is not None:
        return found
    beside = uproject.parent.parent / "Engine"
    if not association and beside.is_dir():
        return beside.parent  # a source build next to the project
    raise CoverageBlocked(
        f"cannot find the engine for {uproject.name} (EngineAssociation {association!r}); "
        "set [project] engine in .ubmode/unreal.toml"
    )


def coverage_tool(settings: ubconfig.UnrealSettings) -> Path:
    candidates = [settings.opencppcoverage, shutil.which("OpenCppCoverage"), str(_DEFAULT_TOOL)]
    for candidate in candidates:
        if candidate and Path(candidate).is_file():
            return Path(candidate)
    raise CoverageBlocked(
        "OpenCppCoverage is not installed (https://github.com/OpenCppCoverage/OpenCppCoverage); "
        "or set [coverage] opencppcoverage in .ubmode/unreal.toml"
    )


def _uproject(files: list[Path], config: Path | None, settings: ubconfig.UnrealSettings) -> Path:
    if settings.uproject and config is not None:
        return (config.parent.parent / settings.uproject).resolve()
    found = unreal.nearest_uproject(files[0])
    if found is None:
        raise CoverageBlocked(f"no *.uproject above {files[0]}; set [project] uproject in .ubmode/unreal.toml")
    return found


def _common_test_filter(files: list[Path], override: str | None) -> str:
    filters: dict[str, Path] = {}
    try:
        for file in files:
            filters.setdefault(ubconfig.resolve_test_filter(file, override), file)
    except ubconfig.ConfigError as exc:
        raise CoverageBlocked(str(exc)) from exc
    if len(filters) != 1:
        examples = "; ".join(f"{file} -> {chosen!r}" for chosen, file in filters.items())
        raise CoverageBlocked(
            f"selected files resolve to different automation filters ({examples}); "
            "run one group at a time or pass an explicit --test-filter for the whole selection"
        )
    return next(iter(filters))


def make_setup(files: list[Path], test_filter: str | None) -> Setup:
    config = ubconfig.config_for(files[0])
    settings = ubconfig.load_settings(config)
    chosen = _common_test_filter(files, test_filter)
    uproject = _uproject(files, config, settings)
    editor = engine_root(uproject, settings) / "Engine" / "Binaries" / "Win64" / "UnrealEditor-Cmd.exe"
    if not editor.is_file():
        raise CoverageBlocked(f"{editor} does not exist; set [project] engine in .ubmode/unreal.toml")
    return Setup(
        uproject, editor, coverage_tool(settings), modules_for(files), chosen,
        settings.nullrhi, settings.timeout_seconds,
    )


# --- commands ---------------------------------------------------------------------


def _quote(text: str) -> str:
    return f'"{text}"'


def editor_command(setup: Setup, test_filter: str, report_dir: Path, log: Path) -> list[str]:
    """Tokens of the editor command line, already quoted the way the editor parses them."""

    tokens = [
        _quote(str(setup.editor)),
        _quote(str(setup.uproject)),
        f'-ExecCmds="Automation RunTests {test_filter};Quit"',
        '-TestExit="Automation Test Queue Empty"',
        f"-ReportExportPath={_quote(str(report_dir))}",
        f"-abslog={_quote(str(log))}",
        "-unattended",
        "-nosplash",
        "-nosound",
        "-NoP4",
    ]
    return tokens + (["-nullrhi"] if setup.nullrhi else [])


def coverage_command(setup: Setup, export: Path, editor: list[str]) -> str:
    """OpenCppCoverage limited to the modules' DLLs and source folders, wrapping the editor."""

    tokens = [_quote(str(setup.tool)), "--quiet"]
    for module in setup.modules:
        tokens += ["--modules", _quote(module.dll.name), "--sources", _quote(str(module.directory))]
    tokens += ["--export_type", f"cobertura:{_quote(str(export))}", "--", *editor]
    return " ".join(tokens)


def _kill_tree(process: subprocess.Popen) -> None:
    subprocess.run(
        ["taskkill", "/PID", str(process.pid), "/T", "/F"], capture_output=True, check=False, timeout=30
    )


def _run(command_line: str, log: Path, timeout: int) -> bool:
    """Run under the coverage tool. False when it ran past `timeout` and was killed."""

    print(f"+ {command_line}", file=sys.stderr, flush=True)
    with log.open("wb") as output:
        process = subprocess.Popen(
            command_line, stdout=output, stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        try:
            process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill_tree(process)
            process.wait(timeout=60)
            return False
    return True


# --- results ----------------------------------------------------------------------


def read_results(report_dir: Path) -> TestResults | None:
    index = report_dir / "index.json"
    try:
        data = json.loads(index.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    failures = tuple(
        test.get("fullTestPath", "?") for test in data.get("tests", []) if test.get("state") == "Fail"
    )
    return TestResults(
        succeeded=int(data.get("succeeded", 0)) + int(data.get("succeededWithWarnings", 0)),
        failed=int(data.get("failed", 0)),
        not_run=int(data.get("notRun", 0)),
        failures=failures,
    )


# --- one measurement --------------------------------------------------------------


def _editor_run(setup: Setup, test_filter: str, work: Path, name: str) -> Path:
    """Run the editor under coverage. The Cobertura report, or CoverageBlocked."""

    export = work / f"{name}.raw.cobertura.xml"
    report_dir = work / f"{name}-report"
    for stale in (export, report_dir / "index.json"):
        stale.unlink(missing_ok=True)
    editor = editor_command(setup, test_filter, report_dir, work / f"{name}-editor.log")
    finished = _run(coverage_command(setup, export, editor), work / f"{name}-coverage.log", setup.timeout)
    if not finished:
        raise CoverageBlocked(f"the {name} run took longer than {setup.timeout} s and was stopped")
    if not export.is_file():
        raise CoverageBlocked(
            f"the {name} run wrote no coverage report; see {work / (name + '-editor.log')}. "
            "An editor that quits at startup usually means a stale build or a missing plugin."
        )
    return export


def _startup_baseline(setup: Setup, work: Path) -> Path:
    cache = setup.uproject.parent / "Saved" / "ubmode" / "coverage"
    cached = cache / f"startup-{build_key(setup.modules)}.cobertura.xml"
    if cached.is_file():
        print(f"Startup baseline: {cached} (cached for this build)", file=sys.stderr)
        return cached
    export = _editor_run(setup, _NO_TEST, work, "startup")
    cache.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(export, cached)
    return cached


def _report_tests(results: TestResults | None, setup: Setup, work: Path) -> None:
    if results is None:
        raise CoverageBlocked(
            f"the test run wrote no index.json; see {work / 'tests-editor.log'}. Coverage is not read "
            "without it, because the editor's exit code does not say whether tests ran."
        )
    if results.ran == 0:
        raise CoverageBlocked(f"no automation test matched {setup.test_filter!r}")
    print(
        f"Automation {setup.test_filter}: {results.succeeded} passed, {results.failed} failed, "
        f"{results.not_run} not run",
        file=sys.stderr,
    )
    for name in results.failures:
        print(f"  failed: {name} (its coverage still counts)", file=sys.stderr)


def _check_fresh(setup: Setup) -> None:
    stale = stale_reasons(setup.modules)
    if stale:
        raise CoverageBlocked("build stale: rebuild first.\n  " + "\n  ".join(stale))


def measure(root: Path, files: list[Path], test_filter: str | None = None) -> None:
    """Write `tests.cobertura.xml` and `startup.cobertura.xml` under `root/target/coverage/cpp`."""

    out = Path(root) / "target" / "coverage" / "cpp"
    for old in (out / TESTS_REPORT, out / STARTUP_REPORT):
        old.unlink(missing_ok=True)  # a failed run must not leave the last run's numbers
    setup = make_setup(files, test_filter)
    _check_fresh(setup)
    out.mkdir(parents=True, exist_ok=True)
    lock = setup.uproject.parent / "Saved" / "ubmode" / "tests.lock"
    with exclusive(lock, f"the editor runs of {setup.uproject.name}"):
        startup = _startup_baseline(setup, out)
        tests = _editor_run(setup, setup.test_filter, out, "tests")
        _report_tests(read_results(out / "tests-report"), setup, out)
        shutil.copyfile(startup, out / STARTUP_REPORT)
        shutil.copyfile(tests, out / TESTS_REPORT)
