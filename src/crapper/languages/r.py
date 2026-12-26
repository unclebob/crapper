"""R functions, methods, and cyclomatic complexity.

Decision points are `if`, `for`, `while`, `repeat`, each `switch` alternative
that has a value, each `tryCatch` handler, `&&` / `||`, and `%||%`. The
vectorized `ifelse()`, `&`, and `|` compute on whole vectors and are not
decisions. An operator called as a function, `` `||`(x, y) ``, is the operator.

A function stored under a name outside any other function is an entry:
`f <- function`, a named element of a `list(...)`, an R6, reference class, or
ggproto method, and the functions given to `setMethod`, `setAs`, `setValidity`,
`setClass`, S7's `new_class`, and `method(generic, class) <- function`. Every
other function stays inside the one that encloses it. The namespace is the
package and the file (`pkg.file`), or `pkg.file.Class` for a method.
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
_CALLED_DECISIONS = {"if", "for", "while", "repeat", *_LOGIC}
_HANDLER_CALLS = {"tryCatch", "withCallingHandlers", "try_fetch"}
_NOT_HANDLERS = {"expr", "finally"}

_ASSIGN_LEFT = {"<-", "<<-", "="}
_ASSIGN_RIGHT = {"->", "->>"}
_TARGETS = {"identifier", "string", "extract_operator", "subset", "subset2"}

# Formals of each class generator, class name first, and the ones listing functions.
_GENERATORS = {
    "R6Class": (("classname", "public", "private", "active"), {"public", "private", "active"}),
    "setRefClass": (("Class", "fields", "contains", "methods"), {"fields", "methods"}),
}
# Calls that take a class's functions directly: the formal naming the class, and
# the arguments that are its functions. None is every named argument.
_CLASS_CALLS = {
    "ggproto": ("_class", None),
    "setClass": ("Class", {"validity"}),
    "new_class": ("name", {"constructor", "validator"}),
}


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
    """The function a call names. Unfinished code can hold arguments outside any call."""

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


def _arguments(call) -> list:
    arguments = call.child_by_field_name("arguments").children
    return [child for child in arguments if child.type == "argument"]


def _matched(call, formals: tuple[str, ...]) -> dict:
    """Argument values by formal: named ones first, then the rest in order, as R does."""

    named = {}
    positional = []
    for argument in _arguments(call):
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
    if node.type == "call":
        return _call_name(node) in _CALLED_DECISIONS
    return node.type in _DECISIONS


def _skip(_node) -> bool:
    return False


def _first_class(node) -> str | None:
    """The first class of `"A"`, `A`, `signature("A", "B")`, `c(x = "A")`, or `list(A, B)`."""

    while node is not None and node.type == "call":
        arguments = _arguments(node)
        node = arguments[0].child_by_field_name("value") if arguments else None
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
    return _name_text(found["f"]), _first_class(found.get("signature"))


def _s4_replacement(call, value) -> tuple[str, str | None] | None:
    found = _s4_method(call, value)
    if found is None:
        return None
    return f"{found[0]}<-", found[1]


def _s4_coercion(call, value) -> tuple[str, str | None] | None:
    """`setAs(from, to, def, replace)` is `as(to)`, and `as(to)<-`, of the class `from`."""

    found = _matched(call, ("from", "to", "def", "replace"))
    target = _first_class(found.get("to"))
    if target is None or value not in (found.get("def"), found.get("replace")):
        return None
    replaces = found.get("replace") == value
    return f"as({target})<-" if replaces else f"as({target})", _first_class(found.get("from"))


def _s4_validity(call, value) -> tuple[str, str | None] | None:
    found = _matched(call, ("Class", "method"))
    if found.get("method") != value:
        return None
    return "validity", _first_class(found.get("Class"))


_DEFINITIONS = {
    "setMethod": _s4_method,
    "setReplaceMethod": _s4_replacement,
    "setAs": _s4_coercion,
    "setValidity": _s4_validity,
}


def _class_name(call, given) -> str | None:
    """The class a generator call names in a string, or the name it is stored under."""

    if given is not None and given.type == "string":
        return _name_text(given)
    stored = _stored_as(call)
    return None if stored is None else stored[0]


def _generator_class(members) -> tuple[bool, str | None]:
    """Whether a `list(...)` holds a class's methods, and the name of that class."""

    if members.parent.type != "argument":
        return False, None
    generator = _call_of(members.parent)
    called = _call_name(generator)
    if called not in _GENERATORS:
        return False, None
    formals, holders = _GENERATORS[called]
    found = _matched(generator, formals)
    if not any(found.get(holder) == members for holder in holders):
        return False, None
    return True, _class_name(generator, found.get(formals[0]))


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


def _class_function(argument) -> tuple[str, str | None] | None:
    """`draw = function` in a `ggproto(...)`, or `validity = function` in a `setClass(...)`."""

    call = _call_of(argument)
    formal, functions = _CLASS_CALLS[_call_name(call)]
    name = _argument_name(argument)
    if not name or (functions is not None and name not in functions):
        return None
    return name, _class_name(call, _matched(call, (formal,)).get(formal))


def _last_expression(braces):
    return [child for child in braces.named_children if child.type != "comment"][-1]


def _passes_on(parent, node) -> bool:
    """Whether the value of `node` is also the value of the expression around it."""

    if parent.type == "parenthesized_expression":
        return True
    if parent.type == "braced_expression":
        return _last_expression(parent) == node
    if parent.type == "if_statement":
        return parent.child_by_field_name("condition") != node
    return False


def _is_local_value(argument, node) -> bool:
    """Whether `node` is the expression a `local(expr, envir)` evaluates."""

    call = _call_of(argument)
    return _call_name(call) == "local" and _matched(call, ("expr",)).get("expr") == node


def _whole_value(node):
    """The outermost expression whose value is `node`.

    `f <- local({ n <- 0; function() n })` and `f <- if (x) function() 1 else
    function() 2` store their functions under `f`.
    """

    while node.parent is not None:
        parent = node.parent
        if parent.type == "argument" and _is_local_value(parent, node):
            node = _call_of(parent)
        elif _passes_on(parent, node):
            node = parent
        else:
            break
    return node


def _stored_as(node) -> tuple[str, str | None] | None:
    """The name and class an expression is stored under, or None when it has no name."""

    node = _whole_value(node)
    parent = node.parent
    if parent is None:
        return None
    if parent.type == "binary_operator":
        return _assigned(parent, node)
    if parent.type != "argument":
        return None
    called = _call_name(_call_of(parent))
    if called == "list":
        return _element(parent)
    if called in _DEFINITIONS:
        return _DEFINITIONS[called](_call_of(parent), node)
    if called in _CLASS_CALLS:
        return _class_function(parent)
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
