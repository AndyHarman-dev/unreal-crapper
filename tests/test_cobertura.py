from pathlib import Path

from crapper.cli import run
from crapper.cobertura import load_cobertura, parse_cobertura, subtract_startup


def _report(lines_by_file: dict[str, dict[int, int]]) -> str:
    classes = []
    for filename, lines in lines_by_file.items():
        rows = "".join(f'<line number="{n}" hits="{h}"/>' for n, h in lines.items())
        classes.append(f'<class name="x" filename="{filename}"><methods/><lines>{rows}</lines></class>')
    return (
        '<?xml version="1.0" encoding="utf-8"?><coverage><sources><source>W:</source></sources>'
        f'<packages><package name="p"><classes>{"".join(classes)}</classes></package></packages></coverage>'
    )


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_classes_of_one_file_merge_and_a_hit_wins():
    text = _report({"a\\X.cpp": {1: 0, 2: 1}}).replace(
        "</classes>", '<class name="y" filename="a\\X.cpp"><lines><line number="1" hits="1"/></lines></class></classes>'
    )
    assert parse_cobertura(text) == {"a\\X.cpp": {1: 1, 2: 1}}


def test_lines_startup_ran_are_left_out():
    tests = {"X.cpp": {1: 1, 2: 1, 3: 1, 4: 0}}
    startup = {"X.cpp": {1: 1, 2: 1, 4: 0}}
    record = subtract_startup(tests, startup)["X.cpp"]
    assert dict(record) == {3: (1, 1), 4: (0, 1)}


def test_tests_report_is_subtracted_and_startup_alone_is_not_read(tmp_path):
    out = tmp_path / "target" / "coverage" / "cpp"
    _write(out / "tests.cobertura.xml", _report({"G\\A.cpp": {1: 1, 2: 1}}))
    _write(out / "startup.cobertura.xml", _report({"G\\A.cpp": {1: 1}, "G\\Only.cpp": {5: 1}}))
    _write(tmp_path / "target" / "coverage" / "other" / "gcovr.cobertura.xml", _report({"B.cpp": {3: 1}}))
    found = load_cobertura(tmp_path)
    assert dict(found["G\\A.cpp"]) == {2: (1, 1)}
    assert dict(found["B.cpp"]) == {3: (1, 1)}
    assert "G\\Only.cpp" not in found


def test_a_function_is_scored_on_the_lines_startup_did_not_run(tmp_path):
    """OpenCppCoverage drops the drive letter; the path still matches by suffix."""

    (tmp_path / "Game.uproject").write_text("{}", encoding="utf-8")
    _write(tmp_path / "Source" / "Game" / "Game.Build.cs", "")
    _write(
        tmp_path / "Source" / "Game" / "Private" / "Gate.cpp",
        "bool Open(bool a)\n{\n    Init();\n    if (a)\n        return true;\n    return false;\n}\n",
    )
    reported = "ng\\Game\\Source\\Game\\Private\\Gate.cpp"
    out = tmp_path / "target" / "coverage" / "cpp"
    _write(out / "tests.cobertura.xml", _report({reported: {1: 1, 3: 1, 4: 1, 5: 0, 6: 1}}))
    _write(out / "startup.cobertura.xml", _report({reported: {1: 1, 3: 1}}))
    assert run(["--root", str(tmp_path), "--use-existing-coverage"]) == 0
    text = (tmp_path / ".metrics" / "crap.edn").read_text(encoding="utf-8")
    # Lines 4 and 6 ran in the tests only, line 5 did not run: 2 of 3.
    assert ':name "Open"' in text and ":coverage 66.6667" in text
