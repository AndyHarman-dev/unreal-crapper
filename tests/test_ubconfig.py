from pathlib import Path

import pytest

from crapper.cli import run
from crapper.ubconfig import (
    ConfigError,
    DryerSettings,
    MacroConfig,
    config_for,
    find_config,
    load_dryer,
    load_macros,
    load_settings,
    resolve_test_filter,
)


def _config(root: Path, text: str) -> Path:
    path = root / ".ubmode" / "unreal.toml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    find_config.cache_clear()
    load_macros.cache_clear()
    load_settings.cache_clear()
    return path


def test_filter_precedence_is_independent_of_table_order(tmp_path):
    _config(tmp_path, '''
[tests]
default_filter = "Suite.Default"
[tests.map]
"Source/**/Door*.cpp" = "Suite.Doors"
"Source/Private/Door.cpp" = "Suite.Exact"
"Source/Private/*.cpp" = "Suite.Private"
''')
    door = tmp_path / 'Source/Private/Door.cpp'
    assert resolve_test_filter(door, 'Suite.Override') == 'Suite.Override'
    assert resolve_test_filter(door) == 'Suite.Exact'
    assert resolve_test_filter(tmp_path / 'Source/Door.cpp') == 'Suite.Doors'
    assert resolve_test_filter(tmp_path / 'Source/Mod/Private/DoorLock.cpp') == 'Suite.Doors'
    assert resolve_test_filter(tmp_path / 'Source/Private/Key.cpp') == 'Suite.Private'
    assert resolve_test_filter(tmp_path / 'Source/Private/Nested/Key.cpp') == 'Suite.Default'
    assert resolve_test_filter(tmp_path / 'Plugin/Source/Door.cpp') == 'Suite.Default'
    assert resolve_test_filter(tmp_path / 'Source/Door.h') == 'Suite.Default'


def test_nearest_mapping_is_relative_to_its_own_root_without_inheritance(tmp_path):
    _config(tmp_path, '[tests]\ndefault_filter = "Suite.Parent"')
    plugin = tmp_path / 'Plugins/Tools'
    _config(plugin, '[tests]\nmap = { "Source/Tool?.cpp" = "Suite.Tool" }')
    assert resolve_test_filter(plugin / 'Source/ToolA.cpp') == 'Suite.Tool'
    with pytest.raises(ConfigError, match='no automation test filter'):
        resolve_test_filter(plugin / 'Source/ToolExtra.cpp')


def test_agreeing_globs_allowed_conflicting_globs_need_override(tmp_path):
    config = _config(tmp_path, '''
[tests.map]
"**/*.cpp" = "Suite.One"
"A*.cpp" = "Suite.One"
"B*.cpp" = "Suite.Two"
''')
    assert resolve_test_filter(tmp_path / 'A.cpp') == 'Suite.One'
    with pytest.raises(ConfigError, match='ambiguous') as caught:
        resolve_test_filter(tmp_path / 'B.cpp')
    assert str(config) in str(caught.value) and 'B.cpp' in str(caught.value)
    assert resolve_test_filter(tmp_path / 'B.cpp', 'Suite.Override') == 'Suite.Override'


@pytest.mark.parametrize('bad', [
    '"glob"', '{ "" = "Suite" }', '{ "../File.cpp" = "Suite" }',
    '{ "C:/File.cpp" = "Suite" }', '{ "/File.cpp" = "Suite" }',
    '{ "A//B.cpp" = "Suite" }', '{ "A/**foo.cpp" = "Suite" }',
    '{ "A.cpp" = [] }', '{ "A.cpp" = "" }', '{ "A.cpp" = "Suite;Quit" }',
    '{ "A.cpp" = "A+B" }', '{ "*.cpp" = "  " }',
])
def test_invalid_mapping_names_config_and_key(tmp_path, bad):
    path = _config(tmp_path, f'[tests]\nmap = {bad}')
    with pytest.raises(ConfigError) as caught:
        load_settings(path)
    assert str(path) in str(caught.value) and 'tests.map' in str(caught.value)


def test_every_macro_setting_is_read(tmp_path):
    path = _config(
        tmp_path,
        """
[project]
uproject = "Game.uproject"

[macros]
erase = ["MY_DIAG"]
stub = ["MY_DECLARE"]
keep = ["check"]

[macros.rewrite]
MY_SCOPE_GUARD = "auto _=[&]()"
""",
    )
    assert load_macros(path) == MacroConfig(
        erase=("MY_DIAG",),
        stub=("MY_DECLARE",),
        keep=("check",),
        rewrite=(("MY_SCOPE_GUARD", "auto _=[&]()"),),
    )


def test_no_file_and_no_macros_table_mean_no_project_macros(tmp_path):
    assert load_macros(None) == MacroConfig()
    assert load_macros(_config(tmp_path, '[project]\nuproject = "Game.uproject"\n')) == MacroConfig()


def test_the_nearest_config_above_a_file_applies(tmp_path):
    outer = _config(tmp_path, "[macros]\nerase = []\n")
    inner = _config(tmp_path / "Plugins" / "Lib", "[macros]\nerase = []\n")
    source = tmp_path / "Plugins" / "Lib" / "Source" / "Lib" / "A.cpp"
    source.parent.mkdir(parents=True)
    source.write_text("", encoding="utf-8")
    assert config_for(source) == inner
    assert config_for(tmp_path / "Source" / "Game" / "B.cpp") == outer


@pytest.mark.parametrize(
    "text, message",
    [
        ("[macros]\nerase = [\n", "unreal.toml"),
        ("[macros]\nerse = []\n", "unknown [macros] key erse"),
        ("[macros]\nerase = \"MY_DIAG\"\n", "macros.erase must be a list"),
        ("[macros]\nerase = [\"MY-DIAG\"]\n", "'MY-DIAG' is not a macro name"),
        ("[macros.rewrite]\nGUARD = \"auto _=[&]()\"\n", "is 12 bytes but GUARD is 5"),
        ("[macros.rewrite]\nGUARD = 1\n", "must be one line of text"),
        ("[macros]\nerase = [\"A\"]\nkeep = [\"A\"]\n", "A is in both macros.erase and macros.keep"),
    ],
)
def test_a_wrong_setting_is_an_error_that_names_the_file(tmp_path, text, message):
    path = _config(tmp_path, text)
    with pytest.raises(ConfigError) as caught:
        load_macros(path)
    assert str(path) in str(caught.value)
    assert message in str(caught.value)


def test_crapper_stops_before_any_work_on_a_bad_config(tmp_path, capsys):
    _config(tmp_path, "[macros]\nerse = []\n")
    (tmp_path / "main.cpp").write_text("int main() { return 0; }\n", encoding="utf-8")
    assert run(["--root", str(tmp_path), "--no-coverage"]) == 1
    assert "unknown [macros] key erse" in capsys.readouterr().err
    assert not (tmp_path / ".metrics").exists()


def test_dryer_ignore_functions_are_read(tmp_path):
    path = _config(tmp_path, '[dryer]\nignore_functions = ["RegisterCommands", "Setup_2"]\n')
    load_dryer.cache_clear()
    assert load_dryer(path) == DryerSettings(ignore_functions=("RegisterCommands", "Setup_2"))
    assert load_dryer(None) == DryerSettings()


@pytest.mark.parametrize(
    "text, message",
    [
        ("[dryer]\nignore = []\n", "unknown [dryer] key ignore"),
        ('[dryer]\nignore_functions = "Setup"\n', "dryer.ignore_functions must be a list"),
        ('[dryer]\nignore_functions = ["A::B"]\n', "'A::B' is not a function name"),
    ],
)
def test_a_wrong_dryer_setting_is_an_error_that_names_the_file(tmp_path, text, message):
    path = _config(tmp_path, text)
    load_dryer.cache_clear()
    with pytest.raises(ConfigError) as caught:
        load_dryer(path)
    assert str(path) in str(caught.value)
    assert message in str(caught.value)
