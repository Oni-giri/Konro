"""Grouped jobs honor their declared timeout even when act ignores it."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from act_ci import graph_artifacts, graph_store, group_graph, group_plan, group_store
from act_ci.overflow import Overflow, Pool
from act_ci.ui_routes import ADMIN_PRINCIPAL as ADMIN
from act_ci.workflow_yaml import WorkflowRefused
from tests.test_graph_dispatch import calls, prepare, run_all
from tests.test_group_dispatch import claim, plan, setup
from tests.test_group_graph import WORKFLOW as GRAPH
from tests.test_group_plan import JOBS, WORKFLOW
from tests.test_overflow import FakeProvider


def limit(text: str, job: str, minutes: str = "1") -> str:
    return text.replace(f"  {job}:\n", f"  {job}:\n    timeout-minutes: {minutes}\n", 1)


def age(row, seconds):
    # Simulate time already spent on an assigned slot. Keep tests short even
    # though the minimum expressible timeout is a whole minute.
    row["started_at"] = (datetime.now(UTC) - timedelta(seconds=seconds)).isoformat()
    return row


@pytest.mark.parametrize("linked", [False, True])
def test_job_limit_is_part_of_each_frozen_selection(linked):
    def parse(text):
        return group_plan.plan_text(text, "push", "main", dependencies=linked)

    unit, lint = parse(limit(JOBS, "unit", "5")).groups
    assert unit.timeout_seconds == 300 and lint.timeout_seconds is None
    original = parse(WORKFLOW).groups
    matrix = parse(limit(WORKFLOW, "tests", "'3'")).groups
    assert len(matrix) == 4 and [g.timeout_seconds for g in matrix] == [180] * 4
    assert [g.selector() for g in matrix] == [g.selector() for g in original]
    assert set(matrix).isdisjoint(original)
    # Older immutable rows had no separate job deadline.
    assert group_plan.Group(job="lint", index=0, total=1, parallel=1) == lint


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("value", ["0", "-1", "1.5", "false", "null", "[]", "1234567890", "${{ matrix.group }}"])
def test_group_planner_refuses_unusable_limits(linked, value):
    with pytest.raises(WorkflowRefused, match="timeout-minutes"):
        group_plan.plan_text(limit(WORKFLOW, "tests", value), "push", "main", dependencies=linked)


@pytest.mark.parametrize("linked", [False, True])
def test_group_limits_do_not_change_the_single_job_fallback(linked):
    text = limit(JOBS.split("  lint:")[0], "unit", "${{ inputs.minutes }}")
    ordinary = group_plan.plan_text(text, "push", "main", dependencies=linked)
    assert not ordinary.groups and "only one group" in ordinary.reason


def test_graph_round_trip_preserves_the_splitter_limit_and_old_nodes():
    text = limit(limit(GRAPH, "tests", "2"), "summary", "4")
    build, tests, summary = group_plan.plan_text(text, "push", "main", dependencies=True).graph
    assert group_graph.Node.decode(summary.encode()).groups[0].timeout_seconds == 240
    decoded = group_graph.Node.decode(tests.encode())
    assert decoded == tests
    rows = decoded.expand({"build": {"rows": '{"group":["api","cli"]}'}})
    assert [r.timeout_seconds for r in rows] == [120, 120]
    old = json.loads(build.encode())
    old.pop("timeout_seconds")
    for group in old["groups"]:
        group.pop("timeout_seconds")
    assert group_graph.Node.decode(json.dumps(old)) == build


@pytest.mark.parametrize("remote", [False, True])
async def test_live_job_timeout_stops_process_and_releases_capacity(tmp_path, monkeypatch, remote):
    state, parent, _ = setup(
        tmp_path, monkeypatch, workflow=limit(WORKFLOW, "tests"), slots=1, rentals=int(remote),
        overflow=Overflow("fixture", after_seconds=0) if remote else None,
    )
    worker, db = state.worker, state.db
    if remote:
        fake = FakeProvider()
        fake.result = "hang"
        worker.pool = Pool(db, fake)
    await plan(state, parent)
    first = claim(state)
    child = claim(state) if remote else first
    assert bool(child["assigned_slot"].startswith("overflow-")) == remote
    try:
        await asyncio.wait_for(worker.execute_claimed_run(age(child, 57)), timeout=12)
        assert db.get_worker_run(child["id"])["status"] == "timed_out"
        assert not db.get_run_resources(child["id"])["reservation_active"]
        if remote:
            assert fake.ready.is_set() and fake.deleted and not fake.live
        else:
            assert (tmp_path / "api.started").exists()
        assert "60s" in db.get_worker_run(child["id"])["error_message"]
        assert db.get_run(parent)["status"] == "running"
    finally:
        (tmp_path / "release").touch()
    if remote:
        await worker.execute_claimed_run(first)
    await run_all(state)
    assert db.get_run(parent)["status"] == "timed_out"
    assert "shared" not in db.get_run(parent)["error_message"]
    assert db.count_active_and_queued_runs() == {"running": 0, "queued": 0}


async def test_timing_out_one_dynamic_group_cannot_be_hidden_by_late_siblings(tmp_path, monkeypatch):
    state, parent = prepare(tmp_path, monkeypatch, text=limit(GRAPH, "tests"))
    db = state.db
    await plan(state, parent)
    await state.worker.execute_claimed_run(claim(state))
    first = claim(state)
    assert group_store.execution(db, first).group.timeout_seconds == 60
    await state.worker.execute_claimed_run(age(first, 65))
    await run_all(state)
    assert calls(tmp_path) == ["build", "testscli", "summary"]
    assert db.get_worker_run(first["id"])["status"] == "timed_out"
    assert db.get_run(parent)["status"] == "timed_out"


async def test_shorter_shared_deadline_still_prevents_new_work(tmp_path, monkeypatch):
    state, parent, _ = setup(tmp_path, monkeypatch, workflow=limit(WORKFLOW, "tests", "120"))
    await plan(state, parent)
    child = claim(state)
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE group_plans SET deadline='2000-01-01T00:00:00.000000Z'")
    await state.worker.execute_claimed_run(child)
    state.worker._settle_groups()
    assert not list(tmp_path.glob("*.started"))
    assert not claim(state)
    assert state.db.get_run(parent)["status"] == "timed_out"
    assert "shared" in state.db.get_run(parent)["error_message"]


@pytest.mark.parametrize("linked", [False, True])
@pytest.mark.parametrize("changed", [False, True])
async def test_retry_after_upgrade_keeps_the_selection_and_uses_the_pinned_limit(tmp_path, monkeypatch, linked, changed):
    if linked:
        state, parent = prepare(tmp_path, monkeypatch, text=limit(GRAPH, "tests"))
        failure = tmp_path / "testscli.fail"
    else:
        state, parent, _ = setup(tmp_path, monkeypatch, workflow=limit(WORKFLOW, "tests"))
        (tmp_path / "release").touch()
        failure = tmp_path / "browser.fail"
    failure.touch()
    await run_all(state)
    assert state.db.get_run(parent)["status"] == "failed"
    failure.unlink()

    def legacy(data):
        if "timeout_seconds" in data:
            if changed:
                data["timeout_seconds"] = 999  # Explicit saved metadata must still match.
            else:
                data.pop("timeout_seconds")
        return data

    def rewrite(raw):
        return json.dumps(json.loads(raw, object_hook=legacy))

    with state.db.connection(write=True) as conn:
        for key, raw in conn.execute("SELECT execution_id,group_json FROM group_attempts").fetchall():
            conn.execute("UPDATE group_attempts SET group_json=? WHERE execution_id=?", (rewrite(raw), key))
        for job, spec, frozen in conn.execute("SELECT job,spec,frozen FROM graph_jobs").fetchall():
            conn.execute(
                "UPDATE graph_jobs SET spec=?,frozen=? WHERE job=?", (rewrite(spec), rewrite(frozen), job),
            )
    retry, = state.service.rerun_failed_jobs(ADMIN, parent).runs
    await run_all(state)
    with state.db.connection() as conn:
        records = conn.execute("SELECT group_json FROM group_attempts WHERE parent_id=?", (retry.id,)).fetchall()
    if changed:
        assert not records and state.db.get_run(retry.id)["status"] == "failed"
    else:
        assert state.db.get_run(retry.id)["status"] == "passed"
        row, = records
        selection = json.loads(row[0])
        assert selection["value"] == ("cli" if linked else "browser")
        assert selection["timeout_seconds"] == 60


@pytest.mark.parametrize("remote", [False, True])
@pytest.mark.parametrize("cancel", [True, False])
async def test_job_clock_crosses_limit_while_claiming_execution(tmp_path, monkeypatch, remote, cancel):
    state, parent, _ = setup(
        tmp_path, monkeypatch, workflow=limit(WORKFLOW, "tests"), slots=1, rentals=int(remote),
        overflow=Overflow("fixture", after_seconds=0) if remote else None,
    )
    await plan(state, parent)
    first = claim(state)
    child = claim(state) if remote else first
    check = group_store.before_execution
    started = []

    def advance(db, key, *, remote, starting):
        allowed = check(db, key, remote=remote, starting=starting)
        if starting:
            assert allowed
            started.append(key)
            if cancel:
                with db.connection(write=True) as conn:
                    conn.execute("UPDATE runs SET cancel_requested=1 WHERE id=?", (parent,))
            loop = asyncio.get_running_loop()
            clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: clock() + 61)
        return allowed

    monkeypatch.setattr(group_store, "before_execution", advance)
    (tmp_path / "release").touch()
    await state.worker.execute_claimed_run(child)
    assert started == [child["id"]]
    result = state.db.get_worker_run(child["id"])
    assert result["status"] == ("cancelled" if cancel else "timed_out")
    assert not list(tmp_path.glob("*.started"))
    if remote:
        provider = state.worker.pool.provider
        assert provider.deleted and not provider.ready.is_set()
        state.db.finish_run(first["id"], status="cancelled")
    if cancel:
        group_store.reconcile(state.db)
        assert state.db.get_run(parent)["status"] == "cancelled"


@pytest.mark.parametrize("boundary", ["timeout", "cancel", "commit"])
async def test_job_deadline_precedes_publishing_and_excludes_database_commit(tmp_path, monkeypatch, boundary):
    state, parent = prepare(tmp_path, monkeypatch, text=limit(GRAPH, "build"))
    await plan(state, parent)
    child = claim(state)
    loop = asyncio.get_running_loop()
    clock = loop.time
    offset = 0
    monkeypatch.setattr(loop, "time", lambda: clock() + offset)
    target, name = (graph_store, "record_outputs") if boundary == "commit" else (graph_artifacts, "verify_uploads")
    original = getattr(target, name)

    def advance(*args, **kwargs):
        nonlocal offset
        result = original(*args, **kwargs)
        if boundary == "cancel":
            with state.db.connection(write=True) as conn:
                conn.execute("UPDATE runs SET cancel_requested=1 WHERE id=?", (parent,))
        offset = 61
        return result

    monkeypatch.setattr(target, name, advance)
    await state.worker.execute_claimed_run(child)
    assert offset == 61
    result = state.db.get_worker_run(child["id"])
    assert result["status"] == {"cancel": "cancelled", "timeout": "timed_out", "commit": "passed"}[boundary]
    with state.db.connection() as conn:
        saved = conn.execute("SELECT outputs FROM graph_jobs WHERE parent=? AND job='build'", (parent,)).fetchone()
        assert bool(json.loads(saved[0])) == (boundary == "commit")


async def test_early_remote_failure_gets_a_new_local_attempt_with_the_same_parent_deadline(tmp_path, monkeypatch):
    state, parent, _ = setup(
        tmp_path, monkeypatch, workflow=limit(WORKFLOW, "tests"), slots=1, rentals=1,
        overflow=Overflow("fixture", after_seconds=0),
    )
    await plan(state, parent)
    first, remote = claim(state), claim(state)
    state.worker.pool.provider.result = "preparation"
    attempt = group_store.execution(state.db, remote)
    await state.worker.execute_claimed_run(age(remote, 54))
    row = state.db.get_worker_run(remote["id"])
    assert row["status"] == "queued" and row["started_at"] is None
    (tmp_path / "release").touch()
    await state.worker.execute_claimed_run(first)
    local = claim(state)
    assert local["id"] == remote["id"] and local["started_at"] > remote["started_at"]
    assert group_store.execution(state.db, local).deadline == attempt.deadline
    await state.worker.execute_claimed_run(local)
    assert state.db.get_worker_run(local["id"])["status"] == "passed"
