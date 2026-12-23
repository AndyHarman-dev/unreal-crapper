"""The Unreal coverage runner, on a fake project. The editor run itself is faked."""

import json
import os
import re
import time
from pathlib import Path

import pytest

from crapper import ubconfig
from crapper.cli import run
from crapper.unreal_coverage import (
    CoverageBlocked,
    make_setup,
    measure,
    modules_for,
    read_results,
    stale_reasons,
)


def _write(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _clear_caches():
    ubconfig.find_config.cache_clear()
    ubconfig.load_settings.cache_clear()
    ubconfig.load_macros.cache_clear()
    from crapper.unreal_coverage import _manifest_modules

    _manifest_modules.cache_clear()


@pytest.fixture
def project(tmp_path):
    """Game.uproject with one built module, a fake engine and a fake OpenCppCoverage."""

    root = tmp_path / "Game"
    _write(root / "Game.uproject", json.dumps({"EngineAssociation": "{GUID}"}))
    source = _write(root / "Source" / "Game" / "Private" / "Gate.cpp", "bool Open(bool a)\n{\n    return a;\n}\n")
    _write(root / "Source" / "Game" / "Game.Build.cs")
    binaries = root / "Binaries" / "Win64"
    _write(binaries / "UnrealEditor.modules", json.dumps({"BuildId": "1", "Modules": {"Game": "UnrealEditor-Game.dll"}}))
    dll = _write(binaries / "UnrealEditor-Game.dll", "binary")
    later = time.time() + 5
    os.utime(dll, (later, later))
    engine = tmp_path / "UE"
    _write(engine / "Engine" / "Binaries" / "Win64" / "UnrealEditor-Cmd.exe")
    tool = _write(tmp_path / "OpenCppCoverage.exe")
    _write(
        root / ".ubmode" / "unreal.toml",
        f'[project]\nengine = "{engine.as_posix()}"\n\n[tests]\ndefault_filter = "Game.Gate"\n\n'
        f'[coverage]\nopencppcoverage = "{tool.as_posix()}"\n',
    )
    _clear_caches()
    yield root, source
    _clear_caches()


def _cobertura(filename: str, hits: dict[int, int]) -> str:
    rows = "".join(f'<line number="{n}" hits="{h}"/>' for n, h in hits.items())
    return (
        f'<coverage><packages><package name="p"><classes><class name="Gate.cpp" filename="{filename}">'
        f"<lines>{rows}</lines></class></classes></package></packages></coverage>"
    )


class FakeEditor:
    """Stands in for OpenCppCoverage + UnrealEditor-Cmd: writes what a real run writes."""

    def __init__(self, source: Path, tests=None):
        # OpenCppCoverage writes the path without its drive letter.
        self.filename = os.path.splitdrive(str(source))[1].lstrip("\\/")
        self.filters: list[str] = []
        self.tests = tests if tests is not None else [("Game.Gate.Opens", "Success"), ("Game.Gate.Shuts", "Fail")]

    def __call__(self, command_line: str, log: Path, timeout: int) -> bool:
        test_filter = re.search(r"RunTests ([^;]+);", command_line).group(1)
        self.filters.append(test_filter)
        export = Path(re.search(r'cobertura:"([^"]+)"', command_line).group(1))
        report = Path(re.search(r'-ReportExportPath="([^"]+)"', command_line).group(1))
        log.write_text("log", encoding="utf-8")
        if test_filter.startswith("__ubmode"):
            export.write_text(_cobertura(self.filename, {1: 1, 2: 0, 3: 0}), encoding="utf-8")
            return True
        export.write_text(_cobertura(self.filename, {1: 1, 2: 1, 3: 1}), encoding="utf-8")
        report.mkdir(parents=True, exist_ok=True)
        index = {
            "succeeded": sum(1 for _, s in self.tests if s == "Success"),
            "succeededWithWarnings": 0,
            "failed": sum(1 for _, s in self.tests if s == "Fail"),
            "notRun": 0,
            "tests": [{"fullTestPath": name, "state": state} for name, state in self.tests],
        }
        (report / "index.json").write_text("\ufeff" + json.dumps(index), encoding="utf-8")
        return True


def test_a_built_module_is_fresh_and_a_later_source_edit_is_stale(project):
    root, source = project
    modules = modules_for([source])
    assert [m.name for m in modules] == ["Game"]
    assert stale_reasons(modules) == []
    later = time.time() + 60
    os.utime(source, (later, later))
    assert "Gate.cpp changed after UnrealEditor-Game.dll was built" in stale_reasons(modules)[0]


def test_a_module_missing_from_the_manifest_or_without_one_is_stale(project):
    root, _source = project
    added = _write(root / "Source" / "New" / "Private" / "N.cpp", "int F() { return 1; }\n")
    _write(root / "Source" / "New" / "New.Build.cs")
    assert "not in" in stale_reasons(modules_for([added]))[0]
    (root / "Binaries" / "Win64" / "UnrealEditor.modules").unlink()
    _clear_caches()
    assert "no Binaries/Win64/UnrealEditor.modules" in stale_reasons(modules_for([added]))[0]


def test_setup_needs_a_filter_and_the_command_line_has_the_editor_flags(project):
    root, source = project
    setup = make_setup([source], "Game.Gate.Opens")
    assert setup.test_filter == "Game.Gate.Opens"
    assert make_setup([source], None).test_filter == "Game.Gate"
    _write(root / ".ubmode" / "unreal.toml", "")
    _clear_caches()
    with pytest.raises(CoverageBlocked, match="no automation test filter"):
        make_setup([source], None)


def test_coverage_resolves_every_source_before_starting_one_editor(project, monkeypatch):
    root, source = project
    other = _write(source.with_name('Other.cpp'))
    second = _write(source.with_name('Gate2.cpp'))
    config = root / '.ubmode/unreal.toml'
    _write(config, config.read_text(encoding='utf-8') + '\n[tests.map]\n"Source/**/Gate*.cpp" = "Suite.Mapped"\n')
    fake = FakeEditor(source)
    monkeypatch.setattr('crapper.unreal_coverage._run', fake)
    for files in ([source, other], [other, source]):
        with pytest.raises(CoverageBlocked, match='different automation filters'):
            measure(root, files)
    assert fake.filters == []
    measure(root, [source, second])
    measure(root, [other, source], 'Suite.Override')
    assert fake.filters == ['__ubmode_startup_only__', 'Suite.Mapped', 'Suite.Override']


def test_coverage_never_runs_an_unmapped_file_with_its_neighbors_filter(project):
    root, source = project
    other = _write(source.with_name('Other.cpp'))
    config = root / '.ubmode/unreal.toml'
    text = config.read_text(encoding='utf-8').replace('default_filter = "Game.Gate"', 'map = { "**/Gate.cpp" = "Suite.One" }')
    _write(config, text)
    with pytest.raises(CoverageBlocked, match='Other.cpp'):
        make_setup([source, other], None)


def test_results_come_from_index_json(tmp_path):
    assert read_results(tmp_path) is None
    (tmp_path / "index.json").write_text(
        "\ufeff" + json.dumps({"succeeded": 2, "succeededWithWarnings": 1, "failed": 1, "notRun": 3,
                               "tests": [{"fullTestPath": "A.B", "state": "Fail"}]}),
        encoding="utf-8",
    )
    results = read_results(tmp_path)
    assert (results.succeeded, results.failed, results.not_run, results.failures) == (3, 1, 3, ("A.B",))


def test_a_measurement_writes_both_reports_and_caches_the_startup_run(project, tmp_path, monkeypatch, capsys):
    root, source = project
    fake = FakeEditor(source)
    monkeypatch.setattr("crapper.unreal_coverage._run", fake)
    out_root = tmp_path / "scores"
    measure(out_root, [source], None)
    measure(out_root, [source], "Game.Gate.Opens")
    cpp = out_root / "target" / "coverage" / "cpp"
    assert (cpp / "tests.cobertura.xml").is_file() and (cpp / "startup.cobertura.xml").is_file()
    assert fake.filters == ["__ubmode_startup_only__", "Game.Gate", "Game.Gate.Opens"]
    assert list((root / "Saved" / "ubmode" / "coverage").glob("startup-*.cobertura.xml"))
    err = capsys.readouterr().err
    assert "failed: Game.Gate.Shuts (its coverage still counts)" in err
    assert "cached for this build" in err


def test_no_index_json_or_no_matching_test_blocks_the_measurement(project, tmp_path, monkeypatch):
    _root, source = project
    monkeypatch.setattr("crapper.unreal_coverage._run", FakeEditor(source, tests=[]))
    with pytest.raises(CoverageBlocked, match="no automation test matched"):
        measure(tmp_path / "scores", [source], None)
    assert not (tmp_path / "scores" / "target" / "coverage" / "cpp" / "tests.cobertura.xml").exists()


def test_crapper_scores_with_the_measurement_and_stops_on_a_stale_build(project, tmp_path, monkeypatch, capsys):
    from crapper.runners import run_coverage

    root, source = project
    monkeypatch.setattr("crapper.cli.run_coverage", run_coverage)  # conftest stubs it out
    monkeypatch.setattr("crapper.unreal_coverage._run", FakeEditor(source))
    out_root = tmp_path / "scores"
    assert run(["--root", str(out_root), "-s", str(root / "Source")]) == 0
    text = (out_root / ".metrics" / "crap.edn").read_text(encoding="utf-8")
    # Line 1 ran at startup and is left out; lines 2 and 3 ran in the tests.
    assert ':name "Open"' in text and ":coverage 100.0" in text

    later = time.time() + 60
    os.utime(source, (later, later))
    (out_root / ".metrics" / "crap.edn").unlink()
    assert run(["--root", str(out_root), "-s", str(root / "Source")]) == 3
    assert "build stale: rebuild first" in capsys.readouterr().err
    assert not (out_root / ".metrics" / "crap.edn").exists()


def test_the_engine_comes_from_settings_the_registry_or_a_source_build_beside_the_project(tmp_path, monkeypatch):
    from crapper import unreal_coverage as uc

    uproject = _write(tmp_path / "Proj" / "Proj.uproject", json.dumps({"EngineAssociation": "5.8"}))
    assert uc.engine_root(uproject, ubconfig.UnrealSettings(engine="D:/UE")) == Path("D:/UE")

    values = {("HKCU", "5.8"): None, ("HKLM", "InstalledDirectory"): "C:/Program Files/Epic Games/UE_5.8"}
    monkeypatch.setattr(uc.os, "name", "nt")
    monkeypatch.setattr(
        uc, "_registry_value",
        lambda hive, key, name: values.get(("HKCU" if "Builds" in key else "HKLM", name)),
    )
    assert uc.engine_root(uproject, ubconfig.UnrealSettings()) == Path("C:/Program Files/Epic Games/UE_5.8")
    values[("HKCU", "5.8")] = "C:/src/UE"
    assert uc.registered_engine("5.8") == Path("C:/src/UE")
    assert uc.registered_engine("") is None

    beside = _write(tmp_path / "Proj" / "Proj.uproject", "{}")
    (tmp_path / "Engine").mkdir()
    assert uc.engine_root(beside, ubconfig.UnrealSettings()) == tmp_path

    (tmp_path / "Engine").rmdir()
    with pytest.raises(CoverageBlocked, match="set \\[project\\] engine"):
        uc.engine_root(beside, ubconfig.UnrealSettings())


def test_an_unreadable_uproject_has_no_engine_association(tmp_path):
    from crapper.unreal_coverage import _association

    assert _association(_write(tmp_path / "a.uproject", "{not json")) == ""
    assert _association(_write(tmp_path / "b.uproject", json.dumps({"EngineAssociation": 5}))) == ""
    assert _association(tmp_path / "missing.uproject") == ""
