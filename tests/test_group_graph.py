"""The graph never runs a producer as a side effect of selecting a consumer."""

from __future__ import annotations

import json
import os
import subprocess
from dataclasses import replace
from pathlib import Path

import pytest

from act_ci import group_graph, group_matrix, group_plan
from act_ci.workflow_yaml import WorkflowRefused
from tests.conftest import init_local_git_fixture

PATH = ".github/workflows/tests.yml"
WORKFLOW = """name: Test
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    outputs:
      rows: ${{ steps.list.outputs.selection }}
      revision: ${{ steps.list.outputs.revision }}
    steps:
      - id: list
        name: Split once
        run: |
          echo 'selection={"group":["api","cli"]}' >> "$GITHUB_OUTPUT"
          echo 'revision=version1' >> "$GITHUB_OUTPUT"
          echo built
  tests:
    runs-on: ubuntu-latest
    needs: build
    strategy:
      fail-fast: false
      matrix: ${{ fromJSON(needs.build.outputs.rows) }}
    env:
      PRODUCER: ${{ needs.build.result }}
      REVISION: ${{ needs.build.outputs.revision }}
    steps:
      - name: Run group
        run: echo "$PRODUCER,$REVISION,$GROUP,$INDEX,$TOTAL"
        env:
          GROUP: ${{ matrix.group }}
          INDEX: ${{ strategy.job-index }}
          TOTAL: ${{ strategy.job-total }}
  summary:
    needs: [build, tests]
    if: always()
    runs-on: ubuntu-latest
    steps:
      - run: echo "$RESULT"
        env:
          RESULT: ${{ needs.tests.result }}
"""


def plan(text=WORKFLOW):
    return group_plan.plan_text(text, "push", "main", dependencies=True)


def test_compile_graph_preserves_dependencies_and_output_mappings():
    built = plan()
    build, tests, end = built.graph
    assert built.groups == build.groups + end.groups
    assert all(group_graph.Node.decode(node.encode()) == node for node in built.graph)
    assert tests.splitter == ("build", "rows", "")
    assert tests.inputs == (("build", ""), ("build", "revision"))
    assert not tests.ready({"build": "failure"}, True)
    assert end.ready({"build": "success", "tests": "failure"}, True)
    assert not group_plan.plan_text(WORKFLOW, "push", "main").groups


@pytest.mark.parametrize("old,new", [
    ("needs: build", "needs: absent"),
    ("needs: build", "needs: summary"),
    ("needs: build", "needs: [build, build]"),
    ("needs.build.outputs.rows", "needs.tests.outputs.rows"),
    ("needs.build.outputs.rows", "needs.build.outputs.missing"),
    ("needs.build.outputs.revision", "needs.other.outputs.revision"),
    ("    needs: build", "    needs: 123"),
    ("  tests:", "  build:"),
])
def test_bad_edges_are_refused(old, new):
    with pytest.raises(WorkflowRefused):
        plan(WORKFLOW.replace(old, new))


@pytest.mark.parametrize("old,new", [
    ("if: always()", "if: github.actor == 'operator'"),
    ('echo "$RESULT"', "echo ${{ needs.tests.result }}"),
    ("${{ needs.build.outputs.revision }}", "prefix-${{ needs.build.outputs.revision }}"),
    ('echo "$PRODUCER,$REVISION,$GROUP,$INDEX,$TOTAL"', "echo ${{ matrix.group }}"),
    ("    needs: build", "    needs: build\n    environment: prod"),
    ("runs-on: ubuntu-latest", "runs-on: ${{ matrix.group }}"),
])
def test_unsupported_syntax_does_not_dispatch(old, new):
    built = plan(WORKFLOW.replace(old, new))
    assert built.reason and not built.groups and not built.graph


def test_product_excludes_before_include_and_preserves_original_indices():
    rows = group_matrix.expand({
        "os": ["linux", "bsd"], "node": ["20", "22"],
        "exclude": [{"os": "bsd", "node": "20"}],
        "include": [{"test": "all"}, {"os": "bsd", "test": "fast"}, {"os": "mac", "node": "24"}],
    })
    assert rows == [
        {"os": "linux", "node": "20", "test": "all"}, {"os": "linux", "node": "22", "test": "all"},
        {"os": "bsd", "node": "22", "test": "fast"}, {"os": "mac", "node": "24"},
    ]
    groups = group_matrix.groups("test", rows, 2)
    assert [g.values() for g in groups] == rows
    assert groups[2].index == 2 and groups[2].parallel == 2 and groups[2].total == 4


@pytest.mark.parametrize("raw", [
    "{}", '{"group":[]}', '{"group":["a","A"]}', '{"a":[1],"a":[2]}', '{"group":[true]}',
    '{"group":[{"run":"cmd"}]}', '{"group":[0,1.5]}', '{"group":["${{ secrets.X }}"]}',
    '{"group":["one;id"]}', '{"group":["../dir"]}', '{"group":["a"],"commands":["b"]}',
    '{"include":[{"group":"api"}]}', json.dumps({"group": list(range(65))}), "[" * 8193,
])
def test_splitter_output_is_checked_before_publication(raw):
    node = plan().graph[1]
    with pytest.raises(WorkflowRefused):
        node.expand({"build": {"rows": raw}})


def test_array_splitter():
    text = WORKFLOW.replace("matrix: ", "matrix:\n        group: ")
    assert [g.value for g in plan(text).graph[1].expand({"build": {"rows": "[0,1,2]"}})] == ["0", "1", "2"]


def test_capture_rejects_missing_duplicate_masked_and_raw_output():
    node = replace(plan().graph[0], outputs=(("key", "step", "value"),))
    event = {"jobID": "build", "stage": "Main", "command": "set-output", "stepID": ["step"],
             "name": "value", "arg": "token"}
    for frames in ([], [event, event], [dict(event, raw_output=True)], [dict(event, stepID=["other"])],
                   [dict(event, arg="masked")], [dict(event, arg="${{ secrets.SECRET }}")]):
        capture = group_graph.Capture(node)
        for frame in frames:
            capture.observe(frame, lambda s: s.replace("masked", "***"))
        with pytest.raises(WorkflowRefused):
            capture.finish()


@pytest.mark.docker
def test_actual_job_outputs_and_one_producer(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "repo"
    workflow = "concurrency: {group: 'tests-${{ github.ref }}', cancel-in-progress: true}\n" + WORKFLOW
    init_local_git_fixture(root, {PATH: workflow})
    built = group_plan.checkout_plan(root, PATH, "push", "main", dependencies=True)
    results, outputs, lines = {}, {}, []
    for node in built.graph:
        context = group_graph.Context(node, {key: results[key] for key in node.needs}, outputs)
        for group in node.expand(outputs):
            selected = group_graph.project(root, PATH, built, group, built.digest, context)
            assert (root / PATH).read_text() == workflow
            assert "concurrency" not in (root / selected).read_text()
            proc = subprocess.run(
                [os.environ.get("KONRO_ACT_BINARY", "act"), "push", "-W", selected, "-j", group.job, "--json",
                 *group.selector(), "-P", "ubuntu-latest=-self-hosted"],
                cwd=root, env={"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin",
                               "DOCKER_HOST": "unix:///nonexistent"},
                text=True, capture_output=True, timeout=30, check=False,
            )
            assert proc.returncode == 0, proc.stdout + proc.stderr
            proof, capture = group_plan.Evidence(group), group_graph.Capture(node)
            for raw in proc.stdout.splitlines() + proc.stderr.splitlines():
                if raw.startswith("{"):
                    event = json.loads(raw)
                    proof.observe(event)
                    capture.observe(event, str)
                    if event.get("raw_output"):
                        lines.append(event["msg"].strip())
            assert proof.passed()
            outputs[node.job] = capture.finish()
        results[node.job] = "success"
    assert lines == ["built", "success,version1,api,0,2", "success,version1,cli,1,2", "success"]


@pytest.mark.parametrize("old,new", [
    ("if: always()", "if: cancelled()"),
    ("on: push", "on: push\nenv: {GLOBAL: '${{ needs.build.result }}'}"),
    ("    outputs:", "    continue-on-error: true\n    outputs:"),
    ("    outputs:", "    env:\n    outputs:"),
    ("  summary:", """      - uses: actions/upload-artifact@v7
        with: {name: result, path: file}
  summary:"""),
    ("  summary:", """      - uses: actions/upload-artifact@v7
        with: {name: 'result-${{ matrix.group }}', path: file, Overwrite: true}
  summary:"""),
    ("  summary:", """      - uses: actions/download-artifact@v8
        with: {name: a..b}
  summary:"""),
    ("  summary:", """      - uses: other/local-action@v1
        with: {name: '${{ matrix.group }}'}
  summary:"""),
])
def test_unprojectable_workflow_keeps_the_ordinary_runner(old, new):
    candidate = plan(WORKFLOW.replace(old, new))
    assert candidate.reason and not candidate.graph


def test_rejects_splitter_typo():
    with pytest.raises(WorkflowRefused, match="axis"):
        plan().graph[1].expand({"build": {"rows": '{"wrong":["a","b"]}'}})


@pytest.mark.docker
@pytest.mark.parametrize("ignore", ["true", "false"])
def test_pinned_runner_obeys_typed_steps_and_multiaxis_selector(tmp_path, ignore):
    workflow = """on: push
jobs:
  checks:
    timeout-minutes: 5
    runs-on: ubuntu-latest
    strategy:
      matrix:
        group: [api, cli]
        node: [20, 22]
    steps:
      - run: exit 1
        continue-on-error: REPLACE
      - run: echo '${{ matrix.group }},${{ matrix.node }}'
""".replace("REPLACE", ignore)
    root, home = tmp_path / "repo", tmp_path / "home"
    home.mkdir()
    init_local_git_fixture(root, {PATH: workflow})
    built = plan(workflow)
    node, = built.graph
    group = node.groups[-1]
    selected = group_graph.project(root, PATH, built, group, built.digest, group_graph.Context(node, {}, {}))
    assert group.selector() == ["--matrix", "group:cli", "--matrix", "node:22"]
    proc = subprocess.run(
        [os.environ.get("KONRO_ACT_BINARY", "act"), "push", "-W", selected, "-j", group.job, "--json",
         *group.selector(), "-P", "ubuntu-latest=-self-hosted"],
        cwd=root, env={"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin", "DOCKER_HOST": "unix:///nonexistent"},
        text=True, capture_output=True, timeout=30, check=False,
    )
    proof = group_plan.Evidence(group)
    logs = []
    for line in (proc.stdout + proc.stderr).splitlines():
        if line.startswith("{"):
            event = json.loads(line)
            proof.observe(event)
            if event.get("raw_output"):
                logs.append(event["msg"].strip())
    if ignore == "true":
        assert proc.returncode == 0 and proof.passed() and logs == ["cli,22"], proc.stdout
    else:
        assert proc.returncode == 1 and proof.failed() and not logs, proc.stdout


def test_preserve_multiline_environment_from_splitter(tmp_path):
    from act_ci.workflow_yaml import load_workflow_yaml

    raw = json.dumps({"group": ["api", "cli"]}, indent=2).replace("\n", "\r\n")
    workflow = WORKFLOW.replace("PRODUCER: ", "ROWS: ${{ needs.build.outputs.rows }}\n      PRODUCER: ")
    init_local_git_fixture(tmp_path, {PATH: workflow})
    built = plan(workflow)
    node = built.graph[1]
    ctx = group_graph.Context(node, {"build": "success"}, {"build": {"rows": raw, "revision": "v1"}})
    group = node.expand(ctx.outputs)[0]
    selected = group_graph.project(tmp_path, PATH, built, group, built.digest, ctx)
    assert load_workflow_yaml((tmp_path / selected).read_text())["jobs"]["tests"]["env"]["ROWS"] == raw


@pytest.mark.parametrize("stage", ["Pre", "Main", "Post"])
def test_failed_action_stages_are_distinct_from_missing_job(stage):
    proof = group_plan.Evidence(group_plan.Group("app", 0, 1, 1))
    proof.observe({"jobID": "app", "stage": stage, "stepResult": "failure"})
    proof.observe({"jobID": "app", "jobResult": "failure"})
    assert proof.failed() and not proof.passed()


def test_single_tolerated_step_has_run_when_job_succeeds():
    proof = group_plan.Evidence(group_plan.Group("app", 0, 1, 1))
    proof.observe({"jobID": "app", "stage": "Main", "stepResult": "failure"})
    assert not proof.passed()
    proof.observe({"jobID": "app", "jobResult": "success"})
    assert proof.passed() and not proof.failed()
