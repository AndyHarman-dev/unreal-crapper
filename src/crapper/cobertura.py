"""Cobertura XML coverage, and the startup subtraction for Unreal editor runs.

Any `*.cobertura.xml` under `target/coverage/` is read: OpenCppCoverage,
gcovr and others write this format. Paths are matched by suffix, because
OpenCppCoverage drops the drive letter (`ng\\Game\\Source\\X.cpp` under a
`<source>W:</source>`).

Unreal: the editor runs a lot of project code while it starts (module
startup, gameplay tags, class default objects), so a test run's report
credits that code to the tests. The runner therefore also records a run that
starts the editor and runs no test, `startup.cobertura.xml`, next to
`tests.cobertura.xml`. OpenCppCoverage only knows whether a line ran (hits are
0 or 1), so a line both runs hit cannot be credited to either. Such lines are
left out of the count; a function is scored on the lines startup never ran.
A function that startup runs completely has no line left and scores 0%.
"""

from __future__ import annotations

import xml.etree.ElementTree as ET
from pathlib import Path

from crapper.coverage import FileCoverage

TESTS_REPORT = "tests.cobertura.xml"
STARTUP_REPORT = "startup.cobertura.xml"


def parse_cobertura(text: str) -> dict[str, dict[int, int]]:
    """`filename -> {line: hits}`. Classes that share a file are merged."""

    found: dict[str, dict[int, int]] = {}
    root = ET.fromstring(text)
    for node in root.iter("class"):
        filename = node.get("filename")
        if not filename:
            continue
        lines = found.setdefault(filename, {})
        for line in node.iter("line"):
            number = int(line.get("number", "0"))
            lines[number] = max(lines.get(number, 0), int(line.get("hits", "0")))
    return found


def as_line_coverage(hits: dict[str, dict[int, int]]) -> dict[str, FileCoverage]:
    """Plain Cobertura: a line is covered when it ran."""

    out: dict[str, FileCoverage] = {}
    for filename, lines in hits.items():
        record = out[filename] = FileCoverage()
        for number, count in lines.items():
            record[number] = (1 if count > 0 else 0, 1)
    return out


def subtract_startup(
    tests: dict[str, dict[int, int]], startup: dict[str, dict[int, int]]
) -> dict[str, FileCoverage]:
    """Lines the startup run hit are left out; the rest count as in the test run."""

    out: dict[str, FileCoverage] = {}
    for filename, lines in tests.items():
        started = startup.get(filename, {})
        record = out[filename] = FileCoverage()
        for number, count in lines.items():
            if started.get(number, 0) > 0:
                continue
            record[number] = (1 if count > 0 else 0, 1)
    return out


def _read_report(path: Path) -> dict[str, dict[int, int]]:
    return parse_cobertura(path.read_text(encoding="utf-8", errors="replace"))


def _report_coverage(path: Path) -> dict[str, FileCoverage]:
    if path.name == TESTS_REPORT and (path.parent / STARTUP_REPORT).is_file():
        return subtract_startup(_read_report(path), _read_report(path.parent / STARTUP_REPORT))
    return as_line_coverage(_read_report(path))


def load_cobertura(root: Path) -> dict[str, FileCoverage]:
    """Every Cobertura report under `target/coverage/`, except the startup baselines."""

    merged: dict[str, FileCoverage] = {}
    for path in sorted((Path(root) / "target" / "coverage").glob("**/*.cobertura.xml")):
        if path.name == STARTUP_REPORT:
            continue
        merged.update(_report_coverage(path))
    return merged
