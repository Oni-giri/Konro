"""Compile a supported workflow into jobs with explicit, bounded data dependencies.

Only the original, validated checkout supplies executable steps. The persisted graph
contains identifiers, topology, matrix data and artifact names, never job scripts.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any

import yaml

from act_ci import group_matrix, group_timings
from act_ci.docker_off import MAX_WORKFLOW_FILE_BYTES
from act_ci.github_workflows import _read
from act_ci.group_plan import (
    _IDENTIFIER,
    _STRATEGY,
    MAX_GROUPS,
    MAX_PARALLEL,
    Group,
    Plan,
    _check_options,
    _validate_references,
    job_timeout_seconds,
    write_projection,
)
from act_ci.workflow_yaml import WorkflowRefused, load_workflow_yaml

_ID = r"([A-Za-z_][A-Za-z0-9_-]{0,99})"
_DYNAMIC = re.compile(r"\${{\s*fromJSON\(\s*needs\." + _ID + r"\.outputs\." + _ID + r"\s*\)\s*}}", re.IGNORECASE)
_OUTPUT = re.compile(r"\${{\s*steps\." + _ID + r"\.outputs\." + _ID + r"\s*}}", re.IGNORECASE)
_INPUT = re.compile(r"\${{\s*needs\." + _ID + r"\.(?:result|outputs\." + _ID + r")\s*}}", re.IGNORECASE)
_MATRIX = re.compile(r"\${{\s*matrix\." + _ID + r"\s*}}", re.IGNORECASE)
_ARTIFACT = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_ACTION = re.compile(r"actions/(upload|download)-artifact@(?:v[4-9](?:\.\d+){0,2}|[a-f0-9]{40})", re.IGNORECASE)
_ALLOWED = {"name", "runs-on", "steps", "strategy", "env", "defaults", "timeout-minutes", "permissions",
            "container", "services", "needs", "if", "continue-on-error", "outputs"}
_CONDITIONS = {"always()", "success()", "failure()", "true", "false"}


class Together(Exception):
    """The workflow needs the ordinary, unmodified runner."""


@dataclass(frozen=True)
class Node:
    job: str
    needs: tuple[str, ...]
    condition: str
    tolerate: bool
    fail_fast: bool
    parallel: int
    groups: tuple[Group, ...]
    splitter: tuple[str, ...]  # producer, output name, optional axis
    outputs: tuple[tuple[str, str, str], ...]  # job key, step id, step key
    inputs: tuple[tuple[str, str], ...]
    uploads: tuple[str, ...]
    downloads: tuple[str, ...]
    required_axes: tuple[str, ...]
    timeout_seconds: int | None = None

    def encode(self) -> str:
        return json.dumps(asdict(self))

    @classmethod
    def decode(cls, raw: str, *, pinned_limit: int | None = None) -> Node:
        data = json.loads(raw)
        data.setdefault("timeout_seconds", pinned_limit)
        data["groups"] = tuple(Group.from_saved(g, pinned_limit=pinned_limit) for g in data["groups"])
        for key in ("needs", "splitter", "uploads", "downloads", "required_axes"):
            data[key] = tuple(data[key])
        for key in ("outputs", "inputs"):
            data[key] = tuple(tuple(item) for item in data[key])
        return cls(**data)

    def ready(self, results: dict[str, str], ancestor_failed: bool) -> bool:
        if self.condition == "always()":
            return True
        if self.condition == "failure()":
            return ancestor_failed
        return (
            self.condition in ("true", "success()") and not ancestor_failed
            and all(results[key] == "success" for key in self.needs)
        )

    def expand(self, outputs: dict[str, dict[str, str]]) -> tuple[Group, ...]:
        if not self.splitter:
            return self.groups
        source, key, axis = self.splitter
        rows = group_matrix.dynamic(self.job, axis, outputs.get(source, {}).get(key, ""), self.parallel)
        if set(self.required_axes) - rows[0].values().keys():
            raise WorkflowRefused("The splitter returned an unexpected matrix axis.")
        names: set[str] = set()
        for row in rows:
            for name in self.downloads:
                artifact_name(name, row)
            for name in self.uploads:
                actual = artifact_name(name, row).casefold()
                if actual in names:
                    raise WorkflowRefused("Use unique artifact names for all groups.")
                names.add(actual)
        return tuple(replace(row, timeout_seconds=self.timeout_seconds) for row in rows)


def _literal_bool(raw: Any) -> bool:
    if raw not in ("true", "false"):
        raise Together("Only literal booleans can control failure handling.")
    return raw == "true"


def _matrix(job: str, spec: dict[str, Any]) -> tuple[tuple[Group, ...], tuple[str, ...], int, bool]:
    if "strategy" not in spec:
        return (Group(job, 0, 1, 1),), (), 1, False
    strategy = spec["strategy"]
    if not isinstance(strategy, dict) or set(strategy) - {"matrix", "max-parallel", "fail-fast"}:
        raise Together("Unsupported strategy options require one workflow.")
    fail_fast = _literal_bool(strategy.get("fail-fast", "true"))
    parallel = group_matrix.positive(strategy.get("max-parallel", str(MAX_PARALLEL)))
    matrix = strategy.get("matrix")
    axis, value = "", matrix
    if isinstance(matrix, dict) and len(matrix) == 1:
        axis, value = next(iter(matrix.items()))
    if isinstance(value, str) and (ref := _DYNAMIC.fullmatch(value)):
        if axis:
            group_matrix._key(axis)
        return (), (ref[1], ref[2], axis), parallel, fail_fast
    return group_matrix.groups(job, group_matrix.expand(matrix), parallel), (), parallel, fail_fast


def artifact_name(template: str, group: Group) -> str:
    values = group.values()
    def replace(match: re.Match[str]) -> str:
        if match[1] not in values:
            raise WorkflowRefused("Artifact name uses a missing matrix key.")
        return values[match[1]]

    name = _MATRIX.sub(replace, template)
    if not _ARTIFACT.fullmatch(name) or ".." in name:
        raise WorkflowRefused("Use simple, distinct artifact names with at most 100 characters.")
    return name


def _artifacts(steps: list[dict[str, Any]]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    uploads, downloads = [], []
    for step in steps:
        action = step.get("uses")
        if not isinstance(action, str) or not action.lower().startswith(("actions/upload-artifact", "actions/download-artifact")):
            continue
        match = _ACTION.fullmatch(action)
        options = step.get("with")
        if not match or not isinstance(options, dict) or "if" in step or "continue-on-error" in step:
            raise Together("Use unconditional named upload/download-artifact v4 or later.")
        if any(key.lower() != key for key in options):
            raise Together("Use lowercase artifact input names.")
        name = options.get("name")
        if not isinstance(name, str) or len(name) > 256 or ".." in name or not _ARTIFACT.fullmatch(_MATRIX.sub("x", name)):
            raise Together("Use literal artifact names or include a matrix value in the name.")
        if match[1].lower() == "upload":
            if "overwrite" in options or "archive" in options or "merge-multiple" in options:
                raise Together("Artifact transfer requires unique zip uploads.")
            uploads.append(name)
        else:
            if set(options) - {"name", "path"}:
                raise Together("Download one named artifact from this run.")
            downloads.append(name)
    if len(uploads) + len(downloads) > 16:
        raise WorkflowRefused("Use at most 16 artifact transfers per job.")
    return tuple(uploads), tuple(downloads)


def _outputs(spec: dict[str, Any], steps: list[dict[str, Any]]) -> tuple[tuple[str, str, str], ...]:
    outputs = spec.get("outputs", {})
    if not isinstance(outputs, dict) or len(outputs) > 16:
        raise WorkflowRefused("Use at most 16 named outputs.")
    result = []
    step_ids = [s.get("id") for s in steps]
    for name, expr in outputs.items():
        ref = _OUTPUT.fullmatch(expr) if isinstance(expr, str) else None
        if not ref or not _IDENTIFIER.fullmatch(name) or step_ids.count(ref[1]) != 1:
            raise Together("Map job outputs directly from a single named step.")
        result.append((name, ref[1], ref[2]))
    return tuple(result)


def _inputs(spec: dict[str, Any], axes: set[str] | None = None) -> tuple[tuple[str, str], ...]:
    inputs: set[tuple[str, str]] = set()

    def visit(value: Any, path: tuple[str, ...], *, artifact: bool = False) -> None:
        if isinstance(value, dict):
            for key, child in value.items():
                visit(key, ())
                upload_or_download = key == "with" and bool(_ACTION.fullmatch(str(value.get("uses", ""))))
                visit(child, (*path, key), artifact=artifact or upload_or_download)
        elif isinstance(value, list):
            for item in value:
                visit(item, (*path, "[]"))
        elif isinstance(value, str) and ("${{" in value or path[-1:] == ("if",)):
            environment = path[:-1] in (("env",), ("steps", "[]", "env")) and bool(path)
            if re.search(r"\bneeds\b", value, re.IGNORECASE):
                ref = _INPUT.fullmatch(value)
                if not environment or not ref:
                    raise Together("Pass needs results and outputs as whole environment values.")
                inputs.add((ref[1], ref[2] or ""))
            if axes is not None and re.search(r"\bmatrix\b", value, re.IGNORECASE):
                name = path == ("name",) or (artifact and path == ("steps", "[]", "with", "name"))
                if not ((environment and _MATRIX.fullmatch(value)) or (
                    name and _MATRIX.search(value) and "${{" not in _MATRIX.sub("", value)
                )):
                    raise Together("Pass dynamic matrix values as environment data.")
                axes.update(match[1] for match in _MATRIX.finditer(value))

    visit({k: v for k, v in spec.items() if k not in ("strategy", "needs", "outputs")}, ())
    return tuple(sorted(inputs))


def _node(job: str, spec: dict[str, Any]) -> Node:
    if set(spec) - _ALLOWED:
        raise Together("Reusable, deployment or unsupported jobs stay together.")
    runner = spec.get("runs-on")
    if not isinstance(runner, str) or not runner.strip() or "${{" in runner:
        raise Together("Choose a fixed runner label.")
    steps = spec.get("steps")
    if not isinstance(steps, list) or not steps or not all(isinstance(s, dict) for s in steps):
        raise WorkflowRefused("Each job needs at least one step.")
    if any(not isinstance(part.get("env", {}), dict) for part in (spec, *steps)):
        raise Together("Use environment mappings in jobs and steps.")
    needs = spec.get("needs", [])
    if isinstance(needs, str):
        needs = [needs]
    if not isinstance(needs, list) or not all(isinstance(n, str) for n in needs) or len(needs) != len(set(needs)):
        raise WorkflowRefused("Each dependency must name a job exactly once.")
    condition = spec.get("if", "success()")
    if not isinstance(condition, str):
        raise WorkflowRefused("Invalid job condition.")
    if condition.strip().startswith("${{") and condition.strip().endswith("}}"):
        condition = condition.strip()[3:-2].strip()
    if condition not in _CONDITIONS:
        raise Together("Unsupported job condition. This workflow stays together.")
    groups, splitter, parallel, fail_fast = _matrix(job, spec)
    outputs = _outputs(spec, steps)
    if outputs and "strategy" in spec:
        raise Together("Use one producer per job output.")
    uploads, downloads = _artifacts(steps)
    tolerate = _literal_bool(spec.get("continue-on-error", "false"))
    if tolerate and (outputs or uploads):
        raise Together("A required producer cannot ignore failures.")
    if splitter and any(not _MATRIX.search(name) for name in uploads):
        raise Together("Dynamic artifact uploads need a matrix value in their name.")
    axes: set[str] = set()
    inputs = _inputs(spec, axes if splitter else None)
    if splitter and not axes:
        raise Together("Pass the splitter's groups to a project step.")
    return Node(job, tuple(needs), condition, tolerate, fail_fast, parallel, groups, splitter, outputs,
                inputs, uploads, downloads, tuple(sorted(axes)))


def _with_timeout(node: Node, spec: dict[str, Any]) -> Node:
    limit = job_timeout_seconds(spec)
    groups = tuple(replace(group, timeout_seconds=limit) for group in node.groups)
    return replace(node, groups=groups, timeout_seconds=limit)


def _ordered(jobs: dict[str, Any]) -> tuple[Node, ...]:
    nodes = {}
    seen: set[str] = set()
    for job, spec in jobs.items():
        if not _IDENTIFIER.fullmatch(job) or job.lower() in seen | {"null"} or not isinstance(spec, dict):
            raise WorkflowRefused("Duplicate or invalid job ID.")
        seen.add(job.lower())
        nodes[job] = _node(job, spec)
    done: dict[str, Node] = {}
    while len(done) < len(nodes):
        for job, node in nodes.items():
            if job not in done and set(node.needs) <= done.keys():
                break
        else:
            raise WorkflowRefused("Missing or cyclic job dependencies.")
        for source, key in (*node.inputs, *((node.splitter[:2],) if node.splitter else ())):
            if source not in node.needs or (key and key not in {output[0] for output in done[source].outputs}):
                raise WorkflowRefused("Use a direct dependency with a declared output.")
        done[job] = node
    return tuple(done.values())


def compile_graph(text: str, doc: dict[str, Any], digest: str) -> Plan:
    try:
        if any(isinstance(t, (yaml.AnchorToken, yaml.AliasToken)) for t in yaml.scan(text, Loader=yaml.BaseLoader)):
            raise Together("Workflows with YAML aliases or anchors stay together.")
        _validate_references(doc)
        if _inputs({k: v for k, v in doc.items() if k != "jobs"}):
            raise Together("Use dependency results in jobs and steps only.")
        nodes = _ordered(doc["jobs"])
    except Together as exc:
        return Plan(digest, reason=str(exc))
    if sum(max(1, len(node.groups)) for node in nodes) > MAX_GROUPS:
        raise WorkflowRefused("The workflow exceeds the group limit.")
    if len(nodes) == 1 and len(nodes[0].groups) == 1:
        return Plan(digest, reason="The workflow contains only one group.")
    nodes = tuple(_with_timeout(node, doc["jobs"][node.job]) for node in nodes)
    rows = tuple(g for node in nodes for g in node.groups)
    names: set[str] = set()
    for node in nodes:
        for group in node.groups:
            for name in node.downloads:
                artifact_name(name, group)
            for name in node.uploads:
                actual = artifact_name(name, group).casefold()
                if actual in names:
                    raise WorkflowRefused("Use unique artifact names across all jobs and groups.")
                names.add(actual)
    return Plan(digest, rows, graph=nodes)


def _valid_output(raw: str) -> None:
    if raw.startswith(("[", "{")):
        group_matrix.dynamic("check", "group" if raw.startswith("[") else "", raw, MAX_PARALLEL)
    else:
        group_matrix.scalar(raw)


class Capture:
    """Observe the runner's file-command events. Never infer outputs from printed text."""

    def __init__(self, node: Node):
        self.node = node
        self.values: dict[str, str] = {}
        self.invalid = False

    def observe(self, event: dict[str, Any], mask: Callable[[str], str]) -> bool:
        if (
            event.get("command") != "set-output" or event.get("jobID") != self.node.job
            or event.get("stage") != "Main" or event.get("raw_output") or event.get("rawOutput")
        ):
            return False
        for key, step, name in self.node.outputs:
            if event.get("stepID") != [step] or event.get("name") != name:
                continue
            raw = event.get("arg")
            try:
                if (
                    not isinstance(raw, str) or len(raw) > group_matrix.MAX_OUTPUT_BYTES
                    or mask(raw) != raw or key in self.values or event.get("dryrun")
                ):
                    raise WorkflowRefused
                _valid_output(raw)
                self.values[key] = raw
            except WorkflowRefused:
                self.invalid = True
        # The runner includes arg in its human-readable message too.
        return True

    def finish(self) -> dict[str, str]:
        if self.invalid or len(self.values) != len(self.node.outputs):
            raise WorkflowRefused("Missing, masked or invalid job output. Use a simple name or bounded group list.")
        return dict(self.values)


@dataclass(frozen=True)
class Context:
    node: Node
    results: dict[str, str]
    outputs: dict[str, dict[str, str]]


def _serialize(text: str, selected: dict[str, Any]) -> str:
    """Keep scalar types from the original YAML, including timeouts and step booleans."""
    def rewrite(node: Any, value: Any, path: tuple[str, ...]) -> Any:
        if len(path) == 3 and path[0] == "jobs" and path[-1] == "strategy":
            return yaml.compose(yaml.safe_dump(value, sort_keys=False), Loader=yaml.SafeLoader)
        if isinstance(node, yaml.MappingNode):
            if path[:1] == ("jobs",) and len(path) in (2, 3) and (len(path) == 2 or path[2] == "env"):
                # The only added nodes are reserved, literal job environment data.
                existing = {key.value for key, _ in node.value}
                allowed = {"env"} if len(path) == 2 else {"KONRO_TEST_IDS", "KONRO_GROUP_COUNT"}
                for name in sorted(allowed & (value.keys() - existing)):
                    node.value.append((yaml.ScalarNode("tag:yaml.org,2002:str", name),
                                       yaml.compose(yaml.safe_dump(value[name]), Loader=yaml.SafeLoader)))
            node.value = [
                (key, rewrite(child, value[key.value], (*path, key.value)))
                for key, child in node.value if key.value in value
            ]
        elif isinstance(node, yaml.SequenceNode):
            node.value = [
                rewrite(child, item, (*path, "[]")) for child, item in zip(node.value, value, strict=True)
            ]
        elif value is not None and value != node.value:
            if path[:1] != ("jobs",) or path[2:-1] not in (("env",), ("steps", "[]", "env")):
                raise WorkflowRefused("Only environment values can change during projection.")
            # Double quotes preserve whitespace, CRLF and indentation in output data.
            return yaml.ScalarNode("tag:yaml.org,2002:str", value, style='"')
        return node

    try:
        tree = rewrite(yaml.compose(text, Loader=yaml.SafeLoader), selected, ())
        return yaml.serialize(tree, Dumper=yaml.SafeDumper, allow_unicode=True, width=4096)
    except (RecursionError, ValueError, yaml.YAMLError):
        raise WorkflowRefused("The workflow could not be projected safely.") from None


def project(
    root: Path, path: str, plan: Plan, group: Group, digest: str, context: Context,
    *, selection: group_timings.Selection | None = None,
) -> str:
    """Emit one standalone job from the validated syntax tree, with explicit dependency data."""
    node = context.node
    if (
        plan.digest != digest or plan.graph.count(node) != 1
        or node.expand(context.outputs).count(group) != 1
        or set(context.results) != set(node.needs)
        or any(state not in ("success", "failure", "cancelled", "skipped") for state in context.results.values())
    ):
        raise WorkflowRefused("The workflow or dependency selection changed.")
    _check_options(root)
    group.selector()
    text = _read(root, path, MAX_WORKFLOW_FILE_BYTES)
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != digest:
        raise WorkflowRefused("The workflow changed during checkout.")
    doc = load_workflow_yaml(text)
    doc.pop("concurrency", None)  # Per-ref replacement belongs to the outer scheduler.
    job = doc["jobs"][group.job]
    # The scheduler owns job-level conditions, fail-fast and completion state.
    # Preserve step conditions and step failure handling for the actual runner.
    for field in ("needs", "if", "continue-on-error", "outputs"):
        job.pop(field, None)
    if group.axis:
        job["strategy"] = {"matrix": {key: [value] for key, value in group.values().items()}}
    for part in (job, *job["steps"]):
        env = part.get("env", {})
        if not isinstance(env, dict):
            raise WorkflowRefused("Use a mapping of environment keys to pass dependency values.")
        for key, value in env.items():
            if not isinstance(value, str):
                continue
            if ref := _STRATEGY.fullmatch(value):
                env[key] = str(group.index if ref[1].lower() == "job-index" else group.total)
            elif ref := _INPUT.fullmatch(value):
                if not ref[2]:
                    env[key] = context.results[ref[1]]
                else:
                    output = context.outputs.get(ref[1], {}).get(ref[2], "")
                    if output or context.results[ref[1]] == "success":
                        _valid_output(output)
                    env[key] = output
    if selection:
        extra = selection.env()
        for part in (doc, job, *job["steps"]):
            env = part.get("env", {})
            if not isinstance(env, dict) or any(not isinstance(key, str) or key.upper() in extra for key in env):
                raise WorkflowRefused("Reserve KONRO_TEST_IDS and KONRO_GROUP_COUNT for delegated groups.")
        job.setdefault("env", {}).update(extra)
    doc["jobs"] = {group.job: job}
    projected = _serialize(text, doc)
    if len(projected.encode("utf-8")) > MAX_WORKFLOW_FILE_BYTES or load_workflow_yaml(projected) != doc:
        raise WorkflowRefused("The selected job could not be represented safely.")
    return write_projection(root, path, projected)
