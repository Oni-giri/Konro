"""Bounded planning of a project's test groups. No commands run during planning."""

from __future__ import annotations

import hashlib
import json
import re
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any

from act_ci.docker_off import MAX_ACTRC_BYTES, MAX_WORKFLOW_FILE_BYTES
from act_ci.github_workflows import _accepts, _read, selected_documents
from act_ci.workflow_yaml import WorkflowRefused, load_workflow_yaml

if TYPE_CHECKING:
    from act_ci.group_graph import Node

VERSION = 1
MAX_GROUPS = 64
MAX_PARALLEL = 16
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_-]{0,99}")
_VALUE = re.compile(r"(?:[A-Za-z][A-Za-z0-9_.-]{0,63}|0|[1-9][0-9]{0,8})")
_STRATEGY = re.compile(r"\${{\s*strategy\.(job-index|job-total)\s*}}", re.I)
_STRATEGY_USE = re.compile(r"\bstrategy\b", re.I)


@dataclass(frozen=True)
class Group:
    job: str
    index: int
    total: int
    parallel: int
    axis: str = ""
    value: str = ""
    others: str = ""
    timeout_seconds: int | None = None

    @classmethod
    def from_saved(cls, data: dict[str, Any], *, pinned_limit: int | None) -> Group:
        # Older records predate job limits. Only fill an absent field from
        # the same digest-verified workflow. Explicit values must still match.
        return cls(**{"timeout_seconds": pinned_limit, **data})

    def values(self) -> dict[str, str]:
        row = {self.axis: self.value} if self.axis else {}
        if self.others:
            row.update(json.loads(self.others))
        return row

    def selector(self) -> list[str]:
        if not _IDENTIFIER.fullmatch(self.job):
            raise WorkflowRefused("Invalid planned job ID.")
        if not self.axis and not self.value and not self.others:
            return []
        args: list[str] = []
        row = self.values()
        if not self.axis or row.get(self.axis) != self.value:
            raise WorkflowRefused("Invalid planned matrix selector.")
        for axis, value in row.items():
            if not _IDENTIFIER.fullmatch(axis) or not isinstance(value, str) or not _VALUE.fullmatch(value):
                raise WorkflowRefused("Invalid planned matrix selector.")
            args.extend(["--matrix", f"{axis}:{value}"])
        return args


@dataclass(frozen=True)
class Plan:
    digest: str
    groups: tuple[Group, ...] = ()
    reason: str = ""
    graph: tuple[Node, ...] = ()


def job_timeout_seconds(spec: dict[str, Any]) -> int | None:
    """act ignores job-level limits. Freeze a literal limit with each schedulable row."""
    if "timeout-minutes" not in spec:
        return None
    raw = spec["timeout-minutes"]
    if not isinstance(raw, str) or not re.fullmatch(r"[1-9][0-9]{0,8}", raw):
        raise WorkflowRefused("Use a positive integer for timeout-minutes on a parallel job.")
    return int(raw) * 60


def _strategy_expression(text: str) -> bool:
    """Scan only expression bodies, respecting quoted strings containing braces."""
    end = 0
    while (start := text.find("${{", end)) >= 0:
        i = start + 3
        quoted = False
        while i < len(text):
            if text[i] == "'":
                quoted = not quoted
            elif not quoted and text.startswith("}}", i):
                break
            i += 1
        if _STRATEGY_USE.search(text, start, i):
            return True
        end = i + 2
    return False


def _validate_references(value: Any, path: tuple[str, ...] = ()) -> None:
    if isinstance(value, dict):
        for name, item in value.items():
            _validate_references(name)
            if name == "if" and isinstance(item, str) and _STRATEGY_USE.search(item):
                raise WorkflowRefused("A group cannot use strategy in a step condition.")
            _validate_references(item, (*path, name))
    elif isinstance(value, list):
        for item in value:
            _validate_references(item, (*path, "[]"))
    elif isinstance(value, str) and _strategy_expression(value):
        # A step expression can contain literal braces and quotes. Only
        # recognize the complete scalar, never parse parts of the expression.
        in_env = path[:1] == ("jobs",) and path[2:-1] in (("env",), ("steps", "[]", "env"))
        if not in_env or not _STRATEGY.fullmatch(value):
            raise WorkflowRefused(
                "Use strategy.job-index and strategy.job-total only as entire job or step env values."
            )


def plan_text(text: str, event: str, branch: str, *, dependencies: bool = False) -> Plan:
    """Preview and execution use exactly the same planner and event check."""
    raw = text.encode("utf-8")
    if len(raw) > MAX_WORKFLOW_FILE_BYTES:
        raise WorkflowRefused("The workflow is too large to plan.")
    digest = hashlib.sha256(raw).hexdigest()
    doc = load_workflow_yaml(text)
    if not isinstance(doc, dict) or not _accepts(doc, event, branch):
        raise WorkflowRefused("The selected workflow does not accept this event and branch.")
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict) or not jobs or len(jobs) > MAX_GROUPS:
        raise WorkflowRefused(f"Expected 1 to {MAX_GROUPS} jobs.")
    if event not in {"push", "pull_request", "workflow_dispatch"}:
        return Plan(digest, reason="This event runs as one workflow.")
    allowed = {"name", "run-name", "on", "env", "defaults", "jobs", "permissions"}
    # GitHub's queue can replace an older check on the same ref. In Konro,
    # automatic PR replacement is owned by the integration, never by a child.
    # Do not opt global locks or deployment concurrency into the group path.
    queue = doc.get("concurrency")
    if (dependencies and isinstance(queue, dict) and set(queue) == {"group", "cancel-in-progress"}
            and queue["cancel-in-progress"] == "true" and isinstance(queue["group"], str)
            and re.fullmatch(r"[A-Za-z0-9._-]{1,64}-\$\{\{\s*github\.ref\s*\}\}", queue["group"])):
        allowed.add("concurrency")
    if set(doc) - allowed:
        return Plan(digest, reason="Unsupported workflow options require a single run.")
    if dependencies:
        from act_ci.group_graph import compile_graph
        return compile_graph(text, doc, digest)
    seen: set[str] = set()
    groups: list[Group] = []
    for job, spec in jobs.items():
        if (
            not isinstance(job, str) or not _IDENTIFIER.fullmatch(job) or job.lower() == "null"
            or job.lower() in seen or not isinstance(spec, dict)
        ):
            raise WorkflowRefused("Duplicate or invalid job ID.")
        seen.add(job.lower())
        supported = {
            "name", "runs-on", "steps", "strategy", "env", "defaults", "timeout-minutes",
            "permissions", "container", "services",
        }
        if set(spec) - supported:
            return Plan(digest, reason="A deployment, reusable workflow, condition or dependency needs a single run.")
        steps = spec.get("steps")
        if not isinstance(steps, list) or not steps or not all(isinstance(s, dict) for s in steps):
            raise WorkflowRefused("Each planned job needs nonempty steps.")
        if not isinstance(spec.get("runs-on"), str) or not spec["runs-on"].strip() or "${{" in spec["runs-on"]:
            return Plan(digest, reason="Choose a fixed runner label to split jobs.")
        if "strategy" not in spec:
            groups.append(Group(job, 0, 1, 1))
            continue
        strategy = spec["strategy"]
        if not isinstance(strategy, dict):
            raise WorkflowRefused("Expected a mapping for strategy.")
        if set(strategy) - {"matrix", "max-parallel", "fail-fast"} or strategy.get("fail-fast") != "false":
            return Plan(digest, reason="Set fail-fast to false for independent test groups.")
        matrix = strategy.get("matrix")
        if not isinstance(matrix, dict):
            return Plan(digest, reason="The matrix must be static to split independently.")
        if len(matrix) != 1 or {"include", "exclude"}.intersection(matrix):
            return Plan(digest, reason="Multiple matrix axes or include/exclude require a single run.")
        axis, values = next(iter(matrix.items()))
        if (
            not isinstance(axis, str) or not _IDENTIFIER.fullmatch(axis)
            or axis.lower() in {"include", "exclude", "null"}
        ):
            raise WorkflowRefused("Invalid matrix axis.")
        if not isinstance(values, list) or not values:
            raise WorkflowRefused("Use a nonempty list of literal matrix groups.")
        if len(values) + len(groups) > MAX_GROUPS:
            raise WorkflowRefused(f"A plan can contain at most {MAX_GROUPS} groups.")
        maximum = strategy.get("max-parallel", str(len(values)))
        if not isinstance(maximum, str) or not re.fullmatch(r"[1-9][0-9]{0,8}", maximum):
            raise WorkflowRefused("max-parallel must be a positive integer.")
        unique: set[str] = set()
        for index, value in enumerate(values):
            if (
                not isinstance(value, str) or not _VALUE.fullmatch(value)
                or value.lower() in ("true", "false", "null") or value.lower() in unique
            ):
                raise WorkflowRefused("Use unique literal matrix values such as api, browser or 0.")
            unique.add(value.lower())
            groups.append(Group(job, index, len(values), min(len(values), int(maximum), MAX_PARALLEL), axis, value))
    if len(groups) > MAX_GROUPS:
        raise WorkflowRefused(f"A plan can contain at most {MAX_GROUPS} groups.")
    if len(groups) < 2:
        return Plan(digest, reason="The workflow contains only one group.")
    _validate_references(doc)
    # Validate that the source can be patched *before* admitting any groups.
    _strategy_edits(text, groups[0])
    return Plan(digest, tuple(replace(g, timeout_seconds=job_timeout_seconds(jobs[g.job])) for g in groups))


def _strategy_edits(text: str, group: Group) -> list[tuple[int, int, str]]:
    """Only substitute validated scalar nodes. Preserve YAML types, comments and scripts."""
    import yaml

    edits: list[tuple[int, int, str]] = []
    # The strict reader has already bounded expansion and rejected duplicate keys.
    def visit(node: Any) -> None:
        if isinstance(node, yaml.MappingNode):
            for _, value in node.value:
                visit(value)
        elif isinstance(node, yaml.SequenceNode):
            for item in node.value:
                visit(item)
        elif isinstance(node, yaml.ScalarNode) and (match := _STRATEGY.fullmatch(node.value)):
            if node.style in ("|", ">") or node.start_mark.line != node.end_mark.line:
                raise WorkflowRefused("Use a single-line env value for a strategy reference.")
            field = group.index if match[1].lower() == "job-index" else group.total
            edits.append((node.start_mark.index, node.end_mark.index, json.dumps(str(field))))

    visit(yaml.compose(text, Loader=yaml.BaseLoader))
    if edits and any(isinstance(t, (yaml.AnchorToken, yaml.AliasToken)) for t in yaml.scan(text, Loader=yaml.BaseLoader)):
        raise WorkflowRefused("Use strategy env references without YAML aliases or anchors.")
    return edits


def _check_options(root: Path) -> None:
    rc = root / ".actrc"
    if (rc.exists() or rc.is_symlink()) and any(
        line.strip() and not line.lstrip().startswith("#")
        for line in _read(root, ".actrc", MAX_ACTRC_BYTES).splitlines()
    ):
        raise WorkflowRefused("Remove repository act options before enabling parallel groups.")


def checkout_plan(root: Path, path: str, event: str, branch: str, *, dependencies: bool = False) -> Plan:
    docs = selected_documents(root, path, event, branch)
    if len(docs) > 1:
        return Plan("", reason="Reusable workflows run together.")
    plan = plan_text(_read(root, path, MAX_WORKFLOW_FILE_BYTES), event, branch, dependencies=dependencies)
    if plan.groups:
        _check_options(root)
    return plan


def write_projection(root: Path, path: str, text: str) -> str:
    """Pass act a private copy without changing the project's tracked workflow.

    Each execution has a fresh clone. Git metadata travels with that clone
    to remote slots too, outside the tree read by tests and build scripts.
    """
    metadata = root / ".git"
    if metadata.is_symlink() or not metadata.is_dir():
        raise WorkflowRefused("A group requires an isolated Git checkout.")
    # act uses the filename as the name of an unnamed workflow.
    directory = Path(tempfile.mkdtemp(dir=metadata, prefix="konro-group-"))
    target = directory / Path(path).name
    with target.open("xb") as stream:
        target.chmod(0o600)
        stream.write(text.encode("utf-8"))
    return f".git/{directory.name}/{target.name}"


def prepare_group(root: Path, path: str, plan: Plan, group: Group, digest: str) -> str:
    """Validate a unique row again in each fresh checkout before invoking the runner."""
    if not plan.groups or plan.digest != digest or plan.groups.count(group) != 1:
        raise WorkflowRefused("The selected test group does not match the frozen workflow.")
    from act_ci.github_workflows import clean_selection
    from act_ci.models import ValidationApiError

    try:
        if not clean_selection(path):
            raise WorkflowRefused("Choose one workflow file.")
    except ValidationApiError:
        raise WorkflowRefused("Invalid group workflow path.") from None
    _check_options(root)
    group.selector()
    text = _read(root, path, MAX_WORKFLOW_FILE_BYTES)
    if hashlib.sha256(text.encode("utf-8")).hexdigest() != digest:
        raise WorkflowRefused("The workflow changed during checkout.")
    edits = _strategy_edits(text, group)
    if edits:
        for start, end, value in reversed(edits):
            text = text[:start] + value + text[end:]
        return write_projection(root, path, text)
    return path


@dataclass
class Evidence:
    """An exit code of zero can also mean act silently selected no matrix rows."""

    group: Group
    succeeded: int = 0
    failures: int = 0
    failed_step: bool = False
    ran_step: bool = False
    mismatch: bool = False

    def observe(self, event: dict[str, Any]) -> None:
        if event.get("raw_output") or event.get("rawOutput") or not event.get("jobID"):
            return
        expected = self.group.values()
        values = {} if event.get("matrix") is None else event.get("matrix")
        if (
            event.get("jobID") != self.group.job or not isinstance(values, dict)
            or {k: str(v) for k, v in values.items()} != expected or event.get("dryrun")
        ):
            self.mismatch = True
        # A step explicitly allowed to fail can be the job's only main step.
        # The runner still owes us an unambiguous successful job result.
        if event.get("stage") == "Main" and event.get("stepResult") in ("success", "failure"):
            self.ran_step = True
        if event.get("stage") in ("Pre", "Main", "Post") and event.get("stepResult") == "failure":
            self.failed_step = True
        if event.get("jobResult"):
            self.succeeded += int(event["jobResult"] == "success")
            self.failures += int(event["jobResult"] == "failure")
            if event["jobResult"] not in ("failure", "success"):
                self.mismatch = True

    def passed(self) -> bool:
        return self.ran_step and self.succeeded == 1 and not self.failures and not self.mismatch

    def failed(self) -> bool:
        return self.failed_step and self.failures == 1 and not self.succeeded and not self.mismatch
