"""Provider keys follow a single allocation through cleanup. No real rentals."""

from __future__ import annotations

import asyncio
import json
import tarfile
from dataclasses import replace
from unittest.mock import AsyncMock

import pytest

from act_ci import infisical, overflow
from act_ci.config import load_settings
from act_ci.db import Database
from act_ci.overflow_budget import budget_snapshot, get_run_lease_summary
from act_ci.overflow_config import Overflow, OverflowProfile
from tests.test_compose_settings import COMPOSE_FILES, _apply_compose_env
from tests.test_infisical import SECRET, metadata
from tests.test_infisical import tls as tls  # noqa: PLC0414 - pytest fixture
from tests.test_infisical import vault as vault  # noqa: PLC0414 - pytest fixture
from tests.test_overflow_worker_multi import (
    FIXED_MID_MONTH,
    AccountFakeProvider,
    _enqueue,
    _FakeClock,
    _make_multi_setup,
    _two_profile_config,
)

KEY1 = "ibk_synthetic-one"
KEY2 = "ibk_synthetic-two"


def profile(pid="free", adapter="instabox", **extra):
    return {"id": pid, "adapter": adapter, "cpus": 4, "ram_mb": 8192, "repos": ["*"], **extra}


def config_file(tmp_path, pid="free", adapter="instabox"):
    obj = metadata(tmp_path)
    obj["aliases"]["runner"]["target"].update(profile=pid, adapter=adapter)
    path = tmp_path / "source-config"
    path.write_text(json.dumps(obj))
    return str(path)


@pytest.mark.parametrize("stack", COMPOSE_FILES)
@pytest.mark.parametrize("mode", ["legacy", "multiple", "mixed"])
def test_environment_and_compose_lookup_is_offline(tmp_path, monkeypatch, stack, mode):
    env = {"KONRO_INFISICAL_CONFIG_FILE": config_file(tmp_path, "instabox" if mode == "legacy" else "free")}
    if mode == "legacy":
        env.update(KONRO_OVERFLOW_PROVIDER="instabox", KONRO_OVERFLOW_API_KEY_ALIAS="runner")
    else:
        items = [profile(api_key_alias="runner")]
        if mode == "mixed":
            items.append(profile("paid", "daytona"))
            env.update(KONRO_OVERFLOW_API_KEYS=json.dumps({"paid": "synthetic"}))
        env.update(KONRO_OVERFLOW_PROVIDERS=json.dumps(items))
    _apply_compose_env(stack, env, monkeypatch)
    cfg = load_settings()
    profiles = cfg.overflow.effective_profiles
    assert profiles[0].api_key_alias == "runner" and profiles[0].api_key == ""
    assert profiles[0].max_machines == 1 and profiles[0].usd_per_hour_micros == 0
    if mode == "mixed":
        assert profiles[1].api_key_alias is None and profiles[1].api_key == "synthetic"
    assert not cfg.infisical.client_secret_file.exists()
    assert "synthetic" not in repr(cfg.overflow)
    with pytest.raises(infisical.Unavailable):
        overflow.create_provider(profiles[0])


@pytest.mark.parametrize("case", ["both", "duplicate", "mismatch", "legacy", "wrong", "unknown", "null", "empty"])
def test_provider_destination_and_key_source_are_exclusive(tmp_path, monkeypatch, case):
    env = {"KONRO_INFISICAL_CONFIG_FILE": config_file(tmp_path)}
    if case in ("both", "mismatch"):
        env.update(KONRO_OVERFLOW_PROVIDER="instabox", KONRO_OVERFLOW_API_KEY_ALIAS="runner")
        if case == "both":
            env.update(KONRO_OVERFLOW_API_KEY=KEY1)
    else:
        item = profile(api_key_alias="runner")
        if case == "duplicate":
            env.update(KONRO_OVERFLOW_API_KEYS=json.dumps({"free": KEY1}))
        elif case == "legacy":
            env.update(KONRO_OVERFLOW_API_KEY_ALIAS="runner")
        elif case == "wrong":
            item["adapter"] = "daytona"
        elif case == "unknown":
            item["api_key_alias"] = "docs-tests"
        elif case == "null":
            item["api_key_alias"] = None
        else:
            item["api_key_alias"] = ""
        env.update(KONRO_OVERFLOW_PROVIDERS=json.dumps([item]))
    _apply_compose_env(COMPOSE_FILES[0], env, monkeypatch)
    with pytest.raises((RuntimeError, ValueError)) as caught:
        load_settings()
    assert KEY1 not in str(caught.value)


class Clients:
    def __init__(self):
        self.live = {}
        self.opened = []
        self.keys = []
        self.deletion_fails = False
        self.invisible = False
        self.started = asyncio.Event()
        self.finish = asyncio.Event()
        self.finish.set()

    def __call__(self, cfg):
        assert cfg.api_key and not cfg.api_key_alias
        self.keys.append(cfg.api_key)
        client = AccountFakeProvider(machine_id=f"box-{len(self.opened)}", live={} if self.invisible else self.live)
        self.opened.append(client)
        execute, delete, prepare = client.execute, client.delete, client.prepare

        async def run(argv):
            self.started.set()
            await self.finish.wait()
            assert not client.closed
            async for event in execute(argv):
                yield event

        async def release(machine):
            assert not client.closed
            if self.deletion_fails:
                raise RuntimeError(KEY1)
            await delete(machine)

        async def inspect(bundle):
            with tarfile.open(bundle) as archive:
                for entry in archive:
                    if entry.isfile():
                        data = archive.extractfile(entry).read()
                        assert KEY1.encode() not in data and KEY2.encode() not in data
            await prepare(bundle)

        client.execute, client.delete, client.prepare = run, release, inspect
        return client


def scoped(resolver, pid, adapter):
    reference = resolver.config.aliases["runner"]
    dest = infisical.Target("overflow", profile=pid, adapter=adapter)
    return infisical.Resolver(replace(resolver.config, aliases={"runner": replace(reference, targets=(dest,))}))


def key(mock, value):
    mock.read = 200, {"secret": dict(SECRET, secretKey="PROVIDER", secretValue=value)}


async def new_pool(state, cfg, resolver, clients):
    providers = await overflow.build_providers(cfg, factory=clients, resolver=resolver)
    worker = state.worker
    worker.pool = overflow.Pool(state.db, providers)
    return worker.pool


@pytest.mark.parametrize("adapter", ["daytona", "instabox"])
async def test_live_rotation_keeps_active_client_and_reloads_next_key(test_settings, tmp_path, vault, caplog, adapter):
    mock, resolver = vault
    resolver = scoped(resolver, adapter, adapter)
    first, second = (KEY1, KEY2) if adapter == "instabox" else ("cloud-one-synthetic", "cloud-two-synthetic")
    key(mock, first)
    cfg = Overflow(adapter=adapter, api_key_alias="runner", max_machines=1)
    state, _ = _make_multi_setup(test_settings, tmp_path, cfg)
    clients = Clients()
    pool = await new_pool(state, cfg, resolver, clients)
    worker = state.worker
    assert not mock.calls and not clients.keys
    clients.finish.clear()
    rid = _enqueue(state)
    running = asyncio.create_task(worker.execute_claimed_run(worker._claim_next([])))
    try:
        async with asyncio.timeout(6):
            await clients.started.wait()
        assert clients.keys == [first]
        key(mock, second)
        await pool.sweep()
        assert clients.keys == [first, second]
        assert not clients.opened[0].closed and clients.opened[1].closed
        assert list(clients.live) == ["box-0"]
    finally:
        clients.finish.set()
        await running
    assert state.db.get_run(rid)["status"] == "passed"
    assert clients.opened[0].closed and clients.opened[0].deleted == ["box-0"]
    next_run = _enqueue(state)
    await worker.execute_claimed_run(worker._claim_next([]))
    assert state.db.get_run(next_run)["status"] == "passed"
    assert clients.keys == [first, second, second]
    assert clients.opened[2].closed and clients.opened[2].deleted == ["box-2"] and not clients.live
    for secret in (first, second):
        assert secret not in repr(cfg) + repr(pool.providers) + caplog.text
        assert secret not in str(state.db.list_run_steps(rid))
        assert secret.encode() not in state.db.db_path.read_bytes()
    await pool.close()


@pytest.mark.parametrize("error", ["lookup", "invalid", "wrong-provider", "factory"])
async def test_lookup_failure_refunds_only_one_hold_and_never_tries_paid_backup(
    test_settings, tmp_path, vault, caplog, error, monkeypatch
):
    mock, resolver = vault
    cfg = _two_profile_config()
    primary = OverflowProfile("free", adapter="instabox", api_key_alias="runner")
    cfg = replace(cfg, profiles=(primary, cfg.profiles[1]))
    state, _ = _make_multi_setup(test_settings, tmp_path, cfg)
    paid = AccountFakeProvider()
    key(mock, {"invalid": " ", "wrong-provider": "cloud", "lookup": KEY1, "factory": KEY1}[error])
    if error == "lookup":
        mock.read = 403, {}

    def clients(profile):
        if profile.id == "backup":
            return paid
        raise RuntimeError(KEY1)

    await new_pool(state, cfg, resolver, clients)
    worker = state.worker
    rid = _enqueue(state)
    claimed = worker._claim_next([])
    assert claimed["overflow_profile_id"] == "free"
    await worker.execute_claimed_run(claimed)
    assert state.db.get_run(rid)["status"] == "queued"
    assert paid.create_calls == 0 and not paid.live and KEY1 not in caplog.text
    with state.db.connection() as conn:
        summary = get_run_lease_summary(conn, rid)
        assert summary.state == "released" and summary.estimated_usd_micros == 0
    assert not worker._claim_next([])
    local = worker._claim_next(["slot-0"])
    assert local["id"] == rid and local["assigned_slot"] == "slot-0"
    monkeypatch.setattr(worker, "_cleanup_slot_daemon_containers", AsyncMock(return_value=True))
    monkeypatch.setattr(worker, "_invoke_act", AsyncMock(return_value=0))
    await worker.execute_claimed_run(local)
    assert state.db.get_run(rid)["status"] == "passed"


@pytest.mark.parametrize("adapter", ["daytona", "instabox"])
async def test_failed_delete_survives_restart_key_outage_and_partial_visibility(
    test_settings, tmp_path, monkeypatch, caplog, vault, adapter
):
    mock, resolver = vault
    clock = _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    first, second = (KEY1, KEY2) if adapter == "instabox" else ("cloud-one-synthetic", "cloud-two-synthetic")
    key(mock, first)
    priced = adapter == "daytona"
    item = OverflowProfile(
        "west", adapter=adapter, api_key_alias="runner", max_machines=1,
        usd_per_hour_micros=400_000 if priced else None, usd_per_start_micros=20_000 if priced else None,
    )
    cfg = Overflow.from_profiles((item,), max_machines=1, max_usd_micros=150_000)
    state, _ = _make_multi_setup(test_settings, tmp_path, cfg)
    clients = Clients()
    clients.deletion_fails = True
    pool = await new_pool(state, cfg, scoped(resolver, "west", adapter), clients)
    rid = _enqueue(state)
    await state.worker.execute_claimed_run(state.worker._claim_next([]))
    assert state.db.get_run(rid)["status"] == "passed"
    assert list(clients.live) == ["box-0"]
    assert clients.opened[0].closed and clients.opened[0].create_calls == 1
    await pool.close()
    clock.advance(250)
    mock.read = 403, {}
    database = Database(state.db.db_path)
    reopened = await overflow.build_providers(cfg, factory=clients, resolver=scoped(resolver, "west", adapter))
    state.worker.pool = restarted = overflow.Pool(database, reopened)
    await restarted.sweep()
    assert clients.keys == [first]
    _enqueue(state)
    assert state.worker._claim_next([]) is None
    clients.invisible = True
    key(mock, second)
    await restarted.sweep()
    with database.connection() as conn:
        row = conn.execute("SELECT * FROM overflow_leases WHERE run_id=?", (rid,)).fetchone()
        assert row["finished"] is None and row["machine"] == "box-0" and row["profile_id"] == "west"
        snap = budget_snapshot(conn, cfg, clock.dt)
        assert snap.profiles[0].usd.total == (120_000 if priced else 0)
    assert state.worker._claim_next([]) is None
    clients.invisible = clients.deletion_fails = False
    clients.live["other"] = {"konro": "other-owner", "run": "other-run"}
    await restarted.sweep()
    assert list(clients.live) == ["other"]
    assert clients.opened[-1].deleted == ["box-0"]
    assert all(c.closed for c in clients.opened)
    assert sum(c.create_calls for c in clients.opened) == 1
    with database.connection() as conn:
        summary = get_run_lease_summary(conn, rid, now=clock.dt)
        assert summary.state == "settled" and summary.machine == "box-0"
        assert not summary.finished_inferred
    assert KEY1 not in caplog.text
    await restarted.close()


async def test_real_instabox_adapters_share_admission_lock_across_key_generations(vault):
    mock, resolver = vault
    cfg = Overflow.from_profiles((
        OverflowProfile("free", adapter="instabox", api_key_alias="runner"),
        OverflowProfile("fixed", adapter="instabox", api_key=KEY2),
    ))
    key(mock, KEY1)
    providers = await overflow.build_providers(cfg, resolver=resolver)
    async with overflow._session(providers["free"]) as original:
        key(mock, KEY2)
        async with overflow._session(providers["free"]) as rotated:
            assert original is not rotated
            assert original.admission_gate is rotated.admission_gate is providers["fixed"].admission_gate
        assert rotated.api.is_closed and not original.api.is_closed
    assert original.api.is_closed
    await providers["fixed"].close()


@pytest.mark.parametrize("lookup_failed", [False, True])
async def test_refused_session_is_closed_before_opening_backup(
    test_settings, tmp_path, lookup_failed
):
    cfg = _two_profile_config()
    profiles = tuple(replace(p, api_key="", api_key_alias=p.id + "_key") for p in cfg.profiles)
    cfg = replace(cfg, profiles=profiles)
    state, _ = _make_multi_setup(test_settings, tmp_path, cfg)
    opened = []

    class Source:
        async def resolve(self, alias, target):
            assert alias == target.profile + "_key"
            if target.profile == "backup":
                assert len(opened) == 1 and opened[0].closed
                if lookup_failed:
                    raise infisical.Unavailable
            return "synthetic-" + target.profile

    def factory(profile):
        client = AccountFakeProvider()
        if profile.id == "primary":
            client.create_error = overflow.NotProvisioned()
        opened.append(client)
        return client

    await new_pool(state, cfg, Source(), factory)
    worker = state.worker
    rid = _enqueue(state)
    await worker.execute_claimed_run(worker._claim_next([]))
    assert state.db.get_run(rid)["status"] == ("queued" if lookup_failed else "passed")
    assert len(opened) == (1 if lookup_failed else 2)
    assert all(c.closed and c.create_calls == 1 for c in opened)
    with state.db.connection() as conn:
        summary = get_run_lease_summary(conn, rid)
        assert summary.profile_id == "backup"
        assert summary.state == ("released" if lookup_failed else "settled")


def test_cli_checks_bound_profile_only_without_printing_values(vault, monkeypatch, capsys, test_settings):
    from act_ci import cli

    mock, resolver = vault
    key(mock, KEY1)
    cfg = replace(test_settings, infisical=scoped(resolver, "instabox", "instabox").config,
                  overflow=Overflow(adapter="instabox", api_key_alias="runner"))
    monkeypatch.setattr(cli, "load_settings", lambda: cfg)
    assert cli._check_provider(["other"]) == 2 and not mock.calls
    assert cli._check_provider(["instabox"]) == 0
    mock.read = 403, {"error": KEY1}
    assert cli._check_provider(["instabox"]) == 1
    output = capsys.readouterr()
    assert output.out == "Provider binding readable.\n"
    assert output.err == "No matching provider binding.\nProvider binding unavailable.\n"
    assert KEY1 not in output.out + output.err
