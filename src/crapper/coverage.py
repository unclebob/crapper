"""Load Cloverage, LCOV, JaCoCo, Go, Haskell HPC, D, and Swift profiles.

Clojure prefers Cloverage's per-line form counts, then LCOV. Java uses JaCoCo
instruction counters. Go uses statement profiles. LCOV scores a function by
its BRDA branch records when it has any, and by line hits otherwise.
`percent_for` returns None when the file is absent; analysis turns that into 0%.
"""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import unquote

from crapper.model import Function
from crapper.runners import nearest_marker

_SPAN = re.compile(
    r'<span[^>]*title="(\d+) out of (\d+) forms covered"[^>]*>\s*(\d+)&nbsp;'
)
_LCOV_DA = re.compile(r"DA:(\d+),(\d+)")
_LCOV_BRDA = re.compile(r"BRDA:(\d+),([^,]*),([^,]*),(-|\d+)")
_DOCTYPE = re.compile(r"<!DOCTYPE[^>]*>", re.IGNORECASE)
_HPC_LINE = re.compile(r'<span\s+class="lineno">\s*(\d+)\s*</span>')
_HPC_TICK = re.compile(r'<span\s+class="(istickedoff|nottickedoff|tickonlytrue|tickonlyfalse)"')
_D_SUMMARY = re.compile(r"^(.*\.d)\s+is\s+\d+(?:\.\d+)?%\s+covered\s*$")


class FileCoverage(dict):
    """Line hits for one file, plus branch hits keyed by line.

    The mapping itself is `line → (covered, total)` from `DA` records, so
    existing callers can keep indexing it. `branches` aggregates each `BRDA`
    record on that line as one branch.
    """

    def __init__(self):
        super().__init__()
        self.branches: dict[int, tuple[int, int]] = {}


def normalize_path(path: str) -> str:
    text = unquote(path).replace("\\", "/")
    if text.startswith("file:"):
        text = text[5:]
    while text.startswith("./"):
        text = text[2:]
    while "//" in text:
        text = text.replace("//", "/")
    return text


def _segments(path: str) -> list[str]:
    return [part for part in normalize_path(path).split("/") if part]


def suffix_match(path: str, suffix: str) -> bool:
    path_parts = _segments(path)
    suffix_parts = _segments(suffix)
    if not suffix_parts or len(suffix_parts) > len(path_parts):
        return False
    return path_parts[-len(suffix_parts) :] == suffix_parts


def _key_items(keys: list[str]) -> list[tuple[str, str]]:
    return [(key, normalize_path(key)) for key in keys]


def _exact_key(items: list[tuple[str, str]], candidates: list[str]) -> str | None:
    for candidate in candidates:
        for original, norm in items:
            if norm == candidate:
                return original
    return None


def _nonempty_parts(candidates: list[str]) -> list[tuple[str, list[str]]]:
    found = []
    for candidate in candidates:
        parts = _segments(candidate)
        if parts:
            found.append((candidate, parts))
    return found


def _key_has_suffix(key_parts: list[str], parts: list[str]) -> bool:
    if len(key_parts) < len(parts):
        return False
    return key_parts[-len(parts) :] == parts


def _forward_matches(
    items: list[tuple[str, str]],
    parts_of: list[tuple[str, list[str]]],
    source_parts: list[tuple[str, ...]],
) -> list[str]:
    forward: list[tuple[int, str]] = []
    for _candidate, parts in parts_of:
        for original, norm in items:
            key_parts = _segments(norm)
            if not _key_has_suffix(key_parts, parts):
                continue
            if _longer_source_owns(key_parts, len(parts), source_parts):
                continue
            forward.append((len(key_parts) - len(parts), original))
    if not forward:
        return []
    smallest = min(extra for extra, _key in forward)
    return list(dict.fromkeys(key for extra, key in forward if extra == smallest))


def _key_is_proper_suffix(parts: list[str], key_parts: list[str]) -> bool:
    if not key_parts or len(key_parts) >= len(parts):
        return False
    return parts[-len(key_parts) :] == key_parts


def _reverse_key(
    items: list[tuple[str, str]],
    parts_of: list[tuple[str, list[str]]],
    source_parts: list[tuple[str, ...]],
) -> str | None:
    own = {tuple(parts) for _candidate, parts in parts_of}
    reverse: list[str] = []
    for _candidate, parts in parts_of:
        for original, norm in items:
            key_parts = _segments(norm)
            if not _key_is_proper_suffix(parts, key_parts):
                continue
            if _another_source_ends_with(key_parts, source_parts, own):
                continue
            reverse.append(original)
    unique = list(dict.fromkeys(reverse))
    if len(unique) == 1:
        return unique[0]
    return None


def _select_key(
    keys: list[str], source_path: str, source_parts: list[tuple[str, ...]]
) -> str | None:
    """Report key for one source file.

    An exact path wins. A report path may be the source path plus a prefix
    (`proj/src/a.go` for `src/a.go`). It is not a match when another source
    file is a longer suffix of that key, so `b/main.go` does not take
    `a/b/main.go`.
    """

    items = _key_items(keys)
    candidates = _candidates(source_path)
    exact = _exact_key(items, candidates)
    if exact is not None:
        return exact
    parts_of = _nonempty_parts(candidates)
    forward = _forward_matches(items, parts_of, source_parts)
    if len(forward) == 1:
        return forward[0]
    if forward:
        return None
    return _reverse_key(items, parts_of, source_parts)


def _longer_source_owns(
    key_parts: list[str], source_len: int, source_parts: list[tuple[str, ...]]
) -> bool:
    for other in source_parts:
        if len(other) <= source_len:
            continue
        if len(other) <= len(key_parts) and key_parts[-len(other) :] == list(other):
            return True
    return False


def _another_source_ends_with(
    key_parts: list[str],
    source_parts: list[tuple[str, ...]],
    own: set[tuple[str, ...]],
) -> bool:
    for other in source_parts:
        if other in own or len(other) < len(key_parts):
            continue
        if list(other[-len(key_parts) :]) == key_parts:
            return True
    return False


def _candidates(source_path: str) -> list[str]:
    relative = normalize_path(source_path)
    absolute = normalize_path(str(Path(source_path).resolve())) if source_path else relative
    no_src = re.sub(r"^src/", "", relative)
    absolute_no_src = re.sub(r"/src/", "/", absolute)
    values = [relative, absolute, no_src, absolute_no_src]
    found: list[str] = []
    for value in values:
        if value and value not in found:
            found.append(value)
    return found


def coverage_percent(covered: int, total: int) -> float:
    if total <= 0:
        return 0.0
    return 100.0 * covered / total


def percent_for_range(lines: dict[int, tuple[int, int]] | None, start: int, end: int) -> float | None:
    if lines is None:
        return None
    covered = 0
    total = 0
    for line in range(start, end + 1):
        entry = lines.get(line)
        if entry is None:
            continue
        covered += entry[0]
        total += entry[1]
    if total == 0:
        return 0.0
    return coverage_percent(covered, total)


def parse_form_coverage(html: str) -> dict[int, tuple[int, int]]:
    found: dict[int, tuple[int, int]] = {}
    for covered, total, line in _SPAN.findall(html):
        total_forms = int(total)
        if total_forms <= 0:
            continue
        found[int(line)] = (int(covered), total_forms)
    return found


def parse_hpc_markup(html: str) -> dict[int, tuple[int, int]]:
    """Convert ``hpc markup`` spans to covered/total ticks per source line."""

    markers = list(_HPC_LINE.finditer(html))
    found: dict[int, tuple[int, int]] = {}
    for index, marker in enumerate(markers):
        stop = markers[index + 1].start() if index + 1 < len(markers) else len(html)
        classes = _HPC_TICK.findall(html[marker.end() : stop])
        if not classes:
            continue
        covered = 0
        total = 0
        for name in classes:
            if name == "istickedoff":
                covered += 1
                total += 1
            elif name == "nottickedoff":
                total += 1
            else:
                covered += 1
                total += 2
        found[int(marker.group(1))] = (covered, total)
    return found


def parse_d_coverage(text: str) -> tuple[str | None, dict[int, tuple[int, int]]]:
    """Read DMD/LDC -cov listings and return source path plus line hits."""

    source = None
    lines: dict[int, tuple[int, int]] = {}
    source_line = 0
    for raw in text.splitlines():
        summary = _D_SUMMARY.match(raw.strip())
        if summary:
            source = normalize_path(summary.group(1))
            continue
        if "|" not in raw:
            continue
        source_line += 1
        count, _source_text = raw.split("|", 1)
        count = count.strip()
        if not count:
            continue
        try:
            hits = int(count)
        except ValueError:
            continue
        lines[source_line] = (1 if hits > 0 else 0, 1)
    return source, lines


def _branch_hit(taken: str) -> bool:
    if taken == "-":
        return False
    return int(taken) > 0


def _add_branch(record: FileCoverage, line: int, taken: str) -> None:
    covered, total = record.branches.get(line, (0, 0))
    record.branches[line] = (covered + (1 if _branch_hit(taken) else 0), total + 1)


def _store_lcov(out: dict[str, FileCoverage], current_file: str | None, current: FileCoverage) -> None:
    if current_file is not None:
        out[current_file] = current


def _read_lcov_line(current: FileCoverage, line: str) -> None:
    match = _LCOV_DA.match(line)
    if match:
        hits = int(match.group(2))
        current[int(match.group(1))] = (1 if hits > 0 else 0, 1)
        return
    branch = _LCOV_BRDA.match(line)
    if branch:
        _add_branch(current, int(branch.group(1)), branch.group(4))


def parse_lcov(text: str) -> dict[str, FileCoverage]:
    out: dict[str, FileCoverage] = {}
    current_file = None
    current = FileCoverage()
    for raw in text.splitlines():
        line = raw.strip()
        if line.startswith("SF:"):
            _store_lcov(out, current_file, current)
            current_file = line[3:]
            current = FileCoverage()
        elif line == "end_of_record":
            _store_lcov(out, current_file, current)
            current_file = None
            current = FileCoverage()
        elif current_file is not None:
            _read_lcov_line(current, line)
    _store_lcov(out, current_file, current)
    return out


def branch_percent(record, start: int, end: int) -> float | None:
    """Branch coverage for a function, or None when that span has no branches."""

    branches = getattr(record, "branches", None)
    if not branches:
        return None
    covered = 0
    total = 0
    for line in range(start, end + 1):
        entry = branches.get(line)
        if entry is None:
            continue
        covered += entry[0]
        total += entry[1]
    if total == 0:
        return None
    return coverage_percent(covered, total)


def parse_go_profile(text: str) -> dict[str, list[tuple[int, int, int, int]]]:
    """Map file → (start_line, end_line, statements, hits)."""

    out: dict[str, list[tuple[int, int, int, int]]] = {}
    for line_number, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("mode:"):
            continue
        fields = line.split()
        if len(fields) != 3 or ":" not in fields[0]:
            raise ValueError(f"invalid coverage segment on line {line_number}: {raw!r}")
        file_part, range_part = fields[0].split(":", 1)
        start_text, end_text = range_part.split(",", 1)
        start_line = int(start_text.split(".", 1)[0])
        end_line = int(end_text.split(".", 1)[0])
        statements = int(fields[1])
        hits = int(fields[2])
        out.setdefault(file_part, []).append((start_line, end_line, statements, hits))
    return out


def _profile_segments(profile, path: str, source_parts: list[tuple[str, ...]] | None = None):
    if profile is None:
        return None
    key = _select_key(list(profile), path, source_parts or [])
    if key is None:
        return None
    return profile[key]


_GO_MODULE = re.compile(r'^\s*module\s+"?([^"\s]+)"?', re.MULTILINE)


def go_import_name(file: Path, stop: Path) -> str | None:
    """The name `go test -coverprofile` gives a file: its module path plus its path in the module."""

    module_dir = nearest_marker(file, "go.mod", stop)
    if module_dir is None:
        return None
    found = _GO_MODULE.search(_read(module_dir / "go.mod") or "")
    if found is None:
        return None
    return f"{found.group(1)}/{file.relative_to(module_dir).as_posix()}"


def go_percent(
    profile: dict[str, list[tuple[int, int, int, int]]] | None,
    path: str,
    start: int,
    end: int,
    source_parts: list[tuple[str, ...]] | None = None,
) -> float | None:
    return _segments_percent(_profile_segments(profile, path, source_parts), start, end)


def _segments_percent(segments, start: int, end: int) -> float | None:
    if segments is None:
        return None
    total = 0
    covered = 0
    for seg_start, seg_end, statements, hits in segments:
        if seg_end < start or seg_start > end:
            continue
        total += statements
        if hits > 0:
            covered += statements
    if total == 0:
        return 0.0
    return coverage_percent(covered, total)


@dataclass
class SwiftFile:
    """Code regions `(start_line, end_line, count)`, or xccov summaries.

    `line_covered` is the line question. The innermost region containing the
    line is covered when its count is greater than zero, so a nested region
    with count zero leaves those lines uncovered. A line in no region is
    uncovered. Summaries are not regions: they still score CRAP, and
    `line_covered` does not read them.

    CRAP counts each region once, and only when its start line lies in the
    function. A segment, used when a file has no function regions, is one
    line (`start_line == end_line`).
    """

    regions: list[tuple[int, int, int]] = field(default_factory=list)
    summaries: list[tuple[int, int, int]] = field(default_factory=list)

    def line_covered(self, line: int) -> bool:
        """True when the innermost region containing `line` has a count above zero."""

        region = _innermost_region(self.regions, line)
        if region is None:
            return False
        return region[2] > 0


def _is_llvm(data) -> bool:
    if not isinstance(data, dict):
        return False
    if data.get("type") == "llvm.coverage.json.export":
        return True
    return isinstance(data.get("data"), list)


def _region_count(start, end, count) -> tuple[int, int, int] | None:
    try:
        return int(start), int(end), int(count)
    except (TypeError, ValueError):
        return None


def _code_region(region) -> tuple[int, int, int] | None:
    """A code region. Branch, gap, skipped, and expansion regions are not lines."""

    if not isinstance(region, list) or len(region) < 5:
        return None
    if len(region) >= 8 and region[7] not in (0, None):
        return None
    return _region_count(region[0], region[2], region[4])


def _segment_counts(segment) -> bool:
    if not segment[3]:
        return False
    if len(segment) >= 5 and not segment[4]:
        return False
    if len(segment) >= 6 and segment[5]:
        return False
    return True


def _segment_region(segment) -> tuple[int, int, int] | None:
    if not isinstance(segment, list) or len(segment) < 4:
        return None
    if not _segment_counts(segment):
        return None
    return _region_count(segment[0], segment[0], segment[2])


def _regions_of(values, reader) -> list[tuple[int, int, int]]:
    found = []
    if not isinstance(values, list):
        return found
    for value in values:
        parsed = reader(value)
        if parsed is not None:
            found.append(parsed)
    return found


def _region_file(region: list) -> int:
    """File id. An index into this function's filenames, not the unit file list."""

    if len(region) <= 5:
        return 0
    try:
        return int(region[5])
    except (TypeError, ValueError):
        return 0


def _filename_at(names, index: int) -> str | None:
    """The function filename `index` names, when that slot is a real path."""

    if isinstance(names, list) and 0 <= index < len(names):
        name = names[index]
        if isinstance(name, str) and name:
            return name
    return None


def _unit_filenames(unit: dict) -> list:
    """Unit file names in file-id order. A hole stays None so later ids do not slide."""

    names = []
    for file in unit.get("files") or []:
        name = None
        if isinstance(file, dict):
            candidate = file.get("filename")
            if isinstance(candidate, str):
                name = candidate
        names.append(name)
    return names


def _region_names(function: dict, unit_names: list) -> list:
    """Function filenames when the export wrote them, otherwise the unit file list."""

    names = function.get("filenames")
    if isinstance(names, list) and names:
        return names
    return unit_names


def _add_function_region(found: dict[str, list[tuple[int, int, int]]], names, region) -> None:
    parsed = _code_region(region)
    if parsed is None or not isinstance(region, list):
        return
    name = _filename_at(names, _region_file(region))
    if name is not None:
        found.setdefault(name, []).append(parsed)


def _llvm_function_regions(unit: dict) -> dict[str, list[tuple[int, int, int]]]:
    found: dict[str, list[tuple[int, int, int]]] = {}
    unit_names = _unit_filenames(unit)
    for function in unit.get("functions") or []:
        if not isinstance(function, dict):
            continue
        names = _region_names(function, unit_names)
        for region in function.get("regions") or []:
            _add_function_region(found, names, region)
    return found


def _llvm_unit(found: dict[str, SwiftFile], unit: dict) -> None:
    regions = _llvm_function_regions(unit)
    seen: set[str] = set()
    for file in unit.get("files") or []:
        if not isinstance(file, dict):
            continue
        name = file.get("filename")
        if not isinstance(name, str) or not name:
            continue
        seen.add(name)
        chosen = regions.get(name) or _regions_of(file.get("segments"), _segment_region)
        found.setdefault(name, SwiftFile()).regions.extend(chosen)
    for name, parsed in regions.items():
        if name not in seen:
            found.setdefault(name, SwiftFile()).regions.extend(parsed)


def _llvm_files(data: dict) -> dict[str, SwiftFile]:
    found: dict[str, SwiftFile] = {}
    for unit in data.get("data") or []:
        if isinstance(unit, dict):
            _llvm_unit(found, unit)
    return found


def _summary(function) -> tuple[int, int, int] | None:
    if not isinstance(function, dict):
        return None
    if "lineNumber" not in function or "executableLines" not in function:
        return None
    try:
        return (
            int(function["lineNumber"]),
            int(function.get("coveredLines") or 0),
            int(function["executableLines"]),
        )
    except (TypeError, ValueError):
        return None


def _summaries(functions) -> list[tuple[int, int, int]]:
    found = []
    if not isinstance(functions, list):
        return found
    for function in functions:
        parsed = _summary(function)
        if parsed is not None:
            found.append(parsed)
    return found


def _xccov_file(found: dict[str, SwiftFile], file: dict) -> None:
    path = file.get("path") or file.get("name")
    if not isinstance(path, str) or not path:
        return
    record = found.setdefault(path, SwiftFile())
    record.summaries.extend(_summaries(file.get("functions")))


def _xccov_targets(data) -> list[dict]:
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if not isinstance(data, dict):
        return []
    targets = data.get("targets")
    if isinstance(targets, list):
        return [item for item in targets if isinstance(item, dict)]
    if isinstance(data.get("files"), list):
        return [data]
    return []


def _xccov_files(data) -> dict[str, SwiftFile]:
    found: dict[str, SwiftFile] = {}
    for target in _xccov_targets(data):
        for file in target.get("files") or []:
            if isinstance(file, dict):
                _xccov_file(found, file)
    return found


def parse_swift_coverage(text: str) -> dict[str, SwiftFile]:
    """llvm-cov JSON export, or `xcrun xccov view --report --json`."""

    data = json.loads(text)
    if _is_llvm(data):
        return _llvm_files(data)
    return _xccov_files(data)


def _contains_line(region: tuple[int, int, int], line: int) -> bool:
    start, end, _count = region
    return start <= line <= end


def _region_rank(region: tuple[int, int, int]) -> tuple[int, int]:
    """Smaller span first. The same span keeps the region that starts later."""

    start, end, _count = region
    return (end - start, -start)


def _innermost_region(regions, line: int) -> tuple[int, int, int] | None:
    containing = [region for region in regions if _contains_line(region, line)]
    if not containing:
        return None
    return min(containing, key=_region_rank)


def _covered_regions(regions, start: int, end: int) -> tuple[int, int]:
    """Each region counts once, and only when its start line lies in the function."""

    total = 0
    covered = 0
    for region_start, _region_end, count in regions:
        if region_start < start or region_start > end:
            continue
        total += 1
        if count > 0:
            covered += 1
    return covered, total


def _region_percent(regions, start: int, end: int) -> float:
    covered, total = _covered_regions(regions, start, end)
    if total == 0:
        return 0.0
    return coverage_percent(covered, total)


def _summary_percent(summaries, start: int, end: int) -> float:
    inside = [item for item in summaries if start <= item[0] <= end]
    if not inside:
        return 0.0
    chosen = min(inside, key=lambda item: item[0])
    return coverage_percent(chosen[1], chosen[2])


def _java_percent(bundle, function: Function) -> float | None:
    names = []
    if function.jacoco_class:
        names.append(function.jacoco_class)
    if function.namespace not in names:
        names.append(function.namespace)
    return _jacoco_from_index(bundle.jacoco or {}, names, function.name, function.start_line)


def _go_file_percent(bundle, function: Function) -> float | None:
    segments = bundle._go_segments(function.path)
    return _segments_percent(segments, function.start_line, function.end_line)


def _named_percent(bundle, function: Function) -> float | None:
    if function.language == "java":
        return _java_percent(bundle, function)
    if function.language == "go":
        return _go_file_percent(bundle, function)
    if function.language == "haskell":
        return _haskell_percent(bundle, function)
    if function.language == "d":
        return _d_percent(bundle, function)
    return _swift_percent(bundle, function)


def _file_percent(bundle, function: Function) -> float | None:
    html = bundle._html_lines(function.path)
    if html is not None:
        return percent_for_range(html, function.start_line, function.end_line)
    record = bundle._lcov_lines(function.path)
    if record is None:
        return None
    branched = branch_percent(record, function.start_line, function.end_line)
    if branched is not None:
        return branched
    return percent_for_range(record, function.start_line, function.end_line)


def _swift_percent(bundle, function: Function) -> float | None:
    record = _lookup(bundle.swift, function.path, bundle.source_parts)
    if record is None:
        return None
    if record.regions:
        return _region_percent(record.regions, function.start_line, function.end_line)
    return _summary_percent(record.summaries, function.start_line, function.end_line)


def _haskell_percent(bundle, function: Function) -> float | None:
    record = _lookup(bundle.hpc_html, function.path, bundle.source_parts)
    if record is None:
        record = _haskell_module_lookup(bundle.hpc_html, function)
    if record is None:
        return None
    return percent_for_range(record, function.start_line, function.end_line)


def _d_percent(bundle, function: Function) -> float | None:
    record = _lookup(bundle.d_coverage, function.path, bundle.source_parts)
    if record is None:
        return None
    return percent_for_range(record, function.start_line, function.end_line)


@dataclass
class JacocoMethod:
    missed: int
    covered: int
    line: int

    @property
    def percent(self) -> float:
        return coverage_percent(self.covered, self.missed + self.covered)


def _jacoco_from_index(classes, class_names, method_name, line) -> float | None:
    pool: list[JacocoMethod] = []
    for name in class_names:
        for method in classes.get(f"{name}#{method_name}", []):
            pool.append(method)
    if not pool:
        return None
    for method in pool:
        if method.line == line:
            return method.percent
    nearest = min(pool, key=lambda method: abs(method.line - line))
    return nearest.percent


def _instruction_counter(method):
    for child in list(method):
        if child.tag == "counter" and child.get("type") == "INSTRUCTION":
            return child
    return None


def _method_line(method) -> int:
    try:
        return int(method.get("line") or "0")
    except ValueError:
        return 0


def _counter_value(counter, name: str) -> int:
    return int(counter.get(name) or "0")


def _record_jacoco_method(found: dict[str, list[JacocoMethod]], class_name: str, method) -> None:
    if method.tag != "method":
        return
    counter = _instruction_counter(method)
    if counter is None:
        return
    key = f"{class_name}#{method.get('name', '')}"
    found.setdefault(key, []).append(
        JacocoMethod(
            missed=_counter_value(counter, "missed"),
            covered=_counter_value(counter, "covered"),
            line=_method_line(method),
        )
    )


def parse_jacoco_index(text: str) -> dict[str, list[JacocoMethod]]:
    """Key methods as `binary.class.name#method`."""

    cleaned = _DOCTYPE.sub("", text)
    root = ET.fromstring(cleaned)
    found: dict[str, list[JacocoMethod]] = {}
    for class_node in root.iter("class"):
        class_name = class_node.get("name", "").replace("/", ".")
        for method in list(class_node):
            _record_jacoco_method(found, class_name, method)
    return found


@dataclass
class CoverageBundle:
    lcov: dict[str, dict[int, tuple[int, int]]] = field(default_factory=dict)
    go_profile: dict[str, list[tuple[int, int, int, int]]] | None = None
    jacoco: dict[str, list[JacocoMethod]] | None = None
    form_html: dict[str, dict[int, tuple[int, int]]] = field(default_factory=dict)
    hpc_html: dict[str, dict[int, tuple[int, int]]] = field(default_factory=dict)
    d_coverage: dict[str, dict[int, tuple[int, int]]] = field(default_factory=dict)
    swift: dict[str, SwiftFile] = field(default_factory=dict)
    source_parts: list[tuple[str, ...]] = field(default_factory=list)
    root: Path | None = None

    def bind_sources(self, paths: list[str]) -> None:
        """Remember project files so a short path cannot take a longer file's report."""

        found: list[tuple[str, ...]] = []
        seen: set[tuple[str, ...]] = set()
        for source in paths:
            for candidate in _candidates(source):
                parts = tuple(_segments(candidate))
                if parts and parts not in seen:
                    seen.add(parts)
                    found.append(parts)
        self.source_parts = found

    def percent_for(self, function: Function) -> float | None:
        if function.language in {"java", "go", "haskell", "d", "swift"}:
            return _named_percent(self, function)
        return _file_percent(self, function)

    def _go_segments(self, path: str) -> list[tuple[int, int, int, int]] | None:
        """Profile segments for one Go file: by import path, else by the longest path suffix."""

        if self.go_profile is None:
            return None
        if self.root is not None:
            name = go_import_name((self.root / path).resolve(), self.root)
            if name in self.go_profile:
                return self.go_profile[name]
        return _profile_segments(self.go_profile, path, self.source_parts)

    def _html_lines(self, path: str) -> dict[int, tuple[int, int]] | None:
        return _lookup(self.form_html, path, self.source_parts)

    def _lcov_lines(self, path: str) -> dict[int, tuple[int, int]] | None:
        return _lookup(self.lcov, path, self.source_parts)


def _lookup(index: dict[str, dict], source_path: str, source_parts: list[tuple[str, ...]]):
    if not index:
        return None
    key = _select_key(list(index), source_path, source_parts)
    if key is None:
        return None
    return index[key]


def _haskell_module_lookup(index: dict[str, dict], function: Function):
    """Find Cabal's dotted module report for a hierarchical source path."""

    namespace = function.coverage_module or function.namespace
    ranked = [
        (len(module), key)
        for key in index
        if (module := _hpc_module(key)) is not None
        and _namespace_belongs_to(namespace, module)
    ]
    if not ranked:
        return None

    longest = max(rank for rank, _key in ranked)
    candidates = [key for rank, key in ranked if rank == longest]
    if len(candidates) == 1:
        return index[candidates[0]]

    source = _segments(function.path)
    if not source:
        return None
    owned = [key for key in candidates if _package_owns_report(source[0], key)]
    if len(owned) == 1:
        return index[owned[0]]
    return None


def _hpc_module(key: str) -> str | None:
    name = Path(normalize_path(key)).name
    if not name.endswith(".hs"):
        return None
    return name[: -len(".hs")]


def _namespace_belongs_to(namespace: str, module: str) -> bool:
    return namespace == module or namespace.startswith(module + ".")


def _package_owns_report(source_package: str, key: str) -> bool:
    parts = _segments(key)
    if not parts:
        return False
    report_package = parts[0]
    return report_package == source_package or report_package.startswith(source_package + "-")


def _read(path: Path) -> str | None:
    if not path.is_file():
        return None
    return path.read_text(encoding="utf-8", errors="replace")


def _glob_paths(root: Path, patterns: tuple[str, ...]) -> list[Path]:
    paths: list[Path] = []
    for pattern in patterns:
        paths.extend(root.glob(pattern))
    return paths


def _lcov_paths(root: Path) -> list[Path]:
    return _glob_paths(root, ("target/coverage/**/lcov.info", "coverage/**/lcov.info"))


def _merge_texts(paths: list[Path]) -> list[str]:
    texts: list[str] = []
    seen: set[Path] = set()
    for path in paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        text = _read(path)
        if text:
            texts.append(text)
    return texts


def _merge_lcov(root: Path) -> dict[str, dict[int, tuple[int, int]]]:
    merged: dict[str, dict[int, tuple[int, int]]] = {}
    for text in _merge_texts(_lcov_paths(root)):
        merged.update(parse_lcov(text))
    return merged


def _go_report_paths(root: Path) -> list[Path]:
    paths = [root / "target" / "coverage" / "coverage.out"]
    paths.append(root / "target" / "coverage" / "go" / "coverage.out")
    paths.append(root / "coverage.out")
    paths.extend(root.glob("*/target/coverage/go/coverage.out"))
    paths.extend(root.glob("*/*/target/coverage/go/coverage.out"))
    return paths


def _merge_go(root: Path) -> dict[str, list[tuple[int, int, int, int]]]:
    paths = _go_report_paths(root)
    merged: dict[str, list[tuple[int, int, int, int]]] = {}
    for text in _merge_texts(paths):
        for key, segments in parse_go_profile(text).items():
            merged.setdefault(key, []).extend(segments)
    return merged


def _merge_jacoco(root: Path) -> dict[str, list[JacocoMethod]]:
    paths = [root / "target" / "site" / "jacoco" / "jacoco.xml"]
    paths.extend(root.glob("*/target/site/jacoco/jacoco.xml"))
    paths.extend(root.glob("*/*/target/site/jacoco/jacoco.xml"))
    merged: dict[str, list[JacocoMethod]] = {}
    for text in _merge_texts(paths):
        for key, methods in parse_jacoco_index(text).items():
            merged.setdefault(key, []).extend(methods)
    return merged


def _merge_forms(root: Path) -> dict[str, dict[int, tuple[int, int]]]:
    coverage_dir = root / "target" / "coverage"
    found: dict[str, dict[int, tuple[int, int]]] = {}
    if not coverage_dir.is_dir():
        return found
    for html_path in coverage_dir.rglob("*.html"):
        text = _read(html_path)
        if not text or "forms covered" not in text:
            continue
        relative = html_path.relative_to(coverage_dir).as_posix()
        relative = relative[: -len(".html")]
        found[relative] = parse_form_coverage(text)
    return found


def _hpc_paths(root: Path) -> list[Path]:
    return _glob_paths(
        root,
        (
            "target/coverage/haskell/**/*.hs.html",
            "dist-newstyle/**/hpc/**/html/**/*.hs.html",
            ".stack-work/**/hpc/**/*.hs.html",
        ),
    )


def _hpc_key(path: Path) -> str:
    parts = list(path.parts)
    if "html" in parts:
        index = len(parts) - 1 - parts[::-1].index("html")
        parts = parts[index + 1 :]
    key = "/".join(parts)
    return key[: -len(".html")]


def _merge_hpc(root: Path) -> dict[str, dict[int, tuple[int, int]]]:
    found: dict[str, dict[int, tuple[int, int]]] = {}
    for path in _hpc_paths(root):
        text = _read(path)
        if not text or 'class="lineno"' not in text:
            continue
        key = _hpc_key(path)
        lines = found.setdefault(key, {})
        for line, (covered, total) in parse_hpc_markup(text).items():
            old_covered, old_total = lines.get(line, (0, 0))
            lines[line] = (max(old_covered, covered), max(old_total, total))
    return found


def _merge_d_coverage(root: Path) -> dict[str, dict[int, tuple[int, int]]]:
    found: dict[str, dict[int, tuple[int, int]]] = {}
    for path in root.glob("target/coverage/d/**/*.lst"):
        text = _read(path)
        if not text:
            continue
        source, parsed = parse_d_coverage(text)
        key = source or f"{path.stem}.d"
        lines = found.setdefault(key, {})
        for line, pair in parsed.items():
            lines[line] = max(lines.get(line, pair), pair)
    return found


def _merge_swift_text(merged: dict[str, SwiftFile], text: str) -> None:
    try:
        parsed = parse_swift_coverage(text)
    except json.JSONDecodeError:
        return
    for key, record in parsed.items():
        current = merged.setdefault(key, SwiftFile())
        current.regions.extend(record.regions)
        current.summaries.extend(record.summaries)


def _merge_swift(root: Path) -> dict[str, SwiftFile]:
    coverage = root / "target" / "coverage" / "swift"
    if not coverage.is_dir():
        return {}
    merged: dict[str, SwiftFile] = {}
    for text in _merge_texts(sorted(coverage.rglob("*.json"))):
        _merge_swift_text(merged, text)
    return merged


def load_bundle(root: Path) -> CoverageBundle:
    go_profile = _merge_go(root)
    jacoco = _merge_jacoco(root)
    return CoverageBundle(
        lcov=_merge_lcov(root),
        go_profile=go_profile or None,
        jacoco=jacoco or None,
        form_html=_merge_forms(root),
        hpc_html=_merge_hpc(root),
        d_coverage=_merge_d_coverage(root),
        swift=_merge_swift(root),
        root=root,
    )
