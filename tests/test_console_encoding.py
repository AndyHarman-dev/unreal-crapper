"""Output a Windows console cannot encode is replaced, not a crash.

Help text contains characters cp1252 cannot encode (−, ², ×). On a strict
cp1252 stream the print raises without the reconfigure in main().
"""

import io
import sys

import pytest

from crapper.cli import main


def _strict_cp1252():
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")


def test_help_output_is_replaced_not_raised_on_cp1252(monkeypatch):
    out, err = _strict_cp1252(), _strict_cp1252()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    with pytest.raises(SystemExit) as done:
        main(["--help"])
    assert done.value.code == 0
    out.flush()
    raw = out.buffer.getvalue()
    assert b"Usage:" in raw
    # The help text contains characters outside cp1252. They must come out as
    # replacement characters, not raise, and never as raw UTF-8 bytes.
    assert raw.count(b"?") >= 1
    # No raw UTF-8 bytes of the unencodable characters may leak through.
    for char in ("\u2212", "\u00b2", "\u00d7", "\u2014"):
        assert char.encode("utf-8") not in raw
