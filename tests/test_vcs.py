"""Which VCS owns a tree, and which files Perforce has open there."""

from pathlib import Path

import re

import pytest

from crapper import vcs


def _ztag(*records: dict[str, str]) -> str:
    blocks = []
    for record in records:
        blocks.append("\n".join(f"... {key} {value}" for key, value in record.items()))
    return "\n\n".join(blocks) + "\n"


class FakeRun:
    def __init__(self, code: int = 0, stdout: str = "", stderr: str = ""):
        self.result = (code, stdout, stderr)
        self.calls: list[tuple[list[str], Path]] = []
        self.envs: list[dict[str, str]] = []

    def __call__(self, command: list[str], cwd: Path, env: dict[str, str]):
        self.calls.append((command, cwd))
        self.envs.append(env)
        return self.result


def test_nearest_marker_wins(tmp_path, monkeypatch):
    monkeypatch.delenv("UBMODE_VCS", raising=False)
    monkeypatch.delenv("P4CONFIG", raising=False)
    (tmp_path / "p4config.txt").write_text("P4CLIENT=x\n", encoding="utf-8")
    inner = tmp_path / "Plugins" / "Thing"
    inner.mkdir(parents=True)
    (inner / ".git").mkdir()
    assert vcs.detect(tmp_path) == "p4"
    assert vcs.detect(inner) == "git"


def test_a_tie_prefers_perforce(tmp_path, monkeypatch):
    monkeypatch.delenv("UBMODE_VCS", raising=False)
    monkeypatch.delenv("P4CONFIG", raising=False)
    (tmp_path / ".git").mkdir()
    (tmp_path / "p4config.txt").write_text("", encoding="utf-8")
    assert vcs.detect(tmp_path) == "p4"


def test_p4config_env_names_the_marker(tmp_path, monkeypatch):
    monkeypatch.delenv("UBMODE_VCS", raising=False)
    monkeypatch.setenv("P4CONFIG", ".p4custom")
    (tmp_path / ".p4custom").write_text("", encoding="utf-8")
    assert vcs.detect(tmp_path) == "p4"


def test_env_override_beats_markers(tmp_path, monkeypatch):
    (tmp_path / "p4config.txt").write_text("", encoding="utf-8")
    monkeypatch.setenv("UBMODE_VCS", "git")
    assert vcs.detect(tmp_path) == "git"


def test_no_marker_defaults_to_git(tmp_path, monkeypatch):
    monkeypatch.delenv("UBMODE_VCS", raising=False)
    monkeypatch.delenv("P4CONFIG", raising=False)
    assert vcs.detect(tmp_path) == "git"


def test_opened_files_keep_adds_and_edits_and_drop_deletes(tmp_path):
    root = tmp_path / "proj"
    (root / "Source").mkdir(parents=True)
    edited = root / "Source" / "Edited.cpp"
    added = root / "Source" / "Added.h"
    edited.write_text("", encoding="utf-8")
    added.write_text("", encoding="utf-8")
    outside = tmp_path / "Other.cpp"
    outside.write_text("", encoding="utf-8")
    run = FakeRun(
        stdout=_ztag(
            {"clientFile": str(edited), "action": "edit"},
            {"clientFile": str(added), "action": "add"},
            {"clientFile": str(root / "Source" / "Gone.cpp"), "action": "delete"},
            {"clientFile": str(outside), "action": "edit"},
        )
    )
    found = vcs.p4_changed_files(root, run=run)
    assert found == sorted([edited.resolve(), added.resolve()])
    command, cwd = run.calls[0]
    assert command[:5] == ["p4", "-C", "utf8", "-ztag", "fstat"]
    expected = str(root.resolve() / "...")
    assert command[-1] == re.sub("[#@*%]", lambda m: vcs._P4_WILDCARDS[m.group()], expected)
    assert cwd == root.resolve()


def test_nothing_opened_is_an_empty_list(tmp_path):
    run = FakeRun(code=1, stderr=f"{tmp_path}\\... - file(s) not opened on this client.\n")
    assert vcs.p4_changed_files(tmp_path, run=run) == []


def test_a_p4_failure_is_reported(tmp_path):
    run = FakeRun(code=1, stderr="Perforce client error: Connect to server failed\n")
    with pytest.raises(vcs.P4Error, match="Connect to server failed") as failed:
        vcs.p4_changed_files(tmp_path, run=run)
    assert failed.value.code == 1


def test_a_missing_p4_is_reported(tmp_path):
    def missing(command, cwd, env):
        raise FileNotFoundError("p4")

    with pytest.raises(vcs.P4Error, match="p4 was not found"):
        vcs.p4_changed_files(tmp_path, run=missing)


def test_p4_reads_the_config_file_that_was_found(tmp_path, monkeypatch):
    monkeypatch.delenv("P4CONFIG", raising=False)
    (tmp_path / ".p4config").write_text("P4CLIENT=x\n", encoding="utf-8")
    run = FakeRun(stdout="")
    vcs.p4_changed_files(tmp_path, run=run)
    assert run.envs[0]["P4CONFIG"] == ".p4config"


def test_an_existing_p4config_env_is_kept(tmp_path, monkeypatch):
    monkeypatch.setenv("P4CONFIG", "custom.cfg")
    run = FakeRun(stdout="")
    vcs.p4_changed_files(tmp_path, run=run)
    assert run.envs[0]["P4CONFIG"] == "custom.cfg"


def test_pwd_points_p4_at_the_root(tmp_path, monkeypatch):
    """p4 trusts PWD over the real cwd, and a parent shell may have set it elsewhere."""

    monkeypatch.setenv("PWD", "/somewhere/else")
    run = FakeRun(stdout="")
    vcs.p4_changed_files(tmp_path, run=run)
    assert run.envs[0]["PWD"] == str(tmp_path.resolve())


def test_p4_runs_in_utf8_mode(tmp_path):
    run = FakeRun(stdout="")
    vcs.p4_changed_files(tmp_path, run=run)
    assert run.command_has_flag("-C", "utf8") or "-C" in " ".join(run.calls[0][0]).split()[:2]
    assert run.envs[0].get("P4CHARSET") == "utf8"


def _command_has_flag(self, flag: str, value: str) -> bool:
    args = self.calls[0][0]
    for index, item in enumerate(args):
        if item == flag and index + 1 < len(args) and args[index + 1] == value:
            return True
    return False


FakeRun.command_has_flag = _command_has_flag


def test_a_root_with_p4_special_characters_is_escaped(tmp_path):
    odd = tmp_path / "Game#2"
    odd.mkdir()
    run = FakeRun(stdout="")
    vcs.p4_changed_files(odd, run=run)
    passed = run.calls[0][0][-1]
    assert passed.endswith("Game%232\\...")
    assert "Game#2" not in passed


def test_not_in_client_view_is_an_error_not_a_success(tmp_path):
    run = FakeRun(code=1, stderr="path - file(s) not in client view.\n")
    with pytest.raises(vcs.P4Error, match="not in client view"):
        vcs.p4_changed_files(tmp_path, run=run)


def test_no_such_file_is_an_error_not_a_success(tmp_path):
    run = FakeRun(code=1, stderr="path - no such file(s).\n")
    with pytest.raises(vcs.P4Error, match="no such file"):
        vcs.p4_changed_files(tmp_path, run=run)


def _git_repo(path: Path) -> None:
    import subprocess

    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=path, check=True)


def test_git_lists_added_and_edited_files_under_the_root(tmp_path, monkeypatch):
    monkeypatch.setenv("UBMODE_VCS", "git")
    _git_repo(tmp_path)
    (tmp_path / "fresh").mkdir()
    added = tmp_path / "fresh" / "café.cpp"
    added.write_text("", encoding="utf-8")
    assert vcs.changed_files(tmp_path) == [added.resolve()]


def test_a_nested_git_repositorys_changes_are_listed_with_the_outer_ones(tmp_path, monkeypatch):
    """The outer status shows a nested repo as one directory; its own status has the files."""

    monkeypatch.setenv("UBMODE_VCS", "git")
    _git_repo(tmp_path)
    nested = tmp_path / "Plugins" / "Kit"
    _git_repo(nested)
    inner = nested / "Source" / "Edited.cpp"
    inner.parent.mkdir()
    inner.write_text("", encoding="utf-8")
    outer = tmp_path / "Outer.cpp"
    outer.write_text("", encoding="utf-8")
    assert sorted(vcs.changed_files(tmp_path)) == sorted([outer.resolve(), inner.resolve()])


def test_a_clean_nested_git_repository_adds_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("UBMODE_VCS", "git")
    _git_repo(tmp_path)
    _git_repo(tmp_path / "Plugins" / "Kit")
    assert vcs.changed_files(tmp_path) == []


def test_a_nested_repository_in_a_skipped_directory_is_not_read(tmp_path, monkeypatch):
    monkeypatch.setenv("UBMODE_VCS", "git")
    _git_repo(tmp_path)
    library = tmp_path / "ThirdParty" / "Lib"
    _git_repo(library)
    (library / "lib.cpp").write_text("", encoding="utf-8")
    assert vcs.changed_files(tmp_path) == []


def test_git_failures_keep_gits_status_and_text(tmp_path, monkeypatch):
    monkeypatch.setenv("UBMODE_VCS", "git")
    with pytest.raises(vcs.GitError, match="not a git repository") as failed:
        vcs.changed_files(tmp_path)
    assert failed.value.code == 128


def test_a_git_message_that_is_not_utf8_is_still_reported(tmp_path, monkeypatch):
    import subprocess

    monkeypatch.setenv("UBMODE_VCS", "git")

    def fail(args, **kwargs):
        return subprocess.CompletedProcess(args, 128, b"", b"fatal: d\xe9p\xf4t introuvable\n")

    monkeypatch.setattr(vcs.subprocess, "run", fail)
    with pytest.raises(vcs.GitError, match="fatal: d.p.t introuvable") as failed:
        vcs.changed_files(tmp_path)
    assert failed.value.code == 128


def test_a_record_missing_on_disk_is_reported(tmp_path, capsys):
    record = _ztag({"clientFile": str(tmp_path / "Бой.cpp"), "action": "edit"})
    run = FakeRun(stdout=record)
    found = vcs.p4_changed_files(tmp_path, run=run)
    assert found == []
    assert "Бой.cpp" in capsys.readouterr().err
