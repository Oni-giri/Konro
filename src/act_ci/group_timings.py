"""Deterministic, resource-aware group planning from a project's test inventory."""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from statistics import median
from typing import Any

from act_ci.github_workflows import _read
from act_ci.group_plan import _IDENTIFIER, MAX_PARALLEL, Plan
from act_ci.workflow_yaml import WorkflowRefused

MAX_TESTS = 512
MAX_INVENTORY = 128 * 1024
MAX_MS = 24 * 60 * 60 * 1000
_ID = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+,\[\]=-]{0,191}")
_LABEL = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}")


@dataclass(frozen=True)
class Case:
    name: str
    together: str = ""
    exclusive: tuple[str, ...] = ()
    memory_mb: int = 0
    estimate_ms: int = 0


@dataclass(frozen=True)
class Inventory:
    digest: str
    job: str
    runtime: str
    browser: str
    cases: tuple[Case, ...]
    setup_ms: int


@dataclass(frozen=True)
class Lane:
    """One estimated slot of a machine class. Times are integer milliseconds."""

    memory_mb: int
    times: Mapping[str, int]
    setup_ms: int
    speed_percent: int = 100


@dataclass(frozen=True)
class Assignment:
    indexes: tuple[int, ...]
    locks: tuple[str, ...]
    ms: int
    lane: int


@dataclass(frozen=True)
class Balance:
    groups: tuple[Assignment, ...]
    predicted_ms: int
    together_ms: int


def digest(*values: Any) -> str:
    return hashlib.sha256(json.dumps(values, separators=(",", ":"), sort_keys=True).encode()).hexdigest()


def unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise WorkflowRefused("Duplicate field in test inventory or timing report.")
    return result


def _positive(value: Any, maximum: int) -> int:
    if type(value) is not int or value < 1 or value > maximum:
        raise WorkflowRefused("Use positive integers within the supported timing and memory limits.")
    return value


def _label(text: Any) -> str:
    if not isinstance(text, str) or not _LABEL.fullmatch(text):
        raise WorkflowRefused("Use simple runtime, browser, set and resource names.")
    return text


def _case(obj: Any) -> Case:
    if not isinstance(obj, dict) or set(obj) - {"id", "together", "exclusive", "memory_mb", "estimate_ms"}:
        raise WorkflowRefused("Unsupported test inventory fields.")
    name = obj.get("id")
    if not isinstance(name, str) or not _ID.fullmatch(name) or ".." in name:
        raise WorkflowRefused("Use simple test IDs of at most 192 characters.")
    locks = obj.get("exclusive", [])
    if not isinstance(locks, list) or len(locks) > 8:
        raise WorkflowRefused("Each test can request at most eight exclusive resources.")
    resources = tuple(sorted(_label(key) for key in locks))
    if len(set(resources)) != len(resources):
        raise WorkflowRefused("Duplicate exclusive resource.")
    return Case(
        name, _label(obj["together"]) if "together" in obj else "", resources,
        _positive(obj["memory_mb"], 2**20) if "memory_mb" in obj else 0,
        _positive(obj["estimate_ms"], MAX_MS) if "estimate_ms" in obj else 0,
    )


def parse_inventory(raw: str) -> Inventory:
    if len(raw.encode()) > MAX_INVENTORY:
        raise WorkflowRefused("The test inventory is too large.")
    try:
        doc = json.loads(raw, object_pairs_hook=unique)
    except (ValueError, RecursionError):
        raise WorkflowRefused("Invalid project test inventory.") from None
    if not isinstance(doc, dict) or set(doc) - {"version", "job", "runtime", "browser", "tests", "setup_ms"}:
        raise WorkflowRefused("Unknown project test inventory format.")
    if type(doc.get("version")) is not int or doc["version"] != 1:
        raise WorkflowRefused("Expected test inventory version 1.")
    job, tests = doc.get("job"), doc.get("tests")
    if not isinstance(job, str) or not _IDENTIFIER.fullmatch(job):
        raise WorkflowRefused("Inventory must name one workflow job.")
    if not isinstance(tests, list) or not 1 <= len(tests) <= MAX_TESTS:
        raise WorkflowRefused(f"Expected 1 to {MAX_TESTS} tests.")
    cases = tuple(sorted((_case(item) for item in tests), key=lambda item: item.name))
    if len({case.name for case in cases}) != len(cases):
        raise WorkflowRefused("Test IDs must be unique.")
    return Inventory(
        digest(raw), job, _label(doc.get("runtime")), _label(doc["browser"]) if "browser" in doc else "",
        cases, _positive(doc.get("setup_ms", 3000), MAX_MS),
    )


def checkout(root: Path, workflow: str) -> Inventory | None:
    relative = f".github/konro/{Path(workflow).name}.json"
    directory = root / ".github/konro"
    if (root / ".github").is_symlink() or directory.is_symlink() or (root / relative).is_symlink():
        raise WorkflowRefused("The test inventory must not be a symlink.")
    if not (root / relative).exists():
        return None
    return parse_inventory(_read(root, relative, MAX_INVENTORY))


def _bundles(cases: tuple[Case, ...]) -> list[tuple[int, ...]]:
    """Union transitive sets and locks. Each indivisible set runs sequentially in one group."""
    owners: dict[tuple[str, str], int] = {}
    parent = list(range(len(cases)))

    def find(i: int) -> int:
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i

    for index, case in enumerate(cases):
        keys = [("lock", name) for name in case.exclusive]
        if case.together:
            keys.append(("set", case.together))
        for key in keys:
            parent[find(index)] = find(owners.setdefault(key, index))
    parts: dict[int, list[int]] = {}
    for i in range(len(cases)):
        parts.setdefault(find(i), []).append(i)
    return [tuple(items) for items in parts.values()]


def balance(inventory: Inventory, lanes: list[Lane], limit: int) -> Balance:
    """Longest sets first, then earliest estimated finish. Charge for extra repeated setup."""
    if (not lanes or limit < 1 or len(lanes) > MAX_PARALLEL
            or any(lane.speed_percent < 1 or lane.setup_ms < 0 or lane.memory_mb < 0 for lane in lanes)):
        raise WorkflowRefused("No eligible test worker.")
    cases = inventory.cases
    bundles = _bundles(cases)
    estimates: list[list[int]] = []
    for lane in lanes:
        known = [lane.times[c.name] for c in cases if c.name in lane.times]
        def scaled(ms: int, speed: int = lane.speed_percent) -> int:
            return (ms * 100 + speed - 1) // speed

        # A median from this worker class already includes its speed.
        fallback = max(1000, int(median(known))) if known else scaled(1000)
        estimates.append([
            lane.times.get(case.name, scaled(case.estimate_ms) if case.estimate_ms else fallback)
            for case in cases
        ])
    weights = [[sum(times[i] for i in part) for part in bundles] for times in estimates]
    order = sorted(range(len(bundles)), key=lambda b: (-median([line[b] for line in weights]), bundles[b]))
    demand = [max(cases[i].memory_mb for i in part) for part in bundles]

    # Reserve room for the largest remaining set before opening the last lane.
    suffix = [0] * (len(order) + 1)
    for pos in reversed(range(len(order))):
        suffix[pos] = max(suffix[pos + 1], demand[order[pos]])

    def assign(width: int) -> tuple[Assignment, ...]:
        items: dict[int, list[int]] = {}
        elapsed = [lane.setup_ms for lane in lanes]
        for pos, b in enumerate(order):
            reserve = len(items) == width - 1 and all(lanes[i].memory_mb < suffix[pos] for i in items)
            choices = [
                i for i, lane in enumerate(lanes) if lane.memory_mb >= demand[b]
                and (i in items or (len(items) < width and (not reserve or lane.memory_mb >= suffix[pos])))
            ]
            if not choices:
                raise WorkflowRefused("A test set exceeds the available per-attempt memory.")
            best = min(choices, key=lambda i: (elapsed[i] + weights[i][b], i))
            elapsed[best] += weights[best][b]
            items.setdefault(best, []).extend(bundles[b])
        result = tuple(
            Assignment(tuple(sorted(group)), tuple(sorted({key for j in group for key in cases[j].exclusive})),
                       elapsed[i], i)
            for i, group in sorted(items.items())
        )
        if sorted(index for row in result for index in row.indexes) != list(range(len(cases))):
            raise WorkflowRefused("The timing planner did not cover every test exactly once.")
        return result

    # A worker used for the one-group baseline must fit every test.
    candidates = [i for i, lane in enumerate(lanes) if lane.memory_mb >= max(demand)]
    if not candidates:
        raise WorkflowRefused("A test set exceeds the available per-attempt memory.")
    single = min(candidates, key=lambda i: (lanes[i].setup_ms + sum(estimates[i]), i))
    together = lanes[single].setup_ms + sum(estimates[single])
    best = Balance((Assignment(tuple(range(len(cases))), tuple(sorted({k for c in cases for k in c.exclusive})),
                               together, single),), together, together)
    best_score = together
    for width in range(2, min(len(lanes), limit, len(bundles)) + 1):
        groups = assign(width)
        elapsed = max(row.ms for row in groups)
        extra = sum(lanes[row.lane].setup_ms for row in groups) - lanes[single].setup_ms
        score = elapsed + max(0, extra)
        if score < best_score:
            best, best_score = Balance(groups, elapsed, together), score
    return best


@dataclass(frozen=True)
class Selection:
    """The ordered IDs travel only as validated job data, never in shell source."""

    ids: tuple[str, ...]
    count: int

    def __post_init__(self) -> None:
        if (type(self.count) is not int or not 1 <= self.count <= MAX_PARALLEL
                or not 1 <= len(self.ids) <= MAX_TESTS
                or any(not isinstance(s, str) or not _ID.fullmatch(s) or ".." in s for s in self.ids)
                or len(set(self.ids)) != len(self.ids)):
            raise WorkflowRefused("Invalid group size or test selection.")

    def env(self) -> dict[str, str]:
        return {"KONRO_TEST_IDS": json.dumps(self.ids, separators=(",", ":")),
                "KONRO_GROUP_COUNT": str(self.count)}


def checked_report(folder: Path, group: int, expected: Selection) -> dict[str, int]:
    """Read one bounded, normalized, declared upload, before graph outputs are published."""
    import zipfile
    import zlib

    from act_ci.failed_tests import MAX_REPORT_BYTES
    from act_ci.graph_artifacts import _path

    limit = min(MAX_REPORT_BYTES, MAX_INVENTORY)
    try:
        with zipfile.ZipFile(_path(folder / "checked", f"timings-{group}")) as report:
            if report.namelist() != ["konro-timings.json"]:
                raise ValueError
            with report.open("konro-timings.json") as member:
                data = member.read(limit + 1)
        if len(data) > limit:
            raise ValueError
        doc = json.loads(data.decode("utf-8"), object_pairs_hook=unique)
        if (not isinstance(doc, dict) or set(doc) != {"version", "tests"}
                or type(doc["version"]) is not int or doc["version"] != 1
                or not isinstance(doc["tests"], list) or len(doc["tests"]) > MAX_TESTS):
            raise ValueError
        results: dict[str, int] = {}
        for case in doc["tests"]:
            if not isinstance(case, dict) or set(case) != {"id", "ms"} or not isinstance(case["id"], str):
                raise ValueError
            if case["id"] in results:
                raise WorkflowRefused("The timing report contains duplicate test results.")
            results[case["id"]] = _positive(case["ms"], MAX_MS)
    except (OSError, KeyError, ValueError, RuntimeError, EOFError, zipfile.BadZipFile, zipfile.LargeZipFile, zlib.error):
        raise WorkflowRefused("Missing or invalid timing report. Upload just konro-timings.json.") from None
    missing, extra = set(expected.ids) - results.keys(), results.keys() - set(expected.ids)
    if missing or extra:
        raise WorkflowRefused(f"Incomplete timing report. Missing {len(missing)} tests, unexpected {len(extra)}.")
    return results


def validate_job(plan: Plan, inventory: Inventory) -> int:
    from act_ci.group_graph import artifact_name

    node = next((node for node in plan.graph if node.job == inventory.job), None)
    if not node or node.tolerate or node.condition not in ("true", "success()") or not node.groups:
        raise WorkflowRefused("Delegate one required static matrix job in a dependency workflow.")
    for i, group in enumerate(node.groups):
        if group.values() != {"group": str(i)} or group.index != i:
            raise WorkflowRefused("The delegated matrix must have one group axis numbered from zero.")
        if f"timings-{i}" not in {artifact_name(name, group) for name in node.uploads}:
            raise WorkflowRefused("Declare a timings- upload for each numbered group.")
    return min(len(node.groups), node.parallel)
