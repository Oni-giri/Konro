"""The groups accepted by the planner must match actual act executions."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from act_ci.group_plan import Evidence, Group, checkout_plan, plan_text, prepare_group
from act_ci.workflow_yaml import WorkflowRefused
from tests.conftest import init_local_git_fixture

PATH = ".github/workflows/tests.yml"
WORKFLOW = """name: Groups
on: [push, pull_request]
jobs:
  tests:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      max-parallel: 2
      matrix:
        group: [api, storage, browser, cli]
    steps:
      - name: Same name
        run: printf '%s,%s,%s\\n' "$GROUP" "$INDEX" "$TOTAL"
        env:
          GROUP: ${{ matrix.group }}
          INDEX: "${{ strategy.job-index }}"
          TOTAL: ${{ strategy.job-total }}
"""
JOBS = """on: push
jobs:
  unit:
    runs-on: ubuntu-latest
    steps: [{run: 'echo unit'}]
  lint:
    runs-on: ubuntu-latest
    steps: [{run: 'echo lint'}]
"""


def test_independent_jobs_and_matrix_are_immutable():
    assert plan_text(JOBS, "push", "main").groups == (Group("unit", 0, 1, 1), Group("lint", 0, 1, 1))
    assert plan_text(WORKFLOW.replace("Same name", "strategy ${{ matrix.group }}"), "push", "main").groups
    groups = plan_text(WORKFLOW, "push", "main").groups
    assert len(groups) == 4 and [g.index for g in groups] == list(range(4))
    assert {g.total for g in groups} == {4} and {g.parallel for g in groups} == {2}
    assert [g.selector() for g in groups] == [
        ["--matrix", f"group:{v}"] for v in ("api", "storage", "browser", "cli")
    ]


@pytest.mark.parametrize(("before", "after"), [
    ("api, storage, browser, cli", ""), ("api, storage", "api, API"),
    ("api, storage", "api, --list"), ("max-parallel: 2", "max-parallel: 0"),
    ("api, storage", "0, 00"), ("api, storage", "api, 'echo foo'"),
    ("group:", "-group:"), ("api, storage", "a, 'a:1'"),
    ("strategy.job-index", "strategy.job-index + 1"),
    ("strategy.job-index", "strategy['job-index']"), ("tests:", "tests: {}\n  tests:"),
    ("jobs:", "jobs: !invalid"), ("api, storage", ", ".join(str(i) for i in range(65))),
    ("printf", "echo ${{ strategy.job-total }} && printf"),
    ("name: Same name", "if: strategy.job-index == 3"),
    ("name: Same name", 'if: "${{ format(\'}}\') && strategy.job-index }}"'),
    ("jobs:", "env:\n  TOP: ${{ strategy.job-total }}\njobs:"),
    ("tests:", "env:\n    name: ${{ strategy.job-index }}"),
])
def test_bad_plan_fails_before_any_groups(before, after):
    with pytest.raises(WorkflowRefused):
        plan_text(WORKFLOW.replace(before, after), "push", "main")


@pytest.mark.parametrize(("before", "after"), [
    ("fail-fast: false", "fail-fast: true"), ("tests:", "tests:\n    needs: build"),
    ("tests:", "tests:\n    environment: prod"), ("tests:", "tests:\n    if: always()"),
    ("tests:", "tests:\n    uses: owner/repo/reusable@main"),
    ("group:", "os: [linux]\n        group:"),
])
def test_unsupported_work_returns_to_unsplit_path(before, after):
    plan = plan_text(WORKFLOW.replace(before, after), "push", "main")
    assert plan.reason and not plan.groups
    assert not plan_text(
        WORKFLOW.replace(before, after).replace("printf", "echo ${{ strategy.fail-fast }} && printf"),
        "push", "main",
    ).groups


def test_revalidate_selection_and_checkout(tmp_path):
    init_local_git_fixture(tmp_path, {PATH: WORKFLOW})
    plan = checkout_plan(tmp_path, PATH, "push", "main")
    group = plan.groups[1]
    with pytest.raises(WorkflowRefused):
        checkout_plan(tmp_path, PATH, "workflow_dispatch", "main")
    with pytest.raises(WorkflowRefused):
        checkout_plan(tmp_path, ".github/workflows/../../tests.yml", "push", "main")
    for args in ({"axis": "graup"}, {"value": "missing"}, {"total": 1}, {"index": 0}):
        with pytest.raises(WorkflowRefused):
            prepare_group(tmp_path, PATH, plan, replace(group, **args), plan.digest)
    (tmp_path / ".actrc").write_text("--matrix group:api\\n")
    with pytest.raises(WorkflowRefused):
        prepare_group(tmp_path, PATH, plan, group, plan.digest)
    (tmp_path / ".actrc").unlink()
    (tmp_path / PATH).write_text(WORKFLOW + "\n")
    with pytest.raises(WorkflowRefused):
        prepare_group(tmp_path, PATH, plan, group, plan.digest)
    (tmp_path / ".actrc").write_text("--matrix group:api\n")
    with pytest.raises(WorkflowRefused):
        checkout_plan(tmp_path, PATH, "push", "main")


def test_legacy_act_options_on_unsplit_job_and_unsafe_paths(tmp_path):
    init_local_git_fixture(tmp_path, {PATH: WORKFLOW.replace("fail-fast: false", "fail-fast: true")})
    (tmp_path / ".actrc").write_text("--verbose\n")
    assert checkout_plan(tmp_path, PATH, "push", "main").reason
    for path in ("", ".github/workflows", "../foo.yml"):
        with pytest.raises(WorkflowRefused):
            checkout_plan(tmp_path, path, "push", "main")
    for name in ("tests:", "group:"):
        with pytest.raises(WorkflowRefused):
            plan_text(WORKFLOW.replace(name, "null:"), "push", "main")


def test_evidence_requires_the_right_matrix_real_step_and_one_success():
    proof = Evidence(Group("tests", 0, 1, 1, "group", "api"))
    event = {"jobID": "tests", "matrix": {"group": "api"}}
    proof.observe(dict(event, jobResult="success", raw_output=True))
    assert not proof.passed()
    proof.observe(dict(event, stage="Main", stepResult="success"))
    assert not proof.passed()
    proof.observe(dict(event, jobResult="success"))
    assert proof.passed()
    proof.observe(dict(event, jobResult="success"))
    assert not proof.passed()
    for change in ({"jobID": "other"}, {"matrix": {"group": "cli"}}, {"dryrun": True}):
        proof = Evidence(Group("tests", 0, 1, 1, "group", "api"))
        proof.observe(dict(event, stage="Main", stepResult="success", **change))
        proof.observe(dict(event, jobResult="success"))
        assert not proof.passed()


@pytest.mark.docker
@pytest.mark.parametrize("numbered", [True, False])
def test_pinned_runner_reports_original_index_for_each_selected_group(tmp_path: Path, numbered):
    act = os.environ.get("KONRO_ACT_BINARY", "act")
    workflow = WORKFLOW.replace("api, storage, browser, cli", "0, 1, 2, 3") if numbered else WORKFLOW
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "repo"
    init_local_git_fixture(root, {PATH: workflow})
    plan = checkout_plan(root, PATH, "push", "main")
    results = []
    for group in plan.groups:
        selected = prepare_group(root, PATH, plan, group, plan.digest)
        assert selected.startswith(".git/konro-group-")
        assert (root / PATH).read_text() == workflow
        proc = subprocess.run(
            [act, "push", "-W", selected, "-j", group.job, "--json", *group.selector(),
             "-P", "ubuntu-latest=-self-hosted"],
            cwd=root, env={"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin",
                           "DOCKER_HOST": "unix:///nonexistent"},
            text=True, capture_output=True, timeout=30,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr
        proof = Evidence(group)
        for line in proc.stdout.splitlines() + proc.stderr.splitlines():
            if line.startswith("{"):
                event = json.loads(line)
                proof.observe(event)
                if event.get("raw_output"):
                    results.append(event["msg"].strip())
        assert proof.passed()
    expected = ["0", "1", "2", "3"] if numbered else ["api", "storage", "browser", "cli"]
    assert results == [f"{value},{index},4" for index, value in enumerate(expected)]


@pytest.mark.parametrize("concurrency,split", [
    ("{group: 'tests-${{ github.ref }}', cancel-in-progress: true}", True),
    ("{group: 'build-${{github.ref}}', cancel-in-progress: true}", True),
    ("{group: deploy, cancel-in-progress: true}", False),
    ("{group: 'deploy-${{ github.ref }}', cancel-in-progress: false}", False),
    ("{group: 'ci-${{ github.sha }}', cancel-in-progress: true}", False),
    ("{group: 'tests-${{ github.ref }}', cancel-in-progress: true, extra: true}", False),
    ("'production'", False),
])
def test_only_github_per_ref_replacement_uses_the_graph(concurrency, split):
    text = "concurrency: " + concurrency + "\n" + WORKFLOW
    assert bool(plan_text(text, "push", "main", dependencies=True).groups) == split
    assert not plan_text(text, "push", "main").groups


def test_projection_requires_clone_metadata_and_keeps_git_clean(tmp_path):
    init_local_git_fixture(tmp_path, {PATH: WORKFLOW})
    plan = checkout_plan(tmp_path, PATH, "push", "main")
    (tmp_path / "inner").mkdir()
    selected = prepare_group(tmp_path / "inner" / "..", PATH, plan, plan.groups[1], plan.digest)
    assert Path(selected).name == "tests.yml"
    assert (tmp_path / selected).stat().st_mode & 0o077 == 0
    assert not subprocess.check_output(["git", "status", "--porcelain"], cwd=tmp_path)
    assert (tmp_path / PATH).read_text() == WORKFLOW
    (tmp_path / ".git").rename(tmp_path / "metadata")
    with pytest.raises(WorkflowRefused, match="isolated"):
        prepare_group(tmp_path, PATH, plan, plan.groups[1], plan.digest)
    (tmp_path / ".git").symlink_to(tmp_path / "metadata")
    with pytest.raises(WorkflowRefused, match="isolated"):
        prepare_group(tmp_path, PATH, plan, plan.groups[1], plan.digest)
