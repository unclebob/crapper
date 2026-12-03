"""Run each language's coverage tool, then leave the reports for the loader.

Failures are reported to the caller. Reports from a failed or unavailable
tool must not be mistaken for current coverage.
"""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

from crapper.discover import is_test_file, language_of

_MAVEN = [
    "mvn",
    "-q",
    "org.jacoco:jacoco-maven-plugin:0.8.12:prepare-agent",
    "test",
    "org.jacoco:jacoco-maven-plugin:0.8.12:report",
]


def _warn(message: str) -> None:
    print(message, file=sys.stderr)


def _show(command: str | list[str]) -> str:
    if isinstance(command, str):
        return command
    return " ".join(shlex.quote(part) for part in command)


def run_shell(command: str | list[str], cwd: Path) -> int:
    """Run a coverage command.

    A list is an argument vector and does not go through a shell, so a path
    with spaces or metacharacters stays one argument. A string is a command
    the user typed in `--coverage-command` and runs in a shell.
    """

    _warn(f"+ ({cwd}) {_show(command)}")
    try:
        if isinstance(command, str):
            completed = subprocess.run(command, cwd=cwd, shell=True)
        else:
            completed = subprocess.run(list(command), cwd=cwd)
    except OSError as exc:
        _warn(f"Coverage command failed to start: {exc}")
        return 127
    return completed.returncode


def nearest_marker(start: Path, marker: str, stop: Path) -> Path | None:
    current = start if start.is_dir() else start.parent
    stop = stop.resolve()
    while True:
        if (current / marker).is_file():
            return current
        if current == stop or current.parent == current:
            return None
        current = current.parent


def _clean_dir(path: Path) -> None:
    if path.exists():
        shutil.rmtree(path)


def _remove_file(path: Path) -> None:
    if path.is_file():
        path.unlink()


_COVERAGE_DIRS = {"typescript", "rust", "go", "python", "haskell", "d", "swift"}


def _outside_language_dirs(coverage: Path, path: Path) -> bool:
    relative = path.relative_to(coverage)
    if path.name in _COVERAGE_DIRS:
        return False
    return not _COVERAGE_DIRS.intersection(relative.parts)


def _remove_cloverage_html(coverage: Path) -> None:
    for path in coverage.rglob("*.html"):
        if not _outside_language_dirs(coverage, path):
            continue
        path.unlink()


def _remove_empty_dirs(coverage: Path) -> None:
    directories = [path for path in coverage.rglob("*") if path.is_dir()]
    for path in sorted(directories, reverse=True):
        if not _outside_language_dirs(coverage, path):
            continue
        try:
            path.rmdir()
        except OSError:
            continue


def _clean_clojure(root: Path) -> None:
    """Remove Cloverage's HTML and top-level lcov without touching other reports.

    Other languages keep their directories. Files that are not Cloverage HTML
    stay, including anything a project keeps under target/coverage itself.
    """

    coverage = root / "target" / "coverage"
    if not coverage.is_dir():
        return
    lcov = coverage / "lcov.info"
    if lcov.is_file():
        lcov.unlink()
    _remove_cloverage_html(coverage)
    _remove_empty_dirs(coverage)


_VITEST_CONFIGS = (
    "vitest.config.ts",
    "vitest.config.mts",
    "vitest.config.cts",
    "vitest.config.js",
    "vitest.config.mjs",
    "vitest.config.cjs",
)


class PackageJsonError(Exception):
    """package.json is present and cannot be read as an object."""


def _package_json(package: Path) -> dict | None:
    path = package / "package.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise PackageJsonError(f"{path}: {exc.msg}") from exc
    if not isinstance(data, dict):
        raise PackageJsonError(f"{path}: expected a JSON object")
    return data


def _uses_vitest(package: Path, scripts: dict) -> bool:
    if "vitest" in str(scripts.get("test", "")):
        return True
    return any((package / name).is_file() for name in _VITEST_CONFIGS)


def _vitest_version(package: Path) -> str | None:
    installed = package / "node_modules" / "vitest" / "package.json"
    if installed.is_file():
        try:
            data = json.loads(installed.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            _warn(f"{installed}: {exc.msg}")
            data = None
        if isinstance(data, dict) and isinstance(data.get("version"), str):
            return data["version"]
    return None


def _manifest_snapshot(package: Path) -> dict[Path, bytes | None]:
    snapshot: dict[Path, bytes | None] = {}
    for name in ("package.json", "package-lock.json", "npm-shrinkwrap.json"):
        path = package / name
        snapshot[path] = path.read_bytes() if path.is_file() else None
    return snapshot


def _restore_manifests(snapshot: dict[Path, bytes | None]) -> None:
    for path, content in snapshot.items():
        if content is None:
            if path.is_file():
                path.unlink()
        elif not path.is_file() or path.read_bytes() != content:
            path.write_bytes(content)


def _ensure_vitest_coverage(package: Path) -> bool:
    """Vitest collects coverage itself. c8 never sees its worker processes."""

    if (package / "node_modules" / "@vitest" / "coverage-v8").is_dir():
        return True
    version = _vitest_version(package)
    spec = f"@vitest/coverage-v8@{version}" if version else "@vitest/coverage-v8"
    _warn(
        f"Installing {spec} so Vitest can write LCOV. "
        "package.json and the lockfile are restored afterward."
    )
    snapshot = _manifest_snapshot(package)
    try:
        code = run_shell(
            ["npm", "install", "--no-save", "--no-package-lock", spec],
            package,
        )
    finally:
        _restore_manifests(snapshot)
    ready = code == 0 and (package / "node_modules" / "@vitest" / "coverage-v8").is_dir()
    if not ready:
        _warn("Vitest's coverage provider is missing. TypeScript coverage will score 0%.")
    return ready


def typescript_packages(root: Path, files: list[Path]) -> list[Path]:
    packages: set[Path] = set()
    root = root.resolve()
    for file in files:
        if language_of(file) != "typescript":
            continue
        package = nearest_marker(file, "package.json", root)
        if package is not None:
            packages.add(package.resolve())
    return sorted(packages)


def typescript_command(
    package: Path, files: list[Path], report_dir: Path
) -> list[str] | None:
    """Argument vector that writes LCOV into `report_dir`, or None when there is no test script."""

    data = _package_json(package)
    if data is None:
        return None
    scripts = data.get("scripts") or {}
    if not isinstance(scripts, dict):
        scripts = {}
    if "coverage" in scripts:
        return ["npm", "run", "coverage"]
    if _uses_vitest(package, scripts):
        return _vitest_coverage_command(package, files, report_dir)
    if "test" not in scripts:
        return None
    return [
        "npx",
        "--yes",
        "c8",
        "--reporter=lcov",
        "--reports-dir",
        str(report_dir),
        "npm",
        "test",
    ]


def _vitest_includes(package: Path, files: list[Path]) -> list[str]:
    includes: list[str] = []
    package = package.resolve()
    for file in files:
        if language_of(file) != "typescript" or is_test_file(file):
            continue
        try:
            relative = Path(file).resolve().relative_to(package)
        except ValueError:
            continue
        includes.append(relative.as_posix())
    return includes


def _vitest_coverage_command(package: Path, files: list[Path], report_dir: Path) -> list[str]:
    binary = package / "node_modules" / ".bin" / "vitest"
    if binary.is_file():
        command = [str(binary)]
    else:
        command = ["npx", "vitest"]
    command.extend(
        [
            "run",
            "--coverage",
            "--coverage.reporter=lcov",
            f"--coverage.reportsDirectory={report_dir}",
            "--coverage.reportOnFailure=true",
        ]
    )
    for include in _vitest_includes(package, files):
        command.append(f"--coverage.include={include}")
    return command


def _coverage_report(root: Path, module: Path, language: str) -> Path:
    root = root.resolve()
    module = module.resolve()
    if module == root:
        return root / "target" / "coverage" / language / "lcov.info"
    slug = module.relative_to(root).as_posix().replace("/", "__")
    return root / "target" / "coverage" / language / slug / "lcov.info"


def rust_modules(root: Path, files: list[Path]) -> list[Path]:
    root = root.resolve()
    return [
        module.resolve()
        for module in _modules_with(files, ".rs", "Cargo.toml", root)
    ]


def _haskell_project(start: Path, stop: Path) -> Path | None:
    start = start.resolve()
    current = start if start.is_dir() else start.parent
    stop = stop.resolve()
    cabal_package = None
    while True:
        if (current / "stack.yaml").is_file() or (current / "cabal.project").is_file():
            return current.resolve()
        if cabal_package is None and any(current.glob("*.cabal")):
            cabal_package = current.resolve()
        if current == stop or current.parent == current:
            return cabal_package
        current = current.parent


def haskell_projects(root: Path, files: list[Path]) -> list[Path]:
    root = root.resolve()
    projects = {
        project
        for file in files
        if language_of(file) == "haskell"
        for project in [_haskell_project(Path(file), root)]
        if project is not None
    }
    return sorted(projects)


def haskell_coverage_command(project: Path) -> list[str] | None:
    if (project / "stack.yaml").is_file():
        return ["stack", "test", "--coverage"]
    command = ["cabal", "test"]
    if (project / "cabal.project").is_file():
        command.append("all:tests")
    elif not any(project.glob("*.cabal")):
        return None
    command.extend(["--enable-coverage", "--test-show-details=direct"])
    return command


def _d_project(start: Path, stop: Path) -> Path | None:
    current = start.resolve().parent
    stop = stop.resolve()
    while True:
        if (current / "dub.json").is_file() or (current / "dub.sdl").is_file():
            return current
        if current == stop or current.parent == current:
            return None
        current = current.parent


def d_projects(root: Path, files: list[Path]) -> list[Path]:
    root = root.resolve()
    projects = {
        project
        for file in files
        if language_of(file) == "d"
        for project in [_d_project(Path(file), root)]
        if project is not None
    }
    return sorted(projects)


def d_coverage_command(report_dir: Path) -> list[str]:
    return [
        "dub",
        "test",
        "--coverage",
        "--force",
        "--",
        f"--DRT-covopt=merge:1 dstpath:{report_dir}",
    ]


def _clean_haskell_reports(project: Path) -> None:
    for relative in ("dist-newstyle", ".stack-work"):
        build = project / relative
        if not build.is_dir():
            continue
        for path in build.rglob("*"):
            if "hpc" not in path.parts or not path.is_file():
                continue
            if path.suffix == ".tix" or path.name.endswith(".hs.html") or path.name.startswith(
                "hpc_index"
            ):
                path.unlink()


def _rust_kind() -> str | None:
    if shutil.which("cargo-llvm-cov"):
        return "llvm-cov"
    if shutil.which("cargo-tarpaulin"):
        return "tarpaulin"
    _warn("Neither cargo-llvm-cov nor cargo-tarpaulin is installed. Installing cargo-llvm-cov.")
    if shutil.which("rustup"):
        code = run_shell(["rustup", "component", "add", "llvm-tools-preview"], Path.home())
        if code != 0:
            _warn("rustup component add llvm-tools-preview failed.")
    code = run_shell(["cargo", "install", "cargo-llvm-cov", "--locked"], Path.home())
    if code == 0 and shutil.which("cargo-llvm-cov"):
        return "llvm-cov"
    _warn("Rust coverage will score 0%.")
    return None


_PYTHON_MARKERS = ("pyproject.toml", "setup.cfg", "setup.py", "pytest.ini", "tox.ini")


def python_roots(root: Path, files: list[Path]) -> list[Path]:
    found: set[Path] = set()
    root = root.resolve()
    for file in files:
        if Path(file).suffix != ".py":
            continue
        module = None
        for marker in _PYTHON_MARKERS:
            module = nearest_marker(Path(file), marker, root)
            if module is not None:
                break
        found.add((module or root).resolve())
    return sorted(found)


def _python_executable(package: Path) -> str:
    for relative in (".venv/bin/python", "venv/bin/python"):
        candidate = package / relative
        if candidate.is_file():
            return str(candidate)
    return "python3"


def uses_pytest(package: Path) -> bool:
    if (package / "pytest.ini").is_file() or (package / "conftest.py").is_file():
        return True
    for name in ("pyproject.toml", "setup.cfg", "tox.ini"):
        path = package / name
        if path.is_file() and "pytest" in path.read_text(encoding="utf-8", errors="replace"):
            return True
    return False


def python_sources(package: Path, files: list[Path]) -> str:
    """Directories coverage.py should report even when a file was never imported."""

    tops: set[str] = set()
    package = package.resolve()
    for file in files:
        path = Path(file)
        if path.suffix != ".py" or is_test_file(path):
            continue
        try:
            relative = path.resolve().relative_to(package)
        except ValueError:
            continue
        tops.add(_source_name(relative))
    return ",".join(sorted(tops))


def _source_name(relative: Path) -> str:
    """A top-level module is named without .py, which coverage.py --source requires."""

    if len(relative.parts) == 1:
        return relative.stem
    return relative.parts[0]


def python_coverage_commands(
    py: str, kind: str, data_file: Path, report: Path, source: str
) -> tuple[list[str], list[str]]:
    run = [py, "-m", "coverage", "run", f"--data-file={data_file}"]
    if source:
        run.append(f"--source={source}")
    if kind == "pytest":
        run.extend(["-m", "pytest"])
    else:
        run.extend(["-m", "unittest", "discover", "-s", "."])
    lcov = [py, "-m", "coverage", "lcov", f"--data-file={data_file}", "-o", str(report)]
    return run, lcov


def _ensure_python_module(py: str, package: Path, module: str) -> bool:
    if run_shell([py, "-c", f"import {module}"], package) == 0:
        return True
    _warn(
        f"Installing {module} for Python coverage. "
        "The project requirements are left unchanged."
    )
    code = run_shell(
        [py, "-m", "pip", "install", "--disable-pip-version-check", module],
        package,
    )
    return code == 0


def rust_coverage_command(kind: str, report: Path) -> list[str]:
    if kind == "llvm-cov":
        return ["cargo", "llvm-cov", "--lcov", "--output-path", str(report)]
    return ["cargo", "tarpaulin", "--out", "Lcov", "--output-dir", str(report.parent)]


def _languages_in(files: list[Path]) -> set[str]:
    found = set()
    for file in files:
        language = language_of(file)
        if language:
            found.add(language)
    return found


def _modules_with(files: list[Path], suffix: str, marker: str, root: Path) -> list[Path]:
    modules: set[Path] = set()
    for file in files:
        if Path(file).suffix != suffix:
            continue
        module = nearest_marker(file, marker, root)
        if module is not None:
            modules.add(module)
    return sorted(modules)


def _cover_clojure(root: Path) -> int:
    if not (root / "deps.edn").is_file() and not (root / "bb.edn").is_file():
        _warn("No deps.edn or bb.edn; skipping Clojure coverage.")
        return 1
    _clean_clojure(root)
    code = run_shell(["clj", "-M:cov", "--lcov"], root)
    if code != 0:
        _warn("clj -M:cov --lcov failed; retrying without --lcov.")
        code = run_shell(["clj", "-M:cov"], root)
    if code != 0:
        _warn(f"Clojure coverage exited {code}. Clojure coverage is unavailable.")
    return code


def _cover_java(root: Path, files: list[Path]) -> int:
    modules = _modules_with(files, ".java", "pom.xml", root)
    if not modules:
        _warn("No pom.xml; skipping Java coverage.")
        return 1
    status = 0
    for module in modules:
        _clean_dir(module / "target" / "site" / "jacoco")
        exec_file = module / "target" / "jacoco.exec"
        if exec_file.exists():
            exec_file.unlink()
        code = run_shell(_MAVEN, module)
        if code != 0:
            _warn(f"Java coverage exited {code} in {module}. Java coverage is unavailable.")
            status = status or code
    return status


def _cover_go(root: Path, files: list[Path]) -> int:
    modules = _modules_with(files, ".go", "go.mod", root)
    if not modules:
        _warn("No go.mod; skipping Go coverage.")
        return 1
    status = 0
    for module in modules:
        profile = module / "target" / "coverage" / "go" / "coverage.out"
        profile.parent.mkdir(parents=True, exist_ok=True)
        if profile.exists():
            profile.unlink()
        code = run_shell(["go", "test", "./...", f"-coverprofile={profile}"], module)
        if code != 0:
            _warn(f"Go coverage exited {code} in {module}. Go coverage is unavailable.")
            status = status or code
    return status


def _prepare_report(report: Path) -> None:
    if report.parent.exists():
        shutil.rmtree(report.parent)
    report.parent.mkdir(parents=True, exist_ok=True)


def _cover_typescript(root: Path, files: list[Path]) -> int:
    packages = typescript_packages(root, files)
    if not packages:
        _warn("No package.json; skipping TypeScript coverage.")
        return 1
    status = 0
    for package in packages:
        report = _coverage_report(root, package, "typescript")
        try:
            command = typescript_command(package, files, report.parent)
        except PackageJsonError as exc:
            _warn(str(exc))
            status = status or 1
            continue
        if command is None:
            _warn(f"No package.json test script in {package}; skipping TypeScript coverage.")
            status = status or 1
            continue
        if _needs_vitest_provider(command) and not _ensure_vitest_coverage(package):
            status = status or 1
            continue
        _prepare_report(report)
        code = run_shell(command, package)
        if code != 0:
            _warn(f"TypeScript coverage exited {code} in {package}. TypeScript coverage is unavailable.")
            status = status or code
    return status


def _needs_vitest_provider(command: list[str]) -> bool:
    if command[:3] == ["npm", "run", "coverage"]:
        return False
    return any(Path(part).name == "vitest" for part in command)


def _python_kind(py: str, package: Path) -> str:
    if not uses_pytest(package):
        return "unittest"
    if _ensure_python_module(py, package, "pytest"):
        return "pytest"
    _warn(f"pytest is missing in {package}. Falling back to unittest.")
    return "unittest"


def _record_python_lcov(
    package: Path, code: int, data_file: Path, lcov_cmd: str | list[str]
) -> int:
    if not data_file.exists():
        if code != 0:
            _warn(f"Python coverage exited {code} in {package}. Python coverage is unavailable.")
        return code or 1
    lcov_code = run_shell(lcov_cmd, package)
    if lcov_code != 0:
        _warn(f"coverage lcov exited {lcov_code} in {package}. Python coverage is unavailable.")
    elif code != 0:
        _warn(f"Python tests exited {code} in {package}. Coverage was still recorded.")
    return code or lcov_code


def _cover_python(root: Path, files: list[Path]) -> int:
    status = 0
    for package in python_roots(root, files):
        report = _coverage_report(root, package, "python")
        py = _python_executable(package)
        if not _ensure_python_module(py, package, "coverage"):
            _warn(f"coverage is missing in {package}. Python coverage is unavailable.")
            status = status or 1
            continue
        report.parent.mkdir(parents=True, exist_ok=True)
        data_file = report.parent / ".coverage"
        report.unlink(missing_ok=True)
        data_file.unlink(missing_ok=True)
        run_cmd, lcov_cmd = python_coverage_commands(
            py, _python_kind(py, package), data_file, report, python_sources(package, files)
        )
        code = _record_python_lcov(package, run_shell(run_cmd, package), data_file, lcov_cmd)
        status = status or code
    return status


def swift_test_command() -> list[str]:
    return ["swift", "test", "--enable-code-coverage"]


def swift_export_command(tool: str, binary: Path, profdata: Path) -> list[str]:
    """argv for llvm-cov's default export, which is JSON.

    Apple LLVM 21 rejects `-format=json` (`Cannot find option named 'json'`).
    Its default export already writes `llvm.coverage.json.export`.
    """

    return [tool, "export", f"-instr-profile={profdata}", str(binary)]


def xcode_export_command(result: Path) -> list[str]:
    return ["xcrun", "xccov", "view", "--report", "--json", str(result)]


def swift_packages(root: Path, files: list[Path]) -> list[Path]:
    root = root.resolve()
    return [module.resolve() for module in _modules_with(files, ".swift", "Package.swift", root)]


def _first_file(package: Path, pattern: str) -> Path | None:
    matches = [path for path in package.glob(pattern) if path.is_file()]
    if not matches:
        return None
    return sorted(matches)[0]


def swift_profdata(package: Path) -> Path | None:
    debug = _first_file(package, ".build/**/debug/**/codecov/default.profdata")
    if debug is not None:
        return debug
    return _first_file(package, ".build/**/codecov/default.profdata")


def _part_ends_with(path: Path, suffix: str) -> bool:
    return any(part.endswith(suffix) for part in path.parts)


def _in_dsym(path: Path) -> bool:
    return _part_ends_with(path, ".dSYM")


def _in_xctest(path: Path) -> bool:
    return _part_ends_with(path, ".xctest")


def _named_test_file(path: Path) -> bool:
    name = path.name
    if name.endswith("PackageTests") or name.endswith("Tests.xctest"):
        return True
    return name.endswith("Tests") and _in_xctest(path)


def _test_executable(path: Path) -> bool:
    if not path.is_file() or _in_dsym(path):
        return False
    return _named_test_file(path)


def _first_test_binary(base: Path) -> Path | None:
    if not base.is_dir():
        return None
    found = sorted(path for path in base.rglob("*") if _test_executable(path))
    if not found:
        return None
    return found[0]


def _tool_stdout(name: str, args: list[str], cwd: Path | None = None) -> str | None:
    tool = shutil.which(name)
    if not tool:
        return None
    return _command_stdout([tool, *args], cwd)


def _shown_directory(package: Path, text: str) -> Path | None:
    stripped = text.strip()
    if stripped == "":
        return None
    path = Path(stripped)
    if not path.is_absolute():
        path = package / path
    return path


def _swift_bin_path(package: Path) -> Path | None:
    text = _tool_stdout("swift", ["build", "--show-bin-path"], package)
    if text is None:
        return None
    return _shown_directory(package, text)


def swift_test_binary(package: Path) -> Path | None:
    """The test executable.

    Prefer the directory `swift build --show-bin-path` prints. Otherwise
    search `.build`. A current toolchain puts `NameTests` inside
    `NameTests.xctest/Contents/MacOS`. On Linux the `.xctest` file is the
    executable. Older toolchains call that file `PackageTests`. A dSYM is
    debug info, not the executable.
    """

    base = _swift_bin_path(package)
    if base is not None:
        found = _first_test_binary(base)
        if found is not None:
            return found
    return _first_test_binary(package / ".build")


def _command_stdout(command: list[str], cwd: Path | None = None) -> str | None:
    """Captured stdout, or None when the command cannot start or exits non-zero."""

    try:
        completed = subprocess.run(
            command,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if completed.returncode != 0:
        return None
    return completed.stdout


def _llvm_cov_beside_swift() -> str | None:
    swift = shutil.which("swift")
    if not swift:
        return None
    sibling = Path(swift).resolve().parent / "llvm-cov"
    if sibling.is_file():
        return str(sibling)
    return None


def _llvm_cov_from_xcrun() -> str | None:
    text = _tool_stdout("xcrun", ["--find", "llvm-cov"])
    if text is None:
        return None
    path = Path(text.strip())
    if path.is_file():
        return str(path)
    return None


def llvm_cov_tool() -> str | None:
    """llvm-cov on PATH, beside swift, or `xcrun --find llvm-cov` on a Mac."""

    found = shutil.which("llvm-cov")
    if found:
        return found
    sibling = _llvm_cov_beside_swift()
    if sibling is not None:
        return sibling
    return _llvm_cov_from_xcrun()


def _xcode_bundle(directory: Path) -> Path | None:
    if not directory.is_dir():
        return None
    for pattern in ("*.xcworkspace", "*.xcodeproj"):
        matches = sorted(path for path in directory.glob(pattern) if path.is_dir())
        if matches:
            return matches[0]
    return None


def _nearest_xcode(start: Path, stop: Path) -> Path | None:
    current = start if start.is_dir() else start.parent
    stop = stop.resolve()
    while True:
        bundle = _xcode_bundle(current)
        if bundle is not None:
            return bundle
        if current == stop or current.parent == current:
            return None
        current = current.parent


def xcode_projects(root: Path, files: list[Path]) -> list[Path]:
    found: set[Path] = set()
    root = root.resolve()
    for file in files:
        if Path(file).suffix != ".swift":
            continue
        bundle = _nearest_xcode(Path(file), root)
        if bundle is not None:
            found.add(bundle.resolve())
    return sorted(found)


def xcode_schemes(project: Path) -> list[str]:
    schemes = project / "xcshareddata" / "xcschemes"
    if not schemes.is_dir():
        return []
    return sorted(path.stem for path in schemes.glob("*.xcscheme"))


def xcode_test_command(project: Path, scheme: str, result: Path) -> list[str]:
    flag = "-workspace" if project.suffix == ".xcworkspace" else "-project"
    return [
        "xcodebuild",
        "test",
        flag,
        str(project),
        "-scheme",
        scheme,
        "-enableCodeCoverage",
        "YES",
        "-resultBundlePath",
        str(result),
    ]


def _redirect(command: list[str], cwd: Path, destination: Path):
    with destination.open("w", encoding="utf-8") as stdout:
        return subprocess.run(list(command), cwd=cwd, stdout=stdout)


def write_command_output(command: list[str], cwd: Path, destination: Path) -> int:
    """Run a command and store its stdout. llvm-cov and xccov write JSON there."""

    _warn(f"+ ({cwd}) {_show(command)} > {destination}")
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        completed = _redirect(command, cwd, destination)
    except OSError as exc:
        _warn(f"Coverage command failed to start: {exc}")
        return 127
    return completed.returncode


def _swift_report(root: Path, module: Path) -> Path:
    return _coverage_report(root, module, "swift").with_name("llvm-cov.json")


def _within(path: Path, directory: Path) -> bool:
    try:
        Path(path).resolve().relative_to(directory.resolve())
    except ValueError:
        return False
    return True


def _swift_sources_outside(files: list[Path], packages: list[Path]) -> list[Path]:
    found = []
    for file in files:
        if Path(file).suffix != ".swift":
            continue
        if any(_within(file, package) for package in packages):
            continue
        found.append(Path(file))
    return found


def _export_swift_package(root: Path, package: Path) -> int:
    profdata = swift_profdata(package)
    binary = swift_test_binary(package)
    tool = llvm_cov_tool()
    report = _swift_report(root, package)
    if profdata is None or binary is None or tool is None:
        _remove_file(report)
        _warn(f"Swift coverage data is missing in {package}. Swift coverage will score 0%.")
        return 1
    code = write_command_output(swift_export_command(tool, binary, profdata), package, report)
    if code != 0:
        _remove_file(report)
        _warn(f"llvm-cov export exited {code} in {package}. Swift coverage will score 0%.")
    return code


def _cover_swift_package(root: Path, package: Path) -> int:
    _remove_file(_swift_report(root, package))
    if shutil.which("swift") is None:
        _warn(f"swift is not installed. Swift coverage will score 0% in {package}.")
        return 127
    code = run_shell(swift_test_command(), package)
    if code != 0:
        _warn(f"Swift coverage exited {code} in {package}. Swift coverage will score 0%.")
        return code
    return _export_swift_package(root, package)


def _cover_xcode(root: Path, project: Path) -> int:
    exported = _swift_report(root, project).parent / "xccov.json"
    _remove_file(exported)
    if shutil.which("xcodebuild") is None:
        _warn(f"xcodebuild is not installed. Swift coverage will score 0% for {project.name}.")
        return 127
    schemes = xcode_schemes(project)
    if not schemes:
        _warn(f"No shared Xcode scheme in {project}. Swift coverage will score 0%.")
        return 1
    result = exported.parent / "Test.xcresult"
    if result.exists():
        shutil.rmtree(result)
    code = run_shell(xcode_test_command(project, schemes[0], result), project.parent)
    if code != 0:
        _warn(f"Xcode coverage exited {code} in {project}. Swift coverage will score 0%.")
        return code
    code = write_command_output(xcode_export_command(result), project.parent, exported)
    if code != 0:
        _remove_file(exported)
        _warn(f"xccov exited {code} in {project}. Swift coverage will score 0%.")
    return code


def _cover_swift(root: Path, files: list[Path]) -> int:
    packages = swift_packages(root, files)
    status = 0
    for package in packages:
        code = _cover_swift_package(root, package)
        status = status or code
    for project in xcode_projects(root, _swift_sources_outside(files, packages)):
        code = _cover_xcode(root, project)
        status = status or code
    return status


def _cover_rust(root: Path, files: list[Path]) -> int:
    modules = rust_modules(root, files)
    if not modules:
        _warn("No Cargo.toml; skipping Rust coverage.")
        return 1
    kind = _rust_kind()
    if kind is None:
        return 1
    status = 0
    for module in modules:
        report = _coverage_report(root, module, "rust")
        report.parent.mkdir(parents=True, exist_ok=True)
        report.unlink(missing_ok=True)
        code = run_shell(rust_coverage_command(kind, report), module)
        if code != 0:
            _warn(f"Rust coverage exited {code} in {module}. Rust coverage is unavailable.")
            status = status or code
    return status


def _cover_haskell(root: Path, files: list[Path]) -> int:
    projects = haskell_projects(root, files)
    if not projects:
        _warn("No stack.yaml, cabal.project, or .cabal file; skipping Haskell coverage.")
        return 1
    _clean_dir(root / "target" / "coverage" / "haskell")
    status = 0
    for project in projects:
        command = haskell_coverage_command(project)
        if command is None:
            status = status or 1
            continue
        _clean_haskell_reports(project)
        code = run_shell(command, project)
        if code != 0:
            _warn(f"Haskell coverage exited {code} in {project}. Haskell coverage is unavailable.")
            status = status or code
    return status


def _cover_d(root: Path, files: list[Path]) -> int:
    projects = d_projects(root, files)
    if not projects:
        _warn("No dub.json or dub.sdl; skipping D coverage.")
        return 1
    status = 0
    for project in projects:
        report_dir = _coverage_report(root, project, "d").parent
        if report_dir.exists():
            shutil.rmtree(report_dir)
        report_dir.mkdir(parents=True)
        code = run_shell(d_coverage_command(report_dir), project)
        if code != 0:
            _warn(f"D coverage exited {code} in {project}. D coverage is unavailable.")
            status = status or code
    return status


def _coverage_actions(root: Path, files: list[Path]):
    return {
        "clojure": lambda: _cover_clojure(root),
        "java": lambda: _cover_java(root, files),
        "go": lambda: _cover_go(root, files),
        "typescript": lambda: _cover_typescript(root, files),
        "python": lambda: _cover_python(root, files),
        "rust": lambda: _cover_rust(root, files),
        "haskell": lambda: _cover_haskell(root, files),
        "d": lambda: _cover_d(root, files),
        "swift": lambda: _cover_swift(root, files),
    }


def run_coverage(root: Path, files: list[Path], command: str | None) -> int:
    """Generate coverage reports for the languages present in `files`.

    A non-zero status means the caller must not read reports already on disk.
    """

    root = root.resolve()
    if command:
        code = run_shell(command, root)
        if code != 0:
            _warn(
                f"Coverage command exited {code}. "
                "Reports already on disk will not be read."
            )
        return code

    actions = _coverage_actions(root, files)
    status = 0
    for language in sorted(_languages_in(files)):
        action = actions.get(language)
        if action is not None:
            code = action()
            status = status or code
    return status
