"""Offset-preserving macro rewrite for C++ and Unreal Engine sources.

Every fixture is synthetic UE-style code. A rewrite must keep the UTF-8 byte
length and every newline, so lines and byte spans still point at the original.
"""

from crapper.languages.cpp_preprocess import GENERIC, UNREAL, preprocess, rules_for
from crapper.languages.treesitter import descendants, parse


def _errors(text: str) -> int:
    _data, tree = parse(text, "cpp")
    return sum(1 for node in descendants(tree.root_node) if node.type == "ERROR" or node.is_missing)


def _types(text: str) -> list[str]:
    _data, tree = parse(text, "cpp")
    return [node.type for node in descendants(tree.root_node)]


def _same_shape(before: str, after: str) -> None:
    assert len(after.encode("utf-8")) == len(before.encode("utf-8"))
    assert [i for i, c in enumerate(before.encode()) if c == 10] == [
        i for i, c in enumerate(after.encode()) if c == 10
    ]


HEADER = """#pragma once
#include "CoreMinimal.h"
#include "Thing.generated.h"

DECLARE_DYNAMIC_MULTICAST_DELEGATE_FiveParams(FOnHit, int32, A, float, B, FString, C, bool, D, FName, E);

UCLASS(BlueprintType, meta = (DisplayName = "Thing (actor)"))
class GAME_API AThing : public AActor
{
    GENERATED_BODY()

public:
    DECLARE_MULTICAST_DELEGATE_OneParam(FOnReady, int32);

    UPROPERTY(EditAnywhere, BlueprintReadWrite, Category = "Thing",
        meta = (ClampMin = "0", ToolTip = "Radius in cm"))
    float Radius = 10.f;

    UFUNCTION(BlueprintCallable)
    int32 Score(int32 Value) const { return Value > 0 ? Value : 0; }
};
"""


def test_an_unreal_header_parses_cleanly_after_rewrite():
    assert _errors(HEADER) > 0
    result = preprocess(HEADER, UNREAL)
    _same_shape(HEADER, result.text)
    assert _errors(result.text) == 0
    assert "function_definition" in _types(result.text)
    assert "class_specifier" in _types(result.text)


def test_rewrites_are_reported_by_name_and_line():
    result = preprocess(HEADER, UNREAL)
    seen = {(rewrite.name, rewrite.line, rewrite.action) for rewrite in result.rewrites}
    assert ("UCLASS", 7, "erase") in seen
    assert ("GAME_API", 8, "erase") in seen
    assert ("DECLARE_DYNAMIC_MULTICAST_DELEGATE_FiveParams", 5, "stub") in seen
    assert ("include-generated", 3, "directive") in seen
    assert ("UPROPERTY", 15, "erase") in seen


def test_multibyte_text_inside_a_macro_keeps_the_byte_length():
    source = 'UPROPERTY(meta = (ToolTip = "Радиус — см"))\nfloat Radius;\n'
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert result.text.strip() == "float Radius;"


def test_comments_and_strings_are_left_alone():
    source = (
        "// UPROPERTY(EditAnywhere)\n"
        "/* UFUNCTION() */\n"
        'const char* Name = "UPROPERTY(x)";\n'
        "UPROPERTY(meta = (ToolTip = \"a ) b\"))\n"
        "int32 Count;\n"
    )
    result = preprocess(source, UNREAL)
    lines = result.text.splitlines()
    assert lines[0] == "// UPROPERTY(EditAnywhere)"
    assert lines[1] == "/* UFUNCTION() */"
    assert lines[2] == 'const char* Name = "UPROPERTY(x)";'
    assert lines[3].strip() == ""
    assert lines[4] == "int32 Count;"


def test_parenthesized_member_pointer_call_parses_without_shifting_source():
    source = (
        'struct Reader {\r\n'
        '    template <class T> bool Read(T& Out, bool (Reader::*Callback)(T&)) {\r\n'
        '        // café ->*\r\n'
        '        const char* Syntax = R"(this->*Callback)";\r\n'
        '        if (!(this ->* /* callback */ Callback)(Out)) { return false; }\r\n'
        '        return true;\r\n'
        '    }\r\n'
        '};\r\n'
        'struct Proxy { int operator->*(int Key) { return Key; } };\r\n'
    )
    result = preprocess(source, GENERIC)
    _same_shape(source, result.text)
    assert _errors(result.text) == 0
    assert 'if (!(this  .* /* callback */ Callback)(Out))' in result.text
    assert result.text.replace('this  .* /*', 'this ->* /*') == source
    (rewrite,) = result.rewrites
    assert source.encode('utf-8')[rewrite.start_byte:rewrite.end_byte] == b'->*'


def test_pointer_to_member_expressions_other_than_the_call_keep_their_grouping():
    source = 'int Read(Field* Ptr, int Field::*Member) { return (*Ptr)->*Member; }\n'
    result = preprocess(source, GENERIC)
    assert result.text == source
    assert not result.rewrites


def test_an_unbalanced_macro_is_left_as_written():
    source = "UPROPERTY(EditAnywhere\nint32 Count;\n"
    result = preprocess(source, UNREAL)
    assert result.text == source
    assert result.rewrites == []


def test_inline_generated_include_is_blanked():
    source = '#include "Thing.h"\n#include UE_INLINE_GENERATED_CPP_BY_NAME(Thing)\nvoid F() {}\n'
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert result.text.splitlines()[0] == '#include "Thing.h"'
    assert result.text.splitlines()[1].strip() == ""
    assert _errors(result.text) == 0


def test_module_log_stat_and_tag_macros_become_empty_declarations():
    source = (
        "DEFINE_LOG_CATEGORY_STATIC(LogThing, Log, All);\n"
        "DECLARE_CYCLE_STAT(TEXT(\"Tick\"), STAT_Tick, STATGROUP_Game);\n"
        "UE_DEFINE_GAMEPLAY_TAG_COMMENT(TAG_State_Dead, \"State.Dead\", \"Dead (final)\");\n"
        "IMPLEMENT_PRIMARY_GAME_MODULE(FDefaultGameModuleImpl, Game, \"Game\");\n"
        "int32 Twice(int32 X) { return X * 2; }\n"
    )
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert _errors(result.text) == 0
    assert "function_definition" in _types(result.text)


def test_optimization_and_pragma_words_are_erased():
    source = (
        "PRAGMA_DISABLE_DEPRECATION_WARNINGS\n"
        "UE_DISABLE_OPTIMIZATION\n"
        "void F() { int X = 1; }\n"
        "UE_ENABLE_OPTIMIZATION\n"
        "BEGIN_SLATE_FUNCTION_BUILD_OPTIMIZATION\n"
        "void G() {}\n"
        "END_SLATE_FUNCTION_BUILD_OPTIMIZATION\n"
        "PRAGMA_ENABLE_DEPRECATION_WARNINGS\n"
    )
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert _errors(result.text) == 0
    assert _types(result.text).count("function_definition") == 2


def test_an_automation_spec_becomes_a_class_with_out_of_line_methods():
    source = (
        'BEGIN_DEFINE_SPEC(FThingSpec, "Game.Thing", EAutomationTestFlags::EditorContext | EAutomationTestFlags::ProductFilter)\n'
        "    int32 Value = 0;\n"
        "END_DEFINE_SPEC(FThingSpec)\n"
        "\n"
        "void FThingSpec::Define()\n"
        "{\n"
        '    Describe("Score", [this]() { It("is positive", [this]() { TestTrue("ok", Value >= 0); }); });\n'
        "}\n"
    )
    assert _errors(source) > 0
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert result.text.splitlines()[0].startswith("class FThingSpec {")
    assert result.text.splitlines()[2].startswith("};")
    assert _errors(result.text) == 0
    assert "function_definition" in _types(result.text)


def test_a_simple_automation_test_declaration_becomes_empty():
    source = (
        'IMPLEMENT_SIMPLE_AUTOMATION_TEST(FThingTest, "Game.Thing.Simple",\n'
        "    EAutomationTestFlags::EditorContext | EAutomationTestFlags::EngineFilter)\n"
        "bool FThingTest::RunTest(const FString& Parameters) { return true; }\n"
    )
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert _errors(result.text) == 0
    assert "function_definition" in _types(result.text)


def test_the_generic_profile_only_erases_export_macros():
    source = "class CORE_API FThing { UPROPERTY() int X; };\n"
    result = preprocess(source, GENERIC)
    assert "CORE_API" not in result.text
    assert "UPROPERTY()" in result.text
    assert {rewrite.name for rewrite in result.rewrites} == {"CORE_API"}


def test_a_project_can_add_its_own_macros():
    source = "MY_REGISTER(Thing, 3);\nMY_TAG(Thing) int32 Value;\n"
    rules = rules_for("unreal", erase=["MY_TAG"], stub=["MY_REGISTER"])
    result = preprocess(source, rules)
    _same_shape(source, result.text)
    assert result.text.splitlines()[0].startswith(";")
    assert result.text.splitlines()[1].strip() == "int32 Value;"
    assert _errors(result.text) == 0


def test_a_macro_name_inside_a_longer_identifier_is_not_matched():
    source = "int32 MyUPROPERTYCount = 0;\nvoid UCLASSHelper() {}\n"
    result = preprocess(source, UNREAL)
    assert result.text == source


def test_statement_macros_without_a_semicolon_become_empty_statements():
    source = (
        "void F(UObject* Thing)\n"
        "{\n"
        "    check(Thing)\n"
        '    UE_LOG(LogTemp, Warning, TEXT("no semicolon"))\n'
        "    if (!Thing) { checkf(false, TEXT(\"bad\")) return; }\n"
        '    UE_LOG(LogTemp, Log, TEXT("kept"));\n'
        "    if (!ensure(Thing)) { return; }\n"
        "}\n"
    )
    assert _errors(source) > 0
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert _errors(result.text) == 0
    lines = result.text.splitlines()
    assert lines[2].strip() == ";"
    assert lines[3].strip() == ";"
    assert "UE_LOG(LogTemp, Log," in lines[5]
    assert "ensure(Thing)" in lines[6]


def test_text_macro_unwraps_so_adjacent_literals_concatenate():
    source = (
        "void F()\n"
        "{\n"
        '    const FString Message = FString::Printf(TEXT("a=%d ") TEXT("b=%d"), 1, 2);\n'
        "}\n"
    )
    assert _errors(source) > 0
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert _errors(result.text) == 0
    assert '"a=%d "' in result.text and "TEXT" not in result.text


def test_slate_argument_blocks_parse():
    source = (
        "class SThing : public SCompoundWidget\n"
        "{\n"
        "public:\n"
        "    SLATE_BEGIN_ARGS(SThing)\n"
        "        : _Scale(1.f)\n"
        "    {}\n"
        "        SLATE_DEFAULT_SLOT(FArguments, Content)\n"
        "        SLATE_ARGUMENT(float, Scale)\n"
        "        SLATE_ATTRIBUTE(FLinearColor, Color)\n"
        "        SLATE_EVENT(FOnClicked, OnClicked)\n"
        "    SLATE_END_ARGS()\n"
        "\n"
        "    void Construct(const FArguments& InArgs) { Scale = InArgs._Scale; }\n"
        "};\n"
    )
    assert _errors(source) > 0
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert _errors(result.text) == 0
    assert "function_definition" in _types(result.text)


def test_engine_declaration_macros_inside_bodies_become_empty():
    source = (
        "struct FEvaluator\n"
        "{\n"
        "    UE_DECLARE_CAMERA_NODE_EVALUATOR(, FEvaluator)\n"
        "    void Run()\n"
        "    {\n"
        "        DECLARE_SCOPE_HIERARCHICAL_COUNTER_ANIMNODE(Run)\n"
        "        int32 X = 1;\n"
        "    }\n"
        "};\n"
    )
    assert _errors(source) > 0
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert _errors(result.text) == 0


def test_pure_virtual_becomes_a_pure_specifier():
    source = (
        "class FBase\n"
        "{\n"
        "    virtual bool Build(FString& Out) const PURE_VIRTUAL(FBase::Build, return false;);\n"
        "};\n"
    )
    assert _errors(source) > 0
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert _errors(result.text) == 0
    assert "=0" in result.text
    assert "function_definition" not in _types(result.text)


def test_a_raw_string_inside_macro_parentheses_is_skipped():
    source = 'UPROPERTY(meta = (Tip = R"(a")b)"))\nint32 X = 1;\n'
    assert _errors(source) > 0
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert result.text.splitlines()[1] == "int32 X = 1;"
    assert _errors(result.text) == 0


def test_an_unterminated_literal_does_not_eat_the_newline():
    source = '#if 0\n  don\'t do this\n#include "Foo.generated.h"\n#endif\nint32 X = 1;\n'
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert result.text.splitlines()[2].strip() == ""


def test_a_byte_order_mark_does_not_hide_the_first_directive():
    source = '﻿#include "Foo.generated.h"\nint32 X = 1;\n'
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert result.text.splitlines()[0].strip() == ""


def test_a_block_comment_that_opens_in_a_directive_extends_it():
    source = '#define NOTE /* a note\nUPROPERTY(EditAnywhere) */\nint32 X = 1;\n'
    result = preprocess(source, UNREAL)
    _same_shape(source, result.text)
    assert "UPROPERTY" in result.text
    assert _errors(result.text) == 0


def test_line_numbers_stay_correct_deep_in_a_large_file():
    body = "".join(f"int32 F{i}() {{ return {i}; }}\n" for i in range(2000))
    source = body + 'UPROPERTY()\nint32 Late = 1;\n'
    result = preprocess(source, UNREAL)
    late = [r for r in result.rewrites if r.name == "UPROPERTY"]
    assert late and late[0].line == 2001


SCOPE_EXIT = """void F(bool bA)
{
    ON_SCOPE_EXIT
    {
        if (bA) { Reset(); }
    };
    ON_SCOPE_EXIT { Done(); };
}
"""


def test_on_scope_exit_becomes_a_lambda_that_parses():
    out = preprocess(SCOPE_EXIT, UNREAL)
    _same_shape(SCOPE_EXIT, out.text)
    assert _errors(SCOPE_EXIT) > 0
    assert _errors(out.text) == 0
    assert "auto _=[&]()" in out.text
    assert [(r.name, r.action, r.line) for r in out.rewrites] == [
        ("ON_SCOPE_EXIT", "rewrite", 3),
        ("ON_SCOPE_EXIT", "rewrite", 7),
    ]


def test_generic_rules_do_not_know_unreal_scope_guards():
    assert preprocess(SCOPE_EXIT, GENERIC).text == SCOPE_EXIT


def test_a_project_rewrite_replaces_the_name_and_keeps_the_rest():
    source = "void F()\n{\n    MY_GUARD { Done(); };\n}\n"
    # A short name cannot hold `auto _=[&]()`; a bare lambda statement fits.
    rules = rules_for("generic", rewrite={"MY_GUARD": "[&]()"})
    out = preprocess(source, rules)
    _same_shape(source, out.text)
    assert "[&]()    { Done(); };" in out.text
    assert _errors(out.text) == 0


def test_a_rewrite_longer_than_the_name_is_rejected():
    try:
        rules_for("unreal", rewrite={"GUARD": "auto _=[&]()"})
    except ValueError as exc:
        assert "GUARD" in str(exc)
    else:
        raise AssertionError("a replacement longer than the name must be rejected")


def test_keep_switches_a_built_in_rule_off():
    source = "UPROPERTY(EditAnywhere)\nfloat Speed;\nON_SCOPE_EXIT { };\n"
    out = preprocess(source, rules_for("unreal", keep=["UPROPERTY", "ON_SCOPE_EXIT"]))
    assert out.text == source
    assert out.rewrites == []


def test_a_project_name_beats_a_built_in_pattern():
    """DECLARE_* is a built-in stub pattern; a project that erases one of them wins."""

    source = "DECLARE_THING(X)\nint A;\n"
    out = preprocess(source, rules_for("unreal", erase=["DECLARE_THING"]))
    assert [(r.name, r.action) for r in out.rewrites] == [("DECLARE_THING", "erase")]
    assert ";" not in out.text.splitlines()[0]


def test_a_string_prefix_macro_is_erased_when_the_project_names_it():
    source = (
        'void F()\n{\n    UE_LOG(LogX, Warning,\n        MY_DIAG TEXT("a "\n'
        '                "b %s"), *Name);\n}\n'
    )
    assert _errors(preprocess(source, UNREAL).text) > 0
    out = preprocess(source, rules_for("unreal", erase=["MY_DIAG"]))
    _same_shape(source, out.text)
    assert _errors(out.text) == 0
