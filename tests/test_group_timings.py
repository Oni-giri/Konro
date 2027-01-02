"""Deterministic partitions, literal environment delivery and bounded coverage reports."""

from __future__ import annotations

import json
import os
import subprocess
import zipfile
from pathlib import Path

import pytest

from act_ci import group_graph, group_plan
from act_ci import group_timings as gt
from act_ci.workflow_yaml import WorkflowRefused, load_workflow_yaml
from tests.conftest import init_local_git_fixture
from tests.test_group_plan import PATH

INVENTORY = ".github/konro/tests.yml.json"
WORKFLOW = """on: push
jobs:
  tests:
    runs-on: ubuntu-latest
    strategy:
      fail-fast: false
      matrix:
        group: [0, 1, 2, 3]
    steps:
      - name: Run project tests
        run: ./run-tests
      - uses: actions/upload-artifact@v4
        with:
          name: timings-${{ matrix.group }}
          path: konro-timings.json
"""
BASE = {"version": 1, "job": "tests", "runtime": "py312", "browser": "chromium", "setup_ms": 10}
CASES = [{"id": f"file.py::test_{n}", "estimate_ms": ms}
         for n, ms in enumerate((3000, 2000, 3000, 2000, 1000, 1000))]


def inventory(cases=CASES, **kw):
    return gt.parse_inventory(json.dumps({**BASE, "tests": cases, **kw}))


def slots(n, *, setup=10):
    return [gt.Lane(1024, {}, setup) for _ in range(n)]


@pytest.mark.parametrize("width,elapsed", [(1, 12010), (2, 6010), (4, 3010)])
def test_cold_start_exact_coverage_and_stable_order(width, elapsed):
    plan = gt.balance(inventory(), slots(width), 4)
    assert plan == gt.balance(inventory(list(reversed(CASES))), slots(width), 4)
    assert len(plan.groups) == width
    assert plan.predicted_ms == elapsed and plan.together_ms == 12010
    assert sorted(i for g in plan.groups for i in g.indexes) == list(range(6))
    assert len(gt.balance(inventory(), slots(width), 2).groups) == min(width, 2)


def test_transitive_affinity_exclusivity_and_memory():
    cases = [dict(CASES[0], together="files"), dict(CASES[1], together="files", exclusive=["db"]),
             dict(CASES[2], exclusive=["db", "port"]), dict(CASES[3], exclusive=["port"], memory_mb=1024),
             *CASES[4:]]
    lanes = [gt.Lane(512, {}, 5), *slots(1)]
    plan = gt.balance(inventory(cases), lanes, 2)
    assert plan.groups[1].lane == 1
    assert plan.groups[1].indexes == (0, 1, 2, 3)
    assert plan.groups[1].locks == ("db", "port")
    with pytest.raises(WorkflowRefused, match="memory"):
        gt.balance(inventory(cases), lanes[:1], 2)


def test_repeated_setup_can_make_one_group_cheaper_and_faster_to_schedule():
    result = gt.balance(inventory(), slots(4, setup=6500), 4)
    assert len(result.groups) == 1 and result.predicted_ms == result.together_ms == 18500


def test_new_and_disappearing_tests_and_slow_worker():
    inv = inventory([{"id": t} for t in "abcdef"])
    history = {"a": 3000, "b": 1000, "removed": 999999}
    fast = gt.Lane(1024, history, 10)
    slow = gt.Lane(1024, {}, 10, speed_percent=10)
    result = gt.balance(inv, [fast, slow], 2)
    assert result.together_ms == 12010
    assert result.groups[0].lane == 0
    assert result.groups[0].indexes[0] == 0
    assert len(result.groups) == 2 and len(result.groups[1].indexes) == 1
    assert gt.balance(inv, [fast], 1).together_ms == 12010


@pytest.mark.parametrize("cases", [
    [], ["a"], [{"id": "a"}] * 2, [{"id": "a"}] * 513,
    [{"id": "../x"}], [{"id": "${{ github.token }}"}], [{"id": "x\nuname"}],
    [{"id": "a", "estimate_ms": True}], [{"id": "a", "memory_mb": -1}],
    [{"id": "a", "together": []}], [{"id": "a", "exclusive": ["lock", "lock"]}],
    [{"id": "a", "exclusive": [None]}], [{"id": "a", "unknown": "flag"}],
])
def test_refuse_ambiguous_inventories(cases):
    with pytest.raises(WorkflowRefused):
        inventory(cases)


def test_duplicate_json_keys_and_oversize_and_symlink(tmp_path):
    with pytest.raises(WorkflowRefused, match="Duplicate"):
        gt.parse_inventory('{"tests":[],"tests":[]}')
    with pytest.raises(WorkflowRefused, match="large"):
        gt.parse_inventory(" " * (gt.MAX_INVENTORY + 1))
    (tmp_path / ".github").mkdir()
    assert gt.checkout(tmp_path, PATH) is None
    (tmp_path / ".github/konro").symlink_to(tmp_path / "unknown")
    with pytest.raises(WorkflowRefused, match="symlink"):
        gt.checkout(tmp_path, PATH)


@pytest.mark.parametrize("old,new", [
    ("group: [0, 1, 2, 3]", "group: [0, 1, 3]"),
    ("group: [0, 1, 2, 3]", "group: [api, cli]"),
    ("timings-", "results-"), ("  tests:", "  test:"),
    ("    strategy:", "    if: failure()\n    strategy:"),
])
def test_only_delegate_a_required_numbered_job_with_upload(old, new):
    plan = group_plan.plan_text(WORKFLOW.replace(old, new), "push", "main", dependencies=True)
    with pytest.raises(WorkflowRefused):
        gt.validate_job(plan, inventory())


@pytest.mark.parametrize("cases,reason", [
    ([{"id": "a", "ms": 3}], "Missing 1"),
    ([{"id": "a", "ms": 3}, {"id": "b", "ms": 5}, {"id": "private", "ms": 1}], "unexpected 1"),
    ([{"id": "a", "ms": 3}, {"id": "a", "ms": 4}], "duplicate"),
    ([{"id": "a", "ms": -5}], "positive integers"),
    ([{"id": "a", "ms": 1.5}], "positive integers"),
    ([{"id": "a", "ms": 3}, {"id": "b", "ms": 4}], ""),
])
def test_report_requires_exact_claimed_id_set(tmp_path, cases, reason):
    select = gt.Selection(("a", "b"), 1)
    target = tmp_path / "checked/1/timings-0/timings-0.zip"
    target.parent.mkdir(parents=True)
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("konro-timings.json", json.dumps({"version": 1, "tests": cases}))
    if reason:
        with pytest.raises(WorkflowRefused, match=reason) as exc:
            gt.checked_report(tmp_path, 0, select)
        assert "private" not in str(exc.value)
    else:
        assert gt.checked_report(tmp_path, 0, select) == {"a": 3, "b": 4}


@pytest.mark.parametrize("raw", [b"\xff", b"[]" * 100000, b"{", b'{"version":1,"tests":{},"tests":[]}'])
def test_report_limits(tmp_path, raw):
    target = tmp_path / "checked/1/timings-0/timings-0.zip"
    target.parent.mkdir(parents=True)
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("konro-timings.json", raw)
    with pytest.raises(WorkflowRefused):
        gt.checked_report(tmp_path, 0, gt.Selection(("a",), 1))


@pytest.mark.parametrize("env", ["", "    env: {EXISTING: 'yes'}\n", "    env: {konro_test_ids: ''}\n"])
def test_env_data(tmp_path, env):
    text = WORKFLOW.replace("    strategy:", env + "    strategy:")
    init_local_git_fixture(tmp_path / "repo", {PATH: text})
    plan = group_plan.plan_text(text, "push", "main", dependencies=True)
    assert gt.validate_job(plan, inventory()) == 4
    context = group_graph.Context(plan.graph[0], {}, {})
    select = gt.Selection(("test_a[x]", "b::2"), 2)
    args = (tmp_path / "repo", PATH, plan, plan.groups[0], plan.digest, context)
    if "konro_test" in env:
        with pytest.raises(WorkflowRefused, match="Reserve"):
            group_graph.project(*args, selection=select)
        return
    selected = group_graph.project(*args, selection=select)
    doc = load_workflow_yaml((tmp_path / "repo" / selected).read_text())
    assert (tmp_path / "repo" / PATH).read_text() == text
    projected = doc["jobs"]["tests"]
    assert projected["env"] == {**select.env(), **({"EXISTING": "yes"} if env else {})}
    assert projected["steps"][0]["run"] == "./run-tests"


@pytest.mark.docker
def test_actual_env_is_literal_data(tmp_path: Path):
    home = tmp_path / "home"
    home.mkdir()
    root = tmp_path / "repo"
    script = '''printf '%s\\n' "$KONRO_TEST_IDS" "$KONRO_GROUP_COUNT"'''
    text = WORKFLOW.split("      - uses:")[0].replace("./run-tests", script)
    init_local_git_fixture(root, {PATH: text})
    plan = group_plan.checkout_plan(root, PATH, "push", "main", dependencies=True)
    node, group = plan.graph[0], plan.groups[0]
    selection = gt.Selection(("pkg/a.py::test[b]", "z::x"), 3)
    selected = group_graph.project(root, PATH, plan, group, plan.digest, group_graph.Context(node, {}, {}), selection=selection)
    result = subprocess.run(
        [os.environ.get("KONRO_ACT_BINARY", "act"), "push", "-W", selected, "-j", group.job, "--json",
         *group.selector(), "-P", "ubuntu-latest=-self-hosted"],
        cwd=root, env={"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin", "DOCKER_HOST": "unix:///nonexistent"},
        text=True, capture_output=True, timeout=30, check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    events = [json.loads(line) for line in (result.stdout + "\n" + result.stderr).splitlines()
              if line.startswith("{")]
    proof = group_plan.Evidence(group)
    for event in events:
        proof.observe(event)
    assert proof.passed(), result.stdout + result.stderr
    raw, n = [e["msg"].strip() for e in events if e.get("raw_output")]
    assert json.loads(raw) == list(selection.ids) and n == "3"


def test_estimates_scale_only_unmeasured_reference_times():
    lane = gt.Lane(512, {"a": 2000}, 10, speed_percent=50)
    result = gt.balance(inventory([{"id": "a"}, {"id": "b"}, {"id": "c", "estimate_ms": 1000}]), [lane], 1)
    assert result.together_ms == 6010
    with pytest.raises(WorkflowRefused):
        gt.balance(inventory(), [gt.Lane(512, {}, 10, speed_percent=0)], 1)


def test_reserve_the_last_lane_for_a_later_large_memory_set():
    cases = [{"id": a, "estimate_ms": 5000} for a in "ab"] + [
        {"id": "c", "estimate_ms": 1000, "memory_mb": 2048},
    ]
    plan = gt.balance(inventory(cases), slots(2) + [gt.Lane(2048, {}, 10)], 2)
    assert [a.lane for a in plan.groups] == [0, 2]
    assert plan.predicted_ms == 6010


@pytest.mark.parametrize("ids,count", [(("a",), 0), ((), 1), (("${{ secrets.KEY }}",), 1), (("x", "x"), 1)])
def test_bad_internal_selection_is_never_projected(ids, count):
    with pytest.raises(WorkflowRefused):
        gt.Selection(ids, count)


def test_opaque_report_error_on_decompression_failure(tmp_path, monkeypatch):
    import zlib

    def damaged(*args, **kwargs):
        raise zlib.error("fixture")

    target = tmp_path / "checked/1/timings-0/timings-0.zip"
    target.parent.mkdir(parents=True)
    with zipfile.ZipFile(target, "w") as archive:
        archive.writestr("konro-timings.json", "[]")
    monkeypatch.setattr(zipfile.ZipFile, "open", damaged)
    with pytest.raises(WorkflowRefused, match="invalid timing report"):
        gt.checked_report(tmp_path, 0, gt.Selection(("a",), 1))
