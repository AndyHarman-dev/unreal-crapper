"""Keep one branch of each `#if` group: the fallback for files that do not parse.

The compiler sees one branch of every `#if`; tree-sitter sees all of them and
needs each to be whole C++. When a branch holds half a statement
(`#if X` / `else if (...)` / `#endif`, or two alternative first lines of one
lambda), the file only parses once the other branches are gone.

The kept branch is the first one whose condition is not the literal `0`, so
`#if 0 ... #else ... #endif` keeps the `#else`. This is "every condition is
true", which needs no macro values. Decisions in the dropped branches are not
counted. The directives and the dropped branches become blanks; newlines stay,
so line numbers and byte offsets are unchanged.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

_CONDITIONAL = re.compile(
    rb"\s*#\s*(ifdef|ifndef|if|elifdef|elifndef|elif|else|endif)\b(.*)", re.DOTALL
)
_OPENERS = frozenset({b"if", b"ifdef", b"ifndef"})
_SWITCHES = frozenset({b"elif", b"elifdef", b"elifndef", b"else"})
_BLOCK_COMMENT = re.compile(rb"/\*.*?\*/", re.DOTALL)


@dataclass(frozen=True)
class Conditional:
    """One `#if`-family directive: its byte span, keyword and condition text."""

    start: int
    end: int
    keyword: bytes
    condition: bytes


def conditional_at(data: bytes, start: int, end: int) -> Conditional | None:
    match = _CONDITIONAL.match(data, start, end)
    if match is None:
        return None
    return Conditional(start, end, match.group(1), match.group(2))


def _is_zero(conditional: Conditional) -> bool:
    """`#if 0` or `#elif 0`, comments and line continuations aside."""

    if conditional.keyword not in (b"if", b"elif"):
        return False
    text = _BLOCK_COMMENT.sub(b" ", conditional.condition).split(b"//", 1)[0]
    return text.replace(b"\\", b" ").strip() == b"0"


@dataclass
class _Group:
    parent: bool  # the region around the group is kept
    taken: bool  # an earlier branch of this group was kept
    current: bool  # the branch being read is kept
    branch_start: int


class _Branches:
    def __init__(self, size: int) -> None:
        self.size = size
        self.stack: list[_Group] = []
        self.active = True
        self.dropped: list[tuple[int, int]] = []

    def open(self, conditional: Conditional) -> None:
        kept = self.active and not _is_zero(conditional)
        self.stack.append(_Group(self.active, kept, kept, conditional.end))
        self.active = kept

    def switch(self, conditional: Conditional) -> None:
        group = self.stack[-1]
        self.close_branch(group, conditional.start)
        eligible = conditional.keyword == b"else" or not _is_zero(conditional)
        group.current = group.parent and not group.taken and eligible
        group.taken = group.taken or group.current
        group.branch_start = conditional.end
        self.active = group.current

    def close(self, conditional: Conditional) -> None:
        group = self.stack.pop()
        self.close_branch(group, conditional.start)
        self.active = group.parent

    def close_branch(self, group: _Group, end: int) -> None:
        if not group.current:
            self.dropped.append((group.branch_start, end))

    def feed(self, conditional: Conditional) -> None:
        if conditional.keyword in _OPENERS:
            self.open(conditional)
        elif not self.stack:
            return  # a stray #elif, #else or #endif: nothing to close
        elif conditional.keyword in _SWITCHES:
            self.switch(conditional)
        else:
            self.close(conditional)

    def finish(self) -> list[tuple[int, int]]:
        while self.stack:  # an #if without #endif runs to the end of the file
            self.close_branch(self.stack.pop(), self.size)
        return self.dropped


def blanked_spans(conditionals: list[Conditional], size: int) -> list[tuple[int, int]]:
    """Byte spans to blank: every conditional directive and every dropped branch."""

    branches = _Branches(size)
    for conditional in conditionals:
        branches.feed(conditional)
    return [(c.start, c.end) for c in conditionals] + branches.finish()
