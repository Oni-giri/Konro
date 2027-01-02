"""Remote runs exercise the real checkout and log parser without contacting a provider."""

import asyncio
import json
import sqlite3
import subprocess
import tarfile
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from shlex import quote

import pytest

from act_ci import github_store
from act_ci.app import create_app
from act_ci.models import TriggerRunRequest
from act_ci.overflow import Overflow, Pool, available
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture


class FakeProvider:
    id = "disposable"
    result = 0

    def __init__(self):
        self.live = {}
        self.deleted = []
        self.ready = asyncio.Event()

    async def create(self, labels, begin):
        lifetime = begin()
        assert lifetime > 0
        if self.result == "unavailable":
            raise RuntimeError("private API error")
        self.live[self.id] = labels
        return self

    async def wait_ready(self):
        pass

    async def prepare(self, bundle):
        if self.result == "preparation":
            raise RuntimeError("preparation failed")
        with tarfile.open(bundle) as archive:
            self.files = archive.getnames()
            if "event.json" in self.files:
                self.event = json.load(archive.extractfile("event.json"))
            self.secrets = archive.extractfile("act.secrets").read()

    async def execute(self, argv):
        self.argv = argv
        self.ready.set()
        if self.result == "hang":
            await asyncio.Event().wait()
        if self.result == "dropped":
            raise RuntimeError("private API error")
        yield b"Log with sam"
        yield b"ple-secret\n"
        yield self.result

    async def delete(self, machine_id):
        self.deleted.append(machine_id)
        self.live.pop(machine_id, None)

    async def machines(self, owner):
        for mid, labels in list(self.live.items()):
            if labels["konro"] == owner:
                yield mid, labels["run"]

    async def close(self):
        pass


def _build_state(test_settings, tmp_path, *, overflow=None):
    cfg = replace(
        test_settings,
        overflow=overflow or Overflow("provider-key", after_seconds=0),
        act_binary="/bin/true",
        allow_dind_jobs=True,
    )
    state = create_app(cfg).state
    worker = state.worker
    worker.pool = Pool(state.db, FakeProvider())
    repo = tmp_path / "source"
    init_local_git_fixture(repo)
    state.service.create_repo_admin(
        name="demo",
        git_url=str(repo),
        credential_type="none",
        allow_dind=True,
        allow_overflow=True,
        secrets_dict={"DEMO": "sample-secret"},
    )
    return state


@pytest.fixture
def setup(test_settings, tmp_path):
    return _build_state(test_settings, tmp_path)


def freeze_db_clock(monkeypatch, now: datetime) -> datetime:
    from act_ci import db as db_mod
    from act_ci import runner as runner_mod

    utc_now = now.astimezone(UTC)
    now_iso = utc_now.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    monkeypatch.setattr(db_mod, "utc_now_iso", lambda: now_iso)
    monkeypatch.setattr(
        db_mod.Database,
        "_normalize_utc_dt",
        staticmethod(
            lambda dt: utc_now
            if dt is None
            else (dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC))
        ),
    )
    monkeypatch.setattr(runner_mod, "_utc_now", lambda: utc_now)
    return utc_now


def enqueue(state):
    return state.service.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="demo", ref="main")).id


async def git(path, *args):
    return (
        await asyncio.to_thread(subprocess.check_output, ["git", *args], cwd=path, text=True)
    ).strip()


def fail_once(monkeypatch, db, name, *, after=0):
    from itertools import chain, repeat
    from unittest.mock import DEFAULT, Mock

    failure = sqlite3.OperationalError("private storage details")
    results = chain(repeat(DEFAULT, after), [failure], repeat(DEFAULT))
    method = Mock(wraps=getattr(db, name), side_effect=results)
    monkeypatch.setattr(db, name, method)
    return method


def test_overflow_settings(monkeypatch):
    monkeypatch.setenv("KONRO_OVERFLOW_PROVIDER", "daytona")
    monkeypatch.delenv("KONRO_OVERFLOW_API_KEY", raising=False)
    with pytest.raises(ValueError):
        Overflow.from_env()
    monkeypatch.setenv("KONRO_OVERFLOW_API_KEY", "example")
    assert "example" not in repr(Overflow.from_env())
    monkeypatch.setenv("KONRO_OVERFLOW_MAX_HOURS", "nan")
    with pytest.raises(ValueError):
        Overflow.from_env()


def test_default_prefers_local_then_uses_overflow_immediately(setup, monkeypatch):
    freeze_db_clock(monkeypatch, datetime(2026, 6, 15, 12, 0, tzinfo=UTC))
    w = setup.worker
    w.settings = replace(w.settings, overflow=Overflow("key"))
    first, second, third, fourth = [enqueue(setup) for _ in range(4)]
    local = w._claim_next(["slot-0"])
    assert (local["id"], local["assigned_slot"]) == (first, "slot-0")
    remote = w._claim_next([])
    assert (remote["id"], remote["assigned_slot"]) == (second, "overflow-0")
    assert w._claim_next([])["id"] == third
    assert not w._claim_next([])
    setup.db.release_run_reservation(first)
    assert w._claim_next(["slot-0"])["id"] == fourth


def test_arrival_between_checks_cannot_skip_idle_local_slot(setup, monkeypatch):
    db = setup.db
    claim, connect = db.claim_next_run, db._connect
    attempted = False

    def nonblocking_connect():
        conn = connect()
        conn.execute("PRAGMA busy_timeout=0")
        return conn

    def claim_with_arrival(**kwargs):
        nonlocal attempted
        result = claim(**kwargs)
        if kwargs.get("remote") is None and result is None:
            # Try to queue a run from a separate connection exactly after the local check.
            attempted = True
            with pytest.raises(sqlite3.OperationalError) as exc:
                enqueue(setup)
            assert exc.value.sqlite_errorcode == sqlite3.SQLITE_BUSY
        return result

    with monkeypatch.context() as patch:
        patch.setattr(db, "_connect", nonblocking_connect)
        patch.setattr(db, "claim_next_run", claim_with_arrival)
        assert setup.worker._claim_next(["slot-0"]) is None
        assert attempted

    # Once the scheduler commits, the waiting writer can proceed.
    run = enqueue(setup)
    local = setup.worker._claim_next(["slot-0"])
    assert (local["id"], local["assigned_slot"]) == (run, "slot-0")


@pytest.mark.parametrize(
    ("delay", "elapsed", "expected_wait"),
    [
        (0, -1, None),  # A backward clock adjustment cannot re-enable a disabled delay.
        (120, 119, "Waiting 1s before trying overflow providers"),
        (120, 120, None),
    ],
)
def test_overflow_delay_from_enqueue_matches_queue_reasons(
    setup, monkeypatch, delay, elapsed, expected_wait
):
    from act_ci.overflow_budget import explain_run_overflow_block

    created = freeze_db_clock(monkeypatch, datetime(2026, 6, 15, 12, 0, tzinfo=UTC))
    cfg = Overflow("key", after_seconds=delay)
    setup.worker.settings = replace(setup.worker.settings, overflow=cfg)
    run = enqueue(setup)
    now = freeze_db_clock(monkeypatch, created + timedelta(seconds=elapsed))
    reasons = setup.db.explain_queued_runs(
        healthy_slots=[],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2,
        max_skip_wait_seconds=900,
        remote=cfg,
    )
    assert reasons[run] == ("No free slot" if expected_wait else "Ready to start on overflow")
    with setup.db.connection() as conn:
        reason = explain_run_overflow_block(
            conn, cfg, now=now, repo_name="demo", timeout_seconds=1800, created_at=created
        )
        assert reason == expected_wait
    claim = setup.worker._claim_next([])
    if expected_wait:
        assert claim is None
    else:
        assert claim["id"] == run


def test_smaller_machine_checks_only_resolved_limits(setup):
    w = setup.worker
    assert not w.settings.budgets_enabled
    w.settings = replace(w.settings, overflow=Overflow("key", after_seconds=0, cpus=1, ram_mb=2048))
    for limits in ({"ram_mb": 2049}, {"cpus": 1.1}):
        setup.service.trigger_run(
            ADMIN_PRINCIPAL, TriggerRunRequest(repo="demo", ref="main", **limits)
        )
    unlimited = enqueue(setup)
    assert w._claim_next([])["id"] == unlimited
    assert w._claim_next([]) is None


def test_monthly_cap_reserves_concurrent_lifetimes(setup, monkeypatch):
    now = freeze_db_clock(monkeypatch, datetime(2026, 6, 15, 12, 0, tzinfo=UTC))
    w = setup.worker
    w.settings = replace(w.settings, overflow=Overflow("key", after_seconds=0, max_hours=1))
    enqueue(setup)
    enqueue(setup)
    assert w._claim_next([])
    assert not w._claim_next([])
    with setup.db.connection() as conn:
        capacity = available(conn, w.settings.overflow, now + timedelta(days=40))
        assert capacity.seconds == 3600
        assert capacity.machines == 2


def test_monthly_cap_splits_concurrent_lifetimes_across_month_end(
    test_settings, tmp_path, monkeypatch
):
    from act_ci.overflow_budget import (
        explain_run_overflow_block_detail,
        query_month_ledger,
    )
    from act_ci.overflow_config import US_PER_SECOND

    now = freeze_db_clock(monkeypatch, datetime(2026, 12, 31, 23, 38, tzinfo=UTC))
    cfg = Overflow("key", after_seconds=0, max_machines=3, max_hours=1)
    state = _build_state(test_settings, tmp_path, overflow=cfg)
    w = state.worker
    first, second, third = [enqueue(state) for _ in range(3)]

    assert w._claim_next([])["id"] == first
    assert w._claim_next([])["id"] == second
    assert w._claim_next([]) is None
    assert state.db.get_run(third)["status"] == "queued"

    with state.db.connection() as conn:
        dec = query_month_ledger(conn, 2026, 12, now)
        jan = query_month_ledger(conn, 2027, 1, now)
        assert dec.held_us == 2640 * US_PER_SECOND
        assert dec.settled_us == 0
        assert jan.held_us == 1320 * US_PER_SECOND
        assert jan.settled_us == 0
        dec_cap = available(conn, cfg, now)
        assert dec_cap.machines == 1
        assert dec_cap.seconds == 960
        assert available(conn, cfg, datetime(2027, 1, 1, tzinfo=UTC)).seconds == 2280
        reason, _ = explain_run_overflow_block_detail(
            conn, cfg, now=now, repo_name="demo", timeout_seconds=1800
        )
        assert reason == "global_hours_insufficient"


def test_new_month_counts_only_the_overlap_of_an_ongoing_rental(setup):
    from act_ci.overflow import reserve

    midnight = datetime(2027, 1, 1, tzinfo=UTC)
    cfg = Overflow("example", max_hours=1)
    with setup.db.connection(write=True) as conn:
        # A two-minute run plus three minutes for setup and cleanup.
        reserve(conn, "crossing", midnight - timedelta(minutes=2), timeout=120)
        assert available(conn, cfg, midnight).seconds == 3600 - 180
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, finished = ? WHERE run_id = 'crossing'",
            (midnight.timestamp() - 115, midnight.timestamp() + 15),
        )
        after = available(conn, cfg, midnight + timedelta(seconds=16))
        assert after.seconds == 3600 - 15
        assert after.machines == cfg.max_machines


async def test_idle_slot_status_matches_overflow_policy_and_budget(setup, monkeypatch):
    freeze_db_clock(monkeypatch, datetime(2026, 6, 15, 12, 0, tzinfo=UTC))
    w = setup.worker
    w._worker_task = asyncio.current_task()
    enqueue(setup)
    original = w.settings
    w.settings = replace(original, job_allowed_networks=("10.0.0.0/8",))
    local, first, second = w.slot_statuses()
    assert local["state"] == "ready"
    assert first["state"] == second["state"] == "unavailable"
    assert "private networks" in first["detail"]
    assert not w._claim_next([])

    w.settings = replace(original, overflow=replace(original.overflow, max_hours=0))
    assert w.slot_statuses()[1]["state"] == "unavailable"
    assert "monthly" in w.slot_statuses()[1]["detail"]
    assert not w._claim_next([])

    # Leave room for just one minimum-size run, then use that reservation.
    w.settings = replace(original, overflow=replace(original.overflow, max_hours=0.1))
    with setup.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET timeout_seconds = 1")
    _, first, second = w.slot_statuses()
    assert first["state"] == "ready" and second["state"] == "unavailable"
    assert "monthly" in second["detail"]
    w.slots[1].active_run_id = w._claim_next([])["id"]
    _, first, second = w.slot_statuses()
    assert first["state"] == "busy" and first["run_id"] == w.slots[1].active_run_id
    assert second["state"] == "unavailable" and "monthly" in second["detail"]
    enqueue(setup)
    assert not w._claim_next([])


@pytest.mark.parametrize(
    "boundary,cur_ym,cur_secs,next_ym,next_secs",
    [
        (datetime(2026, 12, 31, 23, 58, 30, tzinfo=UTC), (2026, 12), 180, (2027, 1), 182),
        (datetime(2026, 2, 28, 23, 59, 14, tzinfo=UTC), (2026, 2), 92, (2026, 3), 270),
        (datetime(2028, 2, 29, 23, 58, 46, tzinfo=UTC), (2028, 2), 148, (2028, 3), 214),
    ],
)
async def test_idle_slot_status_splits_minimum_reservations_across_month_end(
    setup, monkeypatch, boundary, cur_ym, cur_secs, next_ym, next_secs
):
    from act_ci.overflow_budget import query_month_ledger
    from act_ci.overflow_config import US_PER_SECOND

    now = freeze_db_clock(monkeypatch, boundary)
    w = setup.worker
    w._worker_task = asyncio.current_task()
    w.settings = replace(w.settings, overflow=replace(w.settings.overflow, max_hours=0.1))
    with setup.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET timeout_seconds = 1")

    local, first, second = w.slot_statuses()
    assert local["state"] == "ready"
    assert first["state"] == "ready" and second["state"] == "ready"

    r1, r2, r3 = enqueue(setup), enqueue(setup), enqueue(setup)
    claimed_1 = w._claim_next([])
    assert claimed_1 is not None and claimed_1["id"] == r1
    w.slots[1].active_run_id = claimed_1["id"]

    _, first, second = w.slot_statuses()
    assert first["state"] == "busy" and first["run_id"] == r1
    assert second["state"] == "ready"

    claimed_2 = w._claim_next([])
    assert claimed_2 is not None and claimed_2["id"] == r2
    w.slots[2].active_run_id = claimed_2["id"]

    _, first, second = w.slot_statuses()
    assert first["state"] == "busy" and first["run_id"] == r1
    assert second["state"] == "busy" and second["run_id"] == r2
    assert w._claim_next([]) is None
    assert setup.db.get_run(r3)["status"] == "queued"

    with setup.db.connection() as conn:
        cur_ledger = query_month_ledger(conn, cur_ym[0], cur_ym[1], now)
        next_ledger = query_month_ledger(conn, next_ym[0], next_ym[1], now)
        assert cur_ledger.held_us == cur_secs * US_PER_SECOND
        assert cur_ledger.settled_us == 0
        assert next_ledger.held_us == next_secs * US_PER_SECOND
        assert next_ledger.settled_us == 0


@pytest.mark.parametrize(
    "column,value",
    [
        ("allow_overflow", 0),
        ("job_allowed_networks", "10.0.0.0/8"),
        ("runner_build", "fail"),
    ],
)
def test_local_only(setup, column, value):
    enqueue(setup)
    with setup.db.connection(write=True) as conn:
        conn.execute(f"UPDATE repos SET {column} = ?", (value,))
    assert not setup.worker._claim_next([])


@pytest.mark.parametrize("fork", [True, False])
async def test_local_only_after_claim(setup, monkeypatch, fork):
    run_id = enqueue(setup)
    w = setup.worker
    if fork:
        monkeypatch.setattr(
            github_store, "pr_commit_for_run_or_original", lambda *_: {"is_fork": 1}
        )
    else:
        with setup.db.connection(write=True) as conn:
            conn.execute("""UPDATE repos SET default_branch_secret_keys_json = '["DEMO"]'""")
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == "queued"
    assert not w.pool.provider.live and not w.pool.provider.deleted
    assert w._claim_next([]) is None
    assert w._claim_next(["slot-0"])["id"] == run_id


@pytest.mark.parametrize(
    "result,status",
    [
        (0, "passed"),
        (1, "failed"),
        ("dropped", "failed"),
        ("preparation", "queued"),
        ("unavailable", "queued"),
    ],
)
async def test_remote_lifecycle(setup, result, status):
    w = setup.worker
    provider = w.pool.provider
    provider.result = result
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    run = setup.db.get_run(run_id)
    assert run["status"] == status, run["error_message"]
    assert not setup.db.list_active_reservations()
    assert provider.deleted == ([] if result == "unavailable" else [provider.id])
    assert not provider.live
    if status == "queued":
        assert not w._claim_next([])
        assert w._claim_next(["slot-0"])["id"] == run_id
        return
    if result == "dropped":
        assert "Lost contact" in run["error_message"]
        return
    metrics = setup.db.get_run_resources(run_id)
    assert metrics["overflow_minutes"] >= 0
    assert metrics["overflow_machine"] == provider.id
    assert "work/README.md" in provider.files
    assert b"sample-secret" in provider.secrets
    assert b"provider-key" not in provider.secrets
    assert "unix:///var/run/docker.sock" in provider.argv
    rows = str(setup.db.list_run_steps(run_id))
    assert "Log with" in rows and "sample-secret" not in rows


@pytest.mark.parametrize("stage", ["overflow", "status", "timer", "final"])
@pytest.mark.parametrize("exit_code", [0, 1])
async def test_local_log_write_failure_preserves_remote_result(
    setup, monkeypatch, caplog, stage, exit_code
):
    w = setup.worker
    provider = w.pool.provider
    original = setup.db.upsert_step_log
    failed = asyncio.Event()

    def write(run_id, **entry):
        target = stage if stage in {"overflow", "status"} else "output"
        if entry["step_id"] == target and not failed.is_set():
            failed.set()
            raise sqlite3.OperationalError("private storage details")
        original(run_id, **entry)

    async def execute(argv):
        yield b'{"stepID":"status","executionResult":"success","msg":"finished"}\n'
        yield b"tail of log\n"
        if stage == "timer":
            await asyncio.wait_for(failed.wait(), 2)
        yield exit_code

    monkeypatch.setattr(setup.db, "upsert_step_log", write)
    monkeypatch.setattr(provider, "execute", execute)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    run = setup.db.get_run(run_id)
    assert failed.is_set()
    assert run["status"] == ("passed" if exit_code == 0 else "failed")
    assert run["exit_code"] == exit_code
    assert provider.deleted == [provider.id]
    steps = str(setup.db.list_run_steps(run_id))
    assert "incomplete log" in steps
    assert "OperationalError" in caplog.text
    assert "private storage details" not in caplog.text + steps + str(run)


@pytest.mark.parametrize("after_exit", [False, True])
async def test_consumer_error_is_distinct_from_a_dropped_stream(
    setup, caplog, after_exit, tmp_path
):
    from unittest.mock import AsyncMock

    from act_ci.overflow import RemoteFailure

    w = setup.worker
    run_id = enqueue(setup)
    assert w._claim_next([])["id"] == run_id
    provider = w.pool.provider
    provider.result = 23
    provider.prepare = AsyncMock()

    async def consume(output):
        assert await output.readline()
        if after_exit:
            assert not await output.readline()
        raise ValueError("private log detail")

    async def run():
        return await w.pool.run(
            run_id,
            asyncio.get_running_loop().time() + 10,
            tmp_path / "bundle",
            [],
            consume,
            lambda: True,
        )

    if after_exit:
        assert await run() == 23
    else:
        with pytest.raises(RemoteFailure, match="process the overflow log"):
            await run()
    assert "ValueError" in caplog.text and "private log detail" not in caplog.text
    assert provider.deleted == [provider.id]


async def test_cancel_and_restart_cleanup(setup):
    w = setup.worker
    run_id = enqueue(setup)
    provider = w.pool.provider
    provider.result = "hang"
    job = asyncio.create_task(w.execute_claimed_run(w._claim_next([])))
    await asyncio.wait_for(provider.ready.wait(), 5)
    await w.pool.sweep()
    assert provider.live
    w.slots[1].cancel_event.set()
    await asyncio.wait_for(job, 5)
    assert setup.db.get_run(run_id)["status"] == "cancelled"
    assert not provider.live
    provider.live["orphan"] = {"konro": w.pool.owner, "run": "old"}
    provider.live["foreign"] = {"konro": "other", "run": "old"}
    await Pool(setup.db, provider).sweep()
    assert list(provider.live) == ["foreign"]


@pytest.mark.parametrize("kind", ["token", "deploy_key"])
async def test_checkout_and_provider_credentials_stay_out_of_the_bundle(setup, monkeypatch, kind):
    import gzip

    w = setup.worker
    repo = setup.db.get_repo_by_name("demo")
    setup.service.update_repo_admin(
        repo["id"],
        name="demo",
        git_url=repo["git_url"],
        credential_type=kind,
        credential_value="checkout-fixture",
    )
    payloads = []

    async def capture(bundle):
        # Inspect the entire uncompressed tar, including Git metadata and path names.
        payloads.append(gzip.decompress(bundle.read_bytes()))

    monkeypatch.setattr(w.pool.provider, "prepare", capture)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == "passed"
    (payload,) = payloads
    assert b"work/.git/config" in payload and b"sample-secret" in payload
    assert b"checkout-fixture" not in payload and b"provider-key" not in payload


async def test_embedded_git_credential_stops_before_checkout_or_machine_request(setup, monkeypatch):
    from unittest.mock import AsyncMock

    w = setup.worker
    orig_url = setup.db.get_repo_by_name("demo")["git_url"]
    with setup.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET git_url = 'https://user:fixture@example.invalid/repo.git'")
    monkeypatch.setattr(w, "_clone_and_checkout", AsyncMock())
    monkeypatch.setattr(w.pool.provider, "create", AsyncMock())
    run_id = enqueue(setup)
    # Preclaim admission skips embedded-credential origins without taking an overflow lease.
    assert w._claim_next([]) is None
    with setup.db.connection() as conn:
        assert conn.execute("SELECT COUNT(*) FROM overflow_leases").fetchone()[0] == 0

    # A late URL edit after claim still stops before checkout or machine request.
    with setup.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET git_url = ?", (orig_url,))
    claimed = w._claim_next([])
    assert claimed is not None and claimed["id"] == run_id
    with setup.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET git_url = 'https://user:fixture@example.invalid/repo.git'")
    await w.execute_claimed_run(claimed)
    w._clone_and_checkout.assert_not_awaited()
    w.pool.provider.create.assert_not_awaited()
    assert not w._claim_next([])
    assert w._claim_next(["slot-0"])["id"] == run_id


def test_archive_is_private_and_never_follows_symlinks(tmp_path):
    from act_ci.overflow import pack

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    secret = tmp_path / "input"
    secret.write_text("test data")
    (workspace / "link").symlink_to(secret)
    bundle = tmp_path / "archive"
    pack(bundle, "/bin/true", workspace, secret, None)
    assert bundle.stat().st_mode & 0o777 == 0o600
    with tarfile.open(bundle) as archive:
        assert archive.getmember("work/link").issym()
    bundle.unlink()
    with pytest.raises(FileNotFoundError):
        pack(bundle, "/bin/true", workspace, secret, tmp_path / "missing")
    assert not bundle.exists()


@pytest.mark.parametrize("cross_arch", [False, True])
def test_remote_preparation_uses_the_matching_act_and_removes_archives(tmp_path, cross_arch):
    from act_ci.overflow import pack
    from act_ci.remote_act import ROOT, prepare_command

    source = tmp_path / "source"
    source.mkdir()
    (source / "marker").touch()
    secret = tmp_path / "secrets"
    secret.write_text("test data")
    bundle = tmp_path / "checkout archive"
    native = tmp_path / "act"
    native.write_text('#!/bin/sh\ntest -d "$HOME" && test "$1" = --version && echo compatible\n')
    native.chmod(0o755)
    pack(bundle, "/bin/false" if cross_arch else str(native), source, secret, None)
    archive = tmp_path / "guest's archive"
    if cross_arch:
        with tarfile.open(archive, "w:gz") as tar:
            tar.add(native, arcname="act")

    guest = tmp_path / "guest"
    cmd = prepare_command(str(bundle), act_archive=str(archive) if cross_arch else None)
    cmd = cmd.replace(str(ROOT), quote(str(guest)))
    cmd = cmd.replace("/home/runner/work/_temp", quote(str(tmp_path / "temp")))
    result = subprocess.run(
        ["sh", "-ec", cmd], check=True, capture_output=True, env={"PATH": "/usr/bin:/bin"}
    )
    assert result.stdout == b"compatible\n"
    assert (guest / "work" / "marker").exists()
    assert (guest / "act.secrets").stat().st_mode & 0o777 == 0o600
    assert not bundle.exists() and not archive.exists()


async def test_unconfirmed_create_reconciled_only_after_successful_listing(setup, monkeypatch):
    w = setup.worker
    pool = w.pool
    run_id = enqueue(setup)
    pool.provider.result = "unavailable"
    await w.execute_claimed_run(w._claim_next([]))
    with setup.db.connection(write=True) as conn:
        conn.execute("UPDATE overflow_leases SET requested = requested - 150")

    async def broken(owner):
        raise ConnectionError
        yield

    def finished():
        with setup.db.connection() as conn:
            return conn.execute("SELECT finished FROM overflow_leases").fetchone()[0]

    with monkeypatch.context() as patch:
        patch.setattr(pool.provider, "machines", broken)
        await pool.sweep()
    assert finished() is None
    assert setup.service.get_run_status(ADMIN_PRINCIPAL, run_id).resources.overflow_usage_pending
    await pool.sweep()
    assert finished() is not None
    after = setup.service.get_run_status(ADMIN_PRINCIPAL, run_id)
    assert not after.resources.overflow_usage_pending


async def test_timeout_removes_machine_and_releases_slot(setup):
    w = setup.worker
    enqueue(setup)
    with setup.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET timeout_seconds = 1")
    w.pool.provider.result = "hang"
    run = w._claim_next([])
    await asyncio.wait_for(w.execute_claimed_run(run), 5)
    assert setup.db.get_run(run["id"])["status"] == "timed_out"
    assert w.pool.provider.deleted == ["disposable"]
    assert not setup.db.list_active_reservations()


async def test_failed_delete_holds_capacity_until_sweep(setup, monkeypatch):
    w = setup.worker
    w._worker_task = asyncio.current_task()
    w.settings = replace(w.settings, overflow=Overflow("key", after_seconds=0, max_machines=1))
    provider = w.pool.provider
    run_id = enqueue(setup)
    enqueue(setup)

    async def unavailable(_):
        raise ConnectionError

    with monkeypatch.context() as patch:
        patch.setattr(provider, "delete", unavailable)
        await w.execute_claimed_run(w._claim_next([]))
    assert not w._claim_next([])
    assert w.slot_statuses()[1]["state"] == "unavailable"
    assert "reserved" in w.slot_statuses()[1]["detail"]
    before = setup.service.get_run_status(ADMIN_PRINCIPAL, run_id)
    assert before.status == "passed" and before.resources.overflow_usage_pending
    assert before.resources.overflow_machine == provider.id
    assert before.resources.overflow_minutes is None
    await w.pool.sweep()
    assert not provider.live
    after = setup.service.get_run_status(ADMIN_PRINCIPAL, run_id)
    assert not after.resources.overflow_usage_pending and after.resources.overflow_minutes > 0
    assert w.slot_statuses()[1]["state"] == "ready"
    assert w._claim_next([])


async def test_delete_failure_wakes_cleanup_for_a_prompt_retry(setup, monkeypatch):
    from act_ci import overflow

    w = setup.worker
    provider = w.pool.provider
    deleted = asyncio.Event()
    started = asyncio.Event()
    original_delete = provider.delete
    original_sweep = w.pool.sweep

    async def sweep():
        await original_sweep()
        started.set()

    async def delete(machine_id):
        if machine_id in w.pool.provider.live and not w.pool.cleaning:
            await original_delete(machine_id)
            deleted.set()
        else:
            raise ConnectionError

    monkeypatch.setattr(overflow, "CLEANUP_BACKOFF_SECONDS", 0.01)
    monkeypatch.setattr(w.pool, "sweep", sweep)
    monkeypatch.setattr(provider, "delete", delete)
    cleanup = asyncio.create_task(w.pool.cleanup_loop())
    try:
        await asyncio.wait_for(started.wait(), 2)
        enqueue(setup)
        await w.execute_claimed_run(w._claim_next([]))
        await asyncio.wait_for(deleted.wait(), 2)
        assert not provider.live
    finally:
        cleanup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cleanup


async def test_restart_retries_a_machine_still_invisible_at_startup(setup, monkeypatch):
    from act_ci import overflow

    w = setup.worker
    run_id = enqueue(setup)
    provider = w.pool.provider
    provider.result = "unavailable"
    await w.execute_claimed_run(w._claim_next([]))
    pool = Pool(setup.db, provider)  # Previous worker's cleanup event was lost.
    listed = asyncio.Event()
    deleted = asyncio.Event()
    original_delete = provider.delete

    async def machines(owner):
        if listed.is_set():
            yield "late-machine", run_id
        listed.set()

    async def delete(machine_id):
        await original_delete(machine_id)
        deleted.set()

    monkeypatch.setattr(overflow, "SETUP_SECONDS", 0.1)
    monkeypatch.setattr(provider, "machines", machines)
    monkeypatch.setattr(provider, "delete", delete)
    cleanup = asyncio.create_task(pool.cleanup_loop())
    try:
        await asyncio.wait_for(deleted.wait(), 2)
        assert provider.deleted == ["late-machine"]
        assert setup.db.get_run_resources(run_id)["overflow_machine"] == "late-machine"
    finally:
        cleanup.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cleanup


async def test_failed_boot_is_billed_until_confirmed_deletion(setup, monkeypatch):
    from act_ci.overflow import BootFailed

    w = setup.worker
    provider = w.pool.provider

    async def failed_boot(labels, begin):
        begin()
        provider.live[provider.id] = labels
        raise BootFailed(provider.id)

    monkeypatch.setattr(provider, "create", failed_boot)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    assert provider.deleted == [provider.id]
    assert not provider.live
    assert setup.db.get_run(run_id)["status"] == "queued"
    metrics = setup.db.get_run_resources(run_id)
    assert metrics["overflow_machine"] == provider.id
    assert metrics["overflow_minutes"] > 0


def test_remote_can_run_when_docker_locks_an_idle_local_slot(setup):
    w = setup.worker
    enqueue(setup)
    enqueue(setup)
    assert w._claim_next(["slot-0"])["assigned_slot"] == "slot-0"
    assert w._claim_next(["slot-1"])["assigned_slot"] == "overflow-0"


async def test_restart_during_checkout_refunds_unrequested_machine(setup):
    w = setup.worker
    run_id = enqueue(setup)
    w._claim_next([])
    await w.pool.sweep()
    assert setup.db.get_run_resources(run_id)["reservation_active"]
    setup.db.recover_interrupted_runs()
    setup.db.release_run_reservation(run_id)
    await w.pool.sweep()
    with setup.db.connection() as conn:
        assert conn.execute("SELECT started = finished FROM overflow_leases").fetchone()[0]


async def test_lost_create_with_live_machine(setup, monkeypatch):
    w = setup.worker
    provider = w.pool.provider
    create = provider.create

    async def lost(*args):
        await create(*args)
        raise ConnectionError

    monkeypatch.setattr(provider, "create", lost)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    assert provider.live
    assert not setup.db.list_run_steps(run_id)
    assert not setup.db.get_run_resources(run_id)["reservation_active"]
    before = setup.service.get_run_status(ADMIN_PRINCIPAL, run_id)
    assert before.status == "queued" and before.resources.overflow_usage_pending
    assert before.resources.overflow_machine is None
    await w.pool.sweep()
    assert not provider.live
    metrics = setup.db.get_run_resources(run_id)
    assert metrics["overflow_machine"] == provider.id
    assert not metrics["overflow_usage_pending"]
    assert metrics["overflow_minutes"] > 0


@pytest.mark.parametrize("requested", [False, True])
async def test_revoke_before_upload(setup, monkeypatch, requested):
    w = setup.worker
    provider = w.pool.provider
    create = provider.create

    async def revoke(*args):
        machine = await create(*args) if requested else None
        with setup.db.connection(write=True) as conn:
            conn.execute("UPDATE repos SET allow_overflow = 0")
        return machine or await create(*args)

    monkeypatch.setattr(provider, "create", revoke)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    assert not hasattr(provider, "files")
    assert provider.deleted == ([provider.id] if requested else [])
    assert setup.db.get_run(run_id)["status"] == "queued"


@pytest.mark.parametrize("interruptions", [1, 3])
async def test_deletion_survives_cancellation(setup, monkeypatch, interruptions):
    w = setup.worker
    provider = w.pool.provider
    delete = provider.delete
    deleting = asyncio.Event()
    release = asyncio.Event()

    async def slow_delete(mid):
        deleting.set()
        await release.wait()
        await delete(mid)

    monkeypatch.setattr(provider, "delete", slow_delete)
    enqueue(setup)
    task = asyncio.create_task(w.execute_claimed_run(w._claim_next([])))
    await asyncio.wait_for(deleting.wait(), 5)
    for _ in range(interruptions):
        task.cancel()
        await asyncio.sleep(0)
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 5)
    assert provider.deleted == [provider.id]


async def test_oversized_line_is_dropped_without_exposing_fragments():
    from act_ci.overflow import RemoteOutput

    async def events():
        yield b"x" * (2 * 1024 * 1024)
        yield b"tail\nnext"
        yield b" line\n"
        yield 0

    output = RemoteOutput(events())
    assert await output.readline() == b"[Oversized remote log line omitted]\n"
    assert await output.readline() == b"next line\n"
    assert await output.readline() == b""
    assert output.exit_code == 0


@pytest.mark.parametrize("transient_error", [False, True])
async def test_requeued_run_can_complete_locally(setup, monkeypatch, transient_error):
    from unittest.mock import AsyncMock

    w = setup.worker
    run_id = enqueue(setup)
    w.pool.provider.result = "preparation"
    if transient_error:
        fail_once(monkeypatch, setup.db, "requeue_overflow")
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.list_run_steps(run_id) == []
    assert not w.pool.provider.ready.is_set()
    local = w._claim_next(["slot-0"])
    assert setup.db.get_run_resources(run_id)["reservation_active"]
    monkeypatch.setattr(w, "_cleanup_slot_daemon_containers", AsyncMock(return_value=True))
    monkeypatch.setattr(w, "_invoke_act", AsyncMock(return_value=0))
    await w.execute_claimed_run(local)
    assert setup.db.get_run(run_id)["status"] == "passed"
    assert setup.db.get_run_resources(run_id)["slot_id"] == "slot-0"
    assert not setup.db.get_run_resources(run_id)["reservation_active"]
    assert "Overflow machine" not in str(setup.db.list_run_steps(run_id))


async def test_protected_secret_is_withheld_from_feature_branch(setup):
    repo = setup.db.get_repo_by_name("demo")
    path = repo["git_url"]
    for args in (
        ["checkout", "-b", "feature"],
        ["commit", "--allow-empty", "-m", "feature"],
        ["checkout", "main"],
    ):
        await git(path, *args)
    with setup.db.connection(write=True) as conn:
        conn.execute("""UPDATE repos SET default_branch_secret_keys_json = '["DEMO"]'""")
    run = setup.service.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="demo", ref="feature"))
    w = setup.worker
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run.id)["status"] == "passed"
    assert w.pool.provider.secrets == b""


@pytest.mark.parametrize("stage", ["create", "wait_ready", "prepare"])
async def test_cancel_during_setup(setup, monkeypatch, stage):
    w = setup.worker
    provider = w.pool.provider
    entered = asyncio.Event()

    async def hang(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(provider, stage, hang)
    run_id = enqueue(setup)
    task = asyncio.create_task(w.execute_claimed_run(w._claim_next([])))
    await asyncio.wait_for(entered.wait(), 5)
    w.slots[1].cancel_event.set()
    await asyncio.wait_for(task, 5)
    assert setup.db.get_run(run_id)["status"] == "cancelled"
    assert not provider.live
    assert not setup.db.get_run_resources(run_id)["reservation_active"]


@pytest.mark.parametrize("stage", ["create", "wait_ready", "prepare"])
@pytest.mark.parametrize("outcome", ["cancelled", "timed_out"])
async def test_setup_completion_wins_over_requeue(setup, stage, outcome, monkeypatch):
    w = setup.worker
    provider = w.pool.provider
    original = getattr(provider, stage)

    async def interrupt_before_return(*args):
        result = await original(*args)
        if outcome == "cancelled":
            w.slots[1].cancel_event.set()
        else:
            # Advance the worker's monotonic clock past its 1800s deadline before
            # returning to the policy check, without giving the poller a turn.
            loop = asyncio.get_running_loop()
            clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: clock() + 1801)
        return result

    monkeypatch.setattr(provider, stage, interrupt_before_return)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == outcome
    assert not provider.live
    assert not provider.ready.is_set()


async def test_restored_server_does_not_reap_source_machines(setup, tmp_path):
    from act_ci.backup import restore_backup, write_backup_file
    from act_ci.db import Database

    config = setup.worker.settings
    provider = setup.worker.pool.provider
    original = setup.worker.pool.owner
    provider.live["active"] = {"konro": original, "run": "still-running"}
    target = tmp_path / "restored"
    target.mkdir()
    archive, _ = write_backup_file(
        config.data_dir, tmp_path / "copy.tar.gz", env_key=config.master_key_env
    )
    restore_backup(archive, target, env_key=config.master_key_env)
    restored = Pool(Database(target / config.db_path.name), provider)
    await restored.sweep()
    assert "active" in provider.live
    assert restored.owner != original
    assert Pool(setup.db, provider).owner == original


async def test_startup_clears_stale_bundles_even_after_disabling_overflow(setup, monkeypatch):
    from unittest.mock import AsyncMock

    from act_ci.runner import RunnerWorker

    settings = replace(setup.worker.settings, overflow=None)
    slots = settings.data_dir / "slots"
    previous = slots / "overflow-4"
    stale = previous / "tmp" / "tmp-run"
    stale.mkdir(parents=True)
    (stale / "bundle.tar.gz").write_bytes(b"old bundle")
    checkout = previous / "workspaces" / "ws-run"
    checkout.mkdir(parents=True)
    marker = slots / "external"
    marker.mkdir()
    (marker / "file").write_text("keep")
    (slots / "overflow-5").symlink_to(marker, target_is_directory=True)
    (checkout / "link").symlink_to(marker / "file")
    mode = (marker / "file").stat().st_mode
    worker = RunnerWorker(setup.db, setup.worker.secret_box, settings)
    monkeypatch.setattr(worker, "_cleanup_and_reset_slot", AsyncMock(return_value=True))
    await worker.start()
    try:
        assert not stale.exists() and not checkout.exists()
        assert (marker / "file").read_text() == "keep"
        assert (marker / "file").stat().st_mode == mode
    finally:
        await worker.stop()


@pytest.mark.parametrize("stage", ["image", "create", "refund"])
async def test_rejected_create_requeues_and_refunds_even_after_write_error(
    setup, monkeypatch, stage
):
    from act_ci.overflow import NotProvisioned

    w = setup.worker
    run_id = enqueue(setup)
    original = setup.db.connection

    def fail_one_write(write=False):
        if write:
            monkeypatch.setattr(setup.db, "connection", original)
            raise sqlite3.OperationalError("locked")
        return original()

    async def reject(labels, begin):
        if stage != "image":
            begin()
        if stage == "refund":
            monkeypatch.setattr(setup.db, "connection", fail_one_write)
        raise NotProvisioned

    monkeypatch.setattr(w.pool.provider, "create", reject)
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == "queued"
    assert not w._claim_next([])
    assert w._claim_next(["slot-0"])["id"] == run_id
    if stage == "refund":
        assert w.pool._cleanup_needed.is_set()
        await w.pool.sweep()
    with setup.db.connection() as conn:
        assert conn.execute(
            "SELECT requested IS NULL AND finished = started FROM overflow_leases WHERE run_id = ?",
            (run_id,),
        ).fetchone()[0]
        assert available(conn, w.settings.overflow, datetime.now(UTC)).machines == 2


@pytest.mark.parametrize("delay", [5, 600, "shutdown"])
async def test_failed_accounting_keeps_confirmed_deletion_time(setup, monkeypatch, delay):
    from types import SimpleNamespace

    from act_ci import overflow

    w = setup.worker
    w.settings = replace(w.settings, overflow=replace(w.settings.overflow, max_machines=1))
    clock = datetime.now(UTC).timestamp()
    monkeypatch.setattr(overflow, "time", SimpleNamespace(time=lambda: clock))
    delete = w.pool.provider.delete

    async def confirm(mid):
        nonlocal clock
        await delete(mid)
        clock += 4

    monkeypatch.setattr(w.pool.provider, "delete", confirm)
    run_id = enqueue(setup)
    next_run = enqueue(setup)
    slot = w.slots[1].slot
    with setup.db.connection(write=True) as conn:
        conn.execute("""CREATE TRIGGER fail_accounting BEFORE UPDATE OF finished ON overflow_leases
                        BEGIN SELECT RAISE(FAIL, 'temporarily unavailable'); END""")
    await w.execute_claimed_run(w._claim_next([]))
    assert not list(slot.temp_root.iterdir())
    assert not list(slot.workspace_root.iterdir())
    assert not w.pool.provider.live
    assert setup.db.get_run(run_id)["status"] == "passed"
    assert not setup.db.list_active_reservations()
    assert not w._claim_next([])
    assert w.pool._cleanup_needed.is_set()
    with setup.db.connection(write=True) as conn:
        conn.execute("DROP TRIGGER fail_accounting")
    if delay == "shutdown":
        clock += 1
        await w.stop()
    else:
        clock += delay
        await w.pool.sweep()
    assert setup.db.get_run_resources(run_id)["overflow_minutes"] == pytest.approx(4 / 60)
    with setup.db.connection() as conn:
        assert available(conn, w.settings.overflow, datetime.now(UTC)).machines == 1
    if delay != "shutdown":
        assert w._claim_next([])["id"] == next_run


async def test_failed_unused_refund_wakes_cleanup_and_preserves_local_retry(setup, monkeypatch):
    from unittest.mock import Mock

    from act_ci import overflow

    w = setup.worker
    run_id = enqueue(setup)
    claimed = w._claim_next([])
    with setup.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET allow_overflow = 0")
    monkeypatch.setattr(overflow, "refund_unused", Mock(side_effect=sqlite3.OperationalError))
    await w.execute_claimed_run(claimed)
    assert w.pool._cleanup_needed.is_set()
    assert w._claim_next(["slot-0"])["id"] == run_id
    await w.pool.sweep()
    with setup.db.connection() as conn:
        assert conn.execute("SELECT started = finished FROM overflow_leases").fetchone()[0]


async def test_cleanup_can_delete_an_orphan_while_accounting_is_unavailable(setup, monkeypatch):
    from unittest.mock import Mock

    w = setup.worker
    run_id = enqueue(setup)
    w.pool.provider.result = "unavailable"
    await w.execute_claimed_run(w._claim_next([]))
    w.pool.provider.live["orphan"] = {"konro": w.pool.owner, "run": run_id}
    with monkeypatch.context() as patch:
        patch.setattr(setup.db, "connection", Mock(side_effect=sqlite3.OperationalError))
        # Both the initial read and accounting writes are unavailable at startup.
        cleaning = asyncio.create_task(w.pool.cleanup_loop())
        try:
            async with asyncio.timeout(2):
                while not w.pool.provider.deleted:
                    await asyncio.sleep(0.01)
        finally:
            cleaning.cancel()
            await asyncio.gather(cleaning, return_exceptions=True)
    assert w.pool.provider.deleted == ["orphan"]
    await w.pool.sweep()
    assert setup.db.get_run_resources(run_id)["overflow_machine"] == "orphan"


async def test_failure_reading_saved_secrets_before_checkout_refunds_immediately(
    setup, monkeypatch
):
    from unittest.mock import Mock

    w = setup.worker
    run_id = enqueue(setup)
    monkeypatch.setattr(w.secret_box, "decrypt_dict", Mock(side_effect=ValueError("test error")))
    await w._execute_on_slot(w.slots[1], w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == "failed"
    assert not setup.db.list_active_reservations()
    with setup.db.connection() as conn:
        assert conn.execute(
            "SELECT requested IS NULL AND finished = started FROM overflow_leases WHERE run_id = ?",
            (run_id,),
        ).fetchone()[0]


async def test_worker_cancellation_during_checkout_refunds_immediately(setup, monkeypatch):
    from unittest.mock import AsyncMock

    w = setup.worker
    run_id = enqueue(setup)
    monkeypatch.setattr(w, "_clone_and_checkout", AsyncMock(side_effect=asyncio.CancelledError))
    with pytest.raises(asyncio.CancelledError):
        await w.execute_claimed_run(w._claim_next([]))
    with setup.db.connection() as conn:
        lease = conn.execute("SELECT * FROM overflow_leases WHERE run_id = ?", (run_id,)).fetchone()
        assert lease["requested"] is None
        assert lease["finished"] == lease["started"]


async def test_daytona_rejecting_a_status_check_still_deletes_and_bills(setup, monkeypatch):
    from unittest.mock import AsyncMock

    from act_ci import daytona_provider as adapter

    w = setup.worker
    api = AsyncMock()
    api.images.pull.return_value.id = "test-image"
    sandbox = api.create.return_value
    sandbox.id = "accepted"
    sandbox.state = "queued"
    sandbox.wait.side_effect = adapter.ForbiddenError("no access")
    monkeypatch.setattr(adapter, "AsyncDaytona", lambda config: api)
    monkeypatch.setattr(adapter.platform, "machine", lambda: "x86_64")
    w.pool.provider = adapter.DaytonaProvider(w.settings.overflow)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == "queued"
    sandbox.wait.assert_awaited_once()
    sandbox.fs.upload_file.assert_not_awaited()
    api.delete.assert_awaited_once_with("accepted", timeout=20)
    assert setup.db.get_run_resources(run_id)["overflow_minutes"] > 0


async def test_revoke_while_daytona_waits_for_docker(setup, monkeypatch):
    from unittest.mock import AsyncMock

    from act_ci.daytona_provider import DaytonaMachine

    w = setup.worker
    sandbox = AsyncMock()
    sandbox.id = "test-machine"

    async def revoke(**kwargs):
        with setup.db.connection(write=True) as conn:
            conn.execute("UPDATE repos SET allow_overflow = 0")

    sandbox.docker.wait_until_ready.side_effect = revoke
    machine = DaytonaMachine(sandbox)

    async def create(labels, begin):
        begin()
        return machine

    monkeypatch.setattr(w.pool.provider, "create", create)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    sandbox.docker.wait_until_ready.assert_awaited_once()
    sandbox.fs.upload_file.assert_not_awaited()
    assert w.pool.provider.deleted == [machine.id]
    assert setup.db.get_run(run_id)["status"] == "queued"


def remember_fork_head(setup, repo, sha):
    github_store.add_pr_commit(
        setup.db,
        repo_id=repo["id"],
        pr_number=12,
        head_sha=sha,
        head_ref="topic",
        base_ref="main",
        head_repo="contributor/demo",
        is_fork=True,
        state="closed",
        source="poll",
    )


@pytest.mark.parametrize(
    "stage", ["policy", "checkout_start", "checkout_end", "checkout_sha", "deferred_sha"]
)
async def test_transient_database_failure_before_execution_requeues_locally(
    setup, monkeypatch, stage, caplog
):
    w = setup.worker
    run_id = enqueue(setup)
    if stage == "deferred_sha":
        repo = setup.db.get_repo_by_name("demo")
        sha = await git(repo["git_url"], "rev-parse", "HEAD")
        remember_fork_head(setup, repo, sha)
    claim = w._claim_next([])
    if stage == "policy":
        # The checkout reads the repo first. Fail its first pre-rental policy check.
        check = fail_once(monkeypatch, setup.db, "get_repo_by_id", after=1)
    elif stage in {"checkout_start", "checkout_end"}:
        check = fail_once(
            monkeypatch, setup.db, "upsert_step_log", after=int(stage == "checkout_end")
        )
    else:
        check = fail_once(monkeypatch, setup.db, "set_run_commit_sha")
    await w.execute_claimed_run(claim)
    assert check.call_count == (2 if stage in {"policy", "checkout_end"} else 1)
    assert setup.db.get_run(run_id)["status"] == "queued"
    assert not setup.db.list_active_reservations()
    assert not w.pool.provider.ready.is_set()
    assert w.pool.provider.deleted == ([w.pool.provider.id] if stage == "deferred_sha" else [])
    assert "private storage details" not in caplog.text
    assert w._claim_next([]) is None
    local = w._claim_next(["slot-0"])
    assert local["id"] == run_id
    assert bool(local["commit_sha"]) == (stage in {"policy", "checkout_end"})


@pytest.mark.parametrize("stage", ["waiting", "upload_check", "running", "fallback"])
async def test_cancellation_poll_failure_never_repeats_a_remote_job(
    setup, stage, monkeypatch, caplog
):
    w = setup.worker
    p = w.pool.provider
    run_id = enqueue(setup)
    observed = asyncio.Event()
    attempts = []
    get_run = setup.db.get_run

    def fail_read(run):
        monkeypatch.setattr(setup.db, "get_run", get_run)
        observed.set()
        raise sqlite3.OperationalError("private storage details")

    async def ready():
        if stage in {"waiting", "upload_check"}:
            monkeypatch.setattr(setup.db, "get_run", fail_read)
            if stage == "waiting":
                await asyncio.wait_for(observed.wait(), 3)
        elif stage == "fallback":
            monkeypatch.setattr(setup.db, "get_run", fail_read)
            raise RuntimeError("machine unavailable")

    async def execute(argv):
        attempts.append(argv)
        if stage == "running":
            monkeypatch.setattr(setup.db, "get_run", fail_read)
            await asyncio.wait_for(observed.wait(), 3)
        yield 0

    monkeypatch.setattr(p, "wait_ready", ready)
    monkeypatch.setattr(p, "execute", execute)
    await w.execute_claimed_run(w._claim_next([]))
    assert observed.is_set()
    assert p.deleted == [p.id] and not p.live
    assert not setup.db.list_active_reservations()
    assert "private storage details" not in caplog.text
    if stage in {"upload_check", "fallback"}:
        assert not hasattr(p, "files") and not attempts
        assert get_run(run_id)["status"] == "queued"
        assert w._claim_next([]) is None
    else:
        assert len(attempts) == 1
        assert get_run(run_id)["status"] == "passed"


@pytest.mark.parametrize("at_head", [True, False])
async def test_fork_commit_must_be_a_current_branch_head_before_remote_execution(
    setup, monkeypatch, at_head
):
    w = setup.worker
    repo = setup.db.get_repo_by_name("demo")
    original = await git(repo["git_url"], "rev-parse", "HEAD")
    remember_fork_head(setup, repo, original)
    if not at_head:
        await git(repo["git_url"], "tag", "old-head")
        await git(repo["git_url"], "commit", "--allow-empty", "-m", "advance")
    run = setup.service.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="demo", ref="main" if at_head else "old-head")
    )
    observed = []

    async def prepare(bundle):
        observed.append(("setup", setup.db.get_run(run.id)["commit_sha"]))

    async def execute(argv):
        observed.append(("start", setup.db.get_run(run.id)["commit_sha"]))
        yield 0

    monkeypatch.setattr(w.pool.provider, "prepare", prepare)
    monkeypatch.setattr(w.pool.provider, "execute", execute)
    await w.execute_claimed_run(w._claim_next([]))
    result = setup.db.get_run(run.id)
    assert result["commit_sha"] == original
    if at_head:
        assert result["status"] == "passed"
        assert observed == [("setup", None), ("start", original)]
    else:
        assert result["status"] == "failed" and "fork pull request" in result["error_message"]
        assert not observed and not w.pool.provider.deleted


@pytest.mark.parametrize("case", ["protected", "merged_fork", "ordinary"])
async def test_branch_head_after_local_only_or_failed_setup(setup, monkeypatch, case):
    from unittest.mock import AsyncMock

    from act_ci.live_logs import StepRequest, step_logs

    w = setup.worker
    repo = setup.db.get_repo_by_name("demo")
    original = await git(repo["git_url"], "rev-parse", "HEAD")
    setup.db.set_repo_branch_rules(repo["id"], cancel_outdated_branches=True, default_branch="main")
    if case == "merged_fork":
        remember_fork_head(setup, repo, original)

    def checkout_log(cursor=None):
        step = setup.db.list_run_step_meta(run_id)[0]
        request = StepRequest(step["job_id"], step["step_id"], cursor)
        return step_logs(setup.service, setup.log_cursors, run_id, [request])["steps"][0]

    before = []

    async def fail_after_checkout(bundle):
        before.append(checkout_log())
        raise RuntimeError("machine unavailable")

    if case == "protected":
        setup.db.set_repo_default_branch_secret_keys(repo["id"], ["DEMO"])
    else:
        monkeypatch.setattr(w.pool.provider, "prepare", fail_after_checkout)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == "queued"
    if case != "protected":
        assert w.pool.provider.deleted == [w.pool.provider.id]
    follow_branch = case != "ordinary"
    assert setup.db.get_run(run_id)["commit_sha"] == (None if follow_branch else original)
    await git(repo["git_url"], "commit", "--allow-empty", "-m", "moving branch")
    head = await git(repo["git_url"], "rev-parse", "HEAD")
    # New triggers can only merge if the fallback will still follow the branch.
    assert (enqueue(setup) == run_id) is follow_branch
    ran = []

    async def invoke(**kwargs):
        path = kwargs["workspace_dir"]
        ran.append(
            (
                await git(path, "rev-parse", "HEAD"),
                await git(path, "branch", "--show-current"),
                kwargs["secrets_dict"],
            )
        )
        return 0

    monkeypatch.setattr(w, "_cleanup_slot_daemon_containers", AsyncMock(return_value=True))
    monkeypatch.setattr(w, "_invoke_act", invoke)
    await w.execute_claimed_run(w._claim_next(["slot-0"]))
    expected = head if follow_branch else original
    assert ran == [(expected, "main", {"DEMO": "sample-secret"})]
    assert setup.db.get_run(run_id)["commit_sha"] == expected
    if case == "merged_fork":
        # A browser can miss the queued state and have the complete first
        # checkout log. It must see the new SHA even at the same text length.
        assert original in before[0]["text"] and before[0]["complete"]
        after = checkout_log(before[0]["cursor"])
        assert after["reset"] and head in after["text"] and original not in after["text"]


@pytest.mark.parametrize("reason", ["cancelled", "timed_out", "shutdown"])
async def test_interrupting_bundle_compression_joins_writer_before_cleanup(
    setup, monkeypatch, reason
):
    import threading
    from unittest.mock import AsyncMock

    from act_ci import overflow

    w = setup.worker
    entered = threading.Event()
    interrupted = threading.Event()
    original = overflow._BundleStream.write

    def slow_write(stream, data):
        if not entered.is_set():
            entered.set()
            stream.stop.wait(timeout=5)
        try:
            return original(stream, data)
        except InterruptedError:
            interrupted.set()
            raise

    monkeypatch.setattr(overflow._BundleStream, "write", slow_write)
    create = AsyncMock()
    monkeypatch.setattr(w.pool.provider, "create", create)
    if reason == "timed_out":
        with setup.db.connection(write=True) as conn:
            conn.execute("UPDATE repos SET timeout_seconds = 1")
    run_id = enqueue(setup)
    slot = w.slots[1]
    task = asyncio.create_task(w.execute_claimed_run(w._claim_next([])))
    assert await asyncio.to_thread(entered.wait, 3)
    if reason == "shutdown":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 2)
    else:
        if reason == "cancelled":
            setup.service.cancel_run(ADMIN_PRINCIPAL, run_id)
        await asyncio.wait_for(task, 2)
        assert setup.db.get_run(run_id)["status"] == reason
    assert interrupted.is_set()
    create.assert_not_awaited()
    assert not list(slot.slot.temp_root.iterdir())
    assert not list(slot.slot.workspace_root.iterdir())
    with setup.db.connection() as conn:
        assert conn.execute(
            "SELECT requested IS NULL AND finished = started FROM overflow_leases WHERE run_id = ?",
            (run_id,),
        ).fetchone()[0]


async def test_shutdown_cannot_interrupt_a_writer_already_stopping(setup, monkeypatch):
    import threading

    from act_ci import overflow

    w = setup.worker
    entered = threading.Event()
    stopping = threading.Event()
    release = threading.Event()
    files_still_present = []

    def slow_stop(bundle, binary, workspace, secrets, event, *, stop):
        entered.set()
        if stop.wait(timeout=5):
            stopping.set()
            release.wait(timeout=5)
            files_still_present.append((workspace.is_dir(), secrets.is_file()))
        raise OSError("writer exiting")

    monkeypatch.setattr(overflow, "pack", slow_stop)
    run_id = enqueue(setup)
    slot = w.slots[1]
    task = asyncio.create_task(w.execute_claimed_run(w._claim_next([])))
    try:
        assert await asyncio.to_thread(entered.wait, 3)
        slot.cancel_event.set()
        assert await asyncio.to_thread(stopping.wait, 2)
        # Simulate the worker forcing task cancellation after its grace period.
        for _ in range(2):
            task.cancel()
            await asyncio.sleep(0)
            assert not task.done()
    finally:
        release.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 2)
    assert files_still_present == [(True, True)]
    assert not list(slot.slot.temp_root.iterdir())
    assert not list(slot.slot.workspace_root.iterdir())
    assert not setup.db.get_run_resources(run_id)["overflow_machine"]


@pytest.mark.parametrize("reason", ["cancelled", "timed_out"])
async def test_packing_error_cannot_override_cancellation_or_timeout(setup, monkeypatch, reason):
    from act_ci import overflow

    w = setup.worker
    loop = asyncio.get_running_loop()
    clock = loop.time

    def interrupt():
        if reason == "cancelled":
            w.slots[1].cancel_event.set()
        else:
            monkeypatch.setattr(loop, "time", lambda: clock() + 1801)

    def fail(*args, **kwargs):
        loop.call_soon_threadsafe(interrupt)
        raise OSError("cannot write bundle")

    monkeypatch.setattr(overflow, "pack", fail)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == reason
    assert not w.pool.provider.live and not w.pool.provider.deleted


async def test_bundle_failure_requeues_locally_before_provisioning(setup, monkeypatch):
    from unittest.mock import Mock

    from act_ci import overflow

    w = setup.worker
    monkeypatch.setattr(overflow, "pack", Mock(side_effect=OSError("cannot write bundle")))
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == "queued"
    assert not w.pool.provider.live and not w.pool.provider.deleted
    assert w._claim_next(["slot-0"])["id"] == run_id


async def test_repo_timeout_increase_after_claim_cannot_exceed_budget(setup):
    w = setup.worker
    w.settings = replace(w.settings, overflow=Overflow("key", after_seconds=0, max_hours=1))
    run_id = enqueue(setup)
    claimed = w._claim_next([])
    with setup.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET timeout_seconds = 7200")
    await w.execute_claimed_run(claimed)
    assert not w.pool.provider.ready.is_set()
    assert setup.db.get_run(run_id)["status"] == "queued"


async def test_cancel_during_image_pull_refunds_without_a_machine(setup, monkeypatch):
    from unittest.mock import AsyncMock

    from act_ci import daytona_provider as adapter

    w = setup.worker
    pulling = asyncio.Event()
    api = AsyncMock()

    async def hang(*args, **kwargs):
        pulling.set()
        await asyncio.Event().wait()

    api.images.pull.side_effect = hang
    monkeypatch.setattr(adapter, "AsyncDaytona", lambda config: api)
    w.pool.provider = adapter.DaytonaProvider(w.settings.overflow)
    run_id = enqueue(setup)
    task = asyncio.create_task(w.execute_claimed_run(w._claim_next([])))
    await asyncio.wait_for(pulling.wait(), 5)
    w.slots[1].cancel_event.set()
    await asyncio.wait_for(task, 5)
    assert setup.db.get_run(run_id)["status"] == "cancelled"
    api.create.assert_not_awaited()
    with setup.db.connection() as conn:
        lease = conn.execute("SELECT * FROM overflow_leases WHERE run_id = ?", (run_id,)).fetchone()
        assert lease["requested"] is None
        assert lease["finished"] == lease["started"]


@pytest.mark.parametrize("exit_code,expected", [(0, "passed"), (1, "failed")])
async def test_cancel_while_deleting_preserves_completed_exit(
    setup, monkeypatch, exit_code, expected
):
    w = setup.worker
    run_id = enqueue(setup)
    provider = w.pool.provider
    provider.result = exit_code
    delete = provider.delete

    async def late_cancel(mid):
        setup.db.request_cancel_run(run_id)
        await delete(mid)

    monkeypatch.setattr(provider, "delete", late_cancel)
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == expected
    assert not provider.live


@pytest.mark.parametrize("transient_error", [False, True])
async def test_cancellation_race_at_requeue_finishes_without_free_slot(
    setup, monkeypatch, transient_error
):
    w = setup.worker
    w.pool.provider.result = "unavailable"
    run_id = enqueue(setup)
    requeue = setup.db.requeue_overflow
    notified = []

    def cancel_before_requeue(run):
        setup.db.request_cancel_run(run)
        setup.db.on_run_finished = notified.append
        return requeue(run)

    monkeypatch.setattr(setup.db, "requeue_overflow", cancel_before_requeue)
    if transient_error:
        fail_once(monkeypatch, setup.db, "requeue_overflow")
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == "cancelled"
    assert notified == [run_id]
    assert not setup.db.list_active_reservations()


async def test_provider_close_failure_does_not_skip_local_teardown(setup, monkeypatch, caplog):
    from unittest.mock import AsyncMock, Mock

    w = setup.worker
    close_local = Mock()
    monkeypatch.setattr(w, "_close_cache_servers", close_local)
    monkeypatch.setattr(w.pool.provider, "close", AsyncMock(side_effect=RuntimeError("private")))
    await w.stop()
    close_local.assert_called_once()
    assert w.pool is None
    assert "private" not in caplog.text


async def test_rented_machine_uses_ephemeral_artifact_server_without_docker_access(setup):
    w = setup.worker
    w.settings = replace(w.settings, artifacts_max_mb=100, allow_dind_jobs=False)
    run_id = enqueue(setup)
    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run_id)["status"] == "passed"
    argv = w.pool.provider.argv
    assert argv[argv.index("--container-daemon-socket") + 1] == "-"
    assert argv[argv.index("--container-options-policy") + 1] == "restrict"
    assert argv[argv.index("--artifact-server-path") + 1] == "/opt/konro/artifacts"
    assert argv[argv.index("--artifact-server-addr") + 1] == "127.0.0.1"
    assert str(w.settings.data_dir) not in str(argv)
    assert not w.slots[1].artifact_url


async def test_repo_deleted_during_local_run_with_failed_cleanup(setup, monkeypatch):
    from unittest.mock import AsyncMock

    w = setup.worker
    run_id = enqueue(setup)

    async def remove_repo(**kwargs):
        assert setup.service.delete_repo_admin(setup.db.get_repo_by_name("demo")["id"])
        return 0

    monkeypatch.setattr(w, "_cleanup_slot_daemon_containers", AsyncMock(return_value=True))
    monkeypatch.setattr(w, "_cleanup_and_reset_slot", AsyncMock(return_value=False))
    monkeypatch.setattr(w, "_invoke_act", remove_repo)
    await w.execute_claimed_run(w._claim_next(["slot-0"]))
    assert setup.db.get_run(run_id) is None
    assert not w.local_slots[0].healthy
    assert w.local_slots[0].stuck_run_id == run_id


async def test_removing_repo_stops_running_machine_but_keeps_usage(setup):
    w = setup.worker
    provider = w.pool.provider
    provider.result = "hang"
    run_id = enqueue(setup)
    task = asyncio.create_task(w.execute_claimed_run(w._claim_next([])))
    await asyncio.wait_for(provider.ready.wait(), 5)
    assert setup.service.delete_repo_admin(setup.db.get_repo_by_name("demo")["id"])
    await asyncio.wait_for(task, 2)
    assert setup.db.get_run(run_id) is None
    assert not provider.live
    with setup.db.connection() as conn:
        assert conn.execute(
            "SELECT finished >= requested FROM overflow_leases WHERE run_id = ?", (run_id,)
        ).fetchone()[0]


@pytest.mark.parametrize("event", ["push", "pull_request", "rerun", "fork"])
async def test_remote_checkout_preserves_events_and_failed_job_filters(setup, event):
    repo = setup.db.get_repo_by_name("demo")
    sha = await git(repo["git_url"], "rev-parse", "HEAD")
    w = setup.worker
    provider = w.pool.provider
    pushed = event == "push"
    run = setup.service.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(repo="demo", ref=sha, event="push" if pushed else "pull_request"),
        push_branch="feature" if pushed else "",
        push_default_branch="main" if pushed else "",
    )
    if not pushed:
        github_store.add_pr_commit(
            setup.db,
            repo_id=repo["id"],
            pr_number=123,
            head_sha=sha,
            head_ref="topic",
            base_ref="main",
            head_repo="org/demo",
            is_fork=event == "fork",
            state="started",
            source="poll",
            run_id=run.id,
        )
    if event == "fork":
        assert not w._claim_next([])
        assert w._claim_next(["slot-0"])["id"] == run.id
        return
    if event == "rerun":
        setup.db.set_run_commit_sha(run.id, sha)
        setup.db.upsert_step_log(
            run.id,
            job_id="checks",
            job_name="Checks",
            step_id="test",
            step_name="Test",
            status="failed",
            exit_code=1,
            append_text="failed\n",
        )
        setup.db.finish_run(run.id, status="failed", exit_code=1)
        run = setup.service.rerun_failed_jobs(ADMIN_PRINCIPAL, run.id).runs[0]

    await w.execute_claimed_run(w._claim_next([]))
    assert setup.db.get_run(run.id)["status"] == "passed"
    assert provider.argv[provider.argv.index("--eventpath") + 1] == "/opt/konro/event.json"
    if pushed:
        assert provider.event["after"] == sha
        assert provider.event["ref"] == "refs/heads/feature"
    else:
        assert provider.event["pull_request"]["head"]["sha"] == sha
        assert provider.event["number"] == 123
    if event == "rerun":
        assert provider.argv[provider.argv.index("-j") + 1] == "checks"


@pytest.mark.parametrize("delay", [120, 0])
def test_installation_delay_drives_real_queue_with_busy_local_slot(
    test_settings, tmp_path, monkeypatch, delay
):
    from act_ci import installation
    from act_ci.db import Database

    cfg = replace(test_settings, overridden=test_settings.overridden - {installation.DELAY})
    db = Database(cfg.db_path)
    with db.connection(write=True) as conn:
        installation.change(conn, cfg, delay=delay)
    state = _build_state(cfg, tmp_path)
    w = state.worker
    with db.connection() as conn:
        row = next(r for r in installation.preview(conn, w.settings) if r["name"] == installation.DELAY)
    assert row["effective"] == delay
    start = freeze_db_clock(monkeypatch, datetime(2026, 6, 15, 12, 0, tzinfo=UTC))
    local, waiting = enqueue(state), enqueue(state)
    assert w._claim_next(["slot-0"])["id"] == local
    remote = w._claim_next([])
    if delay == 0:
        assert (remote["id"], remote["assigned_slot"]) == (waiting, "overflow-0")
    else:
        assert remote is None
        freeze_db_clock(monkeypatch, start + timedelta(seconds=30))
        assert w._claim_next([]) is None
        db.release_run_reservation(local)
        assert w._claim_next(["slot-0"])["id"] == waiting


@pytest.mark.parametrize("selected", [".github/workflows/ci.yml", ".github/workflows/missing.yml"])
async def test_selected_push_uses_the_same_entry_before_remote_transfer(setup, tmp_path, selected):
    worker = setup.worker
    provider = worker.pool.provider
    provider.result = 0
    commit = await git(tmp_path / "source", "rev-parse", "HEAD")
    run_id = setup.service.trigger_run(
        ADMIN_PRINCIPAL,
        TriggerRunRequest(repo="demo", ref=commit, event="push", workflow=selected, reuse=False),
        push_branch="main", push_default_branch="main",
    ).id
    await worker.execute_claimed_run(worker._claim_next([]))
    run = setup.db.get_run(run_id)
    if "missing" in selected:
        assert run["status"] == "failed" and selected in run["error_message"]
        assert not hasattr(provider, "argv") and not provider.live
    else:
        assert run["status"] == "passed", run["error_message"]
        assert provider.argv.count("-W") == 1
        assert provider.argv[provider.argv.index("-W") + 1] == selected
        assert "-j" not in provider.argv
