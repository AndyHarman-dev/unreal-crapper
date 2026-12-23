from pathlib import Path

from crapper.cli import run
from crapper.discover import is_test_file, iter_source_files, language_of
from crapper.languages.cpp import definitions, functions_in_source
from crapper.runners import run_coverage


def _write(root: Path, relative: str, source: str = "") -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _unreal_module(root: Path, module: str = "Game") -> Path:
    _write(root, f"{module}.uproject", "{}")
    _write(root, f"Source/{module}/{module}.Build.cs", "")
    return root / "Source" / module


def _read(root: Path, relative: str):
    source = (root / relative).read_text(encoding="utf-8")
    return {f.name: f for f in functions_in_source(source, relative, str(root))}


HEADER = """\
#pragma once
#include "CoreMinimal.h"
#include "FooActor.generated.h"

DECLARE_DYNAMIC_MULTICAST_DELEGATE_TwoParams(FOnHit, AActor*, Who, float, Damage);

UCLASS(BlueprintType, meta = (DisplayName = "Foo"))
class GAME_API AFooActor : public AActor
{
    GENERATED_BODY()
public:
    AFooActor() = default;
    UPROPERTY(EditAnywhere, meta = (ClampMin = "0"))
    float Speed = 1.f;
    UFUNCTION(BlueprintCallable)
    FORCEINLINE bool IsFast() const { return Speed > 10.f && bReady; }
    virtual void Tick(float DeltaSeconds) override;
    virtual void Fire() PURE_VIRTUAL(AFooActor::Fire, );
};
"""

SOURCE = """\
#include "FooActor.h"
#include UE_INLINE_GENERATED_CPP_BY_NAME(FooActor)

DEFINE_LOG_CATEGORY_STATIC(LogFoo, Log, All);

void AFooActor::Tick(float DeltaSeconds)
{
    Super::Tick(DeltaSeconds);
    check(DeltaSeconds >= 0.f && DeltaSeconds < 1.f)
    UE_LOG(LogFoo, Verbose, TEXT("tick %f"), DeltaSeconds)
    if (!ensure(Owner != nullptr || bOrphan))
    {
        return;
    }
    for (AActor* Actor : Targets)
    {
        GetWorldTimerManager().SetTimer(Handle, [this, Actor]()
        {
            if (Actor) { Hit(Actor); }
        }, 1.f, false);
    }
}
"""


def test_an_unreal_header_and_source_give_module_and_class_namespaces(tmp_path):
    module = _unreal_module(tmp_path)
    _write(module, "Public/FooActor.h", HEADER)
    _write(module, "Private/FooActor.cpp", SOURCE)

    header = _read(tmp_path, "Source/Game/Public/FooActor.h")
    assert set(header) == {"IsFast"}  # `= default`, the override and PURE_VIRTUAL have no body
    assert header["IsFast"].namespace == "Game.AFooActor"
    assert header["IsFast"].complexity == 2
    assert header["IsFast"].start_line == 16
    assert header["IsFast"].language == "cpp"

    source = _read(tmp_path, "Source/Game/Private/FooActor.cpp")
    tick = source["Tick"]
    assert set(source) == {"Tick"}  # the timer lambda stays inside Tick
    assert tick.namespace == "Game.AFooActor"
    # 1 + if + range-for + the lambda's if. The && in check() and the || in
    # ensure() are asserts, not control flow.
    assert tick.complexity == 4
    assert (tick.start_line, tick.end_line) == (6, 22)
    # Spans index the text that was parsed, before the macro rewrite.
    parsed = (module / "Private/FooActor.cpp").read_text(encoding="utf-8").encode("utf-8")
    span = parsed[tick.start_byte : tick.end_byte]
    assert span.startswith(b"void AFooActor::Tick") and span.endswith(b"}")


def test_every_decision_kind_counts(tmp_path):
    _write(
        tmp_path,
        "lib/score.cpp",
        """\
int Score(int a, int b)
{
    if (a and b) { return 1; }
    else if (a or b) { return 2; }
    for (int i = 0; i < a; ++i) {}
    while (b) { --b; }
    do { ++a; } while (a < 3);
    switch (a) { case 1: break; case 2: break; default: break; }
    try { Risky(); } catch (...) {}
    return a > b ? a : b;
}
""",
    )
    # 1 + if, and + else-if, or + for + while + do + 3 labels + catch + ?:
    assert _read(tmp_path, "lib/score.cpp")["Score"].complexity == 13


def test_names_of_operators_destructors_templates_and_nested_namespaces(tmp_path):
    _write(
        tmp_path,
        "src/geo/shape.cpp",
        """\
namespace geo::detail {
namespace {
struct Box {
    ~Box() { Release(); }
    explicit operator bool() const { return Size > 0; }
};
}
template <typename T> T TGrid<T>::At(int i) const { return Cells[i]; }
bool operator==(const Box& L, const Box& R) { return L.Size == R.Size; }
int* Shape::Raw() { return Data; }
}
void Free() {}
""",
    )
    found = _read(tmp_path, "src/geo/shape.cpp")
    assert found["~Box"].namespace == "geo.shape.geo.detail.Box"
    assert found["operator bool"].namespace == "geo.shape.geo.detail.Box"
    assert found["At"].namespace == "geo.shape.geo.detail.TGrid"
    assert found["operator=="].namespace == "geo.shape.geo.detail"
    assert found["Raw"].namespace == "geo.shape.geo.detail.Shape"
    assert found["Free"].namespace == "geo.shape"


def test_a_local_class_inside_a_function_does_not_add_entries_or_complexity(tmp_path):
    _write(
        tmp_path,
        "local.cpp",
        "int Outer() {\n  struct L { int F() { if (x) return 1; return 0; } };\n  return 0;\n}\n",
    )
    found = _read(tmp_path, "local.cpp")
    assert set(found) == {"Outer"}
    assert found["Outer"].complexity == 1


def test_generic_cpp_keeps_unreal_looking_calls(tmp_path):
    """Outside an Unreal project `check` is an ordinary function, so its && counts."""

    _write(tmp_path, "app/main.cpp", "void Run(bool a, bool b) {\n  check(a && b);\n}\n")
    assert _read(tmp_path, "app/main.cpp")["Run"].complexity == 2


def test_cpp_no_coverage_says_the_measurement_was_skipped(tmp_path, capsys):
    _write(tmp_path, "Source/Example.cpp", "int Example() { return 1; }\n")
    assert run(["--root", str(tmp_path), "--no-coverage", "Source/Example.cpp"]) == 0
    assert "Coverage skipped (--no-coverage); complexity only, no CRAP score" in capsys.readouterr().err


def test_a_generated_banner_yields_nothing(tmp_path):
    _write(tmp_path, "gen.h", "// Generated by protoc. DO NOT EDIT.\nint F() { return 1; }\n")
    assert _read(tmp_path, "gen.h") == {}


def test_a_parse_error_inside_a_function_is_reported(tmp_path, capsys):
    _write(tmp_path, "bad.cpp", "void Broken() {\n  int x = ) ;\n}\n")
    found = _read(tmp_path, "bad.cpp")
    assert "Broken" in found
    assert "bad.cpp: C++ parse error inside Broken" in capsys.readouterr().err


def test_a_member_function_pointer_call_scores_without_a_parse_error(tmp_path, capsys):
    _write(
        tmp_path,
        "reader.cpp",
        "struct FReader {\n"
        "  bool Item(int X);\n"
        "  bool Sequence(const int* Items, int Count, bool (FReader::*Read)(int)) {\n"
        "    for (int I = 0; I < Count; ++I) {\n"
        "      if (!(this->*Read)(Items[I])) { return false; }\n"
        "    }\n"
        "    return true;\n"
        "  }\n"
        "};\n",
    )
    found = _read(tmp_path, "reader.cpp")
    assert found["Sequence"].complexity == 3  # 1 + for + if
    assert "parse error" not in capsys.readouterr().err


def test_discovery_skips_generated_files_build_output_and_tests(tmp_path):
    module = _unreal_module(tmp_path)
    kept = [
        _write(module, "Public/Foo.h"),
        _write(module, "Private/Foo.cpp"),
        _write(module, "Private/Foo.inl"),
    ]
    _write(module, "Public/Foo.generated.h")
    _write(module, "Private/Foo.gen.cpp")
    _write(tmp_path, "Intermediate/Build/Win64/UHT/Foo.gen.cpp")
    _write(tmp_path, "Intermediate/Build/Win64/Definitions.Game.h")
    _write(tmp_path, "Binaries/Win64/Stub.h")
    _write(tmp_path, "Plugins/Lib/Source/ThirdParty/zlib/zlib.h")
    _write(module, "Private/Tests/FooTests.cpp")
    _write(module, "Private/Foo.spec.cpp")
    _write(module, "Private/FooTest.cpp")
    _write(tmp_path, "Source/GameTests/Private/Helper.cpp")
    _write(module, "Private/Test/Helper.h")

    found = iter_source_files([tmp_path])
    assert found == sorted((p.resolve() for p in kept), key=lambda p: p.as_posix())
    assert language_of("Foo.hpp") == "cpp"
    assert language_of("Foo.generated.h") is None
    assert is_test_file("Source/GameTests/Private/Helper.cpp")
    assert not is_test_file("Source/Game/Private/Contest.cpp")
    assert not is_test_file("Source/Game/Private/AbilitySpec.cpp")


def test_coverage_warns_that_cpp_outside_unreal_has_no_runner(tmp_path, capsys):
    source = _write(tmp_path, "main.cpp", "int main() { return 0; }\n")
    assert run_coverage(tmp_path, [source], None) == 0
    assert "C++ outside an Unreal project has no built-in coverage runner" in capsys.readouterr().err


def test_cpp_rows_reach_the_snapshot_and_read_lcov(tmp_path):
    module = _unreal_module(tmp_path)
    _write(module, "Private/Gate.cpp", "bool Open(bool a)\n{\n    return a;\n}\n")
    lcov = tmp_path / "target" / "coverage" / "cpp" / "lcov.info"
    lcov.parent.mkdir(parents=True)
    lcov.write_text(
        "SF:Source/Game/Private/Gate.cpp\nDA:1,1\nDA:3,1\nDA:4,1\nend_of_record\n",
        encoding="utf-8",
    )
    assert run(["--root", str(tmp_path), "--use-existing-coverage"]) == 0
    text = (tmp_path / ".metrics" / "crap.edn").read_text(encoding="utf-8")
    assert ':namespace "Game"' in text and ':name "Open"' in text
    assert ":coverage 100.0" in text


def test_on_scope_exit_parses_and_its_block_counts_in_the_function(tmp_path, capsys):
    module = _unreal_module(tmp_path)
    _write(
        module,
        "Private/Task.cpp",
        "void UTask::Activate()\n{\n    bool bOk = false;\n    ON_SCOPE_EXIT\n    {\n"
        "        if (!bOk) { EndTask(); }\n    };\n    bOk = Run();\n}\n",
    )
    found = _read(tmp_path, "Source/Game/Private/Task.cpp")
    assert found["Activate"].complexity == 2
    assert "parse error" not in capsys.readouterr().err


DIAG = (
    '#define MY_DIAG TEXT("[Diag] ")\n'
    "void USave::Capture()\n{\n"
    '    UE_LOG(LogSave, Warning, MY_DIAG TEXT("refused: "\n'
    '        "not ready %s"), *Name);\n'
    "    if (bReady) { Write(); }\n}\n"
)


def test_a_project_macro_listed_in_the_config_stops_the_parse_error(tmp_path, capsys):
    from crapper.ubconfig import find_config, load_macros

    module = _unreal_module(tmp_path)
    _write(module, "Private/Save.cpp", DIAG)
    find_config.cache_clear()
    load_macros.cache_clear()
    _read(tmp_path, "Source/Game/Private/Save.cpp")
    warning = capsys.readouterr().err
    assert "parse error inside Capture (line 4)" in warning
    assert ".ubmode/unreal.toml" in warning

    _write(tmp_path, ".ubmode/unreal.toml", '[macros]\nerase = ["MY_DIAG"]\n')
    find_config.cache_clear()
    found = _read(tmp_path, "Source/Game/Private/Save.cpp")
    assert "parse error" not in capsys.readouterr().err
    assert found["Capture"].complexity == 2


def test_definitions_carry_the_node_and_the_profile(tmp_path):
    _unreal_module(tmp_path)
    source = "void AFoo::Bar()\n{\n    check(true);\n}\n"
    path = _write(tmp_path, "Source/Game/Foo.cpp", source)
    (found,) = definitions(source, path.as_posix(), tmp_path.as_posix())
    assert found.function.name == "Bar"
    assert found.profile == "unreal"
    assert found.node.type == "function_definition"
    assert found.data[found.node.start_byte : found.node.end_byte].startswith(b"void AFoo::Bar()")
    assert found.error_line is None and not found.first_branch


ELSE_IF_IN_BRANCH = """\
void UAnim::Init()
{
    if (Data)
    {
        Bind();
    }
#if !(UE_BUILD_SHIPPING || UE_BUILD_TEST)
    else if (Debug.All || Debug.System)
    {
        Report();
    }
#endif
}
"""


def test_definitions_take_the_first_branch_twin_quietly(tmp_path, capsys):
    path = _write(tmp_path, "Foo.cpp", ELSE_IF_IN_BRANCH)
    (found,) = definitions(ELSE_IF_IN_BRANCH, path.as_posix(), tmp_path.as_posix())
    assert found.first_branch and found.error_line is None
    assert capsys.readouterr().err == ""
