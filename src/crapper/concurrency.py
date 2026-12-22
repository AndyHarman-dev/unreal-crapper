"""Let several agents run the tools at once, on different projects or the same one.

- `exclusive(path, purpose)`: a cross-process lock on a file. It is an OS lock
  (`msvcrt` on Windows, `fcntl` elsewhere), so it is released when the
  holding process exits: a crashed run never leaves a stale lock. A process
  that already holds the lock may take it again (nested calls do not
  deadlock). A run that has to wait says so on stderr once.
- `project_test_lock(root)`: one lock per project for anything that runs the
  project's tests or edits its sources for that: coverage runs and mutation.
  Two such runs on one project would delete each other's reports or test a
  mutant the other one wrote.
- `pip_lock(python)`: one lock per interpreter around `pip install`.
- `write_text_atomic`: readers see the old file or the new one, never half.
"""

from __future__ import annotations

import contextlib
import hashlib
import os
import sys
import tempfile
import time
from pathlib import Path

_HELD: dict[str, int] = {}
_REPLACE_TRIES = 50


def _try_lock(handle) -> bool:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        try:
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    import fcntl

    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        return False
    return True


def _unlock(handle) -> None:
    if os.name == "nt":
        import msvcrt

        handle.seek(0)
        with contextlib.suppress(OSError):
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        return
    import fcntl

    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _wait_for(handle, path: Path, purpose: str, poll: float) -> None:
    if _try_lock(handle):
        return
    print(f"Waiting for {purpose}: another run holds {path}.", file=sys.stderr, flush=True)
    while not _try_lock(handle):
        time.sleep(poll)


@contextlib.contextmanager
def exclusive(path: Path, purpose: str, poll: float = 0.5):
    key = os.path.normcase(str(Path(path).resolve()))
    if _HELD.get(key):
        _HELD[key] += 1
        try:
            yield
        finally:
            _HELD[key] -= 1
        return
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "a+b") as handle:
        _wait_for(handle, path, purpose, poll)
        _HELD[key] = 1
        try:
            yield
        finally:
            _HELD.pop(key, None)
            _unlock(handle)


def project_test_lock(root: Path):
    return exclusive(Path(root) / "target" / ".ubmode-tests.lock", f"the test runs of {root}")


def pip_lock(python: str):
    digest = hashlib.sha1(os.path.normcase(str(python)).encode("utf-8")).hexdigest()[:16]
    path = Path(tempfile.gettempdir()) / f"ubmode-pip-{digest}.lock"
    return exclusive(path, f"pip install into {python}")


def write_text_atomic(path: Path, text: str) -> None:
    """Write beside the target, then rename over it.

    On Windows the rename fails while another process has the target open
    without delete sharing; it is retried for about five seconds.
    """

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:  # same newlines as write_text
            stream.write(text)
        _replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise


def _replace(source: str, target: Path) -> None:
    for attempt in range(_REPLACE_TRIES):
        try:
            os.replace(source, target)
            return
        except PermissionError:
            if attempt == _REPLACE_TRIES - 1:
                raise
            time.sleep(0.1)
