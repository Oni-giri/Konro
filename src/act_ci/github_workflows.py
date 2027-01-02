"""Exact entry workflows for automatic GitHub runs, checked on the actual checkout."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from act_ci.docker_off import MAX_ACTRC_BYTES, MAX_WORKFLOW_FILE_BYTES
from act_ci.models import ValidationApiError
from act_ci.workflow_yaml import WorkflowRefused, load_workflow_yaml

PREFIX = ".github/workflows/"
EXAMPLE = "Use one YAML path such as .github/workflows/tests.yml."
# GitHub paths are case sensitive. Never resolve a traversal or a glob to a file.
PART = re.compile(r"[A-Za-z0-9._ -]+")
MAX_FILES = 64


class SelectionRefused(WorkflowRefused):
    """Report a bad entry workflow separately from permission refusals."""


def clean_selection(value: str | None) -> str | None:
    if value is None or value == "":
        return value
    if (
        len(value) > 256 or not value.startswith(PREFIX)
        or not value.endswith((".yml", ".yaml"))
        or any(
            part in (".", "..") or part != part.strip() or not PART.fullmatch(part)
            for part in value[len(PREFIX):].split("/")
        )
    ):
        raise ValidationApiError(EXAMPLE)
    return value


def _read(root: Path, relative: str, limit: int) -> str:
    path = root
    try:
        for part in relative.split("/"):
            path = path / part
            if path.is_symlink():
                raise SelectionRefused(f"Refusing a symbolic link in {relative}.")
        if not path.is_file() or path.stat().st_size > limit:
            raise SelectionRefused(f"{relative} must be a regular file of at most {limit} bytes.")
        return path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        raise SelectionRefused(f"Could not read {relative} at the checked-out revision.") from None


def _check_options(root: Path) -> None:
    path = root / ".actrc"
    if not path.exists() and not path.is_symlink():
        return
    # Match the runner's LF/CRLF records, without Python's extra Unicode
    # separators or universal-newline conversion.
    for raw in _read(root, ".actrc", MAX_ACTRC_BYTES).split("\n"):
        raw = raw.removesuffix("\r")
        if not raw.isprintable():
            raise SelectionRefused("Remove control characters from .actrc.")
        # Keep common platform and logging settings. Unknown flags may change
        # the selected job, event, checkout, or replace execution with --list.
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "$" not in line and re.fullmatch(
            r"(?:(?:-P|--platform)[ =][^-\s]\S*|-v|--verbose|-q|--quiet|--pull(?:=(?:false|true))?)",
            line,
        ):
            continue
        raise SelectionRefused("Remove conflicting .actrc options before selecting a workflow.")


def _branch_matches(branch: str, pattern: str) -> bool:
    # Linear-space glob matching. A single star cannot cross a slash.
    # Reject syntax we do not implement instead of widening the branch filter.
    if not pattern or len(pattern) > 256 or not pattern.isprintable() or re.search(r"[\[\\?+!\]{}]", pattern):
        raise SelectionRefused("Use exact branch names or * and ** in the selected workflow.")
    matches = [True] + [False] * len(branch)
    for token in re.findall(r"\*\*|.", pattern):
        if token in ("*", "**"):
            for i, char in enumerate(branch, 1):
                matches[i] |= matches[i - 1] and (token == "**" or char != "/")
        else:
            matches = [False] + [matches[i] and token == c for i, c in enumerate(branch)]
    return matches[-1]


def _accepts(doc: dict, event: str, branch: str) -> bool:
    on = doc.get("on")
    if isinstance(on, str):
        return on == event
    if isinstance(on, list):
        return event in on and all(isinstance(item, str) for item in on)
    if not isinstance(on, dict) or event not in on:
        return False
    options = on[event]
    if options is None:
        return True
    if not isinstance(options, dict):
        return False
    if event == "workflow_call":
        return True
    if set(options) - {"branches", "branches-ignore", "tags", "tags-ignore", "types"}:
        raise SelectionRefused("Unsupported event filter. Choose an entry without path filters.")
    if "types" in options:
        kinds = options["types"]
        if event != "pull_request" or not isinstance(kinds, list) or "synchronize" not in kinds:
            return False
    if "branches" in options and "branches-ignore" in options:
        return False
    if "branches" not in options and "branches-ignore" not in options:
        return not ("tags" in options or "tags-ignore" in options)
    ignored = "branches-ignore" in options
    filters = options["branches-ignore" if ignored else "branches"]
    if not branch or not isinstance(filters, list) or not filters or len(filters) > 100:
        return False
    included = ignored
    for pattern in filters:
        if not isinstance(pattern, str) or (ignored and pattern.startswith("!")):
            return False
        if _branch_matches(branch, pattern.removeprefix("!")):
            included = not ignored and not pattern.startswith("!")
    return included


def selected_documents(root: Path, selected: str, event: str, branch: str) -> dict[str, dict]:
    """Fail closed for a missing or incompatible entry and local reusable workflows."""
    _check_options(root)
    checked: dict[str, dict] = {}
    visiting: set[str] = set()

    def visit(path: str, trigger: str) -> None:
        try:
            if not clean_selection(path):
                raise SelectionRefused(EXAMPLE)
        except ValidationApiError:
            raise SelectionRefused(EXAMPLE) from None
        if path in visiting:
            raise SelectionRefused(f"Recursive reusable workflow at {path}.")
        if path in checked:
            return
        if len(checked) + len(visiting) >= MAX_FILES:
            raise SelectionRefused("Too many reusable workflow files.")
        visiting.add(path)
        try:
            doc: Any = load_workflow_yaml(_read(root, path, MAX_WORKFLOW_FILE_BYTES))
        except SelectionRefused:
            raise
        except WorkflowRefused:
            raise SelectionRefused(f"Invalid workflow YAML at {path}.") from None
        if not isinstance(doc, dict) or not _accepts(doc, trigger, branch):
            raise SelectionRefused(f"{path} does not accept this {trigger} event and branch.")
        jobs = doc.get("jobs")
        if not isinstance(jobs, dict) or not jobs:
            raise SelectionRefused(f"Expected jobs in {path}.")
        for job in jobs.values():
            if not isinstance(job, dict) or not job:
                raise SelectionRefused(f"Invalid job in {path}.")
            if "uses" in job:
                uses = job["uses"]
                if not isinstance(uses, str) or not uses or "${{" in uses:
                    raise SelectionRefused(f"Expected a literal reusable workflow in {path}.")
                if uses.startswith("./"):
                    visit(uses[2:], "workflow_call")
        visiting.remove(path)
        checked[path] = doc

    visit(selected, event)
    return checked
