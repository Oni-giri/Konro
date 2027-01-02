"""Exercise frozen plans through the real checkout, database, scheduler and log stream."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from act_ci import group_store
from act_ci.env import PROTECTED
from act_ci.models import TriggerRunRequest
from act_ci.overflow import Overflow, Pool
from act_ci.ui_routes import ADMIN_PRINCIPAL as ADMIN
from tests.conftest import init_local_git_fixture
from tests.github_fakes import FakeGitHub, make_app
from tests.test_github_merge import use_local_checkout
from tests.test_group_plan import PATH, WORKFLOW
from tests.test_overflow import FakeProvider


def scripted_act(tmp_path: Path) -> Path:
    path = tmp_path / "act"
    path.write_text("""#!/usr/bin/env python3
import sys, pathlib, json, time, subprocess
args = sys.argv[1:]
def flag(name):
    return args[args.index(name)+1]
assert flag('-W') == '.github/workflows/tests.yml' or flag('-W').startswith('.git/konro-group-')
assert flag('-j') == 'tests' and flag('--concurrent-jobs') == '1'
axis, value = flag('--matrix').split(':')
root = pathlib.Path(__file__).parent
repo = pathlib.Path(flag('-C'))
commit = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=repo, text=True).strip()
(root / (value + '.started')).write_text(commit)
while not (root / 'release').exists() and not (root / (value + '.release')).exists():
    time.sleep(0.01)
event = dict(jobID='tests', job='Tests', matrix={axis:value}, dryrun=False)
if (root / (value + '.silent')).exists():
    sys.exit(0)
failed = (root / (value + '.fail')).exists()
status = 'failure' if failed else 'success'
print(json.dumps(dict(event, stage='Main', step='test', stepID=['1'], stepResult=status, msg='group-' + value)))
print(json.dumps(dict(event, jobResult=status)))
sys.exit(int(failed))
""")
    path.chmod(0o755)
    return path


def setup(tmp_path, monkeypatch, *, slots=2, parallel=4, rentals=0, overflow=None, workflow=WORKFLOW, ref=None,
          files=None):
    source = tmp_path / "repo"
    commit = init_local_git_fixture(source, {PATH: workflow, **(files or {})})
    app = make_app(
        tmp_path, FakeGitHub(), docker_hosts=tuple(f"unix:///tmp/fake-{i}.sock" for i in range(slots)),
        ram_budget_mb=slots * 1024, cpu_budget=float(slots), default_run_ram_mb=1024, default_run_cpus=1.0,
        check_live_host_ram=False, act_binary=str(scripted_act(tmp_path)), overflow=overflow,
        artifacts_max_mb=50, artifacts_run_max_mb=10, artifacts_days=7,
        overridden=frozenset(PROTECTED),  # This fixture supplies explicit per-run and provider limits.
    )
    state = app.state
    repo = state.service.create_repo_admin(name="app", git_url="https://github.com/example/app.git")
    if overflow:
        with state.db.connection(write=True) as conn:
            conn.execute("UPDATE repos SET allow_overflow=1 WHERE id=?", (repo["id"],))
        state.worker.pool = Pool(state.db, FakeProvider())
    use_local_checkout(state.worker, monkeypatch, source)
    monkeypatch.setattr(state.worker, "_cleanup_slot_daemon_containers", AsyncMock(return_value=True))
    group_store.set_policy(state.db, repo["id"], PATH, parallel, rentals)
    run = state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", workflow=PATH, event="push", ref=ref or commit))
    return state, run.id, commit


def claim(state, slots=4):
    return state.worker._claim_next([s.slot.slot_id for s in state.worker.slots if not s.slot.remote][:slots])


async def plan(state, parent):
    run = claim(state)
    assert run["id"] == parent
    await state.worker.execute_claimed_run(run)
    row = state.db.get_run(parent)
    assert row["status"] == "running", (row, state.db.list_run_steps(parent))
    assert not state.db.get_run_resources(parent)["reservation_active"]


async def wait_for(path):
    async with asyncio.timeout(12):
        while not path.exists():
            await asyncio.sleep(.02)


@pytest.mark.parametrize("slots", [1, 2, 4])
async def test_real_claims_and_overlap(tmp_path, monkeypatch, slots):
    state, parent, commit = setup(tmp_path, monkeypatch, slots=slots)
    await plan(state, parent)
    db = state.db
    expected = min(slots, 2)
    workers = []
    try:
        for i in range(0, 4, expected):
            batch = [claim(state) for _ in range(expected)]
            assert all(row and row["plan_run_id"] == parent for row in batch)
            assert not claim(state)
            assert len(db.list_runs()) == 1
            assert db.count_active_and_queued_runs() == {"running": 1, "queued": 0}
            assert all(not db.get_run(row["id"]) for row in batch)
            workers = [asyncio.create_task(state.worker.execute_claimed_run(row)) for row in batch]
            names = ["api", "storage", "browser", "cli"][i:i + expected]
            await asyncio.gather(*(wait_for(tmp_path / (name + ".started")) for name in names))
            assert all(not task.done() for task in workers)
            assert db.get_run(parent)["status"] == "running"
            for name in names:
                (tmp_path / (name + ".release")).touch()
            await asyncio.gather(*workers)
    finally:
        (tmp_path / "release").touch()
        await asyncio.gather(*workers, return_exceptions=True)
    assert db.get_run(parent)["status"] == "passed", db.list_run_steps(parent)
    assert [p.read_text() for p in tmp_path.glob("*.started")] == [commit] * 4
    steps = [s for s in db.list_run_steps(parent) if s["step_id"] == "1"]
    assert {s["log_text"].strip() for s in steps} == {"group-api", "group-storage", "group-browser", "group-cli"}
    assert len({s["job_id"] for s in steps}) == 4
    assert not claim(state)


async def test_remote_and_local_overlap_with_rental_cap(tmp_path, monkeypatch):
    state, parent, commit = setup(
        tmp_path, monkeypatch, slots=1, rentals=1, overflow=Overflow("fixture", after_seconds=0)
    )
    db, worker = state.db, state.worker
    fake = FakeProvider()
    worker.pool = Pool(db, fake)
    barrier = asyncio.Event()

    async def execute(argv):
        assert argv[argv.index("-j")+1] == "tests"
        assert argv[argv.index("--matrix")+1] == "group:storage"
        fake.ready.set()
        await barrier.wait()
        event = dict(jobID="tests", job="Tests", matrix={"group": "storage"})
        yield (json.dumps(dict(event, stepID=["1"], stage="Main", msg="remote", stepResult="success"))+"\n").encode()
        yield (json.dumps(dict(event, jobResult="success"))+"\n").encode()
        yield 0

    fake.execute = execute
    assert not worker._claim_next([])  # planning does not rent a machine
    await plan(state, parent)
    local, remote = claim(state), claim(state)
    assert local["assigned_slot"] == "slot-0" and remote["assigned_slot"].startswith("overflow-")
    assert not claim(state) and local["commit_sha"] == remote["commit_sha"] == commit
    tasks = [asyncio.create_task(worker.execute_claimed_run(row)) for row in (local, remote)]
    try:
        await asyncio.wait_for(asyncio.gather(wait_for(tmp_path / "api.started"), fake.ready.wait()), 10)
        assert not any(t.done() for t in tasks)
        barrier.set()
        await tasks[1]
        assert db.get_worker_run(remote["id"])["status"] == "passed"
        assert not claim(state)  # Free again, but the per-parent rental cap is exhausted.
        assert fake.deleted and not fake.live
    finally:
        barrier.set()
        (tmp_path / "release").touch()
        await asyncio.gather(*tasks)
    while row := claim(state):
        assert row["assigned_slot"] == "slot-0"
        await worker.execute_claimed_run(row)
    assert db.get_run(parent)["status"] == "passed"
    assert len(db.list_runs()) == 1


@pytest.mark.parametrize("reason", ["failed", "silent"])
async def test_later_success_cannot_hide_a_silent_or_failing_group(tmp_path, monkeypatch, reason):
    state, parent, _ = setup(tmp_path, monkeypatch, slots=1)
    (tmp_path / "release").touch()
    (tmp_path / ("api.fail" if reason == "failed" else "api.silent")).touch()
    await plan(state, parent)
    changed = []
    state.db.on_run_finished = changed.append
    attempts = []
    while row := claim(state):
        attempts.append(row)
        await state.worker.execute_claimed_run(row)
    assert state.db.get_run(parent)["status"] == "failed"
    assert changed == [parent] and len(attempts) == 4
    first = state.db.get_worker_run(attempts[0]["id"])
    assert first["status"] == "failed"
    if reason == "silent":
        assert "evidence" in first["error_message"]
    assert state.db.finish_run(first["id"], status="passed", exit_code=0) is None
    assert not group_store.reconcile(state.db) and changed == [parent]


@pytest.mark.parametrize("action", ["cancel", "timeout", "restart", "disable"])
async def test_stop_claims_and_settle_once(tmp_path, monkeypatch, action):
    state, parent, _ = setup(tmp_path, monkeypatch)
    db, worker = state.db, state.worker
    await plan(state, parent)
    queue = worker.queue_control
    queue.set_draining(True, by="operator")
    assert not claim(state)
    queue.set_draining(False, by="operator")
    child = claim(state)
    if action == "restart":
        assert db.recover_interrupted_runs() == [parent]
    elif action == "cancel":
        state.service.cancel_run(ADMIN, parent)
    elif action == "timeout":
        group_store.reconcile(db, "2099-01-01T00:00:00.000000Z")
    elif action == "disable":
        group_store.set_policy(db, child["repo_id"], PATH, 0, 0)
        group_store.reconcile(db)
    assert not claim(state)
    if action != "restart":
        assert db.get_worker_run(child["id"])["cancel_requested"]
        db.finish_run(child["id"], status="cancelled")
        group_store.reconcile(db)
    assert db.get_run(parent)["status"] == {"cancel": "cancelled", "timeout": "timed_out"}.get(action, "failed")
    assert not group_store.reconcile(db)
    assert not claim(state)


async def test_failure_retains_the_original_group_on_a_partial_retry(tmp_path, monkeypatch):
    state, parent, _ = setup(tmp_path, monkeypatch)
    db, svc = state.db, state.service
    (tmp_path / "release").touch()
    (tmp_path / "browser.fail").touch()
    await plan(state, parent)
    while row := claim(state):
        await state.worker.execute_claimed_run(row)
    original = svc.get_run_status(ADMIN, parent)
    assert original.status == "failed"
    assert len(original.groups) == 4 and original.groups[2].status == "failed"
    assert all(g.slot and g.execution_seconds is not None for g in original.groups)
    (tmp_path / "browser.fail").unlink()
    retry, = svc.rerun_failed_jobs(ADMIN, parent).runs
    assert retry.partial and retry.job == "tests"
    await plan(state, retry.id)
    group, = svc.get_run_status(ADMIN, retry.id).groups
    assert (group.value, group.index, group.total, group.attempt) == ("browser", 2, 4, 2)
    row = claim(state)
    assert row and not claim(state)
    await state.worker.execute_claimed_run(row)
    assert db.get_run(retry.id)["status"] == "passed" and db.get_run(parent)["status"] == "failed"
    again = svc.run_again(ADMIN, retry.id)
    await plan(state, again.id)
    group, = svc.get_run_status(ADMIN, again.id).groups
    assert group.index == 2 and group.total == 4 and group.attempt == 3


async def test_one_github_job_status_waits_for_all_rows(tmp_path, monkeypatch):
    state, parent, _ = setup(tmp_path, monkeypatch)
    from act_ci import github_store as store

    gh, db = state.github, state.db
    fake = FakeGitHub()
    gh.client = fake.client()
    gh.save_tokens_admin(read_token="fake-read", status_token="fake-status")
    repo_id = db.get_run(parent)["repo_id"]
    gh.set_repo_options_admin(repo_id, post_statuses=True, post_job_statuses=True)
    with db.connection(write=True) as conn:
        conn.execute("UPDATE github_repo_settings SET statuses_since='', job_statuses_since='' WHERE repo_id=?", (repo_id,))
    (tmp_path / "release").touch()
    (tmp_path / "api.fail").touch()
    await plan(state, parent)
    for i in range(4):
        row = claim(state)
        await state.worker.execute_claimed_run(row)
        await gh.publish_statuses_once()
        expected = "pending" if i < 3 else "failure"
        assert {s["context"] for s in fake.statuses} == {"act-ci/tests.yml", "konro/tests"}
        assert fake.statuses[-1]["state"] == expected
        assert all(g not in json.dumps(fake.statuses) for g in ("browser", "storage", "group-api"))
    assert not store.list_status_candidates(db)
    (tmp_path / "api.fail").unlink()
    retry, = state.service.rerun_failed_jobs(ADMIN, parent).runs
    await gh.publish_statuses_once()
    await plan(state, retry.id)
    await state.worker.execute_claimed_run(claim(state))
    await gh.publish_statuses_once()
    assert [s["context"] for s in fake.statuses if s["state"] == "success"] == [
        "act-ci/tests.yml/tests", "konro/partial/tests"
    ]


async def test_manual_branch_eligibility_survives_pinned_checkout_and_partial_retry(tmp_path, monkeypatch):
    workflow = WORKFLOW.replace("on: [push, pull_request]", "on: { push: { branches: [main] } }")
    state, parent, commit = setup(tmp_path, monkeypatch, workflow=workflow, ref="main")
    (tmp_path / "release").touch()
    (tmp_path / "storage.fail").touch()
    await plan(state, parent)
    while row := claim(state):
        assert row["requested_ref"] == commit
        await state.worker.execute_claimed_run(row)
    assert len(list(tmp_path.glob("*.started"))) == 4
    (tmp_path / "storage.fail").unlink()
    retry, = state.service.rerun_failed_jobs(ADMIN, parent).runs
    await plan(state, retry.id)
    await state.worker.execute_claimed_run(claim(state))
    assert state.db.get_run(retry.id)["status"] == "passed"
    full = state.service.run_again(ADMIN, parent)
    await plan(state, full.id)
    assert len(state.service.get_run_status(ADMIN, full.id).groups) == 4


async def test_cancellation_race_at_publication_is_not_a_failure(tmp_path, monkeypatch):
    state, parent, _ = setup(tmp_path, monkeypatch)
    freeze = group_store.freeze

    def cancel(*args, **kwargs):
        state.db.request_cancel_run(parent)
        return freeze(*args, **kwargs)

    monkeypatch.setattr(group_store, "freeze", cancel)
    await state.worker.execute_claimed_run(claim(state))
    assert state.db.get_run(parent)["status"] == "cancelled"
    assert not claim(state) and not list(tmp_path.glob("*.started"))


async def test_invalid_claimed_plan_fails_cleanly_and_finalizes_its_own_steps(tmp_path, monkeypatch):
    state, parent, _ = setup(tmp_path, monkeypatch)
    db = state.db
    await plan(state, parent)
    row = claim(state)
    db.upsert_step_log(row["id"], job_id="tests", job_name="Tests", step_id="1", step_name="Start")
    with db.connection(write=True) as conn:
        conn.execute("UPDATE group_plans SET version=999 WHERE run_id=?", (parent,))
    await state.worker.execute_claimed_run(row)
    assert db.get_worker_run(row["id"])["status"] == "failed"
    assert db.get_run(parent)["status"] == "failed"
    step, = [s for s in db.list_run_steps(parent) if s["step_id"] == "1"]
    assert step["status"] == "failed" and step["finished_at"]
    assert not db.get_run_resources(row["id"])["reservation_active"]


async def test_repeat_partial_replays_both_rows_even_if_one_passed(tmp_path, monkeypatch):
    state, parent, _ = setup(tmp_path, monkeypatch)
    (tmp_path / "release").touch()
    for name in ("api", "cli"):
        (tmp_path / f"{name}.fail").touch()
    await plan(state, parent)
    while row := claim(state):
        await state.worker.execute_claimed_run(row)
    (tmp_path / "api.fail").unlink()
    retry, = state.service.rerun_failed_jobs(ADMIN, parent).runs
    await plan(state, retry.id)
    while row := claim(state):
        await state.worker.execute_claimed_run(row)
    assert [g.status for g in state.service.get_run_status(ADMIN, retry.id).groups] == ["passed", "failed"]
    repeated = state.service.run_again(ADMIN, retry.id)
    await plan(state, repeated.id)
    assert [g.value for g in state.service.get_run_status(ADMIN, repeated.id).groups] == ["api", "cli"]


async def test_group_artifacts_are_listed_by_parent_and_deleted_with_repo(tmp_path, monkeypatch):
    from tests.test_artifacts import _write

    state, parent, _ = setup(tmp_path, monkeypatch, slots=1)
    db, svc = state.db, state.service
    (tmp_path / "release").touch()
    await plan(state, parent)
    store = svc.artifact_store()
    folder = tmp_path / "fixture"
    number = 0
    while row := claim(state):
        number += 1
        _write(folder / "1" / "report" / "result.txt", str(number).encode())
        assert store.collect(row["id"], folder).files == 1
        await state.worker.execute_claimed_run(row)
    listing = svc.list_run_artifacts(ADMIN, parent)
    assert len(listing.files) == 4 and listing.total_bytes == 4
    assert len({f.artifact for f in listing.files}) == 4
    assert all(f"/runs/{parent}/" in f.download_url for f in listing.files)
    assert store.files_fingerprint(parent)[:2] == (4, 4)
    for i, file in enumerate(listing.files, 1):
        kept, handle = svc.open_run_artifact(ADMIN, parent, file.id)
        with handle:
            assert handle.read() == str(i).encode()
        assert store.get_file("unrelated", file.id) is None
        assert kept.run_id != parent and not db.get_run(kept.run_id)
    kept = store.list_files(parent)
    assert svc.delete_repo_admin(db.get_run(parent)["repo_id"])
    assert not any(store.file_exists(f) for f in kept)


async def test_repo_version_change_blocks_claim_before_reserving_another_slot(tmp_path, monkeypatch):
    state, parent, _ = setup(
        tmp_path, monkeypatch, rentals=1, overflow=Overflow("fixture", after_seconds=0)
    )
    await plan(state, parent)
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET updated_at='changed'")
    assert not claim(state) and not state.worker._claim_next([])
    group_store.reconcile(state.db)
    assert state.db.get_run(parent)["status"] == "failed"
    with state.db.connection() as conn:
        assert not conn.execute("SELECT 1 FROM overflow_leases").fetchone()


async def test_delayed_settlement_does_not_override_finished_groups(tmp_path, monkeypatch):
    state, parent, _ = setup(tmp_path, monkeypatch)
    await plan(state, parent)
    while row := claim(state):
        state.db.finish_run(row["id"], status="passed", exit_code=0)
        state.db.release_run_reservation(row["id"])
    group_store.reconcile(state.db, "2099-01-01T00:00:00.000000Z")
    assert state.db.get_run(parent)["status"] == "passed"


async def test_fallback_removes_only_the_interrupted_remote_setup(tmp_path, monkeypatch):
    state, parent, _ = setup(
        tmp_path, monkeypatch, slots=1, rentals=1, overflow=Overflow("fixture", after_seconds=0)
    )
    db, worker = state.db, state.worker
    fake = FakeProvider()
    fake.result = "preparation"
    worker.pool = Pool(db, fake)
    await plan(state, parent)
    first, second = claim(state), claim(state)
    assert second["assigned_slot"].startswith("overflow-")
    db.upsert_step_log(
        first["id"], job_id="tests", job_name="Tests", step_id="check", step_name="Waiting",
        append_text="preserve sibling\n",
    )
    size = db.run_log_stats()
    db.upsert_step_log(
        second["id"], job_id="tests", job_name="Tests", step_id="check", step_name="Waiting",
        append_text="remove setup\n",
    )
    await worker.execute_claimed_run(second)
    assert db.get_worker_run(second["id"])["status"] == "queued"
    assert db.run_log_stats() == size
    text = "".join(s["log_text"] for s in db.list_run_steps(parent))
    assert "preserve sibling" in text and "remove setup" not in text
    assert not worker._claim_next([])
    (tmp_path / "release").touch()
    await worker.execute_claimed_run(first)
    row = claim(state)
    assert row["id"] == second["id"] and row["assigned_slot"] == "slot-0"
    await worker.execute_claimed_run(row)
    assert db.get_worker_run(row["id"])["status"] == "passed"


async def test_parent_uses_one_repository_and_token_allowance_and_yields_to_another_repo(tmp_path, monkeypatch):
    state, parent, commit = setup(tmp_path, monkeypatch, slots=3)
    db, svc = state.db, state.service
    repo = db.get_run(parent)["repo_id"]
    db.set_repo_queue_limits(repo, max_active_runs=1, queue_priority=0)
    token = db.insert_token(name="tests", role="operator", token_hash="fixture", token_prefix="fixture")
    db.set_token_queue_limits(token["id"], max_active_runs=1, queue_priority=0)
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET token_id=? WHERE id=?", (token["id"], parent))
    await plan(state, parent)
    blocked = svc.trigger_run(ADMIN, TriggerRunRequest(repo="app", workflow=PATH, ref=commit))
    svc.create_repo_admin(name="other", git_url="https://github.com/example/other.git")
    token_blocked = svc.trigger_run(ADMIN, TriggerRunRequest(repo="other", ref="main"))
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET token_id=? WHERE id=?", (token["id"], token_blocked.id))
    other = svc.trigger_run(ADMIN, TriggerRunRequest(repo="other", ref="main"))
    first = claim(state)
    assert first["plan_run_id"] == parent and first["token_id"] == token["id"]
    # Claiming one group moves the parent behind other, already queued work.
    assert claim(state)["id"] == other.id
    second = claim(state)
    assert second["plan_run_id"] == parent and second["token_id"] == token["id"]
    assert db.get_run(blocked.id)["status"] == "queued"
    assert db.get_run(token_blocked.id)["status"] == "queued"
    assert db.count_active_and_queued_runs() == {"running": 2, "queued": 2}


async def test_two_independent_sqlite_claimers_race_for_last_slot(tmp_path, monkeypatch):
    from act_ci.db import Database

    state, parent, _ = setup(tmp_path, monkeypatch)
    await plan(state, parent)

    def reserve(db):
        return db.claim_next_run(
            healthy_slots=["slot-0"], ram_budget_mb=1024, cpu_budget=1.0,
            default_run_ram_mb=1024, default_run_cpus=1.0, max_skip_wait_seconds=0,
        )

    other_db = Database(state.db.db_path)
    claims = await asyncio.gather(asyncio.to_thread(reserve, state.db), asyncio.to_thread(reserve, other_db))
    winner, = [c for c in claims if c]
    assert winner["plan_run_id"] == parent and winner["assigned_slot"] == "slot-0"


async def test_shared_deadline_signals_running_group_and_no_callback_for_child(tmp_path, monkeypatch):
    state, parent, _ = setup(tmp_path, monkeypatch)
    worker, db = state.worker, state.db
    deliveries = []

    async def deliver(url, run, status):
        if url:
            deliveries.append((run, status))

    monkeypatch.setattr(worker, "_deliver_callback", deliver)
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET callback_url='https://example.test/complete' WHERE id=?", (parent,))
    await plan(state, parent)
    row = claim(state)
    task = asyncio.create_task(worker.execute_claimed_run(row))
    try:
        await wait_for(tmp_path / "api.started")
        with db.connection(write=True) as conn:
            conn.execute("UPDATE group_plans SET deadline='2000-01-01T00:00:00.000000Z'")
        worker._settle_groups()
        assert not claim(state)
        await asyncio.wait_for(task, 10)
        await asyncio.sleep(0)
        assert db.get_run(parent)["status"] == "timed_out"
        assert deliveries == [(parent, "timed_out")]
        result = await state.service.wait_for_run(ADMIN, parent, timeout_seconds=1)
        assert result.conclusion == "timed_out" and len(result.groups) == 4
    finally:
        (tmp_path / "release").touch()
        await asyncio.gather(task, return_exceptions=True)


async def test_concurrent_claims_respect_one_remote_start_per_plan(tmp_path, monkeypatch):
    from act_ci.db import Database

    state, parent, _ = setup(
        tmp_path, monkeypatch, rentals=1, overflow=Overflow("fixture", after_seconds=0)
    )
    await plan(state, parent)
    def reserve(db, slot):
        return db.claim_next_run(
            healthy_slots=[slot], ram_budget_mb=None, cpu_budget=None,
            default_run_ram_mb=1024, default_run_cpus=1.0, max_skip_wait_seconds=0,
            remote=state.worker.settings.overflow,
        )

    other = Database(state.db.db_path)
    rows = await asyncio.gather(asyncio.to_thread(reserve, state.db, "overflow-0"),
                                asyncio.to_thread(reserve, other, "overflow-1"))
    claimed, = [r for r in rows if r]
    assert claimed["plan_run_id"] == parent
    with state.db.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM overflow_leases").fetchone()[0] == 1
        assert conn.execute("SELECT SUM(rented) FROM group_attempts").fetchone()[0] == 1


@pytest.mark.parametrize("at_start", [False, True])
async def test_parent_cancel_between_claim_and_execution_guard(tmp_path, monkeypatch, at_start):
    state, parent, _ = setup(tmp_path, monkeypatch)
    await plan(state, parent)
    row = claim(state)
    before = group_store.before_execution

    def cancel(db, child, *, remote, starting):
        if starting == at_start:
            db.request_cancel_run(parent)
            assert not db.get_worker_run(child)["cancel_requested"]
        return before(db, child, remote=remote, starting=starting)

    monkeypatch.setattr(group_store, "before_execution", cancel)
    await state.worker.execute_claimed_run(row)
    state.worker._settle_groups()
    assert state.db.get_worker_run(row["id"])["status"] == "cancelled"
    assert state.db.get_run(parent)["status"] == "cancelled"
    assert not (tmp_path / "api.started").exists()
