"""C++ functions and cyclomatic complexity, with Unreal Engine macros rewritten first.

The source goes through `cpp_preprocess`, which keeps byte offsets and line
numbers, so every span below points into the original file. Unreal files
(see `unreal.is_unreal_source`) get the `unreal` rule set; any other C++ gets
`generic`.

Entries are `function_definition` nodes with a body: free functions, inline
and out-of-line methods, constructors, destructors and operators. `= default`,
`= delete` and pure virtuals have no body and are not entries. A lambda, or a
local class inside a function, stays inside the enclosing function.

Decisions: `if` (so each `else if`), `for`, range `for`, `while`, `do`,
`catch`, each `case` and `default`, `?:`, and each `&&` / `||` / `and` / `or`.
Unreal asserts and logging (`check`, `ensure`, `UE_LOG`, ...) are not control
flow, so nothing inside their parentheses counts.

Namespace: the Unreal module (nearest `*.Build.cs`), else the file's path,
then the C++ namespaces and classes around the function and the class named
in an out-of-line definition, joined with `.`: `Game.AFooActor`.

`#if` fallback: when a function does not parse with every `#if` branch in
place (a branch holds half a statement), the file is parsed again with one
branch of each group kept (`cpp_branches`). A function that parsed the first
time keeps that score; a broken one takes its first-branch score when that one
is clean. Both cases are reported on stderr.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from crapper import ubconfig, unreal
from crapper.languages.cpp_preprocess import Rules, preprocess, rules_for
from crapper.languages.treesitter import (
    absolute_path,
    complexity,
    end_line,
    node_text,
    parse,
    start_line,
    strip_root,
    strip_src,
)
from crapper.model import Function

_DECISIONS = frozenset(
    {
        "if_statement",
        "for_statement",
        "for_range_loop",
        "while_statement",
        "do_statement",
        "catch_clause",
        "case_statement",
        "conditional_expression",
    }
)
_LOGIC = frozenset({"&&", "||", "and", "or"})
_CLASSES = frozenset({"class_specifier", "struct_specifier", "union_specifier"})
_EXECUTABLE = frozenset({"function_definition", "lambda_expression"})
_DECLARATOR_WRAPPERS = frozenset(
    {"pointer_declarator", "reference_declarator", "parenthesized_declarator", "attributed_declarator"}
)


def _is_decision(node) -> bool:
    if node.type in _DECISIONS:
        return True
    if node.type != "binary_expression":
        return False
    operator = node.child_by_field_name("operator")
    return operator is not None and operator.type in _LOGIC


def _call_name(data: bytes, node) -> str | None:
    function = node.child_by_field_name("function")
    if function is None or function.type != "identifier":
        return None
    return node_text(data, function)


def _skipper(data: bytes, rules: Rules):
    def skip(node) -> bool:
        if node.type == "field_declaration_list":
            return True  # a local class: its methods are not this function's
        if node.type == "call_expression":
            name = _call_name(data, node)
            return name is not None and rules.is_statement(name)
        return False

    return skip


def _inside_executable(node) -> bool:
    current = node.parent
    while current is not None:
        if current.type in _EXECUTABLE:
            return True
        current = current.parent
    return False


def _function_declarator(node):
    """The `function_declarator` under a definition's declarator, through `*`, `&` and parentheses."""

    current = node.child_by_field_name("declarator")
    while current is not None and current.type in _DECLARATOR_WRAPPERS:
        current = current.child_by_field_name("declarator") or _last_named(current)
    return current


def _last_named(node):
    named = [child for child in node.children if child.is_named]
    return named[-1] if named else None


def _scope_name(data: bytes, node) -> str:
    if node.type == "template_type":
        name = node.child_by_field_name("name")
        if name is not None:
            return node_text(data, name)
    return node_text(data, node)


def _operator_cast_name(data: bytes, node) -> str:
    target = node.child_by_field_name("type")
    if target is None:
        return "operator"
    return "operator " + node_text(data, target)


def _split_name(data: bytes, node) -> tuple[list[str], str] | None:
    """(qualifier segments, function name) of a declarator name such as `ns::AFoo::Bar`."""

    scopes: list[str] = []
    current = node
    while current is not None and current.type == "qualified_identifier":
        scope = current.child_by_field_name("scope")
        if scope is not None:
            scopes.append(_scope_name(data, scope))
        current = current.child_by_field_name("name")
    if current is None:
        return None
    if current.type == "operator_cast":
        return scopes, _operator_cast_name(data, current)
    if current.type == "template_function":
        current = current.child_by_field_name("name") or current
    return scopes, node_text(data, current)


def _definition_name(data: bytes, node) -> tuple[list[str], str] | None:
    declarator = _function_declarator(node)
    if declarator is None:
        return None
    if declarator.type == "operator_cast":
        return [], _operator_cast_name(data, declarator)
    if declarator.type == "qualified_identifier":
        return _split_name(data, declarator)
    if declarator.type != "function_declarator":
        return None
    name = declarator.child_by_field_name("declarator")
    if name is None:
        return None
    return _split_name(data, name)


def _class_name(data: bytes, node) -> str | None:
    name = node.child_by_field_name("name")
    if name is None:
        return None
    if name.type == "qualified_identifier":
        split = _split_name(data, name)
        return split[1] if split else None
    return _scope_name(data, name)


def _namespace_names(data: bytes, node) -> list[str]:
    name = node.child_by_field_name("name")
    if name is None:
        return []  # anonymous namespace
    return [
        node_text(data, child) for child in name.children if child.type == "namespace_identifier"
    ] or [node_text(data, name)]


def _enclosing_scopes(data: bytes, node) -> list[str]:
    names: list[str] = []
    current = node.parent
    while current is not None:
        if current.type in _CLASSES:
            name = _class_name(data, current)
            if name:
                names.append(name)
        elif current.type == "namespace_definition":
            names.extend(reversed(_namespace_names(data, current)))
        current = current.parent
    names.reverse()
    return names


def _path_module(path: str, source_root: str | None) -> str:
    relative = strip_src(strip_root(path.replace("\\", "/"), source_root))
    return relative.rsplit(".", 1)[0].replace("/", ".")


def _first_error_line(node) -> int | None:
    """1-based line of the first ERROR or MISSING node under `node`, or None."""

    stack = [node]
    while stack:
        current = stack.pop()
        if current.type == "ERROR" or current.is_missing:
            return current.start_point[0] + 1
        if current.has_error:
            stack.extend(reversed(current.children))
    return None


_MACRO_HINT = (
    "If a project macro causes it, list the macro under [macros] in "
    ".ubmode/unreal.toml (erase, stub, keep or rewrite)."
)


def _warn_parse_errors(path: str, functions: list[str]) -> None:
    shown = ", ".join(functions[:3])
    print(
        f"{path}: C++ parse error inside {shown}{_more(functions)}; complexity may be off. {_MACRO_HINT}",
        file=sys.stderr,
    )


@lru_cache(maxsize=64)
def _rules(profile: str, config: Path | None) -> Rules:
    macros = ubconfig.load_macros(config)
    return rules_for(
        profile, erase=macros.erase, stub=macros.stub, rewrite=macros.rewrite, keep=macros.keep
    )


@dataclass(frozen=True)
class _Source:
    path: str
    module: str
    rules: Rules


@dataclass(frozen=True)
class Definition:
    """One function definition: its score and the syntax node it came from.

    `node` belongs to the tree parsed from `data`, the preprocessed bytes
    (same length and lines as the file). Dryer normalizes `node`; crapper
    keeps `function` only.
    """

    function: Function
    node: object
    data: bytes
    profile: str  # "unreal" or "generic": which macro rule set was applied
    error_line: int | None  # first parse error inside the function, or None
    first_branch: bool  # taken from the first-branch parse (see the module docstring)


@dataclass(frozen=True)
class ParsedFile:
    """One preprocessed and parsed C++ file.

    `data` and `tree` are the parse of the rewritten text (same byte length
    and line numbers as the original); `rewrites` are the macro spans the
    rewriter recorded, each labeled (see `cpp_preprocess.Rewrite`). A span's
    bytes are blank in `data`, so the macro's arguments are read from
    `source`, which has the same length.
    """

    source: str
    data: bytes
    tree: object
    rewrites: list
    profile: str  # "unreal" or "generic": which macro rule set was applied


def parse_file(source: str, path: str, project_root: str | None = None) -> ParsedFile:
    """Preprocess and parse one file with its profile's rules. Prints nothing."""

    context = _source(path, project_root)
    pre = preprocess(source, context.rules)
    data, tree = parse(pre.text, "cpp")
    return ParsedFile(source, data, tree, pre.rewrites, context.rules.profile)


def _source(path: str, project_root: str | None) -> _Source:
    file = absolute_path(path, project_root)
    is_unreal = unreal.is_unreal_source(file)
    rules = _rules("unreal" if is_unreal else "generic", ubconfig.config_for(file))
    module = (unreal.module_of(file) if is_unreal else None) or _path_module(path, project_root)
    return _Source(path, module, rules)


def functions_in_source(
    source: str, path: str, project_root: str | None = None
) -> list[Function]:
    found = definitions(source, path, project_root)
    _report(path, found)
    return [definition.function for definition in found]


def definitions(source: str, path: str, project_root: str | None = None) -> list[Definition]:
    """Every function definition with a body, `#if` fallback applied. Prints nothing.

    A file with a generated banner has none.
    """

    if unreal.has_generated_banner(source):
        return []
    context = _source(path, project_root)
    every_branch = _score(source, context, first_branch=False)
    if all(found.error_line is None for found in every_branch):
        return every_branch
    return _merge(every_branch, _score(source, context, first_branch=True))


def _score(source: str, context: _Source, first_branch: bool) -> list[Definition]:
    data, tree = parse(preprocess(source, context.rules, first_branch).text, "cpp")
    skip = _skipper(data, context.rules)
    found: list[Definition] = []
    stack = [tree.root_node]
    while stack:
        node = stack.pop()
        if node.type == "function_definition" and not _inside_executable(node):
            scored = _scored(data, node, context, skip, first_branch)
            if scored is not None:
                found.append(scored)
        stack.extend(reversed(node.children))
    return found


def _scored(data: bytes, node, context: _Source, skip, first_branch: bool) -> Definition | None:
    if node.child_by_field_name("body") is None:
        return None  # = default, = delete
    split = _definition_name(data, node)
    if split is None:
        return None
    qualifiers, name = split
    function = Function(
        name=name,
        namespace=".".join([context.module, *_enclosing_scopes(data, node), *qualifiers]),
        complexity=complexity(node, _is_decision, skip),
        start_line=start_line(node),
        end_line=end_line(node),
        path=context.path,
        language="cpp",
        start_byte=node.start_byte,
        end_byte=node.end_byte,
    )
    return Definition(
        function, node, data, context.rules.profile, _first_error_line(node), first_branch
    )


def _overlap(a: Function, b: Function) -> bool:
    return a.start_byte < b.end_byte and b.start_byte < a.end_byte


def _take_twin(pool: list[Definition], function: Function) -> Definition | None:
    """Remove and return the pool's entry for the same function: same name, overlapping span."""

    for index, candidate in enumerate(pool):
        if candidate.function.name == function.name and _overlap(candidate.function, function):
            return pool.pop(index)
    return None


def _merge(every_branch: list[Definition], first_branch: list[Definition]) -> list[Definition]:
    """Clean scores from the full parse; a broken function takes a clean first-branch twin.

    Functions only the first-branch parse finds, overlapping nothing kept, are added.
    """

    pool = list(first_branch)
    merged: list[Definition] = []
    for scored in every_branch:
        twin = _take_twin(pool, scored.function)
        better = scored.error_line is not None and twin is not None and twin.error_line is None
        merged.append(twin if better else scored)
    merged.extend(
        extra for extra in pool if not any(_overlap(extra.function, kept.function) for kept in merged)
    )
    return merged


def _report(path: str, found: list[Definition]) -> None:
    fallback = [s.function.name for s in found if s.first_branch]
    broken = [f"{s.function.name} (line {s.error_line})" for s in found if s.error_line is not None]
    if fallback:
        print(
            f"{path}: scored {', '.join(fallback[:3])}{_more(fallback)} with the first branch of "
            "each #if; decisions in the other branches are not counted.",
            file=sys.stderr,
        )
    if broken:
        _warn_parse_errors(path, broken)


def _more(names: list[str]) -> str:
    return f" and {len(names) - 3} more" if len(names) > 3 else ""
