"""Find source files and decide which language each one is written in."""

import os
from pathlib import Path

from crapper import unreal

EXTENSIONS = {
    ".clj": "clojure",
    ".cljc": "clojure",
    ".cljs": "clojure",
    ".bb": "clojure",
    ".java": "java",
    ".go": "go",
    ".ts": "typescript",
    ".tsx": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".js": "typescript",
    ".jsx": "typescript",
    ".mjs": "typescript",
    ".cjs": "typescript",
    ".rs": "rust",
    ".py": "python",
    ".swift": "swift",
    ".cpp": "cpp",
    ".cc": "cpp",
    ".cxx": "cpp",
    ".h": "cpp",
    ".hh": "cpp",
    ".hpp": "cpp",
    ".hxx": "cpp",
    ".inl": "cpp",
}

SKIP_DIRS = unreal.SKIP_DIRS | {
    ".git",
    ".hg",
    ".svn",
    ".idea",
    ".venv",
    "venv",
    "node_modules",
    "vendor",
    "target",
    "dist",
    "build",
    "out",
    "coverage",
    ".metrics",
    "testdata",
    "__pycache__",
    ".clj-kondo",
    ".build",
    ".swiftpm",
    "DerivedData",
}

TEST_DIRS = {"test", "tests", "spec", "specs", "__tests__"}

GO_TEST_SUFFIX = "_test.go"
CLOJURE_TEST_SUFFIXES = ("_test.clj", "_test.cljc", "_test.cljs", "_test.bb")
JS_TEST_SUFFIXES = (
    ".test.ts",
    ".spec.ts",
    ".test.tsx",
    ".spec.tsx",
    ".test.mts",
    ".spec.mts",
    ".test.cts",
    ".spec.cts",
    ".test.js",
    ".spec.js",
    ".test.jsx",
    ".spec.jsx",
    ".test.mjs",
    ".spec.mjs",
    ".test.cjs",
    ".spec.cjs",
)


def language_of(path: str | Path) -> str | None:
    file_path = Path(path)
    name = file_path.name
    if name.endswith(".d.ts") or unreal.is_generated_name(file_path):
        return None
    return EXTENSIONS.get(file_path.suffix)


CPP_TEST_SUFFIXES = (".spec.cpp", "Test.cpp", "Tests.cpp")


def _cpp_test(file_path: Path) -> bool:
    """`*.spec.cpp`, `*Test(s).cpp`, or anything under `Test/`, `Tests/` or a `*Tests` module."""

    if EXTENSIONS.get(file_path.suffix) != "cpp":
        return False
    if file_path.name.endswith(CPP_TEST_SUFFIXES):
        return True
    return any(part == "Test" or part.endswith("Tests") for part in file_path.parent.parts)


def _swift_test(file_path: Path) -> bool:
    """XCTest and Swift Testing keep tests in `Tests/` or a `*Tests` target."""

    if file_path.suffix != ".swift":
        return False
    if file_path.name.endswith("Tests.swift"):
        return True
    return any(part.endswith("Tests") for part in file_path.parts)


def _target_test(file_path: Path) -> bool:
    """Languages whose tests live in a `*Tests` target or module: Swift and C++."""

    return _swift_test(file_path) or _cpp_test(file_path)


def is_test_file(path: str | Path) -> bool:
    file_path = Path(path)
    name = file_path.name
    if name.endswith(GO_TEST_SUFFIX):
        return True
    if name.endswith(CLOJURE_TEST_SUFFIXES):
        return True
    if name.endswith(JS_TEST_SUFFIXES):
        return True
    if name == "conftest.py":
        return True
    if name.endswith("_test.py") or (name.startswith("test_") and name.endswith(".py")):
        return True
    if _target_test(file_path):
        return True
    return any(part in TEST_DIRS for part in file_path.parts)


def _walk(root: Path) -> list[Path]:
    if not root.exists():
        return []
    if root.is_file():
        return [root]
    found: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [
            name for name in dirnames if name not in SKIP_DIRS and name not in TEST_DIRS
        ]
        for name in filenames:
            path = Path(dirpath) / name
            if language_of(path) is None or is_test_file(path):
                continue
            found.append(path)
    return found


def iter_source_files(roots: list[Path]) -> list[Path]:
    files: set[Path] = set()
    for root in roots:
        for path in _walk(root):
            files.add(path.resolve())
    return sorted(files, key=lambda path: path.as_posix())
