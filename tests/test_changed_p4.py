"""--changed in a Perforce tree lists the files Perforce has open."""

import pytest

from crapper.cli import GitError, _changed_files
from crapper import vcs as _vcs


def test_a_perforce_tree_uses_p4_opened_files(tmp_path, monkeypatch):
    vcs = _vcs
    opened = tmp_path / "Source" / "Thing.cpp"
    monkeypatch.setenv("UBMODE_VCS", "p4")
    monkeypatch.setattr(vcs, "p4_changed_files", lambda root: [opened])
    assert _changed_files(tmp_path) == [opened]


def test_a_p4_failure_keeps_the_tools_error_type(tmp_path, monkeypatch):
    vcs = _vcs
    monkeypatch.setenv("UBMODE_VCS", "p4")

    def fail(root):
        raise vcs.P4Error(1, "Connect to server failed")

    monkeypatch.setattr(vcs, "p4_changed_files", fail)
    with pytest.raises(GitError, match="Connect to server failed") as failed:
        _changed_files(tmp_path)
    assert failed.value.code == 1
