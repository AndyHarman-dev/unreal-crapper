"""Offset-preserving macro rewrite for C++ and Unreal Engine sources.

tree-sitter-cpp does not expand macros, and Unreal code is full of them:
`UCLASS(...)`, `UPROPERTY(...)`, `GAME_API`, `DECLARE_*_DELEGATE*(...)`,
`BEGIN_DEFINE_SPEC(...)`. Left alone they turn most headers into ERROR nodes.

`preprocess` rewrites the macros a rule set names:

- erase      `NAME(...)` or a bare `NAME` becomes spaces
- stub       `NAME(...)` becomes `;` and spaces, an empty declaration
- spec       `BEGIN_DEFINE_SPEC(Name, ...)` becomes `class Name {`, and
             `END_DEFINE_SPEC(Name)` becomes `};`
- directive  `#include "X.generated.h"` and
             `#include UE_INLINE_GENERATED_CPP_BY_NAME(X)` become spaces
- rewrite    the name `NAME` becomes given text no longer than it:
             `ON_SCOPE_EXIT {...};` becomes `auto _=[&]() {...};`

For parsing `(receiver->*member)(...)` with a named receiver and member,
`->*` becomes ` .*`. Tree-sitter-cpp supports the dot-star form; the rewrite
is limited to this call shape so it cannot change the grouping of operands.

Every rewrite keeps the UTF-8 byte length and every `\\n` and `\\r`, so a line
number or byte span in the rewritten text points at the same place in the
original file. Comments, string and character literals, raw strings and other
preprocessor directives are never rewritten. A macro whose parentheses do not
close is left as written.

Two rule sets ship: `GENERIC` (export macros only, for any C++ project) and
`UNREAL` (generic plus the engine's own macros). A project adds its own
macro names, or switches a built-in rule off, through
`rules_for(profile, erase=[...], stub=[...], rewrite={...}, keep=[...])`;
crapper fills those from the project's `.ubmode/unreal.toml` (see `ubconfig`).
"""

from __future__ import annotations

import bisect
import re
from dataclasses import dataclass, field

from crapper.languages.cpp_branches import Conditional, blanked_spans, conditional_at

_IDENT_START = frozenset(b"ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz_")
_IDENT_PART = _IDENT_START | frozenset(b"0123456789")
_DIGITS = frozenset(b"0123456789")
_SPACE = frozenset(b" \t\r\n\f\v")
_KEEP = frozenset(b"\r\n")
_RAW_PREFIXES = {b"R", b"u8R", b"uR", b"UR", b"LR"}

_EXPORT = re.compile(r"[A-Z][A-Z0-9_]*_API")

_UNREAL_ERASE_CALLS = frozenset(
    {
        "UCLASS",
        "USTRUCT",
        "UENUM",
        "UINTERFACE",
        "UPROPERTY",
        "UFUNCTION",
        "UPARAM",
        "UMETA",
        "UDELEGATE",
        "GENERATED_BODY",
        "GENERATED_UCLASS_BODY",
        "GENERATED_USTRUCT_BODY",
        "GENERATED_UINTERFACE_BODY",
        "GENERATED_IINTERFACE_BODY",
        "UE_DEPRECATED",
        "UE_DEPRECATED_FORGAME",
        "UE_DEPRECATED_MACRO",
        "RIGVM_METHOD",
        "UE_PUSH_MACRO",
        "UE_POP_MACRO",
    }
)

_UNREAL_ERASE_WORDS = frozenset(
    {
        "UE_DISABLE_OPTIMIZATION",
        "UE_ENABLE_OPTIMIZATION",
        "UE_DISABLE_OPTIMIZATION_SHIP",
        "UE_ENABLE_OPTIMIZATION_SHIP",
        "FORCEINLINE",
        "FORCENOINLINE",
        "FORCEINLINE_DEBUGGABLE",
        "UE_NODISCARD",
        "UE_NODISCARD_CTOR",
    }
)

_UNREAL_ERASE_WORD_PATTERNS = (
    re.compile(r"PRAGMA_[A-Z0-9_]+"),
    re.compile(r"[A-Z][A-Z0-9_]*_FUNCTION_BUILD_OPTIMIZATION"),
)

# Declaration macros. Every engine `DECLARE_*` (delegates, events, log
# categories, stats, scope counters) and `UE_DECLARE_*` / `UE_DEFINE_*`
# (gameplay tags, camera node evaluators, playback capabilities) declares or
# defines something; none is control flow. Some are written without a `;`.
_UNREAL_STUB_PATTERNS = (
    re.compile(r"DECLARE_[A-Za-z0-9_]+"),
    re.compile(r"UE_DECLARE_[A-Za-z0-9_]+"),
    re.compile(r"UE_DEFINE_[A-Za-z0-9_]+"),
    re.compile(r"DEFINE_LOG_CATEGORY[A-Z_]*"),
    re.compile(r"DEFINE_STAT"),
    re.compile(r"IMPLEMENT_[A-Z_]*MODULE"),
    re.compile(r"IMPLEMENT_[A-Z_]*AUTOMATION_TEST"),
    re.compile(r"DEFINE_SPEC"),
    re.compile(r"DEFINE_LATENT_AUTOMATION_COMMAND[A-Za-z0-9_]*"),
    re.compile(r"CSV_DEFINE_CATEGORY[A-Z_]*"),
    re.compile(r"CSV_DECLARE_CATEGORY[A-Z_]*"),
    re.compile(r"SLATE_(?!BEGIN_ARGS$|USER_ARGS$|END_ARGS$)[A-Z_]+"),
)

# Statement macros. UE lets these stand without a trailing `;` because they
# expand to a block. Only that form is rewritten, to an empty statement; with
# a `;` they already parse as a call and are kept.
_UNREAL_STATEMENT_CALLS = frozenset(
    {
        "check",
        "checkf",
        "checkSlow",
        "checkfSlow",
        "checkCode",
        "checkNoEntry",
        "checkNoReentry",
        "checkNoRecursion",
        "verify",
        "verifyf",
        "verifySlow",
        "verifyfSlow",
        "ensure",
        "ensureMsgf",
        "ensureAlways",
        "ensureAlwaysMsgf",
        "unimplemented",
        "SCOPE_CYCLE_COUNTER",
        "QUICK_SCOPE_CYCLE_COUNTER",
    }
)
_UNREAL_STATEMENT_PATTERNS = (
    re.compile(r"UE_C?LOG[A-Z_]*"),
    re.compile(r"UE_C?VLOG[A-Z_]*"),
    re.compile(r"TRACE_CPUPROFILER_EVENT_SCOPE[A-Z_]*"),
    re.compile(r"SCOPED_NAMED_EVENT[A-Z_]*"),
    re.compile(r"CSV_SCOPED_[A-Z_]+"),
    re.compile(r"LLM_SCOPE[A-Z_]*"),
    re.compile(r"SCOPE_LOG_TIME[A-Z_]*"),
)

# `TEXT("a")` is a prefixed string literal. Unwrapping it keeps the literal,
# so `TEXT("a") TEXT("b")` concatenates the way the compiler sees it.
_UNREAL_UNWRAP_CALLS = frozenset({"TEXT", "UTF8TEXT", "UTF16TEXT", "WIDETEXT"})

# Name rewrites. `ON_SCOPE_EXIT { ... };` (Misc/ScopeExit.h) runs its block
# when the scope ends. As a lambda declaration it parses, and its decisions
# count toward the enclosing function, whose scope it runs in.
_UNREAL_REWRITES = {"ON_SCOPE_EXIT": "auto _=[&]()"}

_SPEC_BEGIN = "BEGIN_DEFINE_SPEC"
_SPEC_END = "END_DEFINE_SPEC"
_SLATE_BEGIN = frozenset({"SLATE_BEGIN_ARGS", "SLATE_USER_ARGS"})
_SLATE_END = "SLATE_END_ARGS"
_PURE_VIRTUAL = "PURE_VIRTUAL"
_ENGINE_FORMS = {
    _SPEC_BEGIN: "spec-begin",
    _SPEC_END: "spec-end",
    **{name: "slate-begin" for name in _SLATE_BEGIN},
    _SLATE_END: "slate-end",
    _PURE_VIRTUAL: "pure-virtual",
}
_INLINE_GENERATED = re.compile(rb"^\s*#\s*include\s+UE_INLINE_GENERATED_CPP_BY_NAME\b")
_GENERATED_HEADER = re.compile(rb'^\s*#\s*include\s*["<][^">]*\.generated\.h[">]')


@dataclass(frozen=True)
class Rules:
    """Which macro names a profile rewrites, and how."""

    profile: str
    erase_calls: frozenset[str] = frozenset()
    erase_words: frozenset[str] = frozenset()
    erase_word_patterns: tuple[re.Pattern, ...] = ()
    stub_calls: frozenset[str] = frozenset()
    stub_patterns: tuple[re.Pattern, ...] = ()
    statement_calls: frozenset[str] = frozenset()
    statement_patterns: tuple[re.Pattern, ...] = ()
    unwrap_calls: frozenset[str] = frozenset()
    engine_forms: bool = False
    generated_includes: bool = False
    # Never rewritten, whatever another rule says.
    keep: frozenset[str] = frozenset()
    # NAME -> UTF-8 replacement for the name alone, never longer than NAME.
    rewrites: dict[str, bytes] = field(default_factory=dict, hash=False)

    def call_action(self, name: str) -> str | None:
        """Exact names, which a project can add, come before the built-in patterns."""

        if name in self.keep:
            return None
        if self.engine_forms and name in _ENGINE_FORMS:
            return _ENGINE_FORMS[name]
        if name in self.unwrap_calls:
            return "unwrap"
        if name in self.stub_calls:
            return "stub"
        if name in self.erase_calls:
            return "erase"
        if any(pattern.fullmatch(name) for pattern in self.stub_patterns):
            return "stub"
        return None

    def is_statement(self, name: str) -> bool:
        return name not in self.keep and _named(name, self.statement_calls, self.statement_patterns)

    def word_action(self, name: str) -> str | None:
        if name in self.keep:
            return None
        if _EXPORT.fullmatch(name) or _named(name, self.erase_words, self.erase_word_patterns):
            return "erase"
        return None

    def word_rewrite(self, name: str) -> bytes | None:
        if name in self.keep:
            return None
        return self.rewrites.get(name)


def _named(name: str, names: frozenset[str], patterns: tuple[re.Pattern, ...]) -> bool:
    return name in names or any(pattern.fullmatch(name) for pattern in patterns)


@dataclass(frozen=True)
class Rewrite:
    """One rewritten macro: its name, 1-based line, action, and byte span."""

    name: str
    line: int
    action: str
    start_byte: int
    end_byte: int


@dataclass(frozen=True)
class Preprocessed:
    text: str
    rewrites: list[Rewrite] = field(default_factory=list)


def _rewrite_table(rewrite) -> dict[str, bytes]:
    """`{NAME: replacement}` or `(NAME, replacement)` pairs, checked to fit in NAME."""

    pairs = rewrite.items() if isinstance(rewrite, dict) else rewrite
    table: dict[str, bytes] = {}
    for name, replacement in pairs:
        encoded = replacement.encode("utf-8")
        if len(encoded) > len(name.encode("utf-8")) or _KEEP.intersection(encoded):
            raise ValueError(
                f"rewrite for {name} must be one line no longer than the name: {replacement!r}"
            )
        table[name] = encoded
    return table


def rules_for(
    profile: str,
    erase: list[str] | tuple[str, ...] = (),
    stub: list[str] | tuple[str, ...] = (),
    rewrite=(),
    keep: list[str] | tuple[str, ...] = (),
) -> Rules:
    """The rule set for `generic` or `unreal`, plus a project's own macro names.

    A name in `erase` is erased as a call when parentheses follow it and as a
    word otherwise. A name in `stub` becomes an empty declaration. `rewrite`
    maps a name to replacement text for the name alone, no longer than it. A
    name in `keep` is never rewritten, which switches a built-in rule off.
    """

    extra_erase = frozenset(erase)
    extra_stub = frozenset(stub)
    extra_rewrite = _rewrite_table(rewrite)
    if profile == "generic":
        return Rules(
            profile="generic",
            erase_calls=extra_erase,
            erase_words=extra_erase,
            stub_calls=extra_stub,
            keep=frozenset(keep),
            rewrites=extra_rewrite,
        )
    if profile == "unreal":
        return Rules(
            profile="unreal",
            erase_calls=_UNREAL_ERASE_CALLS | extra_erase,
            erase_words=_UNREAL_ERASE_WORDS | extra_erase,
            erase_word_patterns=_UNREAL_ERASE_WORD_PATTERNS,
            stub_calls=extra_stub,
            stub_patterns=_UNREAL_STUB_PATTERNS,
            statement_calls=_UNREAL_STATEMENT_CALLS,
            statement_patterns=_UNREAL_STATEMENT_PATTERNS,
            unwrap_calls=_UNREAL_UNWRAP_CALLS,
            engine_forms=True,
            generated_includes=True,
            keep=frozenset(keep),
            rewrites={**_rewrite_table(_UNREAL_REWRITES), **extra_rewrite},
        )
    raise ValueError(f"unknown preprocess profile {profile!r}; expected 'generic' or 'unreal'")


GENERIC = rules_for("generic")
UNREAL = rules_for("unreal")


# --- lexing -----------------------------------------------------------------


def _skip_quoted(data: bytes, i: int, quote: int) -> int:
    """End of a string or character literal that opens at `i`."""

    n = len(data)
    i += 1
    while i < n:
        c = data[i]
        if c == 0x5C:  # backslash
            i += 2
            continue
        if c == quote:
            return i + 1
        if c == 0x0A:
            return i  # unterminated: leave the newline to the outer walk
        i += 1
    return n


def _raw_string_at(data: bytes, i: int) -> int | None:
    """End of a raw string whose `"` is at `i`, or None when it is not one.

    The `"` must follow R, u8R, uR, UR or LR with nothing but those letters.
    """

    if data[i] != 0x22:
        return None
    start = i - 1
    while start >= 0 and data[start] in (0x75, 0x38, 0x6C, 0x55, 0x4C):
        start -= 1
    if start < 0 or data[start] != 0x52:  # R
        return None
    return _skip_raw(data, i)


def _skip_raw(data: bytes, i: int) -> int:
    """End of a raw string whose opening quote is at `i`: R"delim( ... )delim"."""

    n = len(data)
    open_paren = data.find(b"(", i + 1, min(n, i + 18))
    if open_paren < 0:
        return _skip_quoted(data, i, 0x22)
    delimiter = data[i + 1 : open_paren]
    close = data.find(b")" + delimiter + b'"', open_paren + 1)
    if close < 0:
        return n
    return close + len(delimiter) + 2


def _skip_number(data: bytes, i: int) -> int:
    n = len(data)
    i += 1
    while i < n:
        c = data[i]
        if c in _IDENT_PART or c in (0x2E, 0x27):  # . and digit separator '
            i += 1
        elif c in (0x2B, 0x2D) and data[i - 1] in b"eEpP":
            i += 1
        else:
            break
    return i


def _skip_ident(data: bytes, i: int) -> int:
    n = len(data)
    while i < n and (data[i] in _IDENT_PART or data[i] >= 0x80):
        i += 1
    return i


def _skip_comment(data: bytes, i: int) -> int | None:
    """End of a comment that starts at `i`, or None when none starts there."""

    if data[i] != 0x2F or i + 1 >= len(data):
        return None
    nxt = data[i + 1]
    if nxt == 0x2F:
        end = data.find(b"\n", i)
        return len(data) if end < 0 else end
    if nxt == 0x2A:
        end = data.find(b"*/", i + 2)
        return len(data) if end < 0 else end + 2
    return None


def _skip_literal(data: bytes, i: int) -> int | None:
    """End of a comment, string, character or raw literal starting at `i`."""

    end = _skip_comment(data, i)
    if end is not None:
        return end
    c = data[i]
    if c == 0x22:
        return _skip_quoted(data, i, 0x22)
    if c == 0x27:
        return _skip_quoted(data, i, 0x27)
    return None


def _directive_end(data: bytes, i: int) -> int:
    """End of the preprocessor line starting at `i`, following `\\` continuations.

    The body is walked, not jumped to the newline, so a block comment opened
    inside the directive extends it to the comment's end. A macro written
    inside that comment is therefore never rewritten.
    """

    n = len(data)
    while i < n:
        comment_end = _skip_comment(data, i)
        if comment_end is not None:
            i = comment_end
            continue
        if data[i] == 0x0A and not _continued(data, i):
            return i
        i += 1
    return n


def _continued(data: bytes, newline: int) -> bool:
    """The line that ends at `newline` ends in `\\`, before an optional `\\r`."""

    before = newline - 1
    if before >= 0 and data[before] == 0x0D:
        before -= 1
    return before >= 0 and data[before] == 0x5C


def _matching_paren(data: bytes, open_at: int) -> int | None:
    """Index just past the `)` that closes the `(` at `open_at`, or None."""

    n = len(data)
    depth = 0
    i = open_at
    while i < n:
        c = data[i]
        raw_end = _raw_string_at(data, i)
        if raw_end is not None:
            i = raw_end
            continue
        literal_end = _skip_literal(data, i)
        if literal_end is not None:
            i = literal_end
            continue
        if c == 0x28:
            depth += 1
        elif c == 0x29:
            depth -= 1
            if depth == 0:
                return i + 1
        i += 1
    return None


def _next_non_space(data: bytes, i: int) -> int:
    n = len(data)
    while i < n and data[i] in _SPACE:
        i += 1
    return i


def _next_significant(data: bytes, i: int) -> int:
    """First index at or after `i` that is not whitespace or a comment."""

    n = len(data)
    while i < n:
        if data[i] in _SPACE:
            i += 1
            continue
        end = _skip_comment(data, i)
        if end is None:
            return i
        i = end
    return n


def _single_string_argument(data: bytes, open_at: int, close_at: int) -> bool:
    """True when the parentheses hold exactly one string literal: `TEXT("x")`."""

    start = _next_significant(data, open_at + 1)
    if start >= close_at or data[start] != 0x22:
        return False
    return _next_significant(data, _skip_quoted(data, start, 0x22)) == close_at - 1


def _room(data: bytes, start: int, end: int) -> int:
    return (end - start) - sum(1 for b in data[start:end] if b in _KEEP)


def _first_argument(data: bytes, open_at: int, close_at: int) -> str:
    inner = data[open_at + 1 : close_at - 1]
    return inner.split(b",", 1)[0].strip().decode("utf-8", errors="replace")


# --- rewriting ----------------------------------------------------------------


def _overwrite(buffer: bytearray, start: int, end: int, replacement: bytes = b"") -> None:
    """Write `replacement` into [start, end), skipping newlines, then blank the rest."""

    pending = iter(replacement)
    for index in range(start, end):
        if buffer[index] in _KEEP:
            continue
        buffer[index] = next(pending, 0x20)


_STATEMENT_BEFORE = frozenset(b";{})")
_ARROW_STAR = b"->*"

# Actions whose replacement does not depend on the arguments:
# action -> (rewrite label, replacement, token the compiler then sees or None).
_FIXED_REWRITES: dict[str, tuple[str, bytes, int | None]] = {
    "stub": ("stub", b";", 0x3B),
    "erase": ("erase", b"", None),
    "spec-end": ("spec", b"};", 0x3B),
    "slate-end": ("slate", b"};", 0x3B),
    # PURE_VIRTUAL(...) is a body that only reports a fatal error.
    "pure-virtual": ("pure-virtual", b"=0", 0x30),
}


def _raw_prefix(data: bytes, start: int, end: int) -> bool:
    """`R`, `u8R`, `uR`, `UR` or `LR` right before a `"`: a raw string opens here."""

    return data[start:end] in _RAW_PREFIXES and end < len(data) and data[end] == 0x22


def _opens_call(data: bytes, i: int) -> bool:
    return i < len(data) and data[i] == 0x28


class _Rewriter:
    def __init__(self, data: bytes, rules: Rules, first_branch: bool = False):
        self.data = data
        self.rules = rules
        self.first_branch = first_branch
        self.buffer = bytearray(data)
        self.rewrites: list[Rewrite] = []
        self.conditionals: list[Conditional] = []
        self._newlines = [i for i, b in enumerate(data) if b == 0x0A]
        # The last significant token the compiler would see. Comments,
        # directives and erased macros are not tokens.
        self.prev: int | None = None
        self.prev2: int | None = None
        self.prev_word: str | None = None

    def mark(self, byte: int, word: str | None = None) -> None:
        self.prev2 = self.prev
        self.prev = byte
        self.prev_word = word

    def at_statement(self) -> bool:
        """A statement can start here: file start, or after `;`, `{`, `}`, `)`, `:`, `else`, `do`."""

        if self.prev is None or self.prev in _STATEMENT_BEFORE:
            return True
        if self.prev == 0x3A:  # ':' but not '::'
            return self.prev2 != 0x3A
        return self.prev_word in {"else", "do"}

    def record(self, name: str, action: str, start: int, end: int, replacement: bytes = b"") -> None:
        _overwrite(self.buffer, start, end, replacement)
        line = bisect.bisect_right(self._newlines, start - 1) + 1
        self.rewrites.append(Rewrite(name, line, action, start, end))

    def directive(self, start: int) -> int:
        end = _directive_end(self.data, start)
        conditional = conditional_at(self.data, start, end)
        if conditional is not None:
            self.conditionals.append(conditional)
        if self.rules.generated_includes:
            line = self.data[start:end]
            if _INLINE_GENERATED.match(line):
                self.record("include-inline-generated", "directive", start, end)
            elif _GENERATED_HEADER.match(line):
                self.record("include-generated", "directive", start, end)
        return end

    def identifier(self, start: int) -> int:
        data = self.data
        end = _skip_ident(data, start)
        if _raw_prefix(data, start, end):
            self.mark(0x22)
            return _skip_raw(data, end)
        name = data[start:end].decode("utf-8", errors="replace")
        replacement = self.rules.word_rewrite(name)
        if replacement is not None:
            self.rewrite(name, start, end, replacement)
            return end
        close_at = self.macro_call(name, start, end)
        if close_at is not None:
            return close_at
        if self.rules.word_action(name) is not None:
            self.record(name, "erase", start, end)
            return end
        self.mark(0x61, name)
        return end

    def rewrite(self, name: str, start: int, end: int, replacement: bytes) -> None:
        """Replace the name alone; the last character written is the token the compiler sees."""

        self.record(name, "rewrite", start, end, replacement)
        tail = replacement.rstrip()
        if tail:
            self.mark(tail[-1])

    def macro_call(self, name: str, start: int, end: int) -> int | None:
        """Rewrite `name(...)` when the rules name it. The end of the call, or None."""

        open_at = _next_non_space(self.data, end)
        if not _opens_call(self.data, open_at):
            return None
        action = self.call_kind(name)
        if action is None:
            return None
        close_at = _matching_paren(self.data, open_at)
        if close_at is None:
            return None
        if self.call(name, action, start, open_at, close_at):
            return close_at
        return None

    def call_kind(self, name: str) -> str | None:
        """The rules' action for a call, `statement` for a statement macro here, or None."""

        action = self.rules.call_action(name)
        if action is not None:
            return action
        if self.rules.is_statement(name) and self.at_statement():
            return "statement"
        return None

    def statement(self, name: str, start: int, close_at: int) -> bool:
        """A statement macro with no `;` after it becomes an empty statement."""

        following = _next_significant(self.data, close_at)
        if following < len(self.data) and self.data[following] == 0x3B:
            return False
        self.record(name, "stub", start, close_at, b";")
        self.mark(0x3B)
        return True

    def call(self, name: str, action: str, start: int, open_at: int, close_at: int) -> bool:
        """Apply `action` to the call. False leaves the call as written."""

        fixed = _FIXED_REWRITES.get(action)
        if fixed is not None:
            self.fixed(name, fixed, start, close_at)
            return True
        if action == "statement":
            return self.statement(name, start, close_at)
        if action == "unwrap":
            return self.unwrap(name, start, open_at, close_at)
        if action == "spec-begin":
            spec = _first_argument(self.data, open_at, close_at)
            self.record(name, "spec", start, close_at, f"class {spec} {{".encode("utf-8"))
            self.mark(0x7B)
            return True
        self.slate_begin(name, start, close_at)
        return True

    def fixed(self, name: str, rewrite: tuple[str, bytes, int | None], start: int, close_at: int) -> None:
        label, replacement, token = rewrite
        self.record(name, label, start, close_at, replacement)
        if token is not None:
            self.mark(token)

    def unwrap(self, name: str, start: int, open_at: int, close_at: int) -> bool:
        """`TEXT("x")` keeps the literal and blanks the macro name and parentheses."""

        if not _single_string_argument(self.data, open_at, close_at):
            return False
        _overwrite(self.buffer, start, open_at + 1)
        _overwrite(self.buffer, close_at - 1, close_at)
        line = bisect.bisect_right(self._newlines, start - 1) + 1
        self.rewrites.append(Rewrite(name, line, "unwrap", start, close_at))
        self.mark(0x22)
        return True

    def slate_begin(self, name: str, start: int, close_at: int) -> None:
        # SLATE_BEGIN_ARGS(SWidget) opens the FArguments struct and its
        # constructor; the `{}` or `: _A(x) {}` written after it is the body.
        replacement = b"struct FArgs{FArgs()"
        if _room(self.data, start, close_at) < len(replacement):
            replacement = b"struct A{A()"
        self.record(name, "slate", start, close_at, replacement)
        self.mark(0x29)

    def skip_bom(self) -> int:
        """A BOM is not a token. Blank it so the rewritten text carries no
        stray character, and keep the first line a directive candidate."""

        if not self.data.startswith(b"\xef\xbb\xbf"):
            return 0
        self.buffer[0:3] = b"   "
        return 3

    def run(self) -> Preprocessed:
        data = self.data
        n = len(data)
        i = self.skip_bom()
        line_start = True
        while i < n:
            c = data[i]
            if c in _SPACE:
                if c == 0x0A:
                    line_start = True
                i += 1
                continue
            if c == 0x23 and line_start:  # '#'
                i = self.directive(i)
                continue
            line_start = False
            i = self.token(i, c)
        if self.first_branch:
            self.keep_first_branches()
        text = bytes(self.buffer).decode("utf-8", errors="replace")
        return Preprocessed(text=text, rewrites=self.rewrites)

    def keep_first_branches(self) -> None:
        """Blank conditional directives and the branches `cpp_branches` drops."""

        spans = blanked_spans(self.conditionals, len(self.data))
        for start, end in spans:
            _overwrite(self.buffer, start, end)
        self.rewrites = [r for r in self.rewrites if not _inside_any(r.start_byte, spans)]

    def token(self, i: int, c: int) -> int:
        """Step over the comment, literal, number, identifier or punctuator at `i`."""

        data = self.data
        comment_end = _skip_comment(data, i)
        if comment_end is not None:
            return comment_end  # a comment is not a token
        literal_end = _skip_literal(data, i)
        if literal_end is not None:
            self.mark(c)
            return literal_end
        if c in _DIGITS:
            self.mark(0x30)
            return _skip_number(data, i)
        if c in _IDENT_START or c >= 0x80:
            return self.identifier(i)
        if c == 0x2D and data.startswith(_ARROW_STAR, i) and self.member_pointer_call(i):
            end = i + len(_ARROW_STAR)
            self.record("->*", "member-pointer", i, end, b" .*")
            self.mark(0x2A)
            return end
        self.mark(c)
        return i + 1

    def member_pointer_call(self, i: int) -> bool:
        """Whether `i` is the operator in `(identifier->*identifier)(...)`."""

        if self.prev2 != 0x28 or self.prev_word in (None, "operator"):
            return False
        data = self.data
        member = _next_significant(data, i + len(_ARROW_STAR))
        if member == len(data) or not (data[member] in _IDENT_START or data[member] >= 0x80):
            return False
        close = _next_significant(data, _skip_ident(data, member))
        return data[close:close + 1] == b")" and _opens_call(data, _next_significant(data, close + 1))


def _inside_any(byte: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= byte < end for start, end in spans)


def preprocess(source: str, rules: Rules = UNREAL, first_branch: bool = False) -> Preprocessed:
    """Rewrite the macros `rules` names. Byte length and newlines are kept.

    With `first_branch`, only one branch of each `#if` group is kept (see
    `cpp_branches`); the parse fallback for files that fail with all branches.
    """

    return _Rewriter(source.encode("utf-8"), rules, first_branch).run()
