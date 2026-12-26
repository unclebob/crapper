from pathlib import Path

import pytest

from crapper.analyze import analyze_files
from crapper.coverage import load_bundle
from crapper.discover import is_test_file, iter_source_files, language_of
from crapper.languages.r import functions_in_source
from crapper.runners import r_coverage_command, r_package_name, r_packages, run_coverage


def _write(root: Path, relative: str, source: str) -> Path:
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source, encoding="utf-8")
    return path


def _package(root: Path, name: str = "demo") -> None:
    _write(root, "DESCRIPTION", f"Type: Package\nPackage: {name}\nVersion: 0.1.0\n")


def _found(source: str, path: str = "box.R") -> list[tuple[str, str, int]]:
    functions = functions_in_source(source, path, "/proj")
    return [(fn.namespace, fn.name, fn.complexity) for fn in functions]


def _complexity(body: str) -> int:
    return _found(f"f <- function(x, y) {{\n{body}\n}}\n")[0][2]


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("x", 1),
        ("if (x) 1", 2),
        ("if (x) 1 else if (y) 2 else 3", 3),
        ("for (i in x) next", 2),
        ("while (x) break", 2),
        ("repeat break", 2),
        ("x && y || x", 3),
        ("x %||% y", 2),
        ("x & y | x", 1),
        ("x %in% y", 1),
        ("ifelse(x, 1, 2)", 1),
        ('switch(x, a = 1, "b" = 2, stop("no"))', 4),
        ("switch(x, a = , b = 1, 2)", 3),
        ("switch(a = 1, b = 2, EXPR = x)", 3),
        ("base::switch(x, a = 1)", 2),
        ("tryCatch(x, error = function(e) 1, warning = identity, finally = y)", 3),
        ("tryCatch(expr = x, error = identity)", 2),
        ("withCallingHandlers(x, message = identity)", 2),
        ("rlang::try_fetch(x, error = identity)", 2),
        ("other(x, error = identity)", 1),
        ("`||`(x, `if`(y, 1, 2))", 3),
        ("x[a = 1]", 1),
        ("lapply(x, function(i) if (i) 1 else 2)", 2),
        ('"if (x && y)" # if (x) 1', 1),
    ],
)
def test_decisions(body, expected):
    assert _complexity(body) == expected


def test_a_default_argument_belongs_to_its_function():
    assert _found("f <- function(x = if (y) 1 else 2) x\n") == [("box", "f", 2)]


def test_every_assignment_operator_names_a_function():
    source = """
a <- function() 1
b = function() 1
c <<- \\(x) x
(function() 1) -> d
(function() 1) ->> e
"f<-" <- function(x, value) x
`%+%` <- function(a, b) a
print.box <- function(x, ...) x
g$h <- function() 1
i <- j <- function() 1
if (ready) {
  k <- function() 1
}
"""
    assert [name for _namespace, name, _cc in _found(source)] == [
        "a", "b", "c", "d", "e", "f<-", "%+%", "print.box", "g$h", "j", "k",
    ]  # fmt: skip


def test_a_function_without_a_stored_name_is_not_an_entry():
    source = """
lapply(xs, function(x) x)
rows <- lapply(xs, function(x) x)
cached <- memoise(function(x) x)
unnamed <- list(function(x) x)
use(list(a = function(x) x))
use(options = list(a = function(x) x))
total <- 1 + function(x) x
if (function(x) x) 1
rows <- { function(x) x; 1 }
setGeneric("area", function(shape) standardGeneric("area"))
Base <- ggproto("Base", NULL, function(x) x)
setClass("Box", prototype = function(x) x)
levels(x) <- function(x) x
(function() 1)()
"" <- function(x) x
"""
    assert _found(source) == []


def test_a_nested_function_stays_inside_its_function():
    source = """
outer <- function(x) {
  inner <- function(y) if (y) 1 else 2
  tools <- list(a = function() x && y)
  inner(x)
}
"""
    assert _found(source) == [("box", "outer", 3)]


def test_list_elements_are_named_by_their_list():
    source = """
handlers <- list(
  yes = function(x) x,
  deep = list("no" = function(x) if (x) 1),
  size = 3
)
"""
    assert _found(source) == [("box", "handlers$yes", 1), ("box", "handlers$deep$no", 2)]


def test_class_methods_are_namespaced_by_their_class():
    source = """
Stored <- R6::R6Class("Box", public = list(
  n = NULL,
  open = function() if (self$n) 1
), private = list(shut = function() 1), active = list(size = function() 2))
Unnamed <- R6Class(public = list(go = function() 1))
NullName <- R6Class(NULL, list(go = function() 1))
R6Class(public = list(go = function() 1))
R6Class("Odd", inherit = list(go = function() 1))
Account <- setRefClass("Account", fields = list(total = "numeric", due = function(v) 0),
  methods = list(pay = function(x) x))
"""
    assert _found(source) == [
        ("box.Box", "open", 2),
        ("box.Box", "shut", 1),
        ("box.Box", "size", 1),
        ("box.Unnamed", "go", 1),
        ("box.NullName", "go", 1),
        ("box", "go", 1),
        ("box.Account", "due", 1),
        ("box.Account", "pay", 1),
    ]


def test_s4_and_s7_methods_are_namespaced_by_the_first_class():
    source = """
setGeneric("area", function(shape) standardGeneric("area"))
setMethod("area", "Square", function(shape) shape@side^2)
setMethod("+", signature("Square", "Circle"), function(e1, e2) if (e1) 1)
setMethod(definition = function(object) 1, f = "show", signature = "Circle")
setMethod("plain", definition = function(x) x)
setMethod("bad", "Square", function(x) x, valueClass = function(x) x)
setReplaceMethod("side", "Square", function(x, value) x)
setReplaceMethod("none", "Square", valueClass = function(x) x)
setMethod("!", c(x = "Circle"), function(x) x)
setMethod("empty", signature(), function(x) x)
method(area, Circle) <- function(x) x
S7::method(base::print, list(Circle, Square)) <- function(x) x
method() <- function(x) x
"""
    assert _found(source) == [
        ("box.Square", "area", 1),
        ("box.Square", "+", 2),
        ("box.Circle", "show", 1),
        ("box", "plain", 1),
        ("box.Square", "bad", 1),
        ("box.Square", "side<-", 1),
        ("box.Circle", "!", 1),
        ("box", "empty", 1),
        ("box.Circle", "area", 1),
        ("box.Circle", "print", 1),
    ]


def test_ggproto_members_are_namespaced_by_their_class():
    source = """
Geom <- ggplot2::ggproto("GeomBase", NULL,
  size = 1,
  draw = function(self) if (self$size) 1,
  tools = list(scale = function(x) x)
)
Stat <- ggproto(NULL, Geom, compute = function(x) x)
"""
    assert _found(source) == [
        ("box.GeomBase", "draw", 2),
        ("box.GeomBase", "tools$scale", 1),
        ("box.Stat", "compute", 1),
    ]


def test_functions_of_a_class_definition_belong_to_the_class():
    source = """
setClass("Box", slots = c(n = "numeric"), validity = function(object) if (object@n) TRUE)
setValidity("Lid", function(object) TRUE)
setAs("Box", "Lid", function(from) from)
setAs("Box", "Lid", def = NULL, replace = function(from, value) value)
Shape <- S7::new_class("Shape",
  constructor = function() 1, validator = function(self) NULL, other = function() 1)
"""
    assert _found(source) == [
        ("box.Box", "validity", 2),
        ("box.Lid", "validity", 1),
        ("box.Box", "as(Lid)", 1),
        ("box.Box", "as(Lid)<-", 1),
        ("box.Shape", "constructor", 1),
        ("box.Shape", "validator", 1),
    ]


def test_a_function_that_is_the_value_of_an_expression_has_its_name():
    source = """
next_id <- local({
  n <- 0
  step <- function() 1
  function() n && step()
  # the counter
})
pick <- if (ready) function() 1 else {
  function() 2 || 3
}
"""
    assert _found(source) == [
        ("box", "step", 1),
        ("box", "next_id", 2),
        ("box", "pick", 1),
        ("box", "pick", 2),
    ]


def test_a_function_in_another_argument_is_not_the_definition():
    source = """
setAs("Box", "Lid", def = coerce, where = function() 1)
setAs("Box", def = function(from) from)
setAs(function() 1, "Lid", coerce)
setValidity("Lid", method = check, where = function() 1)
setValidity(function() 1)
kept <- local(1, envir = function() 1)
"""
    assert _found(source) == []


def test_local_takes_its_expression_by_name_or_by_position():
    source = """
named <- local(envir = scope, expr = function() 1)
placed <- local(envir = scope, function() 1)
"""
    assert _found(source) == [("box", "named", 1), ("box", "placed", 1)]


def test_unfinished_code_does_not_stop_the_reader():
    assert _found("if(i=h(p,function(),i=function()f(w") == []


def test_namespace_is_the_package_and_the_file(tmp_path):
    source = "f <- function() 1\n"
    _package(tmp_path / "pkg", "demo.kit")

    def namespace(path):
        return functions_in_source(source, path, str(tmp_path))[0].namespace

    assert namespace("pkg/R/search-core.R") == "demo.kit.search-core"
    assert namespace("pkg/scripts/run.r") == "demo.kit.scripts.run"
    assert namespace("R/plain.R") == "plain"
    assert namespace("src/tools/plain.R") == "tools.plain"


def test_a_description_without_a_package_does_not_name_one(tmp_path):
    assert r_package_name(tmp_path) is None
    _write(tmp_path, "DESCRIPTION", "Type: project\nImports: shiny\n")
    assert r_package_name(tmp_path) is None
    source = _write(tmp_path, "R/app.R", "f <- function() 1\n")
    assert r_packages(tmp_path, [source]) == []
    _package(tmp_path)
    assert r_packages(tmp_path, [tmp_path / "app.py"]) == []
    assert r_packages(tmp_path, [source]) == [tmp_path.resolve()]


def test_discovery_skips_testthat_files_and_package_libraries(tmp_path):
    kept = [_write(tmp_path, name, "x\n") for name in ("R/box.R", "R/old.r", "R/test-server.R")]
    for name in ("scripts/test-box.R", "test_box.R", "tests/testthat/helper.R"):
        _write(tmp_path, name, "x\n")
        assert is_test_file(name) is True
    _write(tmp_path, "renv/activate.R", "x\n")
    _write(tmp_path, "packrat/init.R", "x\n")
    assert iter_source_files([tmp_path]) == sorted(path.resolve() for path in kept)
    assert language_of("R/box.R") == "r"
    assert is_test_file("scripts/test-box.sh") is False


def test_lines_are_the_function_and_not_its_name():
    (function,) = functions_in_source("f <-\n  function(x) {\n    x\n  }\n", "box.R", None)
    assert (function.start_line, function.end_line, function.language) == (2, 4, "r")


_LCOV = """\
TN:
SF:{path}
BRDA:1,0,0,1
BRDA:1,0,1,0
DA:1,0
DA:2,3
DA:3,0
BRDA:6,0,0,-
BRDA:6,0,1,-
DA:5,2
DA:6,0
DA:8,2
end_of_record
"""


def _covered_project(root: Path) -> list[Path]:
    _package(root)
    source = "size <- function(x) if (x) 1 else 2\nran <- function() 1\nmissed <- function() 1\n"
    source += "later <- function(x) {\n  y <- x\n  z <- function() if (y) 1\n\n  z\n}\n"
    return [_write(root, "R/box.R", source)]


def test_a_covr_report_scores_branches_and_the_other_lines(tmp_path, monkeypatch, capsys):
    files = _covered_project(tmp_path)
    commands = []

    def run(command, cwd):
        commands.append((command, cwd))
        if "lcov" in command[2]:
            Path(command[3]).write_text(_LCOV.format(path=files[0].as_posix()), encoding="utf-8")
        return 0

    monkeypatch.setattr("crapper.runners.shutil.which", lambda _name: "Rscript")
    monkeypatch.setattr("crapper.runners.run_shell", run)
    run_coverage(tmp_path, files, None)

    report = tmp_path.resolve() / "target" / "coverage" / "r" / "lcov.info"
    assert commands[1] == (r_coverage_command(report), tmp_path.resolve())
    assert capsys.readouterr().err == ""
    entries = analyze_files(files, tmp_path, load_bundle(tmp_path))
    assert {entry.name: entry.coverage for entry in entries} == {
        "size": 50.0,
        "ran": 100.0,
        "missed": 0.0,
        "later": 50.0,
    }


def test_each_r_package_is_measured_in_its_own_directory(tmp_path, monkeypatch):
    files = []
    for name in ("one", "two"):
        _package(tmp_path / name, name)
        files.append(_write(tmp_path / name, "R/box.R", "f <- function() 1\n"))
    monkeypatch.setattr("crapper.runners.shutil.which", lambda _name: "Rscript")
    where = []
    monkeypatch.setattr("crapper.runners.run_shell", lambda _command, cwd: where.append(cwd) or 0)
    run_coverage(tmp_path, files, None)
    root = tmp_path.resolve()
    assert where == [root / "one", root / "one", root / "two", root / "two"]


@pytest.mark.parametrize(
    ("which", "codes", "warning"),
    [
        (None, [], "Rscript is not on the path"),
        ("Rscript", [1], "R cannot load covr 4.1.0 or later"),
        ("Rscript", [0, 1], "R coverage exited 1"),
    ],
)
def test_r_coverage_that_cannot_run_is_reported(
    tmp_path, monkeypatch, capsys, which, codes, warning
):
    files = _covered_project(tmp_path)
    remaining = list(codes)
    monkeypatch.setattr("crapper.runners.shutil.which", lambda _name: which)
    monkeypatch.setattr("crapper.runners.run_shell", lambda *_args: remaining.pop(0))
    run_coverage(tmp_path, files, None)
    assert warning in capsys.readouterr().err
    assert remaining == []


@pytest.mark.parametrize("which", [None, "Rscript"])
def test_an_r_run_without_a_result_forgets_the_previous_report(tmp_path, monkeypatch, which):
    files = _covered_project(tmp_path)
    old = _write(tmp_path, "target/coverage/r/lcov.info", _LCOV.format(path="R/box.R"))
    monkeypatch.setattr("crapper.runners.shutil.which", lambda _name: which)
    monkeypatch.setattr("crapper.runners.run_shell", lambda *_args: 1)
    run_coverage(tmp_path, files, None)
    assert not old.exists()


def test_r_code_outside_a_package_is_not_measured(tmp_path, monkeypatch, capsys):
    source = _write(tmp_path, "analysis.R", "f <- function() 1\n")
    monkeypatch.setattr("crapper.runners.run_shell", lambda *_args: pytest.fail("ran"))
    run_coverage(tmp_path, [source], None)
    assert "No R package DESCRIPTION" in capsys.readouterr().err
