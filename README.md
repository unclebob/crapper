# crapper

CRAP scores for Clojure, Java, Go, TypeScript, Rust, Python, Swift, and R. One run detects the language of each source file, applies that language's complexity and coverage rules, and writes the snapshot [uml-viewer](https://github.com/unclebob/uml-viewer) already reads.

The formula is the one from [crap4clj](https://github.com/unclebob/crap4clj), [crap4java](https://github.com/unclebob/crap4java), and [crap4go](https://github.com/unclebob/crap4go):

```text
CRAP = CC² × (1 − coverage)³ + CC
```

`CC` is cyclomatic complexity. `coverage` is the fraction of the function exercised by tests. A score of 1–5 is low risk, 5–30 is worth a look, and 30+ is complex and under-tested.

## Run

```bash
./crapper
```

The first run creates `.venv` and installs the tool. From a project root it walks the tree, skips `test`, `spec`, `vendor`, `node_modules`, `renv`, and `target`, and writes two results:

- a table on stdout, worst score first
- `.metrics/crap.edn`, replaced on every successful analysis

```bash
./crapper --no-coverage                  # complexity only; coverage is N/A
./crapper --use-existing-coverage        # read reports already on disk
./crapper src/demo/core.clj src/ui       # these files and trees
./crapper --changed                      # git additions and edits
./crapper combat                         # path fragment, same idea as crap4clj
./crapper --threshold 30                 # exit 2 when the worst score is higher
```

## Snapshot

`.metrics/crap.edn` has the same shape crap4clj writes:

```clojure
{:entries [{:name "place"
            :namespace "demo.Board"
            :complexity 3
            :coverage 75.0
            :crap 3.1}]}
```

uml-viewer groups entries by `:namespace` and joins each operation on `:name`. `nil` coverage is what `--no-coverage` writes: complexity only, and CRAP is `nil` too. A function the coverage report does not mention scores 0%.

| Language | `:namespace` | `:name` |
| --- | --- | --- |
| Clojure | the `ns` | the `defn` / `defn-` name |
| Java | `package.Class`, or `package.Outer.Inner` | the method name |
| Go | the package import path, or `import/path.Receiver` | the function or method name |
| TypeScript | the dotted module path, or `module.Class` | the function or method name |
| Rust | `crate::module`, or `crate::module::Type` | the function or method name |
| Python | the dotted module path, or `module.Class` | the function or method name |
| Swift | the module, or `Module.Type` | the function, method, initializer, subscript, or property |
| R | `package.file`, or `package.file.Class` | the function or method name |

Rename or move is a new entry. There is no identity matching across runs.

## What each language counts

Clojure follows crap4clj: `if` / `when` and their variants, `and`, `or`, `loop`, `catch`, and each clause of `cond`, `condp`, `case`, `cond->`, `cond->>`, `some->`, and `some->>`. Coverage prefers Cloverage's per-line form counts and falls back to LCOV.

Java follows crap4java: `if`, loops, `catch`, `?:`, each `switch` label, and `&&` / `||`. Constructors and methods inside anonymous classes are omitted. Coverage is JaCoCo's `INSTRUCTION` counter.

Go follows crap4go: `if`, `for`, `range`, each `switch` and `select` clause, and `&&` / `||`. Coverage is `go test -coverprofile`, which names each file by its module import path (the `module` line of the nearest `go.mod` plus the path inside that module). crapper and mutator look a file up by that name first, then by the longest matching path suffix.

TypeScript, TSX, and JavaScript (`.js`, `.jsx`, `.mjs`, `.cjs`) use the same structural decisions as Java, including `&&` inside JSX, plus `??` and `?.`. Top-level functions, class methods, and top-level arrow functions are entries. An inline Express callback — `.get`, `.post`, `.put`, `.patch`, `.delete`, `.head`, `.options`, `.all`, `.use`, and `.route(path).get(...)` — is its own entry, named `GET /users`. A second callback on that same route is `GET /users#2`. Its decisions are not also charged to the enclosing function. Other nested callbacks stay inside the enclosing function. Coverage is LCOV. When the report has branch records (`BRDA`) inside a function, the score uses those branches; a function with no branches uses line hits. A `coverage` script is used as-is. A Vitest project runs `vitest --coverage` (installing `@vitest/coverage-v8` into `node_modules` when it is missing, without editing `package.json`). Other test scripts are wrapped in `c8`.

Rust counts `if`, loops, each `match` arm, `?`, and `&&` / `||`. `mod tests` is skipped. Coverage is LCOV from `cargo llvm-cov` or `cargo tarpaulin`, run in the nearest directory that contains `Cargo.toml`. When neither tool is installed, the run installs `cargo-llvm-cov`.

Python counts `if`, `elif`, `for`, `while`, `except`, each `match` case, a comprehension filter, a conditional expression, and each `and` / `or`. Nested functions stay inside the enclosing function. Coverage is LCOV from `coverage.py`, running pytest when the project uses it and `unittest` otherwise. `coverage` and `pytest` are installed into the project's interpreter when they are missing.

Swift counts `if` (each `else if` is another `if`), `guard`, `for`, `while`, `repeat-while`, each `catch`, `?:`, each `switch` case including `default`, `&&`, `||`, `??`, and optional chaining (`a?.b`, `a?[i]`, `a?()`). These are not decisions: `try` / `try?` / `try!`, `as?` / `as!` / `is`, a `where` clause, `#if`, and the `?` on an optional type (`Int?`) or a failable `init?`. One `if` or `guard` is one decision even when it lists several conditions. `case 1, 2` is one case. Operators inside a string or a comment are not decisions; an interpolated expression is. `#if` does not hide the branches the grammar still parses.

Entries are top-level functions, methods on classes, structs, enums, actors, extensions, and protocols, initializers, deinitializers, subscripts, computed properties, and property observers. A requirement or accessor with no statements, such as `{ get set }`, is not an entry. `get`, `set`, `willSet`, and `didSet` stay inside the property. A closure stored directly in a `let` or `var` is an entry. Any other closure stays inside the enclosing function, the same way a nested callback stays inside its function in TypeScript. A type declared inside a function keeps its own methods, and those methods are not also charged to the outer function.

The namespace is the module, or `Module.Type` for a member (`Module.Outer.Inner` for a nested type, `Module.Array` for an extension). The module is the SwiftPM target whose path contains the file, otherwise the directory under `Sources/`, otherwise the nearest `.xcworkspace`, or an `.xcodeproj` when that directory has no workspace, otherwise the dotted directory path with `src/` removed. uml-viewer groups on that namespace and joins `:name`. mutator uses the same function list, including each entry's byte span, so a nested closure's mutations belong to the enclosing function.

R counts `if`, `for`, `while`, `repeat`, each `switch` alternative that has a value, each condition handler of `tryCatch`, `withCallingHandlers`, and `try_fetch`, `&&`, `||`, and `%||%` (R's `??`). `ifelse()`, `&`, and `|` work on whole vectors and are not decisions, and neither is `finally`. In `switch(x, a = , b = 1, 2)` the empty `a` shares `b`'s branch, so there are two. An operator called as a function, `` `||`(x, y) ``, counts as the operator.

An R entry is a function stored under a name outside any other function. `f <- function(x) ...` is `f`, whichever assignment operator it uses, and an S3 method is `print.box`. `f <- local({ n <- 0; function() n })` and a function chosen by `if` are `f` too. A named element of a list is `handlers$yes`. A nested function stays inside the enclosing function.

These belong to a class. When a signature lists several classes, the first one is used.

| R code | Entries |
| --- | --- |
| `R6Class` | the functions in `public`, `private`, and `active` |
| `setRefClass` | the functions in `methods` and `fields` |
| `ggproto` | each named function |
| `setMethod`, `setReplaceMethod` | the method, or `name<-` |
| `setAs(from, to, ...)` | `as(to)` of the class `from`, and `as(to)<-` for its `replace` function |
| `setClass(validity = )`, `setValidity` | `validity` |
| S7 `new_class` | `constructor` and `validator` |
| S7 `method(generic, class) <- function` | the method |

A function that is only an argument, such as the one in `memoise(function(x) ...)`, `assign("f", function(x) ...)`, or a top-level `lapply`, is not an entry. Neither is the function in `setGeneric` or S7's `new_generic`, which chooses a method rather than being one. Methods added with R6's `$set()` or a reference class's `$methods()` are not entries either.

The R namespace starts with the `Package` of the nearest `DESCRIPTION`, followed by the file's dotted path without `R/`: `R/search.R` in package `demo` is `demo.search`. Without a package it is the dotted path alone. `renv` and `packrat` are skipped, and so are `test-*.R` and `test_*.R`, except in a package's `R/` directory, which holds no tests.

## Coverage commands

By default a run deletes the previous report for each language it is about to measure and regenerates it:

| Language | Command | Report |
| --- | --- | --- |
| Clojure | `clj -M:cov --lcov` (needs `deps.edn` or `bb.edn`) | `target/coverage/` |
| Java | JaCoCo Maven plugin `0.8.12` in each module with `pom.xml` | `target/site/jacoco/jacoco.xml` |
| Go | `go test ./... -coverprofile=...` | `target/coverage/go/coverage.out` |
| TypeScript | `npm run coverage`, or Vitest `--coverage`, or `npx c8 ... npm test` | `coverage/lcov.info` or `target/coverage/typescript/lcov.info` |
| Rust | `cargo llvm-cov` or `cargo tarpaulin`, per Cargo package | `target/coverage/rust/lcov.info` |
| Python | `coverage run` with pytest or unittest, then `coverage lcov` | `target/coverage/python/lcov.info` |
| Swift | `swift test --enable-code-coverage`, then `llvm-cov export` (JSON by default); or `xcodebuild test -enableCodeCoverage YES` and `xcrun xccov view --report --json` | `target/coverage/swift/**/*.json` |
| R | `covr::package_coverage()`, then `covr::lcov()`, in each package with a `DESCRIPTION` | `target/coverage/r/lcov.info` |

A missing tool or a failed test run scores that language at 0% and still writes the snapshot. Pass `--coverage-command` to replace those defaults with one command of your own. `--no-coverage` is the run that leaves coverage and CRAP as N/A.

Swift coverage is region coverage. llvm-cov code regions count; branch, gap, skipped, and expansion regions do not. A report with no function regions uses segments that carry a count. An xccov report joins a function on `lineNumber` and uses `coveredLines` / `executableLines`. A path in the report may be absolute; the file is matched by suffix, as the other languages are.

Each llvm-cov region is `(start_line, end_line, count)` on `SwiftFile.regions`. `SwiftFile.line_covered(line)` is true when the innermost region containing that line has a count greater than zero. A nested region with count zero leaves its lines uncovered, and a line in no region is uncovered. A segment is one line, so its start and end are the same. CRAP still counts each region once, and only when its start line lies in the function. An xccov summary stays `(line, covered, executable)` and is not a region, so `line_covered` does not read it.

R coverage needs `Rscript` on the path and covr 4.1.0 or later, the first release with `lcov()`, in a library the project can load. crapper does not install covr, because in an renv project that would change the project's library. A failing test is reported and the lines that ran still count. R code that is not in a package has no standard test run, so it is skipped; use `--coverage-command`, or put an LCOV report at `target/coverage/r/lcov.info`. To produce a package's report on another machine, run this in the package and then pass `--use-existing-coverage`:

```r
dir.create("target/coverage/r", recursive = TRUE)
options(covr.full_traversal = TRUE, covr.branch_coverage = TRUE)
covr::lcov(covr::package_coverage(allow_failures = TRUE), "target/coverage/r/lcov.info")
```

`covr.full_traversal` traces functions kept in a list, such as `handlers$yes`. Without it covr leaves them out and they score 0%. `covr.branch_coverage` records which sides of each `if` and `switch` ran. In R a line with branches counts each branch, and any other line counts once. Without the option a tested one-line `if (x) 1 else 2` scores 0% until both sides run, because covr counts a line only when all of it ran.

covr loses the counts of a process that the tests start and then kill, such as a parallel worker, and says so in its output. R code inside R Markdown or Quarto documents is not read.

## Swift coverage on a Mac

iOS coverage is produced by Xcode on a Mac. crapper runs the commands below when `swift` or `xcodebuild` is on the path. To score a report that was produced on another machine, put the JSON under `target/coverage/swift/` and pass `--use-existing-coverage`.

Swift package:

```bash
swift test --enable-code-coverage
bin="$(xcrun --find llvm-cov)"
profdata="$(find .build -path '*/codecov/default.profdata' -print -quit)"
base="$(swift build --show-bin-path)"
binary="$(find "$base" -type f -path '*.xctest/Contents/MacOS/*Tests' ! -path '*.dSYM/*' -print -quit)"
mkdir -p target/coverage/swift
"$bin" export -instr-profile="$profdata" "$binary" \
  > target/coverage/swift/llvm-cov.json
```

`llvm-cov export` writes JSON without `-format=json`. Apple LLVM 21 rejects that flag. On a current toolchain the test binary is `NameTests` inside `NameTests.xctest/Contents/MacOS`, under the directory `swift build --show-bin-path` prints. Older toolchains call it `PackageTests` (on Linux the `.xctest` file itself is the executable). When `xcrun` is missing, llvm-cov beside `swift` is the next place to look. crapper falls back to searching `.build` when `swift build --show-bin-path` prints nothing.

Xcode, including an iOS app. The scheme has to be shared (`xcshareddata/xcschemes`). Use `-workspace App.xcworkspace` when the app has a workspace.

```bash
xcodebuild test -project App.xcodeproj -scheme App \
  -enableCodeCoverage YES \
  -resultBundlePath target/coverage/swift/Test.xcresult
xcrun xccov view --report --json target/coverage/swift/Test.xcresult \
  > target/coverage/swift/xccov.json
```

## Development

```bash
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
```
