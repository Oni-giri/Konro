"""Expand only bounded, unambiguous matrix data. No workflow expressions are evaluated."""

from __future__ import annotations

import itertools
import json
import re
from typing import Any

from act_ci.group_plan import _IDENTIFIER, _VALUE, MAX_GROUPS, MAX_PARALLEL, Group
from act_ci.workflow_yaml import WorkflowRefused

MAX_OUTPUT_BYTES = 8192
_MAX_AXES = 8
_MAX_EDITS = 64
_FORBIDDEN = {"true", "false", "null", "include", "exclude"}


def _key(key: Any) -> str:
    if not isinstance(key, str) or not _IDENTIFIER.fullmatch(key) or key.lower() in _FORBIDDEN:
        raise WorkflowRefused("Invalid matrix key.")
    return key


def scalar(value: Any) -> str:
    if type(value) is int:
        value = str(value)
    if not isinstance(value, str) or not _VALUE.fullmatch(value) or value.lower() in {"true", "false", "null"}:
        raise WorkflowRefused("Matrix values must be simple names or nonnegative integers.")
    return value


def _row(mapping: Any) -> dict[str, str]:
    if not isinstance(mapping, dict) or not 1 <= len(mapping) <= _MAX_AXES:
        raise WorkflowRefused("Expected a nonempty matrix row with at most eight fields.")
    return {_key(k): scalar(v) for k, v in mapping.items()}


def _edits(matrix: dict[str, Any], key: str) -> list[dict[str, str]]:
    edits = matrix.get(key, [])
    if not isinstance(edits, list) or len(edits) > _MAX_EDITS:
        raise WorkflowRefused("Too many or invalid matrix include/exclude entries.")
    return [_row(row) for row in edits]


def expand(matrix: Any) -> list[dict[str, str]]:
    """Apply excludes to the product, then augment compatible original rows or append new ones."""
    if not isinstance(matrix, dict) or not matrix or len(matrix) > _MAX_AXES + 2:
        raise WorkflowRefused("Expected a matrix with at most eight axes.")
    axes: dict[str, list[str]] = {}
    count = 1
    for name, items in matrix.items():
        if name in ("include", "exclude"):
            continue
        if not isinstance(items, list) or not items or (count := count * len(items)) > MAX_GROUPS:
            raise WorkflowRefused("The matrix is empty or expands beyond the group limit.")
        values = [scalar(item) for item in items]
        if len({v.casefold() for v in values}) != len(values):
            raise WorkflowRefused("Matrix values must be unique.")
        axes[_key(name)] = values
    excludes, includes = _edits(matrix, "exclude"), _edits(matrix, "include")
    keys = set(axes).union(*(set(row) for row in includes))
    if len(keys) > _MAX_AXES or len({k.casefold() for k in keys}) != len(keys):
        raise WorkflowRefused("Too many or ambiguous matrix keys.")
    if any(row.keys() - axes.keys() for row in excludes):
        raise WorkflowRefused("A matrix exclude names an unknown axis.")
    originals = [dict(zip(axes, values, strict=True)) for values in itertools.product(*axes.values())] if axes else []
    originals = [row for row in originals if not any(item.items() <= row.items() for item in excludes)]
    rows = [dict(row) for row in originals]
    for item in includes:
        compatible = False
        for index, row in enumerate(originals):
            if all(row[k] == v for k, v in item.items() if k in axes):
                rows[index].update(item)
                compatible = True
        if not compatible:
            rows.append(item)
    if not 1 <= len(rows) <= MAX_GROUPS:
        raise WorkflowRefused("Matrix expansion must produce between 1 and 64 groups.")
    if len({json.dumps(row, sort_keys=True).lower() for row in rows}) != len(rows):
        raise WorkflowRefused("Matrix expansion produced duplicate groups.")
    return rows


def groups(job: str, rows: list[dict[str, str]], limit: int) -> tuple[Group, ...]:
    result = []
    for index, row in enumerate(rows):
        first, *rest = row
        result.append(Group(job, index, len(rows), min(len(rows), limit, MAX_PARALLEL), first, row[first],
                            json.dumps({key: row[key] for key in rest}) if rest else ""))
    return tuple(result)


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    row = dict(items)
    if len(row) != len(items):
        raise WorkflowRefused("Duplicate key in matrix output.")
    return row


def decode(raw: str) -> Any:
    if not raw or len(raw.encode("utf-8")) > MAX_OUTPUT_BYTES:
        raise WorkflowRefused("Missing or oversized matrix output.")
    try:
        return json.loads(raw, object_pairs_hook=_unique)
    except (ValueError, RecursionError):
        raise WorkflowRefused("Invalid JSON in matrix output.") from None


def dynamic(job: str, axis: str, raw: str, limit: int) -> tuple[Group, ...]:
    """Accept an array for a declared axis, or a single-axis object from a project splitter."""
    matrix = decode(raw)
    if axis:
        matrix = {axis: matrix}
    if not isinstance(matrix, dict) or len(matrix) != 1 or {"include", "exclude"}.intersection(matrix):
        raise WorkflowRefused("The splitter must produce a single group axis.")
    return groups(job, expand(matrix), limit)


def positive(value: Any) -> int:
    if not isinstance(value, str) or not re.fullmatch(r"[1-9][0-9]{0,8}", value):
        raise WorkflowRefused("max-parallel must be a positive integer.")
    return min(MAX_PARALLEL, int(value))
