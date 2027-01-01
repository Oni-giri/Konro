"""End-to-end worker, pool, cleanup and queue-status tests with two fake accounts."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import sqlite3
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from act_ci import db as db_mod
from act_ci import overflow, overflow_budget
from act_ci import runner as runner_mod
from act_ci.app import create_app
from act_ci.db import Database
from act_ci.models import TriggerRunRequest
from act_ci.overflow import BootFailed, LocalOnly, NotProvisioned, Pool, build_providers
from act_ci.overflow_budget import (
    budget_snapshot,
    get_run_lease_summary,
    query_active_machines,
    query_month_ledger,
    reserve,
)
from act_ci.overflow_config import LEGACY_PROFILE_ID, Overflow, OverflowProfile
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture
from tests.test_overflow import FakeProvider

PRIMARY_SECRET = "SYNTHETIC_PRIMARY_KEY_7f6e5d"
BACKUP_SECRET = "SYNTHETIC_BACKUP_KEY_4c3b2a"
FIXED_MID_MONTH = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)


class _FakeClock:
    """Deterministic UTC wall clock shared across db, runner, overflow and budget calls."""

    def __init__(self, initial: datetime) -> None:
        self.ts = initial.astimezone(UTC).timestamp()

    @property
    def dt(self) -> datetime:
        return datetime.fromtimestamp(self.ts, tz=UTC)

    def advance(self, seconds: float) -> datetime:
        self.ts += seconds
        return self.dt

    def set(self, dt: datetime) -> None:
        self.ts = dt.astimezone(UTC).timestamp()

    def iso(self) -> str:
        return self.dt.strftime("%Y-%m-%dT%H:%M:%S.%fZ")

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
        clock = self

        class _FrozenDatetime(datetime):
            @classmethod
            def now(cls, tz=None):
                return clock.dt if tz is None else clock.dt.astimezone(tz)

        monkeypatch.setattr(overflow, "time", SimpleNamespace(time=lambda: clock.ts))
        monkeypatch.setattr(db_mod, "utc_now_iso", clock.iso)
        monkeypatch.setattr(
            Database,
            "_normalize_utc_dt",
            staticmethod(
                lambda dt: clock.dt
                if dt is None
                else (dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC))
            ),
        )
        monkeypatch.setattr(runner_mod, "datetime", _FrozenDatetime)
        monkeypatch.setattr(overflow_budget, "datetime", _FrozenDatetime)
        return self


class AccountFakeProvider(FakeProvider):
    """FakeProvider with call tracking, shared-project support and custom outcomes."""

    def __init__(
        self,
        *,
        machine_id: str = "box-1",
        live: dict[str, dict[str, str]] | None = None,
    ) -> None:
        super().__init__()
        self.id = machine_id
        self.live = live if live is not None else {}
        self.create_calls = 0
        self.lifetimes: list[int] = []
        self.create_error: BaseException | None = None
        self.error_before_begin = False
        self.leave_live_on_error = False
        self.closed = False

    async def create(self, labels, begin):
        self.create_calls += 1
        if self.create_error is not None and self.error_before_begin:
            raise self.create_error
        life = begin()
        self.lifetimes.append(life)
        if self.create_error is not None:
            if self.leave_live_on_error:
                self.live[self.id] = labels
            raise self.create_error
        self.live[self.id] = labels
        return self

    async def close(self):
        self.closed = True


def _two_profile_config(
    *,
    primary_repos: tuple[str, ...] = ("*",),
    backup_repos: tuple[str, ...] = ("*",),
    primary_max_machines: int | None = 1,
    backup_max_machines: int | None = 1,
    global_max_machines: int | None = 2,
    global_max_usd_micros: int | None = 500_000,
    primary_max_usd_micros: int | None = 200_000,
    backup_max_usd_micros: int | None = 500_000,
    primary_cpus: int = 4,
    primary_ram_mb: int = 8192,
    backup_cpus: int = 4,
    backup_ram_mb: int = 8192,
    after_seconds: int = 0,
) -> Overflow:
    p1 = OverflowProfile(
        id="primary",
        api_key=PRIMARY_SECRET,
        cpus=primary_cpus,
        ram_mb=primary_ram_mb,
        max_machines=primary_max_machines,
        max_usd_micros=primary_max_usd_micros,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=primary_repos,
    )
    p2 = OverflowProfile(
        id="backup",
        api_key=BACKUP_SECRET,
        cpus=backup_cpus,
        ram_mb=backup_ram_mb,
        max_machines=backup_max_machines,
        max_usd_micros=backup_max_usd_micros,
        usd_per_hour_micros=800_000,
        usd_per_start_micros=50_000,
        repos=backup_repos,
    )
    return Overflow.from_profiles(
        (p1, p2),
        after_seconds=after_seconds,
        max_machines=global_max_machines,
        max_usd_micros=global_max_usd_micros,
    )


def _make_multi_setup(test_settings, tmp_path, cfg: Overflow):
    full_cfg = replace(
        test_settings,
        overflow=cfg,
        act_binary="/bin/true",
        allow_dind_jobs=True,
    )
    state = create_app(full_cfg).state
    providers = {
        p.id: AccountFakeProvider(machine_id=f"{p.id}-box") for p in cfg.effective_profiles
    }
    state.worker.pool = Pool(state.db, providers)
    repo_dir = tmp_path / "source"
    init_local_git_fixture(repo_dir)
    state.service.create_repo_admin(
        name="demo",
        git_url=str(repo_dir),
        credential_type="none",
        timeout_seconds=720,
        allow_dind=True,
        allow_overflow=True,
        secrets_dict={"DEMO": "sample-secret"},
    )
    return state, providers


def _enqueue(state, repo: str = "demo", **kwargs) -> str:
    return state.service.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo, ref="main", **kwargs)
    ).id


async def test_two_profile_worker_reassignment_on_not_provisioned_and_pricing_settlement(
    test_settings, tmp_path, monkeypatch, caplog
):
    clock = _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    w = state.worker
    p1, p2 = providers["primary"], providers["backup"]
    p1.create_error = NotProvisioned("capacity full")

    orig_delete = p2.delete

    async def timed_delete(mid: str) -> None:
        clock.advance(180.0)
        await orig_delete(mid)

    monkeypatch.setattr(p2, "delete", timed_delete)

    run_id = _enqueue(state)
    claimed = w._claim_next([])
    assert claimed is not None and claimed["overflow_profile_id"] == "primary"

    await w.execute_claimed_run(claimed)

    run = state.db.get_run(run_id)
    assert run["status"] == "passed"
    assert p1.create_calls == 1 and p2.create_calls == 1
    assert p1.deleted == [] and p2.deleted == ["backup-box"]
    assert not p1.live and not p2.live

    with state.db.connection() as conn:
        lease = conn.execute(
            "SELECT * FROM overflow_leases WHERE run_id = ?", (run_id,)
        ).fetchone()
        assert lease["profile_id"] == "backup"
        assert lease["machine"] == "backup-box"
        # Full timeout + setup + cleanup padding stayed in reserved_until at billable begin.
        assert lease["reserved_until"] - lease["requested"] == pytest.approx(900.0, abs=2.0, rel=0)
        summary = get_run_lease_summary(conn, run_id)
        assert summary is not None
        assert summary.profile_id == "backup"
        assert summary.duration_us == 180_000_000
        # 180s at $0.80/hr ($0.04) plus $0.05 start charge equals $0.09.
        assert summary.estimated_usd_micros == 90_000
        snap = budget_snapshot(conn, cfg, clock.dt)
        assert snap.profiles[0].usd.total == 0
        assert snap.profiles[1].usd.settled == 90_000

    # Synthetic credentials never appear in bundle, secrets, argv, repr or logs.
    joined = f"{cfg!r} {p2.secrets!r} {p2.argv!r} {caplog.text}"
    assert PRIMARY_SECRET not in joined and BACKUP_SECRET not in joined


@pytest.mark.parametrize("block_kind", ["repo", "paused", "budget", "size"])
async def test_definitive_refusal_respects_backup_policy_pause_budget_and_size(
    test_settings, tmp_path, monkeypatch, block_kind
):
    _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = _two_profile_config(
        backup_repos=("other",) if block_kind == "repo" else ("*",),
        backup_max_usd_micros=50_000 if block_kind == "budget" else 500_000,
        backup_ram_mb=1024 if block_kind == "size" else 8192,
    )
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    w = state.worker
    p1, p2 = providers["primary"], providers["backup"]
    p1.create_error = NotProvisioned("denied")
    if block_kind == "paused":
        state.db.set_overflow_paused(paused=True, profile_id="backup")

    run_id = _enqueue(state, ram_mb=2048 if block_kind == "size" else None)
    claimed = w._claim_next([])
    assert claimed is not None and claimed["overflow_profile_id"] == "primary"

    await w.execute_claimed_run(claimed)

    assert p1.create_calls == 1 and p2.create_calls == 0
    assert state.db.get_run(run_id)["status"] == "queued"
    with state.db.connection() as conn:
        summary = get_run_lease_summary(conn, run_id)
        assert summary is not None and summary.state == "released"
        assert summary.estimated_usd_micros == 0
    assert w._claim_next(["slot-0"])["id"] == run_id


@pytest.mark.parametrize("failure_mode", ["ambiguous_error", "ambiguous_lost_live", "boot_failed"])
async def test_ambiguous_create_and_boot_failed_never_retry_backup_and_reconcile(
    test_settings, tmp_path, monkeypatch, failure_mode
):
    clock = _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    w = state.worker
    p1, p2 = providers["primary"], providers["backup"]

    if failure_mode == "boot_failed":
        p1.create_error = BootFailed("primary-box")
        p1.leave_live_on_error = True
    elif failure_mode == "ambiguous_lost_live":
        p1.create_error = ConnectionError("lost response")
        p1.leave_live_on_error = True
    else:
        p1.create_error = ConnectionError("timeout")

    run_id = _enqueue(state)
    claimed = w._claim_next([])
    assert claimed is not None and claimed["overflow_profile_id"] == "primary"

    await w.execute_claimed_run(claimed)

    assert p1.create_calls == 1 and p2.create_calls == 0
    assert state.db.get_run(run_id)["status"] == "queued"

    with state.db.connection() as conn:
        before = get_run_lease_summary(conn, run_id, now=clock.dt)
        assert before is not None and before.profile_id == "primary"
        if failure_mode == "boot_failed":
            assert before.state == "settled" and before.machine == "primary-box"
            assert p1.deleted == ["primary-box"]
            return
        assert before.state == "pending" and before.usage_pending
        assert before.estimated_usd_micros is not None and before.estimated_usd_micros > 0

    # Advance past SETUP_SECONDS and sweep.
    clock.advance(180.0)
    await w.pool.sweep()

    with state.db.connection() as conn:
        after = get_run_lease_summary(conn, run_id, now=clock.dt)
        assert after is not None and after.state == "settled"
        assert after.duration_us == 180_000_000
        # 180s at $0.40/hr ($0.02) plus $0.02 start fee equals $0.04.
        assert after.estimated_usd_micros == 40_000
        if failure_mode == "ambiguous_lost_live":
            assert after.machine == "primary-box"
            assert p1.deleted == ["primary-box"]
        else:
            assert after.machine is None
            assert p1.deleted == []


async def test_shared_account_and_overlapping_machine_id_isolation_including_legacy(
    test_settings, tmp_path, monkeypatch
):
    _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    shared_live: dict[str, dict[str, str]] = {}
    p_legacy = OverflowProfile(id=LEGACY_PROFILE_ID, api_key=PRIMARY_SECRET, repos=("*",))
    p_backup = OverflowProfile(id="backup", api_key=BACKUP_SECRET, repos=("*",))
    cfg = Overflow.from_profiles((p_legacy, p_backup), after_seconds=0, max_machines=2)
    state, _ = _make_multi_setup(test_settings, tmp_path, cfg)

    legacy_client = AccountFakeProvider(machine_id="legacy-1", live=shared_live)
    backup_client = AccountFakeProvider(machine_id="backup-1", live=shared_live)
    pool = Pool(state.db, {LEGACY_PROFILE_ID: legacy_client, "backup": backup_client})
    state.worker.pool = pool

    assert pool.owner_for(LEGACY_PROFILE_ID) == pool.owner
    assert pool.owner_for("backup") != pool.owner

    shared_live["legacy-orphan"] = {"konro": pool.owner, "run": "old-legacy"}
    shared_live["backup-active"] = {"konro": pool.owner_for("backup"), "run": "run-active"}
    shared_live["backup-orphan"] = {"konro": pool.owner_for("backup"), "run": "old-backup"}
    pool.active["run-active"] = "backup"

    # Sweeping the legacy profile never touches backup machines in the same project.
    await pool._sweep_profile(LEGACY_PROFILE_ID, legacy_client, accounting_ready=True)
    assert legacy_client.deleted == ["legacy-orphan"]
    assert set(shared_live) == {"backup-active", "backup-orphan"}

    # Sweeping backup deletes only the backup orphan and keeps the active backup machine.
    await pool._sweep_profile("backup", backup_client, accounting_ready=True)
    assert backup_client.deleted == ["backup-orphan"]
    assert set(shared_live) == {"backup-active"}

    # Overlapping machine IDs across two separate accounts stay completely isolated.
    acc1 = AccountFakeProvider(machine_id="same-id")
    acc2 = AccountFakeProvider(machine_id="same-id")
    acc2.result = "hang"
    state.worker.pool = Pool(state.db, {LEGACY_PROFILE_ID: acc1, "backup": acc2})
    cfg_sep = Overflow.from_profiles(
        (
            OverflowProfile(id=LEGACY_PROFILE_ID, api_key=PRIMARY_SECRET, max_machines=1, repos=("*",)),
            OverflowProfile(id="backup", api_key=BACKUP_SECRET, max_machines=1, repos=("*",)),
        ),
        after_seconds=0,
        max_machines=2,
    )
    state.worker.settings = replace(state.worker.settings, overflow=cfg_sep)

    r1 = _enqueue(state)
    r2 = _enqueue(state)
    c1 = state.worker._claim_next([])
    c2 = state.worker._claim_next([])
    assert c1["overflow_profile_id"] == LEGACY_PROFILE_ID
    assert c2["overflow_profile_id"] == "backup"

    t2 = asyncio.create_task(state.worker.execute_claimed_run(c2))
    await asyncio.wait_for(acc2.ready.wait(), 5)
    assert "same-id" in acc2.live

    await state.worker.execute_claimed_run(c1)
    assert state.db.get_run(r1)["status"] == "passed"
    assert acc1.deleted == ["same-id"] and not acc1.live
    assert "same-id" in acc2.live and acc2.deleted == []

    state.worker.slots[2].cancel_event.set()
    await asyncio.wait_for(t2, 5)
    assert state.db.get_run(r2)["status"] == "cancelled"
    assert acc2.deleted == ["same-id"] and not acc2.live


async def test_paused_profile_overrun_settlement_and_zero_slot_cleanup(
    test_settings, tmp_path, monkeypatch
):
    clock = _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = _two_profile_config(primary_max_machines=1, backup_max_machines=1)
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    w = state.worker
    p1 = providers["primary"]

    orig_delete = p1.delete
    fail_delete = True

    async def flaky_delete(mid: str) -> None:
        if fail_delete:
            raise ConnectionError("temporary delete error")
        await orig_delete(mid)

    monkeypatch.setattr(p1, "delete", flaky_delete)

    r1 = _enqueue(state)
    c1 = w._claim_next([])
    assert c1 is not None and c1["overflow_profile_id"] == "primary"
    await w.execute_claimed_run(c1)
    assert state.db.get_run(r1)["status"] == "passed"
    assert "primary-box" in p1.live

    # Pause primary while its failed deletion is still pending.
    state.db.set_overflow_paused(paused=True, profile_id="primary")

    # A new run skips paused primary and selects backup.
    r2 = _enqueue(state)
    c2 = w._claim_next([])
    assert c2 is not None and c2["overflow_profile_id"] == "backup"
    assert c2["id"] == r2
    await w.execute_claimed_run(c2)
    assert state.db.get_run(r2)["status"] == "passed"

    # Global pause blocks all new claims.
    state.db.set_overflow_paused(paused=True)
    _enqueue(state)
    assert w._claim_next([]) is None

    # Deletion finally succeeds AFTER reserved_until (overrun of 1080s on a 900s reservation).
    fail_delete = False
    clock.advance(1080.0)
    await w.pool.sweep()
    assert not p1.live and p1.deleted == ["primary-box"]

    # Repeat sweep must not alter the settled timestamp or double-refund.
    clock.advance(300.0)
    await w.pool.sweep()
    with state.db.connection() as conn:
        summary = get_run_lease_summary(conn, r1, now=clock.dt)
        assert summary is not None and summary.state == "settled"
        assert summary.duration_us == 1_080_000_000
        assert summary.overrun is True
        # 1080s at $0.40/hr ($0.12) plus $0.02 start fee equals $0.14.
        assert summary.estimated_usd_micros == 140_000

    # Zero global slots still starts cleanup_loop and sweeps configured profiles.
    zero_cfg = _two_profile_config(global_max_machines=0)
    zero_settings = replace(
        test_settings,
        data_dir=tmp_path / "zero-data",
        overflow=zero_cfg,
        act_binary="/bin/true",
    )
    zero_state = create_app(zero_settings).state
    zw = zero_state.worker
    assert not any(st.slot.remote for st in zw.slots)
    created_clients: dict[str, AccountFakeProvider] = {}

    def fake_factory(profile: OverflowProfile) -> AccountFakeProvider:
        client = AccountFakeProvider(machine_id=f"{profile.id}-orphan")
        created_clients[profile.id] = client
        return client

    monkeypatch.setattr(overflow, "create_provider", fake_factory)
    monkeypatch.setattr(zw, "_cleanup_and_reset_slot", AsyncMock(return_value=True))
    await zw.start()
    try:
        assert zw.pool is not None
        assert set(created_clients) == {"primary", "backup"}
        created_clients["primary"].live["orphan-p"] = {
            "konro": zw.pool.owner_for("primary"),
            "run": "old-p",
        }
        created_clients["backup"].live["orphan-b"] = {
            "konro": zw.pool.owner_for("backup"),
            "run": "old-b",
        }
        await zw.pool.sweep()
        assert created_clients["primary"].deleted == ["orphan-p"]
        assert created_clients["backup"].deleted == ["orphan-b"]
    finally:
        await zw.stop()
    assert all(client.closed for client in created_clients.values())


async def test_begin_pause_reassignment_revoke_before_upload_and_late_cancel(
    test_settings, tmp_path, monkeypatch
):
    _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    w = state.worker
    p1, p2 = providers["primary"], providers["backup"]

    # 1. Primary paused between claim and begin reassigns atomically to backup.
    r1 = _enqueue(state)
    c1 = w._claim_next([])
    assert c1 is not None and c1["overflow_profile_id"] == "primary"
    state.db.set_overflow_paused(paused=True, profile_id="primary")
    await w.execute_claimed_run(c1)
    assert state.db.get_run(r1)["status"] == "passed"
    assert p1.create_calls == 1 and p1.lifetimes == []  # begin refused before provider create
    assert p2.create_calls == 1 and p2.deleted == ["backup-box"]

    # Resume primary for subsequent scenarios.
    state.db.set_overflow_paused(paused=False, profile_id="primary")

    # 2. Cancellation arriving during primary NotProvisioned prevents trying backup.
    p1.create_error = NotProvisioned("full")
    r2 = _enqueue(state)
    c2 = w._claim_next([])
    assert c2 is not None and c2["overflow_profile_id"] == "primary"
    orig_p1_create = p1.create

    async def cancel_on_primary(labels, begin):
        state.db.request_cancel_run(r2)
        return await orig_p1_create(labels, begin)

    monkeypatch.setattr(p1, "create", cancel_on_primary)
    await w.execute_claimed_run(c2)
    assert state.db.get_run(r2)["status"] == "cancelled"
    assert p2.create_calls == 1  # unchanged from run 1
    with state.db.connection() as conn:
        assert get_run_lease_summary(conn, r2).state == "released"

    # 3. Repo revoked during backup wait_ready blocks bundle transfer and deletes backup box.
    monkeypatch.setattr(p1, "create", orig_p1_create)
    r3 = _enqueue(state)
    c3 = w._claim_next([])
    assert c3 is not None and c3["overflow_profile_id"] == "primary"

    orig_wait_ready = p2.wait_ready

    async def revoke_during_ready():
        with state.db.connection(write=True) as conn:
            conn.execute("UPDATE repos SET allow_overflow = 0")

    monkeypatch.setattr(p2, "wait_ready", revoke_during_ready)
    del p2.files
    await w.execute_claimed_run(c3)
    assert state.db.get_run(r3)["status"] == "queued"
    assert not hasattr(p2, "files")
    assert p2.deleted == ["backup-box", "backup-box"]

    # 4. Late cancellation during backup execution deletes backup box and never requeues.
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET allow_overflow = 1")
    monkeypatch.setattr(p2, "wait_ready", orig_wait_ready)
    p2.result = "hang"
    p2.ready.clear()
    r4 = _enqueue(state)
    c4 = w._claim_next([])
    assert c4 is not None and c4["overflow_profile_id"] == "primary"
    task = asyncio.create_task(w.execute_claimed_run(c4))
    await asyncio.wait_for(p2.ready.wait(), 5)
    state.db.request_cancel_run(r4)
    await asyncio.wait_for(task, 5)
    assert state.db.get_run(r4)["status"] == "cancelled"
    assert not p2.live and p2.deleted == ["backup-box", "backup-box", "backup-box"]


async def test_partial_startup_and_pool_close_hygiene_and_daytona_profile(
    test_settings, tmp_path, monkeypatch, caplog
):
    from act_ci import daytona_provider as adapter

    cfg = _two_profile_config()
    opened: list[AccountFakeProvider] = []

    def failing_factory(profile: OverflowProfile) -> AccountFakeProvider:
        if profile.id == "backup":
            raise RuntimeError(f"boom {BACKUP_SECRET}")
        client = AccountFakeProvider()
        opened.append(client)
        return client

    with pytest.raises(RuntimeError):
        await build_providers(cfg, factory=failing_factory)
    assert len(opened) == 1 and opened[0].closed is True

    # Pool.close closes every remaining provider even when the first raises.
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    p1, p2 = providers["primary"], providers["backup"]
    monkeypatch.setattr(
        p1, "close", AsyncMock(side_effect=RuntimeError(f"close failed {PRIMARY_SECRET}"))
    )
    await state.worker.pool.close()
    assert p2.closed is True
    assert PRIMARY_SECRET not in caplog.text and BACKUP_SECRET not in caplog.text

    # DaytonaProvider builds cleanly from OverflowProfile without exposing api_key.
    api = AsyncMock()
    monkeypatch.setattr(adapter, "AsyncDaytona", lambda config: api)
    profile = cfg.effective_profiles[0]
    daytona_client = adapter.DaytonaProvider(profile)
    assert PRIMARY_SECRET not in repr(daytona_client)
    assert PRIMARY_SECRET not in repr(profile)


async def test_claim_and_status_avoid_monthly_ledger_scans_on_empty_and_local_queues(
    test_settings, tmp_path, monkeypatch
):
    _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = _two_profile_config(after_seconds=0)
    state, _ = _make_multi_setup(test_settings, tmp_path, cfg)
    w = state.worker
    w._worker_task = asyncio.current_task()

    repo_local = tmp_path / "local-only"
    init_local_git_fixture(repo_local)
    state.service.create_repo_admin(
        name="local-only",
        git_url=str(repo_local),
        credential_type="none",
        allow_overflow=False,
    )

    ledger_calls = 0
    orig_query = overflow_budget.query_month_ledger

    def counted_query(*args, **kwargs):
        nonlocal ledger_calls
        ledger_calls += 1
        return orig_query(*args, **kwargs)

    monkeypatch.setattr(overflow_budget, "query_month_ledger", counted_query)

    # 1. Empty queue makes zero monthly ledger lookups on claim.
    assert w._claim_next([]) is None
    assert ledger_calls == 0

    # 2. Local-only queued runs make zero monthly ledger lookups on claim and explain.
    local_runs = [_enqueue(state, repo="local-only") for _ in range(4)]
    assert w._claim_next([]) is None
    assert ledger_calls == 0
    reasons_local = state.db.explain_queued_runs(
        healthy_slots=[],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        remote=cfg,
    )
    assert ledger_calls == 0
    assert all(reasons_local[rid] == "No free slot" for rid in local_runs)

    # 3. Multiple overflow-eligible runs do at most one monthly ledger lookup in explain.
    state.db.set_overflow_paused(paused=True)
    remote_runs = [_enqueue(state, repo="demo") for _ in range(5)]
    reasons_paused = state.db.explain_queued_runs(
        healthy_slots=[],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        remote=cfg,
    )
    assert ledger_calls == 0  # Global pause returns before querying monthly ledger!
    assert all("paused" in reasons_paused[rid] for rid in remote_runs)

    # Unpause and tighten USD cap so the monthly ledger is needed, still only 1 query for 5 runs.
    state.db.set_overflow_paused(paused=False)
    tight_cfg = _two_profile_config(
        global_max_usd_micros=50_000,
        primary_max_usd_micros=50_000,
        backup_max_usd_micros=50_000,
    )
    reasons_usd = state.db.explain_queued_runs(
        healthy_slots=[],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        remote=tight_cfg,
    )
    assert ledger_calls == 1
    assert all("USD budget" in reasons_usd[rid] for rid in remote_runs)

    # 4. slot_statuses queries the monthly ledger once across all idle remote slots.
    ledger_calls = 0
    w.settings = replace(w.settings, overflow=tight_cfg)
    statuses = w.slot_statuses()
    assert ledger_calls == 1
    assert [s["state"] for s in statuses[1:]] == ["ready", "unavailable"]

    # Pause status reflects in slot_statuses without querying monthly ledger.
    ledger_calls = 0
    state.db.set_overflow_paused(paused=True)
    paused_statuses = w.slot_statuses()
    assert ledger_calls == 0
    assert all(s["state"] == "unavailable" and "paused" in s["detail"] for s in paused_statuses[1:])

    # 5. Claim scanning multiple overflow-eligible runs queries the monthly ledger once.
    state.db.set_overflow_paused(paused=False)
    w.settings = replace(w.settings, overflow=cfg)
    ledger_calls = 0
    oversized = [_enqueue(state, repo="demo", ram_mb=32768) for _ in range(4)]
    assert len(oversized) == 4
    claimed = w._claim_next([])
    assert claimed is not None and claimed["id"] in remote_runs
    assert ledger_calls == 1


@pytest.mark.parametrize("known_machine_id", [True, False])
async def test_overrun_observed_alive_survives_failed_delete_restart_and_disappearance(
    test_settings, tmp_path, monkeypatch, known_machine_id
):
    """Machine observed alive past reserved_until keeps active slot and overrun cost floor."""
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    clock = _FakeClock(t0).install(monkeypatch)
    cfg = _two_profile_config(
        primary_max_machines=1,
        backup_max_machines=0,
        global_max_machines=1,
        primary_max_usd_micros=220_000,  # Exactly $0.22 (1800s at $0.40/h + $0.02/start)
        global_max_usd_micros=220_000,
    )
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    p1 = providers["primary"]

    run_id = _enqueue(state)
    _enqueue(state)
    profile = cfg.effective_profiles[0]
    with state.db.connection(write=True) as conn:
        reserve(conn, run_id, t0, 720, profile=profile)
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = ? WHERE run_id = ?",
            (t0.timestamp(), "box-overrun" if known_machine_id else None, run_id),
        )

    # At t0+1800 the machine is listed with exact owner and run ID, but delete fails.
    dt_1800 = t0 + timedelta(seconds=1800)
    clock.set(dt_1800)
    p1.live["box-overrun"] = {"konro": state.worker.pool.owner_for("primary"), "run": run_id}

    async def fail_delete(mid: str) -> None:
        raise ConnectionError("delete failed")

    monkeypatch.setattr(p1, "delete", fail_delete)
    await state.worker.pool.sweep()

    with state.db.connection() as conn:
        row = conn.execute(
            "SELECT machine, last_seen, finished, reserved_until FROM overflow_leases WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        assert row["machine"] == "box-overrun"
        assert row["last_seen"] == dt_1800.timestamp()
        assert row["finished"] is None
        assert row["reserved_until"] == t0.timestamp() + 900.0
        total_active, by_prof = query_active_machines(conn, dt_1800)
        assert total_active == 1 and by_prof == {"primary": 1}
        summary = get_run_lease_summary(conn, run_id, now=dt_1800)
        assert summary is not None and summary.state == "pending" and summary.overrun
        assert summary.reserved_minutes == pytest.approx(15.0)
        assert summary.duration_us == 1_800_000_000
        assert summary.estimated_usd_micros == 220_000
        ledger = query_month_ledger(conn, 2026, 12, dt_1800)
        assert ledger.held_usd_micros == 220_000

    # Active capacity is held, blocking another rental even for lost-create after reserved_until.
    assert state.worker._claim_next([]) is None

    # Simulate a full restart by reopening Database and building a new Pool.
    reopened_db = Database(state.db.db_path)
    restarted_pool = Pool(reopened_db, {"primary": p1, "backup": providers["backup"]})
    with reopened_db.connection() as conn:
        total_active, _ = query_active_machines(conn, dt_1800)
        assert total_active == 1
        # Even without passing now, last_seen preserves the $0.22 overrun floor.
        restart_summary = get_run_lease_summary(conn, run_id)
        assert restart_summary is not None
        assert restart_summary.duration_us == 1_800_000_000
        assert restart_summary.estimated_usd_micros == 220_000

    # At t0+1900 the machine has disappeared (empty complete listing).
    p1.live.clear()
    dt_1900 = t0 + timedelta(seconds=1900)
    clock.set(dt_1900)
    await restarted_pool.sweep()

    with reopened_db.connection() as conn:
        settled = get_run_lease_summary(conn, run_id, now=dt_1900)
        assert settled is not None and settled.state == "settled"
        assert settled.machine == "box-overrun"
        assert settled.finished == t0.timestamp() + 1800.0
        assert settled.reserved_minutes == pytest.approx(15.0)
        assert settled.duration_us == 1_800_000_000
        assert settled.estimated_usd_micros == 220_000
        assert settled.overrun is True
        total_active, _ = query_active_machines(conn, dt_1900)
        assert total_active == 0
        snap = budget_snapshot(conn, cfg, dt_1900)
        assert snap.usd.settled == 220_000 and snap.usd.remaining == 0

    # Subsequent sweep is idempotent and the filled $0.22 cap continues to block new claims.
    dt_2100 = t0 + timedelta(seconds=2100)
    clock.set(dt_2100)
    await restarted_pool.sweep()
    with reopened_db.connection() as conn:
        again = get_run_lease_summary(conn, run_id, now=dt_2100)
        assert again is not None and again.finished == t0.timestamp() + 1800.0
        assert again.estimated_usd_micros == 220_000
    assert (
        reopened_db.claim_next_run(
            healthy_slots=["overflow-0"],
            ram_budget_mb=None,
            cpu_budget=None,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
            now_dt=dt_2100,
            remote=cfg,
        )
        is None
    )


async def test_sweep_overrun_utc_rollover_label_isolation_partial_list_and_confirmed_delete(
    test_settings, tmp_path, monkeypatch
):
    """Cover UTC rollover overrun, sibling/cross-profile/settled isolation, partial listing and confirmed delete."""
    t0 = datetime(2026, 12, 31, 23, 40, 0, tzinfo=UTC)
    clock = _FakeClock(t0).install(monkeypatch)
    cfg = _two_profile_config(
        primary_max_machines=2,
        backup_max_machines=2,
        global_max_machines=4,
        primary_max_usd_micros=None,
        backup_max_usd_micros=None,
        global_max_usd_micros=66_667,  # Matches January portion of the rollover overrun
    )
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool
    p1, p2 = providers["primary"], providers["backup"]
    prof1 = cfg.effective_profiles[0]

    # 1. Lease wholly inside December originally (23:40 to 23:55), overruns into January.
    r_roll = _enqueue(state)
    r_known = _enqueue(state)
    r_settled = _enqueue(state)
    r_unreq = _enqueue(state)
    r_confirmed = _enqueue(state)
    with state.db.connection(write=True) as conn:
        for rid in (r_roll, r_known, r_settled, r_unreq, r_confirmed):
            reserve(conn, rid, t0, 720, profile=prof1)
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = NULL WHERE run_id = ?",
            (t0.timestamp(), r_roll),
        )
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'real-box' WHERE run_id = ?",
            (t0.timestamp(), r_known),
        )
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'done-box', finished = ? WHERE run_id = ?",
            (t0.timestamp(), t0.timestamp() + 180.0, r_settled),
        )
        # r_unreq stays requested = NULL, machine = NULL
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'conf-box' WHERE run_id = ?",
            (t0.timestamp(), r_confirmed),
        )

    # At 2027-01-01 00:10:00 UTC (t0+1800), list machines with delete failing for r_roll and r_confirmed.
    t_jan_10 = t0 + timedelta(seconds=1800)
    clock.set(t_jan_10)
    owner1 = pool.owner_for("primary")
    owner2 = pool.owner_for("backup")
    p1.live["roll-box"] = {"konro": owner1, "run": r_roll}
    p1.live["sibling-box"] = {"konro": owner1, "run": r_known}  # Wrong machine ID for r_known
    p1.live["done-box"] = {"konro": owner1, "run": r_settled}  # Already settled lease
    p1.live["forged-unreq"] = {"konro": owner1, "run": r_unreq}  # Unrequested lease
    p1.live["conf-box"] = {"konro": owner1, "run": r_confirmed}
    p2.live["cross-box"] = {"konro": owner2, "run": r_known}  # Wrong profile for r_known

    orig_p1_delete = p1.delete

    async def selective_delete(mid: str) -> None:
        if mid in {"roll-box", "conf-box"}:
            raise ConnectionError("delete failed")
        await orig_p1_delete(mid)

    monkeypatch.setattr(p1, "delete", selective_delete)
    await pool.sweep()

    # Sibling, settled, forged-unreq and cross-profile machines were deleted without corrupting leases.
    assert "sibling-box" in p1.deleted
    assert "done-box" in p1.deleted
    assert "forged-unreq" in p1.deleted
    assert "cross-box" in p2.deleted
    with state.db.connection() as conn:
        # r_known must stay open with its real machine ID and no last_seen from sibling/cross-profile.
        row_known = conn.execute(
            "SELECT machine, last_seen, finished FROM overflow_leases WHERE run_id = ?", (r_known,)
        ).fetchone()
        assert row_known["machine"] == "real-box"
        assert row_known["last_seen"] is None
        assert row_known["finished"] is None
        # r_settled must remain settled at its original t0+180 timestamp.
        row_settled = conn.execute(
            "SELECT finished, last_seen FROM overflow_leases WHERE run_id = ?", (r_settled,)
        ).fetchone()
        assert row_settled["finished"] == t0.timestamp() + 180.0
        assert row_settled["last_seen"] is None
        # r_unreq must NOT attach forged-unreq or last_seen.
        row_unreq = conn.execute(
            "SELECT machine, last_seen, requested FROM overflow_leases WHERE run_id = ?",
            (r_unreq,),
        ).fetchone()
        assert row_unreq["machine"] is None and row_unreq["last_seen"] is None
        assert row_unreq["requested"] is None
        # r_roll has machine='roll-box', last_seen=t_jan_10, and spans Dec (1200s) + Jan (600s).
        dec_l = query_month_ledger(conn, 2026, 12, t_jan_10)
        jan_l = query_month_ledger(conn, 2027, 1, t_jan_10)
        roll_sum = get_run_lease_summary(conn, r_roll, now=t_jan_10)
        assert roll_sum is not None and roll_sum.machine == "roll-box"
        assert [(m.year, m.month, m.duration_us, m.total_usd_micros) for m in roll_sum.months] == [
            (2026, 12, 1_200_000_000, 153_334),
            (2027, 1, 600_000_000, 66_667),
        ]
        assert jan_l.held_usd_micros >= 66_667 and dec_l.held_usd_micros >= 153_334

    # Incomplete listing must NOT trigger absence reconciliation for r_roll.
    p1.live.pop("roll-box")
    t_jan_11 = t0 + timedelta(seconds=1900)
    clock.set(t_jan_11)
    orig_machines = p1.machines

    async def partial_machines(owner: str):
        yield "conf-box", r_confirmed
        raise ConnectionError("listing truncated")

    monkeypatch.setattr(p1, "machines", partial_machines)
    await pool.sweep()
    with state.db.connection() as conn:
        assert (
            conn.execute(
                "SELECT finished FROM overflow_leases WHERE run_id = ?", (r_roll,)
            ).fetchone()["finished"]
            is None
        )

    # Restore complete listing and working delete: r_roll disappears (settles at 1800s),
    # while r_confirmed is confirmed deleted at 1900s (retaining exact confirmed delete time).
    monkeypatch.setattr(p1, "machines", orig_machines)
    monkeypatch.setattr(p1, "delete", orig_p1_delete)
    await pool.sweep()

    with state.db.connection() as conn:
        roll_final = get_run_lease_summary(conn, r_roll, now=t_jan_11)
        conf_final = get_run_lease_summary(conn, r_confirmed, now=t_jan_11)
        assert roll_final is not None and roll_final.state == "settled"
        assert roll_final.duration_us == 1_800_000_000
        assert [(m.year, m.month, m.total_usd_micros) for m in roll_final.months] == [
            (2026, 12, 153_334),
            (2027, 1, 66_667),
        ]
        assert conf_final is not None and conf_final.state == "settled"
        assert conf_final.duration_us == 1_900_000_000
        assert conf_final.finished == t_jan_11.timestamp()
        # January cap of $0.066667 is exhausted by the settled rollover overrun.
        r_new = _enqueue(state)
        assert r_new
        assert (
            state.db.claim_next_run(
                healthy_slots=["overflow-0"],
                ram_budget_mb=None,
                cpu_budget=None,
                default_run_ram_mb=4096,
                default_run_cpus=2.0,
                max_skip_wait_seconds=900,
                now_dt=t_jan_11,
                remote=cfg,
            )
            is None
        )


async def test_profile_db_error_does_not_skip_cleanup_for_later_profiles(
    test_settings, tmp_path, monkeypatch
):
    """A SQLite failure while sweeping profile A must not block orphan deletion on profile B."""
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    clock = _FakeClock(t0 + timedelta(seconds=300)).install(monkeypatch)
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool
    p1, p2 = providers["primary"], providers["backup"]

    # Pending lease on primary ready for absence settlement, plus an orphan on backup.
    with state.db.connection(write=True) as conn:
        reserve(conn, "missing-primary", t0, 720, profile=cfg.effective_profiles[0])
        conn.execute(
            "UPDATE overflow_leases SET requested = ? WHERE run_id = 'missing-primary'",
            (t0.timestamp(),),
        )
    p2.live["orphan-b"] = {"konro": pool.owner_for("backup"), "run": "old-backup-run"}

    # Fail the second write connection (primary's settlement write after _flush_accounting).
    orig_conn = state.db.connection
    write_calls = 0

    @contextlib.contextmanager
    def flaky_conn(write: bool = False, *, snapshot: bool = False):
        nonlocal write_calls
        if write:
            write_calls += 1
            if write_calls == 2:
                raise sqlite3.OperationalError("database is locked")
        with orig_conn(write=write, snapshot=snapshot) as conn:
            yield conn

    monkeypatch.setattr(state.db, "connection", flaky_conn)
    await pool.sweep()

    # Profile B's orphan was still deleted in the exact same sweep.
    assert p2.deleted == ["orphan-b"]
    assert not p2.live
    assert pool._cleanup_needed.is_set()

    # Next sweep settles primary cleanly once DB recovers.
    monkeypatch.setattr(state.db, "connection", orig_conn)
    await pool.sweep()
    with state.db.connection() as conn:
        settled = get_run_lease_summary(conn, "missing-primary")
        assert settled is not None and settled.state == "settled"

    # Observation write failure on profile A still deletes A's orphan, sweeps B, and defers observation.
    with state.db.connection(write=True) as conn:
        reserve(conn, "obs-primary", t0, 720, profile=cfg.effective_profiles[0])
        conn.execute(
            "UPDATE overflow_leases SET requested = ? WHERE run_id = 'obs-primary'",
            (t0.timestamp(),),
        )
    clock.set(t0 + timedelta(seconds=1800))
    p1.live["obs-box"] = {"konro": pool.owner_for("primary"), "run": "obs-primary"}
    p2.live["orphan-b2"] = {"konro": pool.owner_for("backup"), "run": "old-backup-2"}

    async def fail_obs_delete(mid: str) -> None:
        raise ConnectionError("delete failed")

    monkeypatch.setattr(p1, "delete", fail_obs_delete)
    # Fail observation writes during this sweep, then verify B still deletes its orphan and
    # A's observation stays deferred until the next sweep.
    @contextlib.contextmanager
    def fail_after_first_write(write: bool = False, *, snapshot: bool = False):
        nonlocal write_calls
        if write:
            write_calls += 1
            if write_calls >= 2:
                raise sqlite3.OperationalError("database is locked")
        with orig_conn(write=write, snapshot=snapshot) as conn:
            yield conn

    write_calls = 0
    monkeypatch.setattr(state.db, "connection", fail_after_first_write)
    await pool.sweep()
    # Profile B's orphan was deleted even though DB writes failed during profile A and B.
    assert p2.deleted == ["orphan-b", "orphan-b2"]
    assert ("primary", "obs-primary", "obs-box") in pool._observed

    # Once DB recovers and obs-box disappears, deferred observation flushes before absence settlement.
    p1.live.clear()
    clock.set(t0 + timedelta(seconds=1900))
    monkeypatch.setattr(state.db, "connection", orig_conn)
    await pool.sweep()
    with state.db.connection() as conn:
        obs_settled = get_run_lease_summary(conn, "obs-primary")
        assert obs_settled is not None and obs_settled.state == "settled"
        assert obs_settled.machine == "obs-box"
        assert obs_settled.duration_us == 1_800_000_000
        assert obs_settled.estimated_usd_micros == 220_000


async def test_absent_profile_startup_warning_sanitization_and_db_resilience(
    test_settings, tmp_path, monkeypatch, caplog
):
    """Warn once per startup for unresolved open billable leases on absent profiles only."""
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    w = state.worker
    p1, p2 = providers["primary"], providers["backup"]
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)

    with state.db.connection(write=True) as conn:
        # 1. Open billable lease on removed profile -> MUST warn.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('absent-open', 'm-old', ?, ?, ?, NULL, 'retired-proj', 400000, 20000)
            """,
            (t0.timestamp(), t0.timestamp(), t0.timestamp() + 900.0),
        )
        # 2. Settled history on removed profile -> must NOT warn.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('absent-done', 'm-done', ?, ?, ?, ?, 'settled-only', 400000, 20000)
            """,
            (t0.timestamp(), t0.timestamp(), t0.timestamp() + 900.0, t0.timestamp() + 180.0),
        )
        # 3. Unrequested reservation on removed profile -> must NOT warn.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('absent-unreq', NULL, NULL, ?, ?, NULL, 'unreq-only', 400000, 20000)
            """,
            (t0.timestamp(), t0.timestamp() + 900.0),
        )
        # 4. Open billable lease on configured profile -> must NOT warn.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('active-primary', 'm-p1', ?, ?, ?, NULL, 'primary', 400000, 20000)
            """,
            (t0.timestamp(), t0.timestamp(), t0.timestamp() + 900.0),
        )
        # 5. Corrupted profile ID with synthetic secret marker -> sanitized in log.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('bad-id', 'm-bad', ?, ?, ?, NULL, ?, 400000, 20000)
            """,
            (
                t0.timestamp(),
                t0.timestamp(),
                t0.timestamp() + 900.0,
                f"SECRET {PRIMARY_SECRET}\nleak",
            ),
        )

    p1.live["orphan-p1"] = {"konro": w.pool.owner_for("primary"), "run": "old-p1"}
    w.pool.active["active-primary"] = "primary"
    monkeypatch.setattr(w, "_cleanup_and_reset_slot", AsyncMock(return_value=True))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await w.start()
        try:
            await w.pool.sweep()
        finally:
            w.pool.active.pop("active-primary", None)
            await w.stop()

    warnings = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING and "unconfigured profile" in rec.getMessage()
    ]
    assert len(warnings) == 2
    retired_msg = next(m for m in warnings if "retired-proj" in m)
    assert "matching API key" in retired_msg
    assert "repos set to []" in retired_msg
    assert "drain safely" in retired_msg
    assert any("<invalid-profile-id>" in m for m in warnings)
    joined = "\n".join(warnings)
    assert "settled-only" not in joined
    assert "unreq-only" not in joined
    assert "primary" not in joined
    assert PRIMARY_SECRET not in joined
    assert "m-old" not in joined and "m-bad" not in joined

    # Hold for retired-proj was NOT dropped or reassigned, and configured cleanup still ran.
    assert p1.deleted == ["orphan-p1"]
    assert p2.deleted == []
    with state.db.connection() as conn:
        row = conn.execute(
            "SELECT profile_id, finished, machine FROM overflow_leases WHERE run_id = 'absent-open'"
        ).fetchone()
        assert row["profile_id"] == "retired-proj"
        assert row["finished"] is None
        assert row["machine"] == "m-old"

    # Transient DB error during startup check must not crash startup.
    orig_conn = state.db.connection

    @contextlib.contextmanager
    def broken_read(write: bool = False, *, snapshot: bool = False):
        if not write:
            raise sqlite3.OperationalError("transient read error")
        with orig_conn(write=write, snapshot=snapshot) as conn:
            yield conn

    monkeypatch.setattr(state.db, "connection", broken_read)
    assert overflow.warn_absent_profile_leases(state.db, ("primary", "backup")) == []

    # Even with overflow completely disabled, startup warns once for open billable leases.
    off_settings = replace(test_settings, data_dir=state.db.db_path.parent, overflow=None)
    off_worker = create_app(off_settings).state.worker
    monkeypatch.setattr(off_worker, "_cleanup_and_reset_slot", AsyncMock(return_value=True))
    caplog.clear()
    with caplog.at_level(logging.WARNING):
        await off_worker.start()
        await off_worker.stop()
    off_warnings = [
        rec.getMessage()
        for rec in caplog.records
        if rec.levelno == logging.WARNING and "unconfigured profile" in rec.getMessage()
    ]
    assert any("retired-proj" in m for m in off_warnings)
    assert any("primary" in m for m in off_warnings)


async def test_begin_and_reassign_sample_clock_after_write_lock_across_utc_reset(
    test_settings, tmp_path, monkeypatch
):
    """If acquiring BEGIN IMMEDIATE crosses UTC midnight, begin and reassign see the new month."""
    pre_midnight = datetime(2027, 12, 31, 23, 59, 59, tzinfo=UTC)
    clock = _FakeClock(pre_midnight).install(monkeypatch)
    p1 = OverflowProfile(
        id="p1",
        api_key=PRIMARY_SECRET,
        max_machines=2,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    p2 = OverflowProfile(
        id="p2",
        api_key=BACKUP_SECRET,
        max_machines=2,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    cfg = Overflow.from_profiles(
        (p1, p2),
        after_seconds=0,
        max_machines=2,
        max_usd_micros=100_000,  # $0.10 fits Dec/Jan split, blocks full $0.12 in Jan
    )
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool

    async def noop_consume(output):
        while await output.readline():
            pass

    # 1. Without lock delay at 23:59:59 UTC, the 900s Dec/Jan split fits $0.10 cap and succeeds.
    r_ok = _enqueue(state)
    c_ok = state.db.claim_next_run(
        healthy_slots=["overflow-0"],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=pre_midnight,
        remote=cfg,
    )
    assert c_ok is not None and c_ok["id"] == r_ok
    bundle = tmp_path / "dummy.tar.gz"
    bundle.write_bytes(b"")
    providers["p1"].prepare = AsyncMock()
    rc = await pool.run(
        r_ok,
        asyncio.get_running_loop().time() + 720,
        bundle,
        [],
        noop_consume,
        lambda: True,
        profile_id="p1",
        config=cfg,
        timeout_seconds=720,
        repo_name="demo",
    )
    assert rc == 0
    assert providers["p1"].create_calls == 1
    with state.db.connection() as conn:
        row_ok = conn.execute(
            "SELECT requested, reserved_until FROM overflow_leases WHERE run_id = ?", (r_ok,)
        ).fetchone()
        assert row_ok["requested"] == pre_midnight.timestamp()

    # Clear the first lease and slot reservation so January has full $0.10 headroom.
    state.db.release_run_reservation(r_ok)
    with state.db.connection(write=True) as conn:
        conn.execute("DELETE FROM overflow_leases WHERE run_id = ?", (r_ok,))
    providers["p1"].create_calls = 0
    providers["p1"].lifetimes.clear()
    providers["p2"].create_calls = 0
    providers["p2"].lifetimes.clear()

    # 2. With 2s lock wait advancing wall clock into 2028-01-01 00:00:01 UTC inside BEGIN IMMEDIATE,
    # Pool.run.begin MUST see the post-lock January timestamp and refuse the $0.12 reservation.
    r_delay = _enqueue(state)
    c_delay = state.db.claim_next_run(
        healthy_slots=["overflow-0"],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=pre_midnight,
        remote=cfg,
    )
    assert c_delay is not None and c_delay["id"] == r_delay

    orig_conn = state.db.connection
    lock_advanced = False

    @contextlib.contextmanager
    def rollover_lock_conn(write: bool = False, *, snapshot: bool = False):
        nonlocal lock_advanced
        with orig_conn(write=write, snapshot=snapshot) as conn:
            if write and not lock_advanced:
                lock_advanced = True
                clock.advance(2.0)  # Now 2028-01-01 00:00:01 UTC
            yield conn

    monkeypatch.setattr(state.db, "connection", rollover_lock_conn)
    with pytest.raises(LocalOnly):
        await pool.run(
            r_delay,
            asyncio.get_running_loop().time() + 720,
            bundle,
            [],
            noop_consume,
            lambda: True,
            profile_id="p1",
            config=cfg,
            timeout_seconds=720,
            repo_name="demo",
        )
    # begin() refused before provider create (lifetimes empty) and reassign saw January cap too.
    assert providers["p1"].lifetimes == []
    assert providers["p2"].create_calls == 0
    with orig_conn() as conn:
        summary = get_run_lease_summary(conn, r_delay)
        assert summary is not None and summary.state == "released"
        assert summary.estimated_usd_micros == 0

    # 3. Lock wait crossing midnight inside _try_reassign after p1 NotProvisioned also blocks p2.
    monkeypatch.setattr(state.db, "connection", orig_conn)
    state.db.release_run_reservation(r_delay)
    clock.set(pre_midnight)
    providers["p1"].create_calls = 0
    providers["p1"].lifetimes.clear()
    providers["p1"].create_error = NotProvisioned("full")
    providers["p2"].create_calls = 0
    r_reassign = _enqueue(state)
    c_reassign = state.db.claim_next_run(
        healthy_slots=["overflow-0"],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=pre_midnight,
        remote=cfg,
    )
    assert c_reassign is not None and c_reassign["id"] == r_reassign

    write_count = 0

    @contextlib.contextmanager
    def reassign_rollover_conn(write: bool = False, *, snapshot: bool = False):
        nonlocal write_count
        with orig_conn(write=write, snapshot=snapshot) as conn:
            if write:
                write_count += 1
                if write_count == 2:
                    # 1st write is p1's begin (at 23:59:59); 2nd write is _try_reassign -> Jan 00:00:01.
                    clock.advance(2.0)
            yield conn

    monkeypatch.setattr(state.db, "connection", reassign_rollover_conn)
    with pytest.raises(LocalOnly):
        await pool.run(
            r_reassign,
            asyncio.get_running_loop().time() + 720,
            bundle,
            [],
            noop_consume,
            lambda: True,
            profile_id="p1",
            config=cfg,
            timeout_seconds=720,
            repo_name="demo",
        )
    assert providers["p1"].create_calls == 1
    assert providers["p2"].create_calls == 0
    with orig_conn() as conn:
        summary = get_run_lease_summary(conn, r_reassign)
        assert summary is not None and summary.state == "released"
        assert summary.estimated_usd_micros == 0

    # 4. Deadline expiring while acquiring BEGIN IMMEDIATE stops begin without writing requested.
    monkeypatch.setattr(state.db, "connection", orig_conn)
    state.db.release_run_reservation(r_reassign)
    clock.set(pre_midnight)
    providers["p1"].create_calls = 0
    providers["p1"].lifetimes.clear()
    providers["p1"].create_error = None
    r_expired = _enqueue(state)
    c_expired = state.db.claim_next_run(
        healthy_slots=["overflow-0"],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=pre_midnight,
        remote=cfg,
    )
    assert c_expired is not None and c_expired["id"] == r_expired

    loop = asyncio.get_running_loop()
    fake_mono = [1000.0]
    monkeypatch.setattr(loop, "time", lambda: fake_mono[0])

    @contextlib.contextmanager
    def expire_deadline_conn(write: bool = False, *, snapshot: bool = False):
        with orig_conn(write=write, snapshot=snapshot) as conn:
            if write:
                fake_mono[0] += 5.0  # Exceeds the 2s deadline while waiting for the write lock
            yield conn

    monkeypatch.setattr(state.db, "connection", expire_deadline_conn)
    with pytest.raises(LocalOnly):
        await pool.run(
            r_expired,
            1002.0,
            bundle,
            [],
            noop_consume,
            lambda: True,
            profile_id="p1",
            config=cfg,
            timeout_seconds=720,
            repo_name="demo",
        )
    assert providers["p1"].lifetimes == []
    with orig_conn() as conn:
        row_exp = conn.execute(
            "SELECT requested FROM overflow_leases WHERE run_id = ?", (r_expired,)
        ).fetchone()
        assert row_exp["requested"] is None


async def test_retry_bound_limits_to_original_plus_one_backup_while_skipping_ineligible(
    test_settings, tmp_path, monkeypatch
):
    """Pool.run makes at most one backup attempt after skipping any number of ineligible profiles."""
    _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    profiles = tuple(
        OverflowProfile(
            id=f"p{i}",
            api_key=f"SYNTHETIC_KEY_{i}",
            max_machines=1,
            max_usd_micros=500_000,
            usd_per_hour_micros=400_000,
            usd_per_start_micros=20_000,
            repos=("other",) if i == 2 else ("*",),
        )
        for i in range(1, 6)
    )
    cfg = Overflow.from_profiles(profiles, after_seconds=0, max_machines=5)
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    w = state.worker

    # p2 is disallowed for repo demo, and p3 is paused; p1, p4, p5 are eligible.
    # All five raise NotProvisioned when called.
    state.db.set_overflow_paused(paused=True, profile_id="p3")
    for prov in providers.values():
        prov.create_error = NotProvisioned("no capacity")

    r1 = _enqueue(state)
    c1 = w._claim_next([])
    assert c1 is not None and c1["overflow_profile_id"] == "p1"
    await w.execute_claimed_run(c1)

    # p1 (original) and p4 (the one viable backup after skipping p2 and p3) got 1 create call each.
    # p5 must NOT be tried because the retry bound stops after the second definitive refusal.
    assert [providers[f"p{i}"].create_calls for i in range(1, 6)] == [1, 0, 0, 1, 0]
    assert state.db.get_run(r1)["status"] == "queued"
    with state.db.connection() as conn:
        summary = get_run_lease_summary(conn, r1)
        assert summary is not None and summary.state == "released"
        assert summary.duration_us == 0 and summary.estimated_usd_micros == 0

    # If the backup (p4) succeeds after skipping p2 (repo) and p3 (paused), run passes once.
    providers["p4"].create_error = None
    for prov in providers.values():
        prov.create_calls = 0
    r2 = _enqueue(state)
    c2 = w._claim_next([])
    assert c2 is not None and c2["id"] == r2 and c2["overflow_profile_id"] == "p1"
    await w.execute_claimed_run(c2)
    assert [providers[f"p{i}"].create_calls for i in range(1, 6)] == [1, 0, 0, 1, 0]
    assert state.db.get_run(r2)["status"] == "passed"
    assert providers["p4"].deleted == ["p4-box"]

    # If p1 raises NotProvisioned and backup p4 raises an uncertain error after begin,
    # p5 is never tried and p4's hold remains pending.
    providers["p4"].create_error = ConnectionError("ambiguous timeout")
    for prov in providers.values():
        prov.create_calls = 0
    r3 = _enqueue(state)
    c3 = w._claim_next([])
    assert c3 is not None and c3["id"] == r3 and c3["overflow_profile_id"] == "p1"
    await w.execute_claimed_run(c3)
    assert [providers[f"p{i}"].create_calls for i in range(1, 6)] == [1, 0, 0, 1, 0]
    assert state.db.get_run(r3)["status"] == "queued"
    with state.db.connection() as conn:
        summary = get_run_lease_summary(conn, r3)
        assert summary is not None
        assert summary.profile_id == "p4"
        assert summary.state == "pending" and summary.usage_pending


@pytest.mark.parametrize(
    ("start_dt", "crosses_utc_month"),
    [
        (datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC), False),
        (datetime(2026, 12, 31, 23, 55, 0, tzinfo=UTC), True),
    ],
)
async def test_confirmed_delete_receipt_survives_stale_listing_during_finished_write_outage(
    test_settings, tmp_path, monkeypatch, start_dt, crosses_utc_month
):
    """Stale listings while UPDATE OF finished fails must not overwrite or postpone confirmation."""
    clock = _FakeClock(start_dt).install(monkeypatch)
    west_profile = OverflowProfile(
        id="west",
        api_key=PRIMARY_SECRET,
        max_machines=1,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    cfg = Overflow.from_profiles((west_profile,), after_seconds=0, max_machines=1)
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool
    west = providers["west"]

    with state.db.connection(write=True) as conn:
        reserve(conn, "probe", start_dt, 720, profile=west_profile)
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'known-id' WHERE run_id = 'probe'",
            (start_dt.timestamp(),),
        )
        # Fail only UPDATE OF finished so UPDATE OF last_seen still succeeds during the outage.
        conn.execute(
            """
            CREATE TRIGGER fail_finished_updates
            BEFORE UPDATE OF finished ON overflow_leases
            BEGIN
                SELECT RAISE(ABORT, 'simulated finished write failure');
            END
            """
        )

    # First failed write at t+180 when provider.delete succeeds and queues exact confirmation.
    t_confirmed = start_dt + timedelta(seconds=180)
    clock.set(t_confirmed)
    west.live["known-id"] = {"konro": pool.owner_for("west"), "run": "probe"}
    await pool.release("probe", "known-id", profile_id="west")
    assert west.deleted == ["known-id"]
    assert pool._pending[("west", "probe", "known-id")] == t_confirmed.timestamp()

    # Second failed write at t+360 with a stale listing returning the already deleted machine.
    t_stale = start_dt + timedelta(seconds=360)
    clock.set(t_stale)
    west.live["known-id"] = {"konro": pool.owner_for("west"), "run": "probe"}
    await pool.sweep()
    assert pool._pending[("west", "probe", "known-id")] == t_confirmed.timestamp()
    assert ("west", "probe", "known-id") not in pool._observed
    with state.db.connection() as conn:
        mid = conn.execute(
            "SELECT last_seen, finished FROM overflow_leases WHERE run_id = 'probe'"
        ).fetchone()
        assert mid["last_seen"] is None
        assert mid["finished"] is None

    # Database recovers at t+450 and sweep flushes the original t+180 confirmation receipt.
    t_recover = start_dt + timedelta(seconds=450)
    clock.set(t_recover)
    with state.db.connection(write=True) as conn:
        conn.execute("DROP TRIGGER fail_finished_updates")
    await pool.sweep()

    with state.db.connection() as conn:
        row = conn.execute(
            "SELECT last_seen, finished FROM overflow_leases WHERE run_id = 'probe'"
        ).fetchone()
        assert row["last_seen"] is None
        assert row["finished"] == t_confirmed.timestamp()
        summary = get_run_lease_summary(conn, "probe", now=t_recover)
        assert summary is not None and summary.state == "settled"
        assert summary.duration_us == 180_000_000
        assert summary.estimated_usd_micros == 40_000
        if crosses_utc_month:
            dec = query_month_ledger(conn, 2026, 12, t_recover)
            jan = query_month_ledger(conn, 2027, 1, t_recover)
            assert dec.settled_us == 180_000_000 and dec.settled_usd_micros == 40_000
            assert jan.total_us == 0 and jan.total_usd_micros == 0

    # Repeating settlement and sweep with a later stale listing stays idempotent at 180s.
    t_repeat = start_dt + timedelta(seconds=600)
    clock.set(t_repeat)
    west.live["known-id"] = {"konro": pool.owner_for("west"), "run": "probe"}
    await pool.sweep()
    pool._settle("probe", "known-id", profile_id="west")
    with state.db.connection() as conn:
        row_again = conn.execute(
            "SELECT last_seen, finished FROM overflow_leases WHERE run_id = 'probe'"
        ).fetchone()
        assert row_again["last_seen"] is None
        assert row_again["finished"] == t_confirmed.timestamp()
        summary_again = get_run_lease_summary(conn, "probe", now=t_repeat)
        assert summary_again is not None
        assert summary_again.duration_us == 180_000_000
        assert summary_again.estimated_usd_micros == 40_000


def _install_virtual_cleanup_clock(
    monkeypatch: pytest.MonkeyPatch, pool: Pool, clock: _FakeClock
):
    """Drive cleanup_loop waits deterministically while preserving real urgent wake-ups."""
    waits: list[float] = []
    sleeps: list[float] = []
    wait_ready = asyncio.Event()
    expire_wait = asyncio.Event()

    async def fake_wait_urgent(timeout: float) -> bool:
        waits.append(timeout)
        wait_ready.set()
        urgent_task = asyncio.create_task(pool._urgent_cleanup.wait())
        expire_task = asyncio.create_task(expire_wait.wait())
        try:
            done, pending = await asyncio.wait(
                {urgent_task, expire_task}, return_when=asyncio.FIRST_COMPLETED
            )
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            if urgent_task in done and not urgent_task.cancelled():
                return True
            expire_wait.clear()
            clock.advance(timeout)
            return False
        except BaseException:
            urgent_task.cancel()
            expire_task.cancel()
            await asyncio.gather(urgent_task, expire_task, return_exceptions=True)
            raise

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)
        clock.advance(delay)
        await asyncio.sleep(0)

    monkeypatch.setattr(pool, "_wait_urgent_cleanup", fake_wait_urgent)
    monkeypatch.setattr(pool, "_sleep_cleanup_backoff", fake_sleep)

    async def step_timeout() -> float:
        await asyncio.wait_for(wait_ready.wait(), 2)
        delay = waits[-1]
        wait_ready.clear()
        expire_wait.set()
        await asyncio.wait_for(wait_ready.wait(), 2)
        return delay

    return waits, sleeps, wait_ready, step_timeout


@pytest.mark.parametrize("failure_kind", ["observation", "settlement", "deletion_receipt"])
async def test_cleanup_loop_backs_off_on_persistent_db_write_failures_and_recovers(
    test_settings, tmp_path, monkeypatch, failure_kind
):
    """Persistent sweep DB write failures back off exponentially to 600s and reset on recovery."""
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    t_start = t0 + timedelta(seconds=180)
    clock = _FakeClock(t_start).install(monkeypatch)
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool
    p1 = providers["primary"]

    with state.db.connection(write=True) as conn:
        reserve(conn, "lease-1", t0, 720, profile=cfg.effective_profiles[0])
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = ? WHERE run_id = 'lease-1'",
            (t0.timestamp(), None if failure_kind == "settlement" else "box-1"),
        )
        if failure_kind in {"settlement", "deletion_receipt"}:
            conn.execute(
                """
                CREATE TRIGGER fail_finished_updates
                BEFORE UPDATE OF finished ON overflow_leases
                BEGIN
                    SELECT RAISE(ABORT, 'simulated finished write failure');
                END
                """
            )

    if failure_kind == "observation":
        pool.active["lease-1"] = "primary"
        p1.live["box-1"] = {"konro": pool.owner_for("primary"), "run": "lease-1"}
    elif failure_kind == "deletion_receipt":
        p1.live["box-1"] = {"konro": pool.owner_for("primary"), "run": "lease-1"}

    list_times: dict[str, list[float]] = {"primary": [], "backup": []}
    for pid, prov in providers.items():
        orig_machines = prov.machines

        async def tracked_machines(owner: str, _pid=pid, _orig=orig_machines):
            list_times[_pid].append(clock.ts)
            async for item in _orig(owner):
                yield item

        monkeypatch.setattr(prov, "machines", tracked_machines)

    orig_conn = state.db.connection
    fail_all_writes = failure_kind == "observation"

    @contextlib.contextmanager
    def flaky_conn(write: bool = False, *, snapshot: bool = False):
        if write and fail_all_writes:
            raise sqlite3.OperationalError("database or disk is full")
        with orig_conn(write=write, snapshot=snapshot) as conn:
            yield conn

    monkeypatch.setattr(state.db, "connection", flaky_conn)
    waits, sleeps, wait_ready, step_timeout = _install_virtual_cleanup_clock(
        monkeypatch, pool, clock
    )

    loop_task = asyncio.create_task(pool.cleanup_loop())
    try:
        await asyncio.wait_for(wait_ready.wait(), 2)
        assert waits == [5]
        assert pool._cleanup_needed.is_set()
        if failure_kind == "deletion_receipt":
            assert p1.deleted == ["box-1"]
            assert pool._pending[("primary", "lease-1", "box-1")] == t_start.timestamp()

        for _ in range(9):
            await step_timeout()

        # The open lease at startup sets a 120s restart follow-up horizon, so
        # the fifth wait is clamped from 80s to 45s (5+10+20+40+45 = 120s)
        # before exponential DB backoff continues at 160s.
        expected_gaps = [5.0, 10.0, 20.0, 40.0, 45.0, 160.0, 320.0, 600.0, 600.0]
        assert waits[:9] == expected_gaps
        assert waits[-1] == 600.0
        for pid in ("primary", "backup"):
            gaps = [b - a for a, b in zip(list_times[pid], list_times[pid][1:], strict=False)]
            assert gaps == expected_gaps
        assert sleeps == []

        # Restore database writes and confirm accounting settles cleanly on the next sweep.
        fail_all_writes = False
        if failure_kind in {"settlement", "deletion_receipt"}:
            with orig_conn(write=True) as conn:
                conn.execute("DROP TRIGGER fail_finished_updates")
        elif failure_kind == "observation":
            last_observed_ts = clock.ts
            pool.active.pop("lease-1", None)
            p1.live.clear()

        await step_timeout()
        assert not pool._cleanup_needed.is_set()
        assert waits[-1] == overflow.CLEANUP_INTERVAL_SECONDS

        with orig_conn() as conn:
            summary = get_run_lease_summary(conn, "lease-1", now=clock.dt)
            assert summary is not None and summary.state == "settled"
            if failure_kind == "deletion_receipt":
                assert summary.finished == t_start.timestamp()
                assert summary.duration_us == 180_000_000
                assert summary.estimated_usd_micros == 40_000
            elif failure_kind == "observation":
                assert summary.finished == last_observed_ts
                assert summary.machine == "box-1"
            else:
                assert summary.machine is None

        # After recovery, a fresh write failure starts again with the fast 5s first retry.
        fail_all_writes = True
        await step_timeout()
        assert waits[-1] == overflow.CLEANUP_BACKOFF_SECONDS
    finally:
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task


async def test_urgent_cleanup_interrupts_long_db_backoff_and_preserves_cancellation(
    test_settings, tmp_path, monkeypatch
):
    """A fresh urgent cleanup wake-up interrupts long DB backoff and cancels cleanly."""
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    clock = _FakeClock(t0).install(monkeypatch)
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool
    p1, p2 = providers["primary"], providers["backup"]

    with state.db.connection(write=True) as conn:
        reserve(conn, "active-1", t0, 720, profile=cfg.effective_profiles[0])
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'p1-box' WHERE run_id = 'active-1'",
            (t0.timestamp(),),
        )
        reserve(conn, "lost-2", t0, 720, profile=cfg.effective_profiles[1])
        conn.execute(
            "UPDATE overflow_leases SET requested = ? WHERE run_id = 'lost-2'",
            (t0.timestamp(),),
        )

    pool.active["active-1"] = "primary"
    p1.live["p1-box"] = {"konro": pool.owner_for("primary"), "run": "active-1"}

    orig_conn = state.db.connection
    fail_writes = True

    @contextlib.contextmanager
    def flaky_conn(write: bool = False, *, snapshot: bool = False):
        if write and fail_writes:
            raise sqlite3.OperationalError("database or disk is full")
        with orig_conn(write=write, snapshot=snapshot) as conn:
            yield conn

    monkeypatch.setattr(state.db, "connection", flaky_conn)
    waits, sleeps, wait_ready, step_timeout = _install_virtual_cleanup_clock(
        monkeypatch, pool, clock
    )

    loop_task = asyncio.create_task(pool.cleanup_loop())
    try:
        await asyncio.wait_for(wait_ready.wait(), 2)
        for _ in range(7):
            await step_timeout()
        assert waits[-1] == overflow.CLEANUP_INTERVAL_SECONDS

        # While parked in the 600s backoff, a second run's lost create signals request_cleanup().
        before_urgent = clock.ts
        p2.live["lost-box"] = {"konro": pool.owner_for("backup"), "run": "lost-2"}
        wait_ready.clear()
        pool.request_cleanup()
        await asyncio.wait_for(wait_ready.wait(), 2)

        # Woke without waiting 600s, slept only 5s, deleted backup's orphan,
        # scheduled one readiness follow-up, and then returned to 600s backoff.
        assert clock.ts == before_urgent + overflow.CLEANUP_BACKOFF_SECONDS
        assert sleeps == [overflow.CLEANUP_BACKOFF_SECONDS]
        assert p2.deleted == ["lost-box"]
        assert not p2.live
        assert waits[-1] == overflow.SETUP_SECONDS

        assert await step_timeout() == overflow.SETUP_SECONDS
        assert waits[-1] == overflow.CLEANUP_INTERVAL_SECONDS

        # Once writes recover, backup's deferred deletion receipt settles at the exact delete time.
        fail_writes = False
        await step_timeout()
        with orig_conn() as conn:
            settled = get_run_lease_summary(conn, "lost-2", now=clock.dt)
            assert settled is not None and settled.state == "settled"
            assert settled.machine == "lost-box"
            assert settled.finished == before_urgent + overflow.CLEANUP_BACKOFF_SECONDS
    finally:
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task

    # Also exercise real unpatched asyncio.timeout wait, urgent wake-up and cancellation.
    real_pool = Pool(state.db, {"primary": p1, "backup": p2})
    real_pool.active["active-1"] = "primary"
    fail_writes = True
    sweep_done = asyncio.Event()
    orphan_deleted = asyncio.Event()
    orig_p2_machines = p2.machines
    orig_p2_delete = p2.delete

    async def notify_machines(owner: str):
        async for item in orig_p2_machines(owner):
            yield item
        sweep_done.set()

    async def notify_delete(mid: str) -> None:
        await orig_p2_delete(mid)
        if mid == "real-orphan":
            orphan_deleted.set()

    monkeypatch.setattr(overflow, "CLEANUP_BACKOFF_SECONDS", 0.01)
    monkeypatch.setattr(real_pool, "_cleanup_db_backoff", lambda failures: 30.0)
    monkeypatch.setattr(p2, "machines", notify_machines)
    monkeypatch.setattr(p2, "delete", notify_delete)

    real_task = asyncio.create_task(real_pool.cleanup_loop())
    try:
        await asyncio.wait_for(sweep_done.wait(), 2)
        await asyncio.sleep(0)  # Let cleanup_loop enter the real 30s asyncio.timeout wait.
        p2.live["real-orphan"] = {"konro": real_pool.owner_for("backup"), "run": "lost-3"}
        sweep_done.clear()
        real_pool.request_cleanup()
        await asyncio.wait_for(orphan_deleted.wait(), 2)
        await asyncio.wait_for(sweep_done.wait(), 2)
    finally:
        real_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(real_task, 2)


@pytest.mark.parametrize(
    ("prior_steps", "signal_offset", "followup_waits", "post_followup_waits"),
    [
        # Signal 1s into DB backoff (during the 5s wait) clamps the 80s wait to 50s.
        (0, 1.0, [10.0, 20.0, 40.0, 50.0], [160.0, 320.0]),
        # Signal 6s into DB backoff (during the 10s wait) clamps the 80s wait to 60s.
        (1, 1.0, [20.0, 40.0, 60.0], [160.0, 320.0]),
        # Signal at capped 600s DB backoff clamps a single wait to 120s.
        (
            7,
            0.0,
            [float(overflow.SETUP_SECONDS)],
            [float(overflow.CLEANUP_INTERVAL_SECONDS), float(overflow.CLEANUP_INTERVAL_SECONDS)],
        ),
    ],
    ids=["early_1s", "early_6s", "capped_600s"],
)
async def test_urgent_cleanup_delayed_listing_followup_during_capped_db_backoff(
    test_settings,
    tmp_path,
    monkeypatch,
    prior_steps,
    signal_offset,
    followup_waits,
    post_followup_waits,
):
    """A delayed-listing lost create stays within the SETUP_SECONDS follow-up horizon."""
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    t_start = t0 + timedelta(seconds=180)
    clock = _FakeClock(t_start).install(monkeypatch)
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool
    p2 = providers["backup"]

    # Profile A fails finished-column writes via a real SQLite trigger until recovery.
    with state.db.connection(write=True) as conn:
        reserve(conn, "lease-a", t0, 720, profile=cfg.effective_profiles[0])
        conn.execute(
            "UPDATE overflow_leases SET requested = ? WHERE run_id = 'lease-a'",
            (t0.timestamp(),),
        )
        conn.execute(
            """
            CREATE TRIGGER fail_finished_updates
            BEFORE UPDATE OF finished ON overflow_leases
            BEGIN
                SELECT RAISE(ABORT, 'simulated finished write failure');
            END
            """
        )

    waits, sleeps, wait_ready, step_timeout = _install_virtual_cleanup_clock(
        monkeypatch, pool, clock
    )

    loop_task = asyncio.create_task(pool.cleanup_loop())
    try:
        await asyncio.wait_for(wait_ready.wait(), 2)
        for _ in range(prior_steps):
            await step_timeout()
        if signal_offset:
            clock.advance(signal_offset)

        # Profile B suffers a lost create whose machine only becomes listable
        # 100s later, after the 5s quick retry and any shorter intermediate waits.
        t_lost = clock.ts
        t_lost_dt = clock.dt
        with state.db.connection(write=True) as conn:
            reserve(conn, "lease-b", t_lost_dt, 720, profile=cfg.effective_profiles[1])
            conn.execute(
                "UPDATE overflow_leases SET requested = ? WHERE run_id = 'lease-b'",
                (t_lost,),
            )

        orig_p2_machines = p2.machines
        visible_at = t_lost + 100.0

        async def delayed_machines(owner: str):
            if clock.ts >= visible_at and "delayed-box" not in p2.deleted:
                p2.live["delayed-box"] = {"konro": pool.owner_for("backup"), "run": "lease-b"}
            async for item in orig_p2_machines(owner):
                yield item

        monkeypatch.setattr(p2, "machines", delayed_machines)

        wait_ready.clear()
        pool.request_cleanup()
        await asyncio.wait_for(wait_ready.wait(), 2)

        # Quick retry at t_lost + 5s sees nothing yet and caps waits to the 120s horizon.
        assert clock.ts == t_lost + overflow.CLEANUP_BACKOFF_SECONDS
        assert sleeps == [overflow.CLEANUP_BACKOFF_SECONDS]
        assert p2.deleted == []

        for idx, expected_wait in enumerate(followup_waits):
            assert waits[-1] == expected_wait
            assert await step_timeout() == expected_wait
            if idx < len(followup_waits) - 1:
                assert p2.deleted == []

        # Follow-up sweep at t_lost + 125s deletes the machine and resumes normal DB backoff.
        expected_deleted_at = t_lost + overflow.CLEANUP_BACKOFF_SECONDS + overflow.SETUP_SECONDS
        assert clock.ts == expected_deleted_at
        assert p2.deleted == ["delayed-box"]
        assert not p2.live
        assert pool._pending[("backup", "lease-b", "delayed-box")] == expected_deleted_at
        assert waits[-1] == post_followup_waits[0]

        # Sustained outage continues normal backoff without repeating 120s or 5s polling.
        assert await step_timeout() == post_followup_waits[0]
        assert waits[-1] == post_followup_waits[1]
        assert sleeps == [overflow.CLEANUP_BACKOFF_SECONDS]

        # Once writes recover, the deferred receipt settles at t_lost + 125s and backoff resets.
        with state.db.connection(write=True) as conn:
            conn.execute("DROP TRIGGER fail_finished_updates")
        assert await step_timeout() == post_followup_waits[1]
        assert not pool._cleanup_needed.is_set()
        assert waits[-1] == overflow.CLEANUP_INTERVAL_SECONDS

        with state.db.connection() as conn:
            settled_b = get_run_lease_summary(conn, "lease-b", now=clock.dt)
            assert settled_b is not None and settled_b.state == "settled"
            assert settled_b.machine == "delayed-box"
            assert settled_b.finished == expected_deleted_at
            assert settled_b.duration_us == 125_000_000
            # 125s at $0.80/hr ($0.027778 rounded up) plus $0.05 start charge equals $0.077778.
            assert settled_b.estimated_usd_micros == 77_778
            settled_a = get_run_lease_summary(conn, "lease-a", now=clock.dt)
            assert settled_a is not None and settled_a.state == "settled"
    finally:
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task


@pytest.mark.parametrize(
    "scenario", ["lost_create", "known_id_setup_failed", "boot_failed_known_id"]
)
async def test_late_visible_machine_supersedes_absence_estimate_via_cleanup_loop(
    test_settings, tmp_path, monkeypatch, scenario
):
    """Late-visible unknown and known-ID machines correct absence estimates once via cleanup_loop."""
    clock = _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    w = state.worker
    pool = w.pool
    p1, p2 = providers["primary"], providers["backup"]

    waits, sleeps, wait_ready, step_timeout = _install_virtual_cleanup_clock(
        monkeypatch, pool, clock
    )

    orig_p2_machines = p2.machines
    orig_p2_delete = p2.delete
    expected_mid = "late-box" if scenario == "lost_create" else "backup-box"
    delete_attempts = 0

    loop_task = asyncio.create_task(pool.cleanup_loop())
    try:
        # Initial startup sweep completes cleanly on a healthy database.
        await asyncio.wait_for(wait_ready.wait(), 2)
        assert waits == [float(overflow.CLEANUP_INTERVAL_SECONDS)]

        # At T=0 primary refuses and backup either loses the create response or fails with known ID.
        t0 = clock.ts
        visible_at = t0 + 150.0
        p1.create_error = NotProvisioned("full")
        if scenario == "lost_create":
            p2.create_error = ConnectionError("lost create response")
        elif scenario == "boot_failed_known_id":
            p2.create_error = BootFailed(expected_mid)
        else:
            async def fail_wait_ready() -> None:
                raise ConnectionError("setup failed")

            monkeypatch.setattr(p2, "wait_ready", fail_wait_ready)

        if scenario != "lost_create":
            async def fail_first_delete(mid: str) -> None:
                nonlocal delete_attempts
                delete_attempts += 1
                if delete_attempts == 1:
                    raise ConnectionError("initial delete failed")
                await orig_p2_delete(mid)

            monkeypatch.setattr(p2, "delete", fail_first_delete)

        async def late_visible_machines(owner: str):
            if clock.ts < visible_at:
                return
            if expected_mid not in p2.deleted:
                p2.live[expected_mid] = {"konro": pool.owner_for("backup"), "run": run_id}
            async for item in orig_p2_machines(owner):
                yield item

        monkeypatch.setattr(p2, "machines", late_visible_machines)

        run_id = _enqueue(state)
        claimed = w._claim_next([])
        assert claimed is not None and claimed["overflow_profile_id"] == "primary"

        wait_ready.clear()
        await w.execute_claimed_run(claimed)
        assert state.db.get_run(run_id)["status"] == "queued"
        assert p1.create_calls == 1 and p2.create_calls == 1
        if scenario != "lost_create":
            assert delete_attempts == 1 and p2.deleted == []

        # Urgent cleanup wakes at T+5 with an empty complete listing, then waits 120s.
        await asyncio.wait_for(wait_ready.wait(), 2)
        assert clock.ts == t0 + overflow.CLEANUP_BACKOFF_SECONDS
        assert sleeps == [overflow.CLEANUP_BACKOFF_SECONDS]
        assert waits[-1] == float(overflow.SETUP_SECONDS)
        with state.db.connection() as conn:
            at_5 = get_run_lease_summary(conn, run_id, now=clock.dt)
            assert at_5 is not None and at_5.state == "pending"
            assert at_5.finished_inferred is False
            assert at_5.machine == (None if scenario == "lost_create" else expected_mid)
            total_active, by_prof = query_active_machines(conn, clock.dt)
            assert total_active == 1 and by_prof == {"backup": 1}

        # Second sweep at T+125 sees an empty complete listing and settles by absence.
        assert await step_timeout() == float(overflow.SETUP_SECONDS)
        assert clock.ts == t0 + 125.0
        assert waits[-1] == float(overflow.CLEANUP_INTERVAL_SECONDS)
        with state.db.connection() as conn:
            inferred = get_run_lease_summary(conn, run_id, now=clock.dt)
            assert inferred is not None and inferred.state == "settled"
            assert inferred.finished_inferred is True
            assert inferred.machine == (None if scenario == "lost_create" else expected_mid)
            assert inferred.finished == t0 + 125.0
            assert inferred.duration_us == 125_000_000
            # 125s at $0.80/hr ($0.027778) plus $0.05 start equals $0.077778.
            assert inferred.estimated_usd_micros == 77_778
            inferred_flag = conn.execute(
                "SELECT finished_inferred FROM overflow_leases WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            assert inferred_flag == 1
            total_active, by_prof = query_active_machines(conn, clock.dt)
            assert total_active == 0 and by_prof == {}

        # Machine becomes visible on backup at T+150 and is swept at T+725.
        assert await step_timeout() == float(overflow.CLEANUP_INTERVAL_SECONDS)
        assert clock.ts == t0 + 725.0
        assert p2.deleted == [expected_mid]
        assert not p2.live

        # Estimate is replaced once through confirmed deletion at T+725 with one start fee.
        with state.db.connection() as conn:
            corrected = get_run_lease_summary(conn, run_id, now=clock.dt)
            assert corrected is not None and corrected.state == "settled"
            assert corrected.finished_inferred is False
            assert corrected.machine == expected_mid
            assert corrected.finished == t0 + 725.0
            assert corrected.duration_us == 725_000_000
            # 725s at $0.80/hr ($0.161112 rounded up) plus $0.05 start equals $0.211112.
            assert corrected.estimated_usd_micros == 211_112
            inferred_flag = conn.execute(
                "SELECT finished_inferred FROM overflow_leases WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            assert inferred_flag == 0
            total_active, by_prof = query_active_machines(conn, clock.dt)
            assert total_active == 0 and by_prof == {}
            snap = budget_snapshot(conn, cfg, clock.dt)
            assert snap.usd.settled == 211_112 and snap.hours.settled == 725_000_000
            assert snap.profiles[0].usd.total == 0
            assert snap.profiles[1].usd.settled == 211_112
            assert snap.profiles[1].hours.settled == 725_000_000
        res = state.db.get_run_resources(run_id)
        assert res is not None and res["overflow_machine"] == expected_mid
        assert not res["overflow_usage_pending"]
        assert res["overflow_minutes"] == pytest.approx(725.0 / 60.0)
        assert p2.create_calls == 1

        # Later stale and sibling listings never re-open or alter the settled charge.
        monkeypatch.setattr(p2, "machines", orig_p2_machines)
        p2.live[expected_mid] = {"konro": pool.owner_for("backup"), "run": run_id}
        p2.live["sibling-box"] = {"konro": pool.owner_for("backup"), "run": run_id}
        assert await step_timeout() == float(overflow.CLEANUP_INTERVAL_SECONDS)
        assert clock.ts == t0 + 1325.0
        with state.db.connection() as conn:
            final = get_run_lease_summary(conn, run_id, now=clock.dt)
            assert final is not None and final.machine == expected_mid
            assert final.finished_inferred is False
            assert final.finished == t0 + 725.0
            assert final.estimated_usd_micros == 211_112
            inferred_flag = conn.execute(
                "SELECT finished_inferred FROM overflow_leases WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            assert inferred_flag == 0
    finally:
        loop_task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await loop_task


async def test_late_visible_machine_deletion_failure_restart_overrun_and_utc_rollover(
    test_settings, tmp_path, monkeypatch
):
    """Late discovery past absence holds capacity across restart and UTC rollover until deleted."""
    t0 = datetime(2026, 12, 31, 23, 40, 0, tzinfo=UTC)
    clock = _FakeClock(t0).install(monkeypatch)
    cfg = _two_profile_config(
        primary_max_machines=1,
        backup_max_machines=1,
        global_max_machines=2,
        primary_max_usd_micros=None,
        backup_max_usd_micros=None,
        global_max_usd_micros=None,
    )
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool
    p1, p2 = providers["primary"], providers["backup"]
    backup_profile = cfg.effective_profiles[1]

    r_late = _enqueue(state)
    r_settled_known = _enqueue(state)
    r_refused = _enqueue(state)
    r_extra = _enqueue(state)
    with state.db.connection(write=True) as conn:
        for rid in (r_late, r_settled_known, r_refused):
            reserve(conn, rid, t0, 720, profile=backup_profile)
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = NULL WHERE run_id = ?",
            (t0.timestamp(), r_late),
        )
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'done-box', finished = ? WHERE run_id = ?",
            (t0.timestamp(), t0.timestamp() + 125.0, r_settled_known),
        )
        conn.execute(
            "UPDATE overflow_leases SET requested = NULL, machine = NULL, finished = started WHERE run_id = ?",
            (r_refused,),
        )

    # Complete empty listing at T+125 settles r_late by absence while still in December.
    clock.set(t0 + timedelta(seconds=125))
    await pool.sweep()
    with state.db.connection() as conn:
        inferred = get_run_lease_summary(conn, r_late, now=clock.dt)
        assert inferred is not None and inferred.state == "settled" and inferred.machine is None
        assert inferred.finished == t0.timestamp() + 125.0
        total_active, _ = query_active_machines(conn, clock.dt)
        assert total_active == 0

    # Restart with a repriced backup profile to verify frozen rates stay intact.
    reopened_db = Database(state.db.db_path)
    repriced_cfg = Overflow.from_profiles(
        (
            cfg.effective_profiles[0],
            replace(backup_profile, usd_per_hour_micros=2_000_000, usd_per_start_micros=100_000),
        ),
        after_seconds=0,
        max_machines=2,
    )
    restarted_pool = Pool(reopened_db, {"primary": p1, "backup": p2})

    # Incomplete listing at 2027-01-01 00:10 UTC must not reopen r_late.
    t_jan_10 = t0 + timedelta(seconds=1800)
    clock.set(t_jan_10)
    orig_p2_machines = p2.machines

    async def broken_machines(owner: str):
        yield "late-overrun", r_late
        raise ConnectionError("truncated listing")

    monkeypatch.setattr(p2, "machines", broken_machines)
    await restarted_pool.sweep()
    with reopened_db.connection() as conn:
        still_inferred = get_run_lease_summary(conn, r_late, now=t_jan_10)
        assert still_inferred is not None and still_inferred.finished == t0.timestamp() + 125.0
        assert still_inferred.machine is None

    # Complete listing discovers late-overrun plus guarded decoys, and backup delete fails.
    monkeypatch.setattr(p2, "machines", orig_p2_machines)
    p1.live["wrong-profile"] = {"konro": restarted_pool.owner_for("primary"), "run": r_late}
    p2.live["late-overrun"] = {"konro": restarted_pool.owner_for("backup"), "run": r_late}
    p2.live["done-box"] = {"konro": restarted_pool.owner_for("backup"), "run": r_settled_known}
    p2.live["refused-box"] = {"konro": restarted_pool.owner_for("backup"), "run": r_refused}

    orig_p2_delete = p2.delete

    async def fail_late_delete(mid: str) -> None:
        if mid == "late-overrun":
            raise ConnectionError("delete failed")
        await orig_p2_delete(mid)

    monkeypatch.setattr(p2, "delete", fail_late_delete)
    await restarted_pool.sweep()

    # Wrong-profile, settled-known and refused decoys were cleaned without modifying their leases.
    assert "wrong-profile" in p1.deleted
    assert "done-box" in p2.deleted and "refused-box" in p2.deleted
    with reopened_db.connection() as conn:
        row_known = conn.execute(
            "SELECT machine, last_seen, finished FROM overflow_leases WHERE run_id = ?",
            (r_settled_known,),
        ).fetchone()
        assert row_known["machine"] == "done-box" and row_known["last_seen"] is None
        assert row_known["finished"] == t0.timestamp() + 125.0
        row_refused = conn.execute(
            "SELECT machine, last_seen, requested, finished FROM overflow_leases WHERE run_id = ?",
            (r_refused,),
        ).fetchone()
        assert row_refused["machine"] is None and row_refused["last_seen"] is None
        assert row_refused["requested"] is None and row_refused["finished"] == t0.timestamp()

        # r_late is reopened, holds active capacity on backup and spans Dec + Jan at frozen rates.
        live_sum = get_run_lease_summary(conn, r_late, now=t_jan_10)
        assert live_sum is not None and live_sum.state == "pending" and live_sum.overrun is True
        assert live_sum.machine == "late-overrun"
        assert live_sum.duration_us == 1_800_000_000
        # Dec 1200s at $0.80/hr ($0.266667) + $0.05 start = $0.316667. Jan 600s = $0.133334.
        assert [(m.year, m.month, m.duration_us, m.total_usd_micros) for m in live_sum.months] == [
            (2026, 12, 1_200_000_000, 316_667),
            (2027, 1, 600_000_000, 133_334),
        ]
        total_active, by_prof = query_active_machines(conn, t_jan_10)
        assert total_active == 1 and by_prof == {"backup": 1}
        dec_l = query_month_ledger(conn, 2026, 12, t_jan_10)
        jan_l = query_month_ledger(conn, 2027, 1, t_jan_10)
        assert dec_l.for_profile("backup").held_usd_micros == 316_667
        assert jan_l.for_profile("backup").held_usd_micros == 133_334
        assert jan_l.held_usd_micros == 133_334

    # Backup's single machine slot is held, blocking a backup-only claim while deletion fails.
    backup_only_cfg = Overflow.from_profiles(
        (replace(backup_profile, max_machines=1),), after_seconds=0, max_machines=1
    )
    assert (
        reopened_db.claim_next_run(
            healthy_slots=["overflow-0"],
            ram_budget_mb=None,
            cpu_budget=None,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
            now_dt=t_jan_10,
            remote=backup_only_cfg,
        )
        is None
    )
    assert r_extra

    # Another restart preserves the overrun floor and active capacity, then deletion settles at +2100s.
    reopened_db2 = Database(state.db.db_path)
    restarted_pool2 = Pool(reopened_db2, {"primary": p1, "backup": p2})
    with reopened_db2.connection() as conn:
        floor_sum = get_run_lease_summary(conn, r_late)
        assert floor_sum is not None and floor_sum.duration_us == 1_800_000_000
        assert query_active_machines(conn, t_jan_10) == (1, {"backup": 1})

    t_jan_15 = t0 + timedelta(seconds=2100)
    clock.set(t_jan_15)
    monkeypatch.setattr(p2, "delete", orig_p2_delete)
    await restarted_pool2.sweep()

    with reopened_db2.connection() as conn:
        final = get_run_lease_summary(conn, r_late, now=t_jan_15)
        assert final is not None and final.state == "settled" and final.overrun is True
        assert final.machine == "late-overrun" and final.finished == t_jan_15.timestamp()
        assert final.duration_us == 2_100_000_000
        # Dec 1200s ($0.316667) plus Jan 900s ($0.200000) equals $0.516667.
        assert [(m.year, m.month, m.duration_us, m.total_usd_micros) for m in final.months] == [
            (2026, 12, 1_200_000_000, 316_667),
            (2027, 1, 900_000_000, 200_000),
        ]
        assert final.estimated_usd_micros == 516_667
        assert query_active_machines(conn, t_jan_15) == (0, {})
        jan_snap = budget_snapshot(conn, repriced_cfg, t_jan_15)
        assert jan_snap.usd.settled == 200_000 and jan_snap.hours.settled == 900_000_000
        assert jan_snap.profiles[1].usd.settled == 200_000
        assert jan_snap.active_machines == 0

    # Subsequent sweep with stale and sibling entries is idempotent.
    t_jan_20 = t0 + timedelta(seconds=2400)
    clock.set(t_jan_20)
    p2.live["late-overrun"] = {"konro": restarted_pool2.owner_for("backup"), "run": r_late}
    p2.live["sibling-overrun"] = {"konro": restarted_pool2.owner_for("backup"), "run": r_late}
    await restarted_pool2.sweep()
    with reopened_db2.connection() as conn:
        again = get_run_lease_summary(conn, r_late, now=t_jan_20)
        assert again is not None and again.finished == t_jan_15.timestamp()
        assert again.machine == "late-overrun" and again.estimated_usd_micros == 516_667


async def test_late_visible_machine_obs_write_failure_receipt_retry_and_no_end_rollback(
    test_settings, tmp_path, monkeypatch
):
    """Confirmed delete receipt corrects an absence estimate after observation write failures."""
    t0 = FIXED_MID_MONTH
    clock = _FakeClock(t0).install(monkeypatch)
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool
    p2 = providers["backup"]
    backup_profile = cfg.effective_profiles[1]

    with state.db.connection(write=True) as conn:
        for rid in ("late-deferred", "late-immediate", "no-rollback-obs", "no-rollback-del"):
            reserve(conn, rid, t0, 720, profile=backup_profile)
            conn.execute(
                "UPDATE overflow_leases SET requested = ? WHERE run_id = ?",
                (t0.timestamp(), rid),
            )

    # Settle the first two by absence at T+125 and the last two at T+200.
    clock.set(t0 + timedelta(seconds=125))
    await pool.sweep()
    with state.db.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET finished = ? WHERE run_id IN ('no-rollback-obs', 'no-rollback-del')",
            (t0.timestamp() + 200.0,),
        )

    # 1. Both observation write and immediate settlement write fail while delete succeeds at T+725.
    t_725 = t0 + timedelta(seconds=725)
    clock.set(t_725)
    p2.live["deferred-box"] = {"konro": pool.owner_for("backup"), "run": "late-deferred"}
    orig_conn = state.db.connection

    @contextlib.contextmanager
    def fail_writes(write: bool = False, *, snapshot: bool = False):
        if write:
            raise sqlite3.OperationalError("database is locked")
        with orig_conn(write=write, snapshot=snapshot) as conn:
            yield conn

    monkeypatch.setattr(state.db, "connection", fail_writes)
    await pool.sweep()
    assert p2.deleted == ["deferred-box"] and not p2.live
    assert pool._pending[("backup", "late-deferred", "deferred-box")] == t_725.timestamp()

    # A stale listing at T+800 while DB writes still fail must not postpone the T+725 receipt.
    clock.set(t0 + timedelta(seconds=800))
    p2.live["deferred-box"] = {"konro": pool.owner_for("backup"), "run": "late-deferred"}
    await pool.sweep()
    assert pool._pending[("backup", "late-deferred", "deferred-box")] == t_725.timestamp()
    assert ("backup", "late-deferred", "deferred-box") not in pool._observed

    # At T+900 the machine no longer lists and DB recovers. The receipt still corrects T+125 to T+725.
    p2.live.clear()
    clock.set(t0 + timedelta(seconds=900))
    monkeypatch.setattr(state.db, "connection", orig_conn)
    await pool.sweep()
    with state.db.connection() as conn:
        s1 = get_run_lease_summary(conn, "late-deferred", now=clock.dt)
        assert s1 is not None and s1.state == "settled"
        assert s1.machine == "deferred-box" and s1.finished == t_725.timestamp()
        assert s1.duration_us == 725_000_000 and s1.estimated_usd_micros == 211_112

    # 2. Only the observation write fails and immediate _settle flush corrects the estimate at T+725.
    clock.set(t_725)
    p2.live["immediate-box"] = {"konro": pool.owner_for("backup"), "run": "late-immediate"}
    orig_write_observed = pool._write_observed
    obs_failures = 0

    def fail_obs_once(conn, entries):
        nonlocal obs_failures
        if entries and obs_failures == 0:
            obs_failures += 1
            raise sqlite3.OperationalError("transient observation lock")
        return orig_write_observed(conn, entries)

    monkeypatch.setattr(pool, "_write_observed", fail_obs_once)
    await pool.sweep()
    monkeypatch.setattr(pool, "_write_observed", orig_write_observed)
    assert obs_failures == 1
    assert p2.deleted == ["deferred-box", "deferred-box", "immediate-box"]
    with state.db.connection() as conn:
        s2 = get_run_lease_summary(conn, "late-immediate", now=clock.dt)
        assert s2 is not None and s2.state == "settled"
        assert s2.machine == "immediate-box" and s2.finished == t_725.timestamp()
        assert s2.duration_us == 725_000_000 and s2.estimated_usd_micros == 211_112

    # 3. Backward clock step (T+150 < recorded T+200) never rolls back the recorded end time.
    clock.set(t0 + timedelta(seconds=150))
    p2.live["obs-box"] = {"konro": pool.owner_for("backup"), "run": "no-rollback-obs"}
    await pool.sweep()
    p2.live["del-box"] = {"konro": pool.owner_for("backup"), "run": "no-rollback-del"}
    obs_failures = 0
    monkeypatch.setattr(pool, "_write_observed", fail_obs_once)
    await pool.sweep()
    monkeypatch.setattr(pool, "_write_observed", orig_write_observed)
    assert obs_failures == 1
    with state.db.connection() as conn:
        for rid, mid in (("no-rollback-obs", "obs-box"), ("no-rollback-del", "del-box")):
            summary = get_run_lease_summary(conn, rid, now=clock.dt)
            assert summary is not None and summary.state == "settled"
            assert summary.machine == mid
            assert summary.finished == t0.timestamp() + 200.0
            assert summary.duration_us == 200_000_000
        # Global and backup totals match the four settled leases (2*725s + 2*200s = 1850s).
        snap = budget_snapshot(conn, cfg, clock.dt)
        assert snap.hours.settled == 1_850_000_000
        assert snap.profiles[0].hours.total == 0
        assert snap.profiles[1].hours.settled == 1_850_000_000
        assert snap.active_machines == 0

    # A repeat sweep after recovery is idempotent across all four corrected leases.
    clock.set(t0 + timedelta(seconds=1200))
    await pool.sweep()
    with state.db.connection() as conn:
        assert get_run_lease_summary(conn, "late-deferred").finished == t_725.timestamp()
        assert get_run_lease_summary(conn, "late-immediate").finished == t_725.timestamp()
        assert get_run_lease_summary(conn, "no-rollback-obs").finished == t0.timestamp() + 200.0
        assert get_run_lease_summary(conn, "no-rollback-del").finished == t0.timestamp() + 200.0


async def test_known_id_reopen_failed_delete_restart_multiple_vanishes_and_cross_month(
    test_settings, tmp_path, monkeypatch
):
    """A known-ID lease restores slot and hold on T+725 delete failure, restart and re-vanish."""
    t0 = datetime(2026, 12, 31, 23, 55, 0, tzinfo=UTC)
    clock = _FakeClock(t0).install(monkeypatch)
    cfg = _two_profile_config(
        primary_max_machines=1,
        backup_max_machines=1,
        global_max_machines=2,
        primary_max_usd_micros=None,
        backup_max_usd_micros=None,
        global_max_usd_micros=None,
    )
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool
    p1, p2 = providers["primary"], providers["backup"]
    backup_profile = cfg.effective_profiles[1]

    run_id = _enqueue(state)
    r_extra = _enqueue(state)
    with state.db.connection(write=True) as conn:
        reserve(conn, run_id, t0, 720, profile=backup_profile)
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'known-box' WHERE run_id = ?",
            (t0.timestamp(), run_id),
        )

    # Complete empty listing at T+125 (23:57:05 UTC) settles known-box by absence.
    clock.set(t0 + timedelta(seconds=125))
    await pool.sweep()
    with state.db.connection() as conn:
        inferred = get_run_lease_summary(conn, run_id, now=clock.dt)
        assert inferred is not None and inferred.state == "settled"
        assert inferred.machine == "known-box" and inferred.finished == t0.timestamp() + 125.0
        assert inferred.duration_us == 125_000_000 and inferred.estimated_usd_micros == 77_778
        assert (
            conn.execute(
                "SELECT finished_inferred FROM overflow_leases WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            == 1
        )
        assert query_active_machines(conn, clock.dt) == (0, {})

    # At T+725 (2027-01-01 00:07:05 UTC) known-box reappears and delete fails.
    t_725 = t0 + timedelta(seconds=725)
    clock.set(t_725)
    p2.live["known-box"] = {"konro": pool.owner_for("backup"), "run": run_id}
    orig_p2_delete = p2.delete

    async def fail_delete(_mid: str) -> None:
        raise ConnectionError("delete failed")

    monkeypatch.setattr(p2, "delete", fail_delete)
    await pool.sweep()

    # Reopening restores active slot, pending hold across Dec and Jan, and clears inferred flag.
    backup_only_cfg = Overflow.from_profiles(
        (replace(backup_profile, max_machines=1),), after_seconds=0, max_machines=1
    )
    with state.db.connection() as conn:
        reopened = get_run_lease_summary(conn, run_id, now=t_725)
        assert reopened is not None and reopened.state == "pending"
        assert reopened.machine == "known-box" and reopened.finished is None
        # Reserved until T+900 spans Dec 300s ($0.116667) plus Jan 600s ($0.133334).
        assert [(m.year, m.month, m.duration_us, m.total_usd_micros) for m in reopened.months] == [
            (2026, 12, 300_000_000, 116_667),
            (2027, 1, 600_000_000, 133_334),
        ]
        row = conn.execute(
            "SELECT last_seen, finished_inferred FROM overflow_leases WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        assert row["last_seen"] == t_725.timestamp() and row["finished_inferred"] == 0
        assert query_active_machines(conn, t_725) == (1, {"backup": 1})
        dec_l = query_month_ledger(conn, 2026, 12, t_725)
        jan_l = query_month_ledger(conn, 2027, 1, t_725)
        assert dec_l.for_profile("backup").held_usd_micros == 116_667
        assert jan_l.for_profile("backup").held_usd_micros == 133_334

    assert (
        state.db.claim_next_run(
            healthy_slots=["overflow-0"],
            ram_budget_mb=None,
            cpu_budget=None,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
            now_dt=t_725,
            remote=backup_only_cfg,
        )
        is None
    )
    assert r_extra

    # Restart with a repriced backup profile preserves restored slot, hold and frozen rates.
    reopened_db = Database(state.db.db_path)
    repriced_cfg = Overflow.from_profiles(
        (
            cfg.effective_profiles[0],
            replace(backup_profile, usd_per_hour_micros=2_000_000, usd_per_start_micros=100_000),
        ),
        after_seconds=0,
        max_machines=2,
    )
    restarted_pool = Pool(reopened_db, {"primary": p1, "backup": p2})
    with reopened_db.connection() as conn:
        after_restart = get_run_lease_summary(conn, run_id, now=t_725)
        assert after_restart is not None and after_restart.state == "pending"
        assert after_restart.machine == "known-box"
        assert query_active_machines(conn, t_725) == (1, {"backup": 1})
    assert (
        reopened_db.claim_next_run(
            healthy_slots=["overflow-0"],
            ram_budget_mb=None,
            cpu_budget=None,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
            now_dt=t_725,
            remote=backup_only_cfg,
        )
        is None
    )

    # At T+1025 (past reserved_until T+900) known-box is still live and delete fails again.
    t_1025 = t0 + timedelta(seconds=1025)
    clock.set(t_1025)
    await restarted_pool.sweep()
    with reopened_db.connection() as conn:
        overrun = get_run_lease_summary(conn, run_id, now=t_1025)
        assert overrun is not None and overrun.state == "pending" and overrun.overrun is True
        assert overrun.duration_us == 1_025_000_000
        # Dec 300s ($0.116667) plus Jan 725s ($0.161112) at frozen $0.80/hr + $0.05/start.
        assert [(m.year, m.month, m.duration_us, m.total_usd_micros) for m in overrun.months] == [
            (2026, 12, 300_000_000, 116_667),
            (2027, 1, 725_000_000, 161_112),
        ]

    # At T+1150 a complete listing omits known-box again. Absence preserves last_seen (T+1025).
    p2.live.clear()
    t_1150 = t0 + timedelta(seconds=1150)
    clock.set(t_1150)
    await restarted_pool.sweep()
    with reopened_db.connection() as conn:
        re_inferred = get_run_lease_summary(conn, run_id, now=t_1150)
        assert re_inferred is not None and re_inferred.state == "settled"
        assert re_inferred.finished == t_1025.timestamp()
        assert re_inferred.duration_us == 1_025_000_000
        assert (
            conn.execute(
                "SELECT finished_inferred FROM overflow_leases WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            == 1
        )
        assert query_active_machines(conn, t_1150) == (0, {})

    # At T+1325 known-box reappears a second time and confirmed deletion settles at frozen rates.
    t_1325 = t0 + timedelta(seconds=1325)
    clock.set(t_1325)
    p2.live["known-box"] = {"konro": restarted_pool.owner_for("backup"), "run": run_id}
    monkeypatch.setattr(p2, "delete", orig_p2_delete)
    await restarted_pool.sweep()
    assert p2.deleted == ["known-box"]
    with reopened_db.connection() as conn:
        final = get_run_lease_summary(conn, run_id, now=t_1325)
        assert final is not None and final.state == "settled" and final.overrun is True
        assert final.machine == "known-box" and final.finished == t_1325.timestamp()
        assert final.duration_us == 1_325_000_000
        # Dec 300s ($0.116667) plus Jan 1025s ($0.227778) equals $0.344445.
        assert [(m.year, m.month, m.duration_us, m.total_usd_micros) for m in final.months] == [
            (2026, 12, 300_000_000, 116_667),
            (2027, 1, 1_025_000_000, 227_778),
        ]
        assert final.estimated_usd_micros == 344_445
        assert (
            conn.execute(
                "SELECT finished_inferred FROM overflow_leases WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            == 0
        )
        assert query_active_machines(conn, t_1325) == (0, {})
        jan_snap = budget_snapshot(conn, repriced_cfg, t_1325)
        assert jan_snap.usd.settled == 227_778 and jan_snap.hours.settled == 1_025_000_000

    # A stale listing after confirmed deletion leaves the final receipt untouched.
    t_1925 = t0 + timedelta(seconds=1925)
    clock.set(t_1925)
    p2.live["known-box"] = {"konro": restarted_pool.owner_for("backup"), "run": run_id}
    await restarted_pool.sweep()
    with reopened_db.connection() as conn:
        again = get_run_lease_summary(conn, run_id, now=t_1925)
        assert again is not None and again.finished == t_1325.timestamp()
        assert again.estimated_usd_micros == 344_445


async def test_attach_failed_delete_omitted_reappear_guards_and_known_id_db_outage(
    test_settings, tmp_path, monkeypatch
):
    """Attach, failed delete, re-absence and reappearance work while protecting closed and mismatched rows."""
    t0 = FIXED_MID_MONTH
    clock = _FakeClock(t0).install(monkeypatch)
    cfg = _two_profile_config()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    pool = state.worker.pool
    p1, p2 = providers["primary"], providers["backup"]
    backup_profile = cfg.effective_profiles[1]

    with state.db.connection(write=True) as conn:
        for rid in (
            "r-attach",
            "r-known-outage",
            "r-hist-known",
            "r-hist-unknown",
            "r-confirmed",
            "r-refused",
        ):
            reserve(conn, rid, t0, 720, profile=backup_profile)
        conn.execute(
            "UPDATE overflow_leases SET requested = ? WHERE run_id = 'r-attach'",
            (t0.timestamp(),),
        )
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'known-outage' "
            "WHERE run_id = 'r-known-outage'",
            (t0.timestamp(),),
        )
        # Unmarked historical settlements (finished_inferred = 0) and confirmed/refused rows.
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'hist-box', finished = ? "
            "WHERE run_id = 'r-hist-known'",
            (t0.timestamp(), t0.timestamp() + 125.0),
        )
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = NULL, finished = ? "
            "WHERE run_id = 'r-hist-unknown'",
            (t0.timestamp(), t0.timestamp() + 125.0),
        )
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'confirmed-box', finished = ? "
            "WHERE run_id = 'r-confirmed'",
            (t0.timestamp(), t0.timestamp() + 180.0),
        )
        conn.execute(
            "UPDATE overflow_leases SET requested = NULL, machine = NULL, finished = started "
            "WHERE run_id = 'r-refused'",
        )

    # Empty listing at T+125 marks r-attach and r-known-outage as inferred.
    clock.set(t0 + timedelta(seconds=125))
    await pool.sweep()
    with state.db.connection() as conn:
        for rid in ("r-attach", "r-known-outage"):
            row = conn.execute(
                "SELECT finished, finished_inferred FROM overflow_leases WHERE run_id = ?",
                (rid,),
            ).fetchone()
            assert row["finished"] == t0.timestamp() + 125.0 and row["finished_inferred"] == 1

    # Step 1 has r-attach appear at T+300 as late-attach and its deletion fails.
    orig_p2_delete = p2.delete

    async def fail_attach_delete(mid: str) -> None:
        if mid == "late-attach":
            raise ConnectionError("attach delete failed")
        await orig_p2_delete(mid)

    t_300 = t0 + timedelta(seconds=300)
    clock.set(t_300)
    p2.live["late-attach"] = {"konro": pool.owner_for("backup"), "run": "r-attach"}
    monkeypatch.setattr(p2, "delete", fail_attach_delete)
    await pool.sweep()
    with state.db.connection() as conn:
        row = conn.execute(
            "SELECT machine, last_seen, finished, finished_inferred "
            "FROM overflow_leases WHERE run_id = 'r-attach'"
        ).fetchone()
        assert row["machine"] == "late-attach" and row["last_seen"] == t_300.timestamp()
        assert row["finished"] is None and row["finished_inferred"] == 0
        assert query_active_machines(conn, t_300) == (1, {"backup": 1})

    # Step 2 runs one complete listing at T+400 omitting late-attach so it settles by absence again.
    p2.live.clear()
    t_400 = t0 + timedelta(seconds=400)
    clock.set(t_400)
    await pool.sweep()
    with state.db.connection() as conn:
        row = conn.execute(
            "SELECT machine, last_seen, finished, finished_inferred "
            "FROM overflow_leases WHERE run_id = 'r-attach'"
        ).fetchone()
        assert row["machine"] == "late-attach" and row["last_seen"] == t_300.timestamp()
        assert row["finished"] == t_400.timestamp() and row["finished_inferred"] == 1
        assert query_active_machines(conn, t_400) == (0, {})

    # Step 3 checks guards at T+500 against mismatched ID, wrong profile, unmarked history,
    # confirmed receipt and refused lease.
    t_500 = t0 + timedelta(seconds=500)
    clock.set(t_500)
    monkeypatch.setattr(p2, "delete", orig_p2_delete)
    p2.live["wrong-box"] = {"konro": pool.owner_for("backup"), "run": "r-attach"}
    p1.live["late-attach"] = {"konro": pool.owner_for("primary"), "run": "r-attach"}
    p2.live["hist-box"] = {"konro": pool.owner_for("backup"), "run": "r-hist-known"}
    p2.live["ghost-box"] = {"konro": pool.owner_for("backup"), "run": "r-hist-unknown"}
    p2.live["confirmed-box"] = {"konro": pool.owner_for("backup"), "run": "r-confirmed"}
    p2.live["refused-box"] = {"konro": pool.owner_for("backup"), "run": "r-refused"}
    await pool.sweep()
    assert "late-attach" in p1.deleted
    assert {"wrong-box", "hist-box", "ghost-box", "confirmed-box", "refused-box"} <= set(
        p2.deleted
    )
    with state.db.connection() as conn:
        r_att = conn.execute(
            "SELECT machine, last_seen, finished, finished_inferred "
            "FROM overflow_leases WHERE run_id = 'r-attach'"
        ).fetchone()
        assert r_att["machine"] == "late-attach" and r_att["last_seen"] == t_300.timestamp()
        assert r_att["finished"] == t_400.timestamp() and r_att["finished_inferred"] == 1

        r_hk = conn.execute(
            "SELECT machine, last_seen, finished, finished_inferred "
            "FROM overflow_leases WHERE run_id = 'r-hist-known'"
        ).fetchone()
        assert r_hk["machine"] == "hist-box" and r_hk["last_seen"] is None
        assert r_hk["finished"] == t0.timestamp() + 125.0 and r_hk["finished_inferred"] == 0

        r_hu = conn.execute(
            "SELECT machine, last_seen, finished, finished_inferred "
            "FROM overflow_leases WHERE run_id = 'r-hist-unknown'"
        ).fetchone()
        assert r_hu["machine"] is None and r_hu["last_seen"] is None
        assert r_hu["finished"] == t0.timestamp() + 125.0 and r_hu["finished_inferred"] == 0

        r_cf = conn.execute(
            "SELECT machine, last_seen, finished, finished_inferred "
            "FROM overflow_leases WHERE run_id = 'r-confirmed'"
        ).fetchone()
        assert r_cf["machine"] == "confirmed-box" and r_cf["last_seen"] is None
        assert r_cf["finished"] == t0.timestamp() + 180.0 and r_cf["finished_inferred"] == 0

        r_rf = conn.execute(
            "SELECT machine, last_seen, requested, finished, finished_inferred "
            "FROM overflow_leases WHERE run_id = 'r-refused'"
        ).fetchone()
        assert r_rf["machine"] is None and r_rf["last_seen"] is None and r_rf["requested"] is None
        assert r_rf["finished"] == t0.timestamp() and r_rf["finished_inferred"] == 0

    # Step 4 has late-attach reappear at T+725 and confirmed deletion replaces the T+400 estimate.
    t_725 = t0 + timedelta(seconds=725)
    clock.set(t_725)
    p2.live["late-attach"] = {"konro": pool.owner_for("backup"), "run": "r-attach"}
    await pool.sweep()
    with state.db.connection() as conn:
        settled = get_run_lease_summary(conn, "r-attach", now=t_725)
        assert settled is not None and settled.state == "settled"
        assert settled.machine == "late-attach" and settled.finished == t_725.timestamp()
        assert settled.duration_us == 725_000_000 and settled.estimated_usd_micros == 211_112
        assert (
            conn.execute(
                "SELECT finished_inferred FROM overflow_leases WHERE run_id = 'r-attach'"
            ).fetchone()[0]
            == 0
        )

    # Step 5 deletes a known-ID inferred lease at T+725 while all DB writes fail transiently,
    # followed by a stale listing at T+800 and recovery at T+900 settles exact T+725 receipt.
    p2.live["known-outage"] = {"konro": pool.owner_for("backup"), "run": "r-known-outage"}
    orig_conn = state.db.connection

    @contextlib.contextmanager
    def fail_writes(write: bool = False, *, snapshot: bool = False):
        if write:
            raise sqlite3.OperationalError("database is locked")
        with orig_conn(write=write, snapshot=snapshot) as conn:
            yield conn

    monkeypatch.setattr(state.db, "connection", fail_writes)
    await pool.sweep()
    assert "known-outage" in p2.deleted
    assert pool._pending[("backup", "r-known-outage", "known-outage")] == t_725.timestamp()

    clock.set(t0 + timedelta(seconds=800))
    p2.live["known-outage"] = {"konro": pool.owner_for("backup"), "run": "r-known-outage"}
    await pool.sweep()
    assert pool._pending[("backup", "r-known-outage", "known-outage")] == t_725.timestamp()
    assert ("backup", "r-known-outage", "known-outage") not in pool._observed

    p2.live.clear()
    clock.set(t0 + timedelta(seconds=900))
    monkeypatch.setattr(state.db, "connection", orig_conn)
    await pool.sweep()
    with state.db.connection() as conn:
        known_final = get_run_lease_summary(conn, "r-known-outage", now=clock.dt)
        assert known_final is not None and known_final.state == "settled"
        assert known_final.machine == "known-outage" and known_final.finished == t_725.timestamp()
        assert known_final.duration_us == 725_000_000 and known_final.estimated_usd_micros == 211_112
        assert (
            conn.execute(
                "SELECT finished_inferred FROM overflow_leases WHERE run_id = 'r-known-outage'"
            ).fetchone()[0]
            == 0
        )

    # Repeat sweep and receipt after confirmed settlement are idempotent.
    clock.set(t0 + timedelta(seconds=1100))
    p2.live["late-attach"] = {"konro": pool.owner_for("backup"), "run": "r-attach"}
    p2.live["known-outage"] = {"konro": pool.owner_for("backup"), "run": "r-known-outage"}
    await pool.sweep()
    pool._settle("r-attach", "late-attach", profile_id="backup")
    pool._settle("r-known-outage", "known-outage", profile_id="backup")
    with state.db.connection() as conn:
        assert get_run_lease_summary(conn, "r-attach").finished == t_725.timestamp()
        assert get_run_lease_summary(conn, "r-known-outage").finished == t_725.timestamp()
