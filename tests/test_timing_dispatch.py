"""History and assignment stability through the real checkout, worker, SQLite and API."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest

from act_ci import group_store, timing_store
from act_ci.models import TriggerRunRequest
from act_ci.ui_routes import ADMIN_PRINCIPAL as ADMIN
from tests.test_graph_dispatch import calls, prepare, run_all
from tests.test_group_dispatch import claim, plan, setup, wait_for
from tests.test_group_timings import BASE, CASES, INVENTORY, PATH, WORKFLOW


def start(tmp_path, monkeypatch, *, cases=CASES, slots=2, trusted=True, source=WORKFLOW, **kwargs):
    files = {} if cases is None else {INVENTORY: json.dumps({**BASE, "tests": cases})}
    state, parent = prepare(tmp_path, monkeypatch, text=source, slots=slots, files=files, **kwargs)
    repo_id = state.db.get_run(parent)["repo_id"]
    group_store.set_policy(state.db, repo_id, PATH, 4, 0, True, "balance")
    if trusted:
        with state.db.connection(write=True) as conn:
            conn.execute("""UPDATE runs SET push_branch='main',push_default_branch='main',
                            triggered_by='github-push (webhook)' WHERE id=?""", (parent,))
    return state, parent


def read_assignments(tmp_path, count):
    envs = [json.loads((tmp_path / f"tests{i}.started").read_text())["env"] for i in range(count)]
    assert {e["KONRO_GROUP_COUNT"] for e in envs} == {str(count)}
    return [json.loads(e["KONRO_TEST_IDS"]) for e in envs]


def submit(state, first):
    return state.service.trigger_run(ADMIN, TriggerRunRequest(
        repo="app", workflow=PATH, event="push", ref=state.db.get_run(first)["requested_ref"], reuse=False,
    )).id


@pytest.mark.parametrize("slots", [1, 2, 4])
async def test_exact_inventory_coverage_with_barrier_and_unchanged_retry(tmp_path, monkeypatch, slots):
    state, parent = start(tmp_path, monkeypatch, slots=slots)
    await plan(state, parent)
    for i in range(slots):
        (tmp_path / f"tests{i}.wait").touch()
    workers = [asyncio.create_task(state.worker.execute_claimed_run(claim(state))) for _ in range(slots)]
    try:
        await asyncio.gather(*(wait_for(tmp_path / f"tests{i}.started") for i in range(slots)))
        assert all(not w.done() for w in workers)
        assert not claim(state)
    finally:
        for i in range(slots):
            (tmp_path / f"tests{i}.wait").unlink()
        await asyncio.gather(*workers)
    done = state.service.get_run_status(ADMIN, parent)
    assert done.status == "passed", state.db.list_run_steps(parent)
    assert len(done.groups) == slots
    selected = read_assignments(tmp_path, slots)
    assert sorted(test for row in selected for test in row) == sorted(case["id"] for case in CASES)
    assert all(case["id"] not in done.model_dump_json() for case in CASES)
    timing = done.timing
    assert timing.workers == slots and timing.delegated_job == "tests"
    assert timing.actual_ms and timing.worker_ms and timing.actual_job_ms
    assert timing.reported_tests == timing.reported_test_ms == len(CASES)
    assert timing.forecast_ms >= timing.predicted_job_ms and timing.together_ms == 12010
    assert timing.estimated_usd_micros == 0 and not timing.cost_pending
    assert timing.provisioning_ms == timing.transfer_ms == 0
    with state.db.connection() as conn:
        samples = conn.execute("SELECT item,ms FROM timing_samples").fetchall()
        assert len(samples) == slots + len(CASES)
        assert not any("test_" in row[0] for row in samples)
    # Learned tiny tests and large setup favor one group, but the retry must keep its old bins.
    again = state.service.run_again(ADMIN, parent)
    await run_all(state)
    assert state.db.get_run(again.id)["status"] == "passed"
    assert read_assignments(tmp_path, slots) == selected and len(calls(tmp_path)) == slots * 2
    with state.db.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM timing_samples").fetchone()[0] == len(samples)
    new = submit(state, parent)
    await plan(state, new)
    current = state.service.get_run_status(ADMIN, new)
    assert len(current.groups) == 1
    assert current.timing.together_ms < timing.together_ms
    await run_all(state)
    assert read_assignments(tmp_path, 1) == [[row["id"] for row in CASES]]


@pytest.mark.parametrize("fault", ["omit", "extra"])
async def test_unreported_or_extra_test_fails_whole_run_and_only_that_bin_retries(tmp_path, monkeypatch, fault):
    state, parent = start(tmp_path, monkeypatch)
    marker = tmp_path / ("tests1." + fault)
    marker.touch()
    await run_all(state)
    done = state.service.get_run_status(ADMIN, parent)
    assert done.status == "failed"
    assert [g.status for g in done.groups] == ["passed", "failed"]
    assert "Incomplete timing report" in done.groups[1].error_message
    assert "private-extra" not in done.model_dump_json()
    with state.db.connection() as conn:
        sample = conn.execute("SELECT * FROM timing_samples LIMIT 1").fetchone()
        assert sample
        assert timing_store._recent(conn, sample["scope"], "local", sample["item"], sample["observed_at"]) is None
    original = read_assignments(tmp_path, 2)
    marker.unlink()
    partial, = state.service.rerun_failed_jobs(ADMIN, parent).runs
    await run_all(state)
    second = state.service.get_run_status(ADMIN, partial.id)
    assert second.partial and second.status == "passed"
    assert [g.index for g in second.groups] == [1]
    assert calls(tmp_path) == ["tests0", "tests1", "tests1"]
    assert read_assignments(tmp_path, 2) == original


async def test_delegation_fails_closed_before_execution(tmp_path, monkeypatch):
    state, parent = start(tmp_path, monkeypatch, cases=[dict(CASES[0], memory_mb=1025)])
    await run_all(state)
    assert state.db.get_run(parent)["status"] == "failed"
    assert "memory" in state.db.get_run(parent)["error_message"]
    assert not (tmp_path / "calls").exists()


async def test_policy_revocation_stops_claims_before_execution(tmp_path, monkeypatch):
    state, parent = start(tmp_path, monkeypatch)
    await plan(state, parent)
    first = claim(state)
    group_store.set_policy(state.db, first["repo_id"], PATH, 4, 0, True, "order")
    assert not claim(state)
    assert not group_store.before_execution(state.db, first["id"], remote=False, starting=True)
    await state.worker.execute_claimed_run(first)
    assert state.db.get_run(parent)["status"] == "failed"
    assert not (tmp_path / "calls").exists()


async def test_no_inventory_never_regroups_and_non_default_push_never_learns(tmp_path, monkeypatch):
    state, parent = start(tmp_path, monkeypatch, cases=None, trusted=False)
    (tmp_path / "act").write_text((tmp_path / "act").read_text().replace(
        "if name.startswith('timings-'):", "if False:"))
    await run_all(state)
    done = state.service.get_run_status(ADMIN, parent)
    assert done.status == "passed" and len(done.groups) == 4
    assert done.timing.delegated_job is None and done.timing.forecast_ms is None
    with state.db.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM timing_samples").fetchone()[0] == 0


async def test_exclusive_resource_across_simultaneous_parents(tmp_path, monkeypatch):
    state, first = start(tmp_path, monkeypatch, cases=[dict(CASES[0], exclusive=["database"])])
    other = submit(state, first)
    with state.db.connection() as conn:
        details = [row[3] for row in conn.execute(
            "EXPLAIN QUERY PLAN " + timing_store._LOCK_CONFLICT, ("never-locked",)
        )]
        for table in ("mine", "r", "held"):
            assert any(line.startswith(f"SEARCH {table} ") for line in details), details
    await plan(state, first)
    running = claim(state)
    assert running["plan_run_id"] == first
    await plan(state, other)
    assert not claim(state), "the other parent must wait for the exclusive database"
    await state.worker.execute_claimed_run(running)
    released = claim(state)
    assert released["plan_run_id"] == other
    await state.worker.execute_claimed_run(released)
    assert state.db.get_run(other)["status"] == "passed"


async def test_history_orders_siblings_by_recent_median_and_never_changes_membership(tmp_path, monkeypatch):
    state, parent, _ = setup(tmp_path, monkeypatch, slots=2)
    repo = state.db.get_run(parent)["repo_id"]
    group_store.set_policy(state.db, repo, PATH, 4, 0, timing="order")
    with state.db.connection(write=True) as conn:
        conn.execute("""UPDATE runs SET push_branch='main',push_default_branch='main',
                        triggered_by='github-push (webhook)' WHERE id=?""", (parent,))
    (tmp_path / "release").touch()
    await run_all(state)
    db = state.db
    assert db.get_run(parent)["status"] == "passed"
    with db.connection(write=True) as conn:
        for index, ms in enumerate((50, 20, 2000, 60), 1):
            conn.execute("""UPDATE timing_samples SET ms=? WHERE execution=(
                         SELECT execution_id FROM group_attempts WHERE position=?)""", (ms, index))
        sample = conn.execute("SELECT * FROM timing_samples ORDER BY ms DESC LIMIT 1").fetchone()
        now = datetime.now(UTC)
        for key in ("remote", "local"):
            assert timing_store._recent(conn, sample["scope"], key, sample["item"], now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")) == (
                2000 if key == "local" else None
            )
        assert timing_store._recent(conn, "different-browser", "local", sample["item"], now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")) is None
        expired = (now + timedelta(days=31)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        assert timing_store._recent(conn, sample["scope"], "local", sample["item"], expired) is None
    new = submit(state, parent)
    await plan(state, new)
    group = claim(state)
    assert group_store.execution(db, group).group.value == "browser"
    await state.worker.execute_claimed_run(group)
    await run_all(state)
    view = state.service.get_run_status(ADMIN, new)
    assert view.status == "passed" and view.timing.forecast_ms >= 2000
    assert [g.value for g in view.groups] == ["api", "storage", "browser", "cli"]
    with db.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM timing_samples").fetchone()[0] == 4


def test_reorder_only_uses_existing_turns():
    rows = [{"plan_run_id": key, "timing_ms": ms} for key, ms in
            [("a", 1), ("b", 50), (None, None), ("a", 7), ("b", None), ("a", 3)]]
    timing_store.reorder(rows)
    assert [(r["plan_run_id"], r["timing_ms"]) for r in rows] == [
        ("a", 7), ("b", 50), (None, None), ("a", 3), ("b", None), ("a", 1),
    ]


@pytest.mark.parametrize("fail", [False, True])
async def test_one_local_and_one_fake_remote_with_report_and_cost(tmp_path, monkeypatch, fail):
    import base64
    import hashlib
    import io
    import tarfile
    import zipfile

    import yaml

    from act_ci.overflow import Overflow, Pool
    from tests.test_overflow import FakeProvider

    cfg = Overflow("fixture", after_seconds=0, max_machines=1, usd_per_hour_micros=1000000, usd_per_start_micros=2500)
    state, parent = start(tmp_path, monkeypatch, slots=1, overflow=cfg, rentals=1)
    group_store.set_policy(state.db, state.db.get_run(parent)["repo_id"], PATH, 2, 1, True, "balance")
    provider = FakeProvider()
    state.worker.pool = Pool(state.db, provider)
    selected = []
    data = io.BytesIO()
    gate = asyncio.Event()
    started = asyncio.Event()

    projections = []

    async def upload(bundle):
        with tarfile.open(bundle) as archive:
            assert b"KONRO_TEST_IDS" not in archive.extractfile("work/" + PATH).read()
            projection, = [name for name in archive.getnames() if name.startswith("work/.git/konro-group-") and name.endswith("/tests.yml")]
            projections.append(projection.removeprefix("work/"))
            spec = yaml.safe_load(archive.extractfile(projection))["jobs"]["tests"]
            selected.extend(json.loads(spec["env"]["KONRO_TEST_IDS"]))
            assert spec["env"]["KONRO_GROUP_COUNT"] == "2"
        await asyncio.sleep(.01)
        with zipfile.ZipFile(data, "w") as archive:
            report = {"version": 1, "tests": [{"id": name, "ms": 1} for name in selected]}
            archive.writestr("konro-timings.json", json.dumps(report))

    async def artifact(name, limit, index):
        assert name == "timings-1" and provider.live
        if fail:
            await asyncio.sleep(.012)
            raise RuntimeError("interrupted transfer")
        raw = data.getvalue()
        assert len(raw) < limit
        if index == -1:
            return f"{len(raw)} {hashlib.sha256(raw).hexdigest()}\n"
        return base64.b64encode(raw).decode()

    async def execute(argv):
        assert projections == [argv[argv.index("-W") + 1]]
        started.set()
        await gate.wait()
        event = {"jobID": "tests", "job": "tests", "matrix": {"group": "1"}}
        yield (json.dumps(dict(event, stepID=["1"], stage="Main", msg="test", stepResult="success"))+"\n").encode()
        yield (json.dumps(dict(event, jobResult="success"))+"\n").encode()
        yield 0

    provider.artifact = artifact
    provider.prepare = upload
    provider.execute = execute
    await plan(state, parent)
    local, remote = claim(state), state.worker._claim_next([])
    assert local["assigned_slot"] == "slot-0" and remote["assigned_slot"].startswith("overflow-")
    (tmp_path / "tests0.wait").touch()
    workers = [asyncio.create_task(state.worker.execute_claimed_run(row)) for row in (local, remote)]
    try:
        async with asyncio.timeout(8):
            await asyncio.gather(wait_for(tmp_path / "tests0.started"), started.wait())
        assert not any(w.done() for w in workers)
    finally:
        gate.set()
        (tmp_path / "tests0.wait").unlink()
        await asyncio.gather(*workers)
    local_ids = json.loads(json.loads((tmp_path / "tests0.started").read_text())["env"]["KONRO_TEST_IDS"])
    assert sorted(selected + local_ids) == [case["id"] for case in CASES]
    done = state.service.get_run_status(ADMIN, parent)
    assert done.status == ("failed" if fail else "passed"), state.db.list_run_steps(parent)
    assert done.timing.transfer_ms >= (20 if fail else 10) and done.timing.workers == 2
    assert done.timing.estimated_usd_micros >= 2500 and not done.timing.cost_pending
    assert len(provider.deleted) == 1
    with state.db.connection() as conn:
        assert len({r[0] for r in conn.execute("SELECT machine FROM timing_samples")}) == (1 if fail else 2)


@pytest.mark.parametrize("ram,cpu,dind,expected", [
    (4096, 8, False, 4), (8192, 2, False, 2), (1024, 8, False, 1),
    (2048, None, False, 2), (None, 3, False, 3), (8192, 8, True, 1),
])
def test_capacity_estimate_cannot_exceed_budget_or_docker_lock(test_settings, ram, cpu, dind, expected):
    from dataclasses import replace

    from act_ci.workflow_yaml import WorkflowRefused

    settings = replace(test_settings, ram_budget_mb=ram, cpu_budget=cpu, allow_dind_jobs=True)
    repo = {"allow_dind": dind}
    assert timing_store.capacity(settings, repo, 4, 1024, 1, external=False).local == expected
    assert timing_store.capacity(settings, repo, 0, 1024, 1, external=False).local == 0
    with pytest.raises(WorkflowRefused):
        timing_store.capacity(settings, repo, 4, 0, 1, external=False)


@pytest.mark.parametrize("reason", ["disabled", "denied", "undersized", "budget", "paused", "delay"])
async def test_unavailable_or_slow_remote_does_not_force_a_split(tmp_path, monkeypatch, reason):
    from act_ci.overflow_config import Overflow, OverflowProfile

    profile = OverflowProfile(
        "profile", api_key="fixture", max_machines=1, ram_mb=512 if reason == "undersized" else 4096,
        max_hours=0 if reason == "budget" else 50, repos=("elsewhere",) if reason == "denied" else ("app",),
    )
    cfg = Overflow(profiles=(profile,), max_machines=1, after_seconds=60 if reason == "delay" else 0)
    state, parent = start(tmp_path, monkeypatch, slots=1, overflow=cfg, rentals=1)
    if reason == "paused":
        with state.db.connection(write=True) as conn:
            conn.execute("INSERT INTO overflow_pauses(scope,paused,updated_at) VALUES('profile',1,'2027-01-01')")
    if reason != "disabled":
        group_store.set_policy(state.db, state.db.get_run(parent)["repo_id"], PATH, 2, 1, True, "balance")
    await plan(state, parent)
    status = state.service.get_run_status(ADMIN, parent)
    assert status.timing.workers == (2 if reason == "delay" else 1)
    assert len(status.groups) == 1
    assert not state.worker._claim_next([])


@pytest.mark.parametrize("mode", ["order", "off"])
async def test_retry_cannot_bypass_revoked_delegation(tmp_path, monkeypatch, mode):
    state, parent = start(tmp_path, monkeypatch)
    await run_all(state)
    assert state.db.get_run(parent)["status"] == "passed"
    group_store.set_policy(state.db, state.db.get_run(parent)["repo_id"], PATH, 4, 0, True, mode)
    retry = state.service.run_again(ADMIN, parent)
    await run_all(state)
    assert state.db.get_run(retry.id)["status"] == "failed"
    assert len(calls(tmp_path)) == 2


async def test_enabling_delegation_does_not_repartition_old_retry(tmp_path, monkeypatch):
    state, parent = start(tmp_path, monkeypatch)
    repo = state.db.get_run(parent)["repo_id"]
    group_store.set_policy(state.db, repo, PATH, 4, 0, True, "off")
    (tmp_path / "act").write_text((tmp_path / "act").read_text().replace(
        "if name.startswith('timings-'):", "if False:"))
    await run_all(state)
    group_store.set_policy(state.db, repo, PATH, 4, 0, True, "balance")
    retry = state.service.run_again(ADMIN, parent)
    await run_all(state)
    assert state.db.get_run(retry.id)["status"] == "passed"
    assert len(calls(tmp_path)) == 8
    assert all("KONRO_TEST_IDS" not in p.read_text() for p in tmp_path.glob("*.started"))


async def test_only_the_latest_nine_successful_recent_measurements_form_the_median(tmp_path, monkeypatch):
    state, parent = start(tmp_path, monkeypatch, slots=4)
    for _ in range(3):
        await run_all(state)
        if _ < 2:
            parent = submit(state, parent)
            with state.db.connection(write=True) as conn:
                # Supply the trusted-delivery fields and use cold history for the next fixture.
                conn.execute("""UPDATE runs SET push_branch='main',push_default_branch='main',
                             triggered_by='github-push (webhook)' WHERE id=?""", (parent,))
                conn.execute("UPDATE timing_samples SET scope='previous'")
    with state.db.connection(write=True) as conn:
        ids = [r[0] for r in conn.execute("SELECT execution FROM timing_attempts")]
        assert len(ids) == 12
        now = datetime.now(UTC)
        for i, execution in enumerate(ids, 1):
            when = (now - timedelta(minutes=i)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
            conn.execute("INSERT INTO timing_samples VALUES(?,?,?,?,?,?)", (execution, "scope", "local", "sample", when, i))
        assert timing_store._recent(conn, "scope", "local", "sample", now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")) == 5
