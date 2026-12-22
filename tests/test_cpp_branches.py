"""The first-branch view of `#if` groups, and the reader's fallback to it."""

from pathlib import Path

from crapper.languages.cpp import functions_in_source
from crapper.languages.cpp_preprocess import GENERIC, preprocess


def _first(source: str) -> str:
    out = preprocess(source, GENERIC, first_branch=True).text
    assert len(out.encode("utf-8")) == len(source.encode("utf-8"))
    assert [i for i, c in enumerate(out) if c == "\n"] == [i for i, c in enumerate(source) if c == "\n"]
    return out


def _words(text: str) -> list[str]:
    return text.split()


def test_the_first_branch_stays_and_the_rest_and_directives_go():
    source = "#if WITH_EDITOR\nint A;\n#elif X\nint B;\n#else\nint C;\n#endif\nint D;\n"
    assert _words(_first(source)) == ["int", "A;", "int", "D;"]


def test_if_zero_keeps_the_next_branch():
    source = "#if 0\nint A;\n#elif 0 // off\nint B;\n#else\nint C;\n#endif\n"
    assert _words(_first(source)) == ["int", "C;"]


def test_a_group_inside_a_dropped_branch_is_dropped_whole():
    source = "#ifdef A\nint X;\n#else\n#ifdef B\nint Y;\n#else\nint Z;\n#endif\n#endif\n"
    assert _words(_first(source)) == ["int", "X;"]


def test_an_unclosed_if_and_a_stray_endif_do_not_break_the_walk():
    assert _words(_first("#endif\nint A;\n#if 0\nint B;\n")) == ["int", "A;"]


def test_a_directive_inside_a_comment_is_not_a_directive():
    source = "/*\n#if 0\n*/\nint A;\n"
    assert _first(source) == source


def test_without_the_flag_every_branch_stays():
    source = "#if 0\nint A;\n#else\nint B;\n#endif\n"
    assert preprocess(source, GENERIC).text == source


ELSE_IF = """\
void UAnim::NativeInitializeAnimation()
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

int UAnim::Clean(bool bA)
{
#if WITH_EDITOR
    if (bA) { return 1; }
#else
    if (!bA) { return 2; }
#endif
    return 0;
}
"""

LAMBDA_HEAD = """\
void UNotify::Notify(bool bOverride)
{
    if (bOverride)
    {
#if UE_VERSION_OLDER_THAN(5, 8, 0)
        Params.CustomPreSpawnInitalization = [this](AActor* Actor)
#else
        Params.CustomPreSpawnInitialization = [this](AActor* Actor)
#endif
        {
            if (Actor) { Apply(Actor); }
        };
    }
}
"""


def _read(tmp_path: Path, name: str, source: str):
    (tmp_path / name).write_text(source, encoding="utf-8")
    return {f.name: f for f in functions_in_source(source, name, str(tmp_path))}


def test_an_else_if_that_only_exists_inside_an_if_block_parses_with_the_first_branch(tmp_path, capsys):
    found = _read(tmp_path, "anim.cpp", ELSE_IF)
    err = capsys.readouterr().err
    # 1 + if + else-if + || from the first-branch view.
    assert found["NativeInitializeAnimation"].complexity == 4
    assert (found["NativeInitializeAnimation"].start_line, found["NativeInitializeAnimation"].end_line) == (1, 13)
    # Clean already, so both branches still count: 1 + if + if.
    assert found["Clean"].complexity == 3
    assert "scored NativeInitializeAnimation with the first branch of each #if" in err
    assert "parse error" not in err


def test_two_alternative_heads_of_one_lambda_parse_with_the_first_branch(tmp_path, capsys):
    found = _read(tmp_path, "notify.cpp", LAMBDA_HEAD)
    assert found["Notify"].complexity == 3  # 1 + if + the lambda's if
    assert "parse error" not in capsys.readouterr().err
