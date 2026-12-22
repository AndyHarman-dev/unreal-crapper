"""Several agents at once: locks between processes and atomic snapshot writes."""

import subprocess
import sys
import time
from pathlib import Path

from crapper.concurrency import exclusive, project_test_lock, write_text_atomic

HOLDER = r"""
import sys, time
from pathlib import Path
from crapper.concurrency import exclusive
with exclusive(Path(sys.argv[1]), "test"):
    print("held", flush=True)
    time.sleep(float(sys.argv[2]))
"""


def _hold(lock: Path, seconds: float) -> subprocess.Popen:
    child = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(lock), str(seconds)], stdout=subprocess.PIPE, text=True
    )
    assert child.stdout.readline().strip() == "held"
    return child


def test_a_second_process_waits_until_the_holder_releases(tmp_path, capsys):
    lock = tmp_path / "target" / "x.lock"
    child = _hold(lock, 1.5)
    start = time.monotonic()
    with exclusive(lock, "the test runs", poll=0.05):
        waited = time.monotonic() - start
    child.wait(timeout=10)
    assert waited > 0.8
    assert "Waiting for the test runs" in capsys.readouterr().err


def test_a_killed_holder_leaves_no_stale_lock(tmp_path):
    lock = tmp_path / "x.lock"
    child = _hold(lock, 60)
    child.kill()
    child.wait(timeout=10)
    start = time.monotonic()
    with exclusive(lock, "test", poll=0.05):
        pass
    assert time.monotonic() - start < 5


def test_the_same_process_may_take_a_lock_it_holds(tmp_path):
    with project_test_lock(tmp_path):
        with project_test_lock(tmp_path):  # e.g. mutator, then crapper's coverage run inside it
            pass
    assert (tmp_path / "target" / ".ubmode-tests.lock").is_file()


def test_an_atomic_write_replaces_the_file_and_leaves_no_temporary(tmp_path):
    target = tmp_path / ".metrics" / "crap.edn"
    write_text_atomic(target, "{:entries []}\n")
    write_text_atomic(target, "{:entries [1]}\n")
    assert target.read_text(encoding="utf-8") == "{:entries [1]}\n"
    assert [p.name for p in target.parent.iterdir()] == ["crap.edn"]
