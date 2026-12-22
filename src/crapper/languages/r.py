"""R functions, methods, and cyclomatic complexity.

Decision points are `if`, `for`, `while`, `repeat`, each `switch` alternative
that has a value, each `tryCatch` handler, `&&` / `||`, and `%||%`. The
vectorized `ifelse()`, `&`, and `|` compute on whole vectors and are not
decisions.

A function stored under a name outside any other function is an entry:
`f <- function`, a named element of a `list(...)`, an R6 or reference class
method, `setMethod`, and S7's `method(generic, class) <- function`. Every other
function stays inside the one that encloses it. The namespace is the package
and the file (`pkg.file`), or `pkg.file.Class` for a method.
"""

import re
from pathlib import Path

from crapper.languages.treesitter import (
    absolute_path,
    complexity,
    end_line,
    parse,
    start_line,
    strip_root,
    strip_src,
)
from crapper.model import Function
from crapper.runners import r_package_name

_DECISIONS = {"if_statement", "for_statement", "while_statement", "repeat_statement"}
_LOGIC = {"&&", "||", "%||%"}
_HANDLER_CALLS = {"tryCatch", "withCallingHandlers", "try_fetch"}
_NOT_HANDLERS = {"expr", "finally"}

_ASSIGN_LEFT = {"<-", "<<-", "="}
_ASSIGN_RIGHT = {"->", "->>"}
_TARGETS = {"identifier", "string", "extract_operator", "subset", "subset2"}

# Formals of each class generator, class name first, and the ones holding methods.
_GENERATORS = {
    "R6Class": (("classname", "public", "private", "active"), {"public", "private", "active"}),
    "setRefClass": (("Class", "fields", "contains", "methods"), {"methods"}),
}
_S4_DEFINITIONS = {"setMethod": "", "setReplaceMethod": "<-"}


def _package_file(file: Path) -> tuple[str, str] | None:
    """The package that owns a file, and the file's path inside it."""

    for directory in file.parents:
        name = r_package_name(directory)
        if name is not None:
            return name, file.relative_to(directory).as_posix()
    return None


def _dotted(relative: str) -> str:
    stem = re.sub(r"\.[Rr]$", "", relative)
    return re.sub(r"^R/", "", stem).strip("/").replace("/", ".")


def _file_namespace(path: str, project_root: str | None) -> str:
    owned = _package_file(Path(absolute_path(path, project_root)))
    if owned is None:
        return _dotted(strip_src(strip_root(path.replace("\\", "/"), project_root)))
    package, relative = owned
    return f"{package}.{_dotted(relative)}"


def _text(node) -> str:
    return node.text.decode("utf-8")


def _name_text(node) -> str:
    """A name as R sees it: without backticks, quotes, or a `pkg::` prefix."""

    if node.type == "string":
        content = node.child_by_field_name("content")
        return "" if content is None else _text(content)
    if node.type == "namespace_operator":
        name = node.child_by_field_name("rhs")
        return "" if name is None else _name_text(name)
    return _text(node).strip("`")


def _call_name(node) -> str | None:
    if node is None or node.type != "call":
        return None
    return _name_text(node.child_by_field_name("function"))


def _call_of(argument):
    """The call an argument belongs to. Its direct parent is the argument list."""

    return argument.parent.parent


def _argument_name(argument) -> str | None:
    name = argument.child_by_field_name("name")
    if name is None:
        return None
    return _name_text(name)


def _matched(call, formals: tuple[str, ...]) -> dict:
    """Argument values by formal: named ones first, then the rest in order, as R does."""

    named = {}
    positional = []
    for argument in call.child_by_field_name("arguments").children:
        if argument.type != "argument":
            continue
        name = _argument_name(argument)
        value = argument.child_by_field_name("value")
        if name is None:
            positional.append(value)
        else:
            named[name] = value
    free = [formal for formal in formals if formal not in named]
    return {**named, **dict(zip(free, positional))}


def _is_alternative(argument) -> bool:
    """A `switch` alternative. `a = ,` falls through to the next one and has no value."""

    selector = _matched(_call_of(argument), ("EXPR",)).get("EXPR")
    return argument.child_by_field_name("value") != selector


def _is_handler(argument) -> bool:
    name = _argument_name(argument)
    return name is not None and name not in _NOT_HANDLERS


def _is_branch_argument(argument) -> bool:
    if argument.child_by_field_name("value") is None:
        return False
    called = _call_name(_call_of(argument))
    if called == "switch":
        return _is_alternative(argument)
    return called in _HANDLER_CALLS and _is_handler(argument)


def _is_decision(node) -> bool:
    if node.type == "argument":
        return _is_branch_argument(node)
    if node.type == "binary_operator":
        return _text(node.child_by_field_name("operator")) in _LOGIC
    return node.type in _DECISIONS


def _skip(_node) -> bool:
    return False


def _first_class(node) -> str | None:
    """The first class of `"A"`, `A`, `signature("A", "B")`, or `list(A, B)`."""

    while node is not None and node.type == "call":
        node = _matched(node, ("first",)).get("first")
    if node is None:
        return None
    return _name_text(node)


def _s7_method(target) -> tuple[str, str | None] | None:
    """`method(generic, class) <- function`."""

    if _call_name(target) != "method":
        return None
    found = _matched(target, ("generic", "signature"))
    if "generic" not in found:
        return None
    return _name_text(found["generic"]), _first_class(found.get("signature"))


def _assigned(assignment, value) -> tuple[str, str | None] | None:
    operator = _text(assignment.child_by_field_name("operator"))
    left = assignment.child_by_field_name("lhs")
    right = assignment.child_by_field_name("rhs")
    if operator in _ASSIGN_RIGHT:
        left, right = right, left
    elif operator not in _ASSIGN_LEFT:
        return None
    if right != value:
        return None
    if left.type in _TARGETS:
        return _name_text(left), None
    return _s7_method(left)


def _s4_method(call, value) -> tuple[str, str | None] | None:
    found = _matched(call, ("f", "signature", "definition"))
    if found.get("definition") != value or "f" not in found:
        return None
    name = _name_text(found["f"]) + _S4_DEFINITIONS[_call_name(call)]
    return name, _first_class(found.get("signature"))


def _generator_class(members) -> tuple[bool, str | None]:
    """Whether a `list(...)` holds a class's methods, and the name of that class."""

    if members.parent is None or members.parent.type != "argument":
        return False, None
    generator = _call_of(members.parent)
    formals, holders = _GENERATORS.get(_call_name(generator), ((), set()))
    found = _matched(generator, formals) if formals else {}
    if not any(found.get(holder) == members for holder in holders):
        return False, None
    class_name = found.get(formals[0])
    if class_name is not None and class_name.type == "string":
        return True, _name_text(class_name)
    stored = _stored_as(generator)
    return True, None if stored is None else stored[0]


def _element(argument) -> tuple[str, str | None] | None:
    """A named element of a `list(...)`: a class's method, or `stored$name`."""

    name = _argument_name(argument)
    members = _call_of(argument)
    if not name:
        return None
    is_method, class_name = _generator_class(members)
    if is_method:
        return name, class_name
    stored = _stored_as(members)
    if stored is None:
        return None
    return f"{stored[0]}${name}", stored[1]


def _stored_as(node) -> tuple[str, str | None] | None:
    """The name and class an expression is stored under, or None when it has no name."""

    parent = node.parent
    while parent is not None and parent.type == "parenthesized_expression":
        node, parent = parent, parent.parent
    if parent is None:
        return None
    if parent.type == "binary_operator":
        return _assigned(parent, node)
    if parent.type != "argument":
        return None
    called = _call_name(_call_of(parent))
    if called == "list":
        return _element(parent)
    if called in _S4_DEFINITIONS:
        return _s4_method(_call_of(parent), node)
    return None


def _outermost_functions(root):
    stack = [root]
    while stack:
        node = stack.pop()
        if node.type == "function_definition":
            yield node
            continue
        stack.extend(reversed(node.children))


def functions_in_source(
    source: str, path: str, project_root: str | None = None
) -> list[Function]:
    _data, tree = parse(source, "r")
    module = _file_namespace(path, project_root)
    found: list[Function] = []
    for node in _outermost_functions(tree.root_node):
        stored = _stored_as(node)
        if stored is None or not stored[0]:
            continue
        name, class_name = stored
        found.append(
            Function(
                name=name,
                namespace=f"{module}.{class_name}" if class_name else module,
                complexity=complexity(node, _is_decision, _skip),
                start_line=start_line(node),
                end_line=end_line(node),
                path=path,
                language="r",
            )
        )
    return found
