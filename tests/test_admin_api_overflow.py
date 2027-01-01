"""Admin API tests for #75 overflow budgets, pause/resume, run details and queue privacy."""

from __future__ import annotations

import asyncio
import dataclasses
import sqlite3
import threading
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from act_ci import admin_api_admin, live_logs, overflow_budget, runner
from act_ci.admin_api_admin_models import AdminOverflowBudgets
from act_ci.admin_api_models import AdminRunDetails
from act_ci.admin_auth import CSRF_HEADER
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.models import TriggerRunRequest
from act_ci.overflow_config import LEGACY_PROFILE_ID, Overflow, OverflowProfile
from act_ci.ui_routes import ADMIN_PRINCIPAL

ORIGIN = "http://testserver"
PASSWORD = "correct-horse-battery"
PRIMARY_SECRET = "SYNTHETIC_API_KEY_PRIMARY_91a2b3c4"
BACKUP_SECRET = "SYNTHETIC_API_KEY_BACKUP_56d7e8f9"
IMAGE_MARKER = "registry.internal.invalid/secret-image:v42"
TRUSTED_REPO_MARKER = "secret-trusted-repo-alpha"


def _two_profile_overflow(
    *,
    after_seconds: int = 0,
    global_max_machines: int | None = 3,
    global_max_hours: float | None = 20.0,
    global_max_usd_micros: int | None = 60_000_000,
    primary_max_machines: int | None = 2,
    primary_max_hours: float | None = 10.0,
    primary_max_usd_micros: int | None = 20_000_000,
    primary_usd_per_hour_micros: int | None = 400_000,
    primary_usd_per_start_micros: int | None = 20_000,
    primary_repos: tuple[str, ...] = (TRUSTED_REPO_MARKER,),
    backup_max_machines: int | None = 2,
    backup_max_hours: float | None = 15.0,
    backup_max_usd_micros: int | None = 50_000_000,
    backup_usd_per_hour_micros: int | None = 800_000,
    backup_usd_per_start_micros: int | None = 50_000,
    backup_repos: tuple[str, ...] = ("*",),
) -> Overflow:
    p1 = OverflowProfile(
        id="primary",
        adapter="daytona",
        api_key=PRIMARY_SECRET,
        cpus=4,
        ram_mb=8192,
        max_machines=primary_max_machines,
        max_hours=primary_max_hours,
        max_usd_micros=primary_max_usd_micros,
        usd_per_hour_micros=primary_usd_per_hour_micros,
        usd_per_start_micros=primary_usd_per_start_micros,
        image=IMAGE_MARKER,
        repos=primary_repos,
    )
    p2 = OverflowProfile(
        id="backup",
        adapter="daytona",
        api_key=BACKUP_SECRET,
        cpus=8,
        ram_mb=16384,
        max_machines=backup_max_machines,
        max_hours=backup_max_hours,
        max_usd_micros=backup_max_usd_micros,
        usd_per_hour_micros=backup_usd_per_hour_micros,
        usd_per_start_micros=backup_usd_per_start_micros,
        image=IMAGE_MARKER,
        repos=backup_repos,
    )
    return Overflow.from_profiles(
        (p1, p2),
        after_seconds=after_seconds,
        max_machines=global_max_machines,
        max_hours=global_max_hours,
        max_usd_micros=global_max_usd_micros,
    )


def _make_app(test_settings: Settings, *, overflow: Overflow | None, **extra: Any) -> FastAPI:
    cfg = dataclasses.replace(test_settings, overflow=overflow, **extra)
    return create_app(cfg)


def _csrf(client: TestClient) -> str:
    resp = client.get("/admin/api/session")
    assert resp.status_code == 200, resp.text
    return resp.json()["csrf_token"]


def _put(
    client: TestClient,
    url: str,
    body: Any,
    *,
    csrf: bool = True,
    headers: dict[str, str] | None = None,
) -> Any:
    sent = {"Origin": ORIGIN, "Sec-Fetch-Site": "same-origin"}
    if csrf:
        sent[CSRF_HEADER] = _csrf(client)
    if headers:
        sent.update(headers)
    return client.put(url, json=body, headers=sent)


def _add_repo(
    app: FastAPI,
    name: str = TRUSTED_REPO_MARKER,
    *,
    allow_overflow: bool = True,
    timeout_seconds: int = 720,
    git_url: str | None = None,
    job_allowed_networks: str = "",
    runner_build: str = "off",
) -> dict[str, Any]:
    repo = app.state.service.create_repo_admin(
        name=name,
        git_url=git_url or f"https://example.invalid/{name}.git",
        credential_type="none",
        timeout_seconds=timeout_seconds,
        allow_overflow=allow_overflow,
    )
    if job_allowed_networks:
        app.state.service.set_job_allowed_networks_admin(repo["id"], job_allowed_networks)
    if runner_build != "off":
        app.state.service.set_runner_build_admin(repo["id"], runner_build)
    return repo


def _create_run(
    app: FastAPI,
    repo_name: str = TRUSTED_REPO_MARKER,
    *,
    created_at: datetime | None = None,
    status: str = "queued",
    private: bool = False,
) -> str:
    run = app.state.service.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo_name, private=private)
    )
    if created_at is not None or status != "queued":
        with app.state.db.connection(write=True) as conn:
            if created_at is not None:
                ts = created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
                conn.execute("UPDATE runs SET created_at = ? WHERE id = ?", (ts, run.id))
            if status != "queued":
                conn.execute("UPDATE runs SET status = ? WHERE id = ?", (status, run.id))
    return run.id


def _insert_lease(
    app: FastAPI,
    run_id: str,
    *,
    profile_id: str = "primary",
    started: float,
    reserved_until: float,
    requested: float | None = None,
    finished: float | None = None,
    machine: str | None = None,
    usd_per_hour_micros: int | None = 400_000,
    usd_per_start_micros: int | None = 20_000,
    timeout_seconds: int | None = 720,
    finished_inferred: int = 0,
) -> None:
    with app.state.db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, timeout_seconds, usd_per_hour_micros, usd_per_start_micros,
                finished_inferred
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                run_id,
                machine,
                requested,
                started,
                reserved_until,
                finished,
                profile_id,
                timeout_seconds,
                usd_per_hour_micros,
                usd_per_start_micros,
                finished_inferred,
            ),
        )


def _occupy_local_slot(app: FastAPI, run_id: str, slot_id: str = "slot-0") -> None:
    with app.state.db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (run_id,))
        conn.execute(
            """
            INSERT INTO run_resources(run_id, slot_id, reservation_active, updated_at)
            VALUES (?, ?, 1, ?)
            ON CONFLICT(run_id) DO UPDATE SET
                slot_id = excluded.slot_id,
                reservation_active = 1,
                updated_at = excluded.updated_at
            """,
            (run_id, slot_id, "2026-06-15T12:00:00.000000Z"),
        )


# ---- Auth, CSRF, Origin, Bearer and Disabled Mode ----


def test_overflow_routes_enforce_auth_csrf_origin_and_bearer_refusal(
    test_settings: Settings,
) -> None:
    cfg = _two_profile_overflow()
    routes = [
        ("GET", "/admin/api/overflow", None),
        ("PUT", "/admin/api/overflow/pause", {"paused": True}),
        ("PUT", "/admin/api/overflow/profiles/primary/pause", {"paused": True}),
    ]

    pw_app = _make_app(test_settings, overflow=cfg, admin_password_env=PASSWORD)
    with TestClient(pw_app, follow_redirects=False) as signed_out:
        for method, url, body in routes:
            resp = signed_out.request(method, url, json=body, headers={"Origin": ORIGIN})
            assert (resp.status_code, resp.json()["code"]) == (401, "login_required"), url
            assert resp.headers["cache-control"] == "no-store"
            assert PRIMARY_SECRET not in resp.text and BACKUP_SECRET not in resp.text

    app = _make_app(test_settings, overflow=cfg)
    with TestClient(app, client=("10.1.2.3", 5000)) as remote_client:
        for method, url, body in routes:
            resp = remote_client.request(method, url, json=body, headers={"Origin": ORIGIN})
            assert (resp.status_code, resp.json()["code"]) == (403, "access_refused"), url

    _, op_token = app.state.service.create_token(name="op", role="operator")
    _, viewer_token = app.state.service.create_token(name="vw", role="viewer")
    with TestClient(app) as client:
        for token in (op_token, viewer_token):
            for method, url, body in routes:
                resp = client.request(
                    method,
                    url,
                    json=body,
                    headers={"Origin": ORIGIN, "Authorization": f"Bearer {token}"},
                )
                assert (resp.status_code, resp.json()["code"]) == (403, "bearer_rejected"), url

        for method, url, body in routes:
            if method == "GET":
                continue
            no_csrf = _put(client, url, body, csrf=False)
            assert (no_csrf.status_code, no_csrf.json()["code"]) == (403, "csrf_invalid"), url
            cross = _put(client, url, body, headers={"Origin": "https://evil.example"})
            assert (cross.status_code, cross.json()["code"]) == (403, "origin_rejected"), url

        # Failed requests left pause state untouched.
        assert app.state.db.get_overflow_pauses() == (False, frozenset())


def test_overflow_disabled_mode_and_conflict_on_pause(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(admin_api_admin, "_utc_now", lambda: now)

    app = _make_app(test_settings, overflow=None)
    with TestClient(app) as client:
        resp = client.get("/admin/api/overflow")
        assert resp.status_code == 200, resp.text
        parsed = AdminOverflowBudgets.model_validate(resp.json())
        assert parsed.enabled is False
        assert parsed.period_start == "2026-06-01T00:00:00Z"
        assert parsed.next_reset == "2026-07-01T00:00:00Z"
        assert parsed.as_of == "2026-06-15T12:00:00Z"
        assert parsed.server is None
        assert parsed.profiles == []
        assert parsed.removed_profiles == []

        for url in ("/admin/api/overflow/pause", "/admin/api/overflow/profiles/primary/pause"):
            refused = _put(client, url, {"paused": True})
            assert refused.status_code == 409
            assert refused.json() == {
                "detail": "Overflow is not configured",
                "code": "conflict",
            }


def test_pause_bad_requests_and_unknown_profiles_never_echo_inputs(
    test_settings: Settings,
) -> None:
    cfg = _two_profile_overflow()
    app = _make_app(test_settings, overflow=cfg)
    # Add a retired profile row to verify retired profiles cannot be paused as configured ones.
    t0 = datetime(2026, 6, 10, 0, 0, tzinfo=UTC).timestamp()
    _insert_lease(
        app,
        "run_retired",
        profile_id="retired-old",
        started=t0,
        requested=t0,
        reserved_until=t0 + 900,
        finished=t0 + 180,
        machine="old-box",
    )

    with TestClient(app) as client:
        for bad_body in (
            {},
            {"paused": "SEKRIT_BOOL"},
            {"paused": 1},
            {"paused": None},
            {"paused": True, "SEKRIT_EXTRA": "SEKRIT_VAL"},
        ):
            for url in ("/admin/api/overflow/pause", "/admin/api/overflow/profiles/primary/pause"):
                resp = _put(client, url, bad_body)
                assert (resp.status_code, resp.json()["code"]) == (422, "invalid_request"), (
                    url,
                    bad_body,
                )
                assert "SEKRIT" not in resp.text

        # Malformed profile IDs fail with 422 and never echo the value.
        for bad_id in ("UPPER_SEKRIT", "bad!sekrit", "a" * 65):
            resp = _put(client, f"/admin/api/overflow/profiles/{bad_id}/pause", {"paused": True})
            assert (resp.status_code, resp.json()["code"]) == (422, "invalid_request"), bad_id
            assert bad_id not in resp.text and "SEKRIT" not in resp.text and "sekrit" not in resp.text

        # Unknown and retired profile IDs fail with 404 and never echo the ID.
        for missing_id in ("missing-sekrit-id", "retired-old"):
            resp = _put(
                client, f"/admin/api/overflow/profiles/{missing_id}/pause", {"paused": True}
            )
            assert resp.status_code == 404
            assert resp.json() == {"detail": "Overflow profile not found", "code": "not_found"}
            assert missing_id not in resp.text


# ---- Pause Persistence, Admission, Zero Caps and Safe Data Subset ----


def test_pause_resume_persists_controls_admission_and_never_bypasses_zero_caps(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(admin_api_admin, "_utc_now", lambda: now)

    cfg = _two_profile_overflow(
        primary_repos=("*",),
        backup_repos=("*",),
        backup_max_usd_micros=0,  # Zero cap on backup must remain blocked even after resume.
    )
    app = _make_app(test_settings, overflow=cfg)
    _add_repo(app, "demo", allow_overflow=True)
    woke = 0
    orig_wake = app.state.service.on_run_enqueued

    def count_wake() -> None:
        nonlocal woke
        woke += 1
        if orig_wake:
            orig_wake()

    app.state.service.on_run_enqueued = count_wake

    with TestClient(app) as client:
        # Pausing primary blocks primary while backup remains blocked by its zero USD cap.
        resp = _put(client, "/admin/api/overflow/profiles/primary/pause", {"paused": True})
        assert resp.status_code == 200, resp.text
        data = AdminOverflowBudgets.model_validate(resp.json())
        assert data.server is not None and data.server.paused is False
        assert data.server.can_accept_new is False
        assert data.server.block_reason == "all_profiles_blocked"
        p1, p2 = data.profiles
        assert (p1.id, p1.paused, p1.effectively_paused, p1.block_reason) == (
            "primary",
            True,
            True,
            "profile_paused",
        )
        assert (p2.id, p2.paused, p2.effectively_paused, p2.block_reason) == (
            "backup",
            False,
            False,
            "profile_usd_exhausted",
        )
        assert woke == 0

        # Idempotent pause and global pause do not wake the worker.
        again = _put(client, "/admin/api/overflow/profiles/primary/pause", {"paused": True})
        assert again.status_code == 200 and again.json()["profiles"][0]["paused"] is True

        g_paused = _put(client, "/admin/api/overflow/pause", {"paused": True})
        assert g_paused.status_code == 200
        g_data = AdminOverflowBudgets.model_validate(g_paused.json())
        assert g_data.server is not None and g_data.server.paused is True
        assert g_data.server.block_reason == "global_paused"
        assert all(p.effectively_paused for p in g_data.profiles)
        assert woke == 0

        # Queued run cannot be claimed while paused.
        run_id = _create_run(app, "demo", created_at=now - timedelta(seconds=300))
        claimed = app.state.db.claim_next_run(
            healthy_slots=["overflow-0"],
            ram_budget_mb=None,
            cpu_budget=None,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
            now_dt=now,
            remote=cfg,
        )
        assert claimed is None

    # Restart app on the same database and verify both global and profile pause states persist.
    woke = 0
    reopened = _make_app(test_settings, overflow=cfg)
    reopened.state.service.on_run_enqueued = count_wake
    with TestClient(reopened) as client:
        after_restart = AdminOverflowBudgets.model_validate(client.get("/admin/api/overflow").json())
        assert after_restart.server is not None and after_restart.server.paused is True
        assert after_restart.profiles[0].paused is True

        # Resuming global keeps primary paused and backup blocked by its zero USD cap.
        resumed_global = AdminOverflowBudgets.model_validate(
            _put(client, "/admin/api/overflow/pause", {"paused": False}).json()
        )
        assert resumed_global.server is not None and resumed_global.server.paused is False
        assert resumed_global.profiles[0].paused is True
        assert resumed_global.profiles[1].can_accept_new is False
        assert resumed_global.profiles[1].block_reason == "profile_usd_exhausted"
        assert woke == 1

        # Explicitly resuming backup cannot bypass its zero USD cap.
        resumed_backup = AdminOverflowBudgets.model_validate(
            _put(client, "/admin/api/overflow/profiles/backup/pause", {"paused": False}).json()
        )
        assert resumed_backup.profiles[1].paused is False
        assert resumed_backup.profiles[1].can_accept_new is False
        assert resumed_backup.profiles[1].usd.limit_usd_micros == 0
        assert resumed_backup.profiles[1].usd.threshold_state == "exhausted"
        assert resumed_backup.profiles[1].block_reason == "profile_usd_exhausted"

        # Resuming primary restores admission and wakes the worker.
        resumed_primary = AdminOverflowBudgets.model_validate(
            _put(client, "/admin/api/overflow/profiles/primary/pause", {"paused": False}).json()
        )
        assert resumed_primary.server is not None and resumed_primary.server.can_accept_new is True
        assert resumed_primary.profiles[0].can_accept_new is True
        assert resumed_primary.profiles[0].block_reason is None
        assert woke == 3

        claimed = reopened.state.db.claim_next_run(
            healthy_slots=["overflow-0"],
            ram_budget_mb=None,
            cpu_budget=None,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
            now_dt=now,
            remote=cfg,
        )
        assert claimed is not None and claimed["id"] == run_id
        assert claimed["overflow_profile_id"] == "primary"

        # Pausing after a run is already running does not touch the running run or its lease.
        _put(client, "/admin/api/overflow/pause", {"paused": True})
        assert reopened.state.db.get_run(run_id)["status"] == "running"
        with reopened.state.db.connection() as conn:
            lease = overflow_budget.get_run_lease_summary(conn, run_id, now=now)
        assert lease is not None and lease.state == "held"


@pytest.mark.parametrize(
    ("url", "profile_id"),
    [
        ("/admin/api/overflow/pause", None),
        ("/admin/api/overflow/profiles/primary/pause", "primary"),
    ],
)
async def test_pause_endpoints_do_not_block_event_loop_and_sample_clock_inside_write_lock(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    url: str,
    profile_id: str | None,
) -> None:
    cfg = _two_profile_overflow(primary_repos=("*",), backup_repos=("*",))
    app = _make_app(test_settings, overflow=cfg)
    june_ts = datetime(2026, 6, 15, 12, 0, tzinfo=UTC).timestamp()
    _insert_lease(
        app,
        "run_june_settled",
        profile_id="primary",
        started=june_ts,
        requested=june_ts,
        reserved_until=june_ts + 900,
        finished=june_ts + 180,
        machine="june-box",
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
    )
    with app.state.db.connection(write=True) as conn:
        overflow_budget.set_overflow_paused(
            conn,
            paused=True,
            profile_id=profile_id,
            now=datetime(2026, 6, 30, 23, 59, 0, tzinfo=UTC),
        )

    clock = [datetime(2026, 6, 30, 23, 59, 55, tzinfo=UTC)]
    monkeypatch.setattr(admin_api_admin, "_utc_now", lambda: clock[0])

    main_loop = asyncio.get_running_loop()
    main_thread = threading.get_ident()
    wake_calls: list[tuple[int, asyncio.AbstractEventLoop]] = []
    orig_wake = app.state.service.on_run_enqueued

    def record_wake() -> None:
        wake_calls.append((threading.get_ident(), asyncio.get_running_loop()))
        if orig_wake:
            orig_wake()

    app.state.service.on_run_enqueued = record_wake

    entered_write = asyncio.Event()
    watching_write = [False]
    db_threads: list[int] = []
    orig_connect = app.state.db._connect

    def spy_connect() -> sqlite3.Connection:
        conn = orig_connect()
        if watching_write[0]:
            db_threads.append(threading.get_ident())
            main_loop.call_soon_threadsafe(entered_write.set)
        return conn

    monkeypatch.setattr(app.state.db, "_connect", spy_connect)

    transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
    async with httpx.AsyncClient(transport=transport, base_url=ORIGIN) as http:
        session_resp = await http.get("/admin/api/session")
        assert session_resp.status_code == 200
        csrf = session_resp.json()["csrf_token"]

        ext_conn = sqlite3.connect(str(app.state.settings.db_path), isolation_level=None)
        try:
            ext_conn.execute("BEGIN IMMEDIATE;")
            watching_write[0] = True
            pause_task = asyncio.create_task(
                http.put(
                    url,
                    json={"paused": False},
                    headers={
                        "Origin": ORIGIN,
                        "Sec-Fetch-Site": "same-origin",
                        CSRF_HEADER: csrf,
                    },
                )
            )
            await asyncio.wait_for(entered_write.wait(), timeout=5.0)
            watching_write[0] = False
            assert not pause_task.done()
            assert len(db_threads) == 1 and db_threads[0] != main_thread

            concurrent_resp = await asyncio.wait_for(http.get("/admin/api/session"), timeout=5.0)
            assert concurrent_resp.status_code == 200
            assert not pause_task.done()
            assert wake_calls == []

            # Advance across the UTC month boundary while the pause request waits for the writer.
            clock[0] = datetime(2026, 7, 1, 0, 0, 5, tzinfo=UTC)
            ext_conn.execute("ROLLBACK;")

            pause_resp = await asyncio.wait_for(pause_task, timeout=5.0)
        finally:
            if ext_conn.in_transaction:
                ext_conn.execute("ROLLBACK;")
            ext_conn.close()

    assert pause_resp.status_code == 200, pause_resp.text
    parsed = AdminOverflowBudgets.model_validate(pause_resp.json())
    assert parsed.period_start == "2026-07-01T00:00:00Z"
    assert parsed.next_reset == "2026-08-01T00:00:00Z"
    assert parsed.as_of == "2026-07-01T00:00:05Z"
    assert parsed.server is not None
    assert parsed.server.paused is False
    assert parsed.server.usd.settled_usd_micros == 0
    assert parsed.profiles[0].paused is False
    assert wake_calls == [(main_thread, main_loop)]
    assert app.state.worker._wake_event.is_set()

    scope = overflow_budget.GLOBAL_PAUSE_SCOPE if profile_id is None else profile_id
    with app.state.db.connection(write=False) as conn:
        row = conn.execute(
            "SELECT paused, updated_at FROM overflow_pauses WHERE scope = ?",
            (scope,),
        ).fetchone()
    assert row is not None
    assert row["paused"] == 0
    assert row["updated_at"] == "2026-07-01T00:00:05.000000Z"


# ---- Thresholds, Unknown Prices, Historical Usage, Precision and Safe Subset ----


def test_overflow_snapshot_thresholds_projections_unknown_costs_and_safe_subset(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Exact midpoint of June 2026 (30 days -> 15 days elapsed => 2x projection multiplier).
    now = datetime(2026, 6, 16, 0, 0, tzinfo=UTC)
    monkeypatch.setattr(admin_api_admin, "_utc_now", lambda: now)

    cfg = _two_profile_overflow(
        global_max_machines=4,
        global_max_hours=10.0,
        global_max_usd_micros=2_000_000,  # $2.00
        primary_max_machines=2,
        primary_max_hours=4.0,
        primary_max_usd_micros=1_000_000,  # $1.00
        primary_usd_per_hour_micros=400_000,  # $0.40/h
        primary_usd_per_start_micros=20_000,  # $0.02/start
        backup_max_machines=2,
        backup_max_hours=None,  # unlimited hours
        backup_max_usd_micros=None,  # unlimited USD
        backup_usd_per_hour_micros=400_000,
        backup_usd_per_start_micros=0,
    )
    app = _make_app(test_settings, overflow=cfg)
    t_past = datetime(2026, 6, 10, 0, 0, tzinfo=UTC).timestamp()

    # 1) Settled lease on primary of 4500s at $0.40/h plus $0.02 start equals $0.52 (warning_50).
    _insert_lease(
        app,
        "run_p_settled",
        profile_id="primary",
        started=t_past,
        requested=t_past,
        reserved_until=t_past + 4500,
        finished=t_past + 4500,
        machine="m1",
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
    )
    # 2) Held active lease on primary of 2700s at $0.40/h plus $0.02 start equals $0.32.
    #    Total on primary = $0.84 -> warning_80! Projection = $0.52 * 2 + $0.32 = $1.36.
    _insert_lease(
        app,
        "run_p_held",
        profile_id="primary",
        started=now.timestamp(),
        requested=now.timestamp(),
        reserved_until=now.timestamp() + 2700,
        finished=None,
        machine="m2",
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
    )
    # 3) Removed historical profile with exact microdollar charge of 300s at $0.40/h plus $0.02 equals $0.053334.
    _insert_lease(
        app,
        "run_retired",
        profile_id="retired-east",
        started=t_past,
        requested=t_past,
        reserved_until=t_past + 900,
        finished=t_past + 300,
        machine="old-1",
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
    )

    with TestClient(app) as client:
        resp = client.get("/admin/api/overflow")
        assert resp.status_code == 200, resp.text
        raw_text = resp.text
        # Never expose API keys, image or trusted repo allowlist.
        assert PRIMARY_SECRET not in raw_text
        assert BACKUP_SECRET not in raw_text
        assert IMAGE_MARKER not in raw_text
        assert TRUSTED_REPO_MARKER not in raw_text
        for prof in resp.json()["profiles"]:
            assert not (set(prof) & {"api_key", "image", "repos", "cpus", "ram_mb"})

        data = AdminOverflowBudgets.model_validate(resp.json())
        assert data.enabled is True
        assert data.period_start == "2026-06-01T00:00:00Z"
        assert data.next_reset == "2026-07-01T00:00:00Z"
        assert data.server is not None
        assert data.server.has_quote is True
        assert data.server.active_machines == 1
        assert data.server.available_machines == 3
        assert data.server.has_active_hold is True
        assert data.server.pending_requested_leases == 1
        assert data.server.hours.limit_hours == pytest.approx(10.0)
        assert data.server.hours.settled_hours == pytest.approx(4800 / 3600)
        assert data.server.hours.held_hours == pytest.approx(2700 / 3600)
        assert data.server.usd.settled_usd_micros == 573_334
        assert data.server.usd.held_usd_micros == 320_000
        assert data.server.usd.total_usd_micros == 893_334
        assert data.server.usd.remaining_usd_micros == 2_000_000 - 893_334
        assert data.server.usd.threshold_state == "ok"

        p1, p2 = data.profiles
        assert (p1.priority, p2.priority) == (1, 2)
        assert p1.usd_per_hour_micros == 400_000
        assert p1.usd_per_start_micros == 20_000
        assert p1.usd.settled_usd_micros == 520_000
        assert p1.usd.held_usd_micros == 320_000
        assert p1.usd.total_usd_micros == 840_000
        assert p1.usd.remaining_usd_micros == 160_000
        assert p1.usd.projected_month_end_usd_micros == 1_360_000
        assert p1.usd.threshold_state == "warning_80"
        assert p1.hours.threshold_state == "warning_50"
        assert p1.has_active_hold is True

        # Backup has no caps -> unlimited.
        assert p2.hours.limit_hours is None and p2.hours.threshold_state == "unlimited"
        assert p2.usd.limit_usd_micros is None and p2.usd.threshold_state == "unlimited"

        # Historical removed profile preserves exact microdollar precision.
        assert len(data.removed_profiles) == 1
        hist = data.removed_profiles[0]
        assert hist.profile_id == "retired-east"
        assert hist.settled_usd_micros == 53_334
        assert hist.settled_hours == pytest.approx(300 / 3600)

    # Add an unpriced legacy lease -> USD cap fails closed with unknown_blocked.
    _insert_lease(
        app,
        "run_unpriced",
        profile_id="primary",
        started=t_past,
        requested=t_past,
        reserved_until=t_past + 1800,
        finished=t_past + 1800,
        machine="legacy-1",
        usd_per_hour_micros=None,
        usd_per_start_micros=None,
    )
    with TestClient(app) as client:
        unknown = AdminOverflowBudgets.model_validate(client.get("/admin/api/overflow").json())
        assert unknown.server is not None
        assert unknown.server.unknown_cost_leases == 1
        assert unknown.server.unknown_cost_hours == pytest.approx(0.5)
        assert unknown.server.usd.has_unknown_cost is True
        assert unknown.server.usd.threshold_state == "unknown_blocked"
        assert unknown.server.usd.remaining_usd_micros is None
        assert unknown.server.usd.projected_month_end_usd_micros is None
        assert unknown.server.block_reason == "global_usd_unknown"
        assert unknown.server.can_accept_new is False
        assert unknown.profiles[0].usd.threshold_state == "unknown_blocked"


def test_overflow_no_quote_and_single_provider_usd_budget(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(admin_api_admin, "_utc_now", lambda: now)

    # Unpriced legacy single-provider configuration -> no_quote.
    unpriced_cfg = Overflow(api_key=PRIMARY_SECRET, max_hours=100.0)
    app_unpriced = _make_app(test_settings, overflow=unpriced_cfg)
    with TestClient(app_unpriced) as client:
        data = AdminOverflowBudgets.model_validate(client.get("/admin/api/overflow").json())
        assert data.server is not None
        assert data.server.has_quote is False
        assert data.server.usd.limit_usd_micros is None
        assert data.server.usd.threshold_state == "no_quote"
        assert len(data.profiles) == 1
        assert data.profiles[0].id == LEGACY_PROFILE_ID
        assert data.profiles[0].has_quote is False
        assert data.profiles[0].usd.threshold_state == "no_quote"
        assert data.profiles[0].usd_per_hour_micros is None
        assert data.profiles[0].usd_per_start_micros is None

    # Priced single-provider with USD cap (no second provider needed).
    priced_cfg = Overflow(
        api_key=PRIMARY_SECRET,
        max_hours=100.0,
        max_usd_micros=10_000_000,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
    )
    app_priced = _make_app(test_settings, overflow=priced_cfg)
    with TestClient(app_priced) as client:
        data = AdminOverflowBudgets.model_validate(client.get("/admin/api/overflow").json())
        assert data.server is not None and data.server.has_quote is True
        assert data.server.usd.limit_usd_micros == 10_000_000
        assert data.server.usd.threshold_state == "ok"
        assert data.profiles[0].usd_per_hour_micros == 400_000
        assert data.profiles[0].usd_per_start_micros == 20_000


def test_instabox_free_budget_and_pause(test_settings: Settings) -> None:
    cfg = Overflow(api_key="ibk_synthetic_api_key", adapter="instabox", max_usd_micros=1)
    with TestClient(_make_app(test_settings, overflow=cfg)) as client:
        resp = client.get("/admin/api/overflow")
        assert resp.status_code == 200 and cfg.api_key not in resp.text
        data = AdminOverflowBudgets.model_validate(resp.json())
        assert data.server is not None and data.server.has_quote
        assert data.server.usd.remaining_usd_micros == 1
        (profile,) = data.profiles
        assert profile.id == profile.adapter == "instabox"
        assert profile.has_quote and profile.can_accept_new
        assert profile.usd_per_hour_micros == profile.usd_per_start_micros == 0
        assert profile.available_machines == profile.max_machines == 1
        url = "/admin/api/overflow/profiles/instabox/pause"
        for paused in (True, False):
            change = _put(client, url, {"paused": paused})
            assert change.status_code == 200 and cfg.api_key not in change.text
            data = AdminOverflowBudgets.model_validate(client.get("/admin/api/overflow").json())
            assert data.profiles[0].paused is paused
            assert data.profiles[0].can_accept_new is not paused


def test_overflow_read_uses_single_consistent_snapshot(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _two_profile_overflow()
    app = _make_app(test_settings, overflow=cfg)
    in_tx_states: list[bool] = []
    orig_snapshot = overflow_budget.budget_snapshot

    def spy_snapshot(conn, overflow_cfg, now):
        in_tx_states.append(conn.in_transaction)
        return orig_snapshot(conn, overflow_cfg, now)

    monkeypatch.setattr(overflow_budget, "budget_snapshot", spy_snapshot)
    with TestClient(app) as client:
        resp = client.get("/admin/api/overflow")
        assert resp.status_code == 200
    assert in_tx_states == [True]


# ---- Run Details Pending -> Final on Local Fallback, Unrequested Releases and Public Boundary ----


def test_run_details_overflow_states_local_fallback_and_public_api_boundary(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    t0 = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    clock = [t0]
    monkeypatch.setattr(live_logs, "_utc_now", lambda: clock[0])

    cfg = _two_profile_overflow(primary_repos=("*",))
    app = _make_app(test_settings, overflow=cfg)
    _add_repo(app, "demo", allow_overflow=True)
    _, op_token = app.state.service.create_token(name="op", role="operator")
    _, vw_token = app.state.service.create_token(name="vw", role="viewer")

    # 1. Local-only run leaves overflow null.
    local_run = _create_run(app, "demo", status="passed")
    # 2. Unrequested released hold leaves overflow null so it does not show as rented.
    released_run = _create_run(app, "demo", status="passed")
    _insert_lease(
        app,
        released_run,
        profile_id="primary",
        started=t0.timestamp(),
        requested=None,
        reserved_until=t0.timestamp() + 900,
        finished=t0.timestamp(),
        machine=None,
    )
    # 3. Held lease before provider create request has state held and usage_pending false.
    held_run = _create_run(app, "demo", status="running")
    _insert_lease(
        app,
        held_run,
        profile_id="primary",
        started=t0.timestamp(),
        requested=None,
        reserved_until=t0.timestamp() + 900,
        finished=None,
        machine=None,
    )
    # 4. Pending cleanup after local fallback (run already passed locally on slot-0!).
    fallback_run = _create_run(app, "demo", status="passed")
    with app.state.db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO run_resources(run_id, slot_id, reservation_active, updated_at)
            VALUES (?, 'slot-0', 0, ?)
            """,
            (fallback_run, "2026-06-15T12:03:00.000000Z"),
        )
    _insert_lease(
        app,
        fallback_run,
        profile_id="backup",
        started=t0.timestamp(),
        requested=t0.timestamp(),
        reserved_until=t0.timestamp() + 900,
        finished=None,
        machine="backup-box-1",
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
    )
    # 5. Unpriced legacy settled lease has cost_unknown true and estimated_usd_micros null.
    unpriced_run = _create_run(app, "demo", status="passed")
    _insert_lease(
        app,
        unpriced_run,
        profile_id=LEGACY_PROFILE_ID,
        started=t0.timestamp(),
        requested=t0.timestamp(),
        reserved_until=t0.timestamp() + 900,
        finished=t0.timestamp() + 180,
        machine="legacy-box",
        usd_per_hour_micros=None,
        usd_per_start_micros=None,
    )

    with TestClient(app) as client:
        for rid in (local_run, released_run):
            body = client.get(f"/admin/api/runs/{rid}").json()
            parsed = AdminRunDetails.model_validate(body)
            assert parsed.model_dump(mode="json") == body
            assert parsed.overflow is None
            assert parsed.overflow_block_reason is None

        held_body = client.get(f"/admin/api/runs/{held_run}").json()
        held_parsed = AdminRunDetails.model_validate(held_body)
        assert held_parsed.model_dump(mode="json") == held_body
        assert held_parsed.overflow_block_reason is None
        assert held_parsed.overflow is not None
        assert held_parsed.overflow.profile_id == "primary"
        assert held_parsed.overflow.state == "held"
        assert held_parsed.overflow.usage_pending is False
        assert held_parsed.overflow.finished_inferred is False
        assert held_parsed.overflow.minutes is None
        assert held_parsed.overflow.held_minutes == pytest.approx(15.0)
        assert held_parsed.overflow.estimated_usd_micros is None
        assert held_parsed.overflow.held_usd_micros == 120_000
        assert held_parsed.overflow.cost_unknown is False

        # Pending state persists even though the run already passed locally.
        pending_body = client.get(f"/admin/api/runs/{fallback_run}").json()
        pending = AdminRunDetails.model_validate(pending_body)
        assert pending.model_dump(mode="json") == pending_body
        assert pending.run.status == "passed"
        assert pending.run.resources is not None
        assert pending.run.resources.slot_id == "slot-0"
        assert pending.run.resources.overflow_usage_pending is True
        assert pending.run.resources.overflow_machine == "backup-box-1"
        assert pending.run.resources.overflow_minutes is None
        assert pending.overflow is not None
        assert pending.overflow.profile_id == "backup"
        assert pending.overflow.machine == "backup-box-1"
        assert pending.overflow.state == "pending"
        assert pending.overflow.usage_pending is True
        assert pending.overflow.finished_inferred is False
        assert pending.overflow.minutes is None
        assert pending.overflow.held_minutes == pytest.approx(15.0)
        assert pending.overflow.estimated_usd_micros is None
        assert pending.overflow.held_usd_micros == 120_000
        assert pending.overflow.cost_unknown is False
        assert pending.overflow.overrun is False

        # If cleanup drags past reserved_until, pending overrun and held USD increase.
        clock[0] = t0 + timedelta(seconds=1800)
        overrun = AdminRunDetails.model_validate(client.get(f"/admin/api/runs/{fallback_run}").json())
        assert overrun.overflow is not None
        assert overrun.overflow.overrun is True
        assert overrun.overflow.held_minutes == pytest.approx(30.0)
        assert overrun.overflow.held_usd_micros == 220_000
        clock[0] = t0

        # Public API tokens never receive profile_id, estimated USD or billing fields.
        for token in (op_token, vw_token):
            pub = client.get(
                f"/api/v1/runs/{fallback_run}",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert pub.status_code == 200
            pub_json = pub.json()
            assert "overflow" not in pub_json
            assert "overflow_block_reason" not in pub_json
            assert "profile_id" not in pub.text
            assert "usd_micros" not in pub.text
            assert PRIMARY_SECRET not in pub.text and BACKUP_SECRET not in pub.text
            # #74 resource fields remain preserved.
            assert pub_json["resources"]["overflow_usage_pending"] is True
            assert pub_json["resources"]["overflow_machine"] == "backup-box-1"

        # Confirm deletion after 180s -> transitions from pending to final ($0.04 and 3 min).
        with app.state.db.connection(write=True) as conn:
            conn.execute(
                "UPDATE overflow_leases SET finished = ? WHERE run_id = ?",
                (t0.timestamp() + 180, fallback_run),
            )
        final_body = client.get(f"/admin/api/runs/{fallback_run}").json()
        final = AdminRunDetails.model_validate(final_body)
        assert final.model_dump(mode="json") == final_body
        assert final.run.resources is not None
        assert final.run.resources.overflow_usage_pending is False
        assert final.run.resources.overflow_minutes == pytest.approx(3.0)
        assert final.overflow is not None
        assert final.overflow.profile_id == "backup"
        assert final.overflow.state == "settled"
        assert final.overflow.usage_pending is False
        assert final.overflow.finished_inferred is False
        assert final.overflow.minutes == pytest.approx(3.0)
        assert final.overflow.held_minutes is None
        assert final.overflow.estimated_usd_micros == 40_000
        assert final.overflow.held_usd_micros is None
        assert final.overflow.cost_unknown is False

        # Legacy unpriced lease reports cost_unknown=True and null USD.
        unpriced_body = client.get(f"/admin/api/runs/{unpriced_run}").json()
        unpriced = AdminRunDetails.model_validate(unpriced_body)
        assert unpriced.overflow is not None
        assert unpriced.overflow.profile_id == LEGACY_PROFILE_ID
        assert unpriced.overflow.state == "settled"
        assert unpriced.overflow.finished_inferred is False
        assert unpriced.overflow.minutes == pytest.approx(3.0)
        assert unpriced.overflow.estimated_usd_micros is None
        assert unpriced.overflow.held_usd_micros is None
        assert unpriced.overflow.cost_unknown is True


def test_run_details_inferred_settlement_transition_privacy_and_legacy_fallback(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from types import SimpleNamespace

    from act_ci.admin_api_models import AdminRunOverflow

    t0 = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    clock = [t0 + timedelta(seconds=125)]
    monkeypatch.setattr(live_logs, "_utc_now", lambda: clock[0])

    app = _make_app(test_settings, overflow=_two_profile_overflow())
    _add_repo(app, "demo")
    _, op_token = app.state.service.create_token(name="op", role="operator")
    _, vw_token = app.state.service.create_token(name="vw", role="viewer")

    # Local fallback after lost create, settled by absence at T+125 ($0.80/h + $0.05/start).
    lost_run = _create_run(app, "demo", status="passed")
    with app.state.db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO run_resources(run_id, slot_id, reservation_active, updated_at)
            VALUES (?, 'slot-0', 0, ?)
            """,
            (lost_run, "2026-06-15T12:00:30.000000Z"),
        )
    _insert_lease(
        app,
        lost_run,
        profile_id="backup",
        started=t0.timestamp(),
        requested=t0.timestamp(),
        reserved_until=t0.timestamp() + 900,
        finished=t0.timestamp() + 125,
        machine=None,
        usd_per_hour_micros=800_000,
        usd_per_start_micros=50_000,
        finished_inferred=1,
    )

    # Known-ID and unpriced inferred cases.
    known_run = _create_run(app, "demo", status="passed")
    _insert_lease(
        app,
        known_run,
        profile_id="backup",
        started=t0.timestamp(),
        requested=t0.timestamp(),
        reserved_until=t0.timestamp() + 900,
        finished=t0.timestamp() + 125,
        machine="known-box-9",
        usd_per_hour_micros=None,
        usd_per_start_micros=None,
        finished_inferred=1,
    )

    with TestClient(app) as client:
        inferred_body = client.get(f"/admin/api/runs/{lost_run}").json()
        inferred = AdminRunDetails.model_validate(inferred_body)
        assert inferred.model_dump(mode="json") == inferred_body
        assert inferred.overflow is not None
        assert inferred.overflow.state == "settled"
        assert inferred.overflow.usage_pending is False
        assert inferred.overflow.finished_inferred is True
        assert inferred.overflow.machine is None
        assert inferred.overflow.minutes == pytest.approx(125.0 / 60.0)
        assert inferred.overflow.estimated_usd_micros == 77_778

        known_body = client.get(f"/admin/api/runs/{known_run}").json()
        known = AdminRunDetails.model_validate(known_body)
        assert known.overflow is not None
        assert known.overflow.state == "settled"
        assert known.overflow.finished_inferred is True
        assert known.overflow.machine == "known-box-9"
        assert known.overflow.cost_unknown is True
        assert known.overflow.estimated_usd_micros is None

        # Non-admin bearer tokens never receive overflow or finished_inferred.
        for token in (op_token, vw_token):
            for rid in (lost_run, known_run):
                pub = client.get(
                    f"/api/v1/runs/{rid}",
                    headers={"Authorization": f"Bearer {token}"},
                )
                assert pub.status_code == 200
                assert "overflow" not in pub.json()
                assert "finished_inferred" not in pub.text
                assert PRIMARY_SECRET not in pub.text and BACKUP_SECRET not in pub.text

        # Late listing observes the machine and confirms deletion at T+725 -> clears flag.
        clock[0] = t0 + timedelta(seconds=725)
        with app.state.db.connection(write=True) as conn:
            conn.execute(
                """
                UPDATE overflow_leases
                SET machine = ?, finished = ?, finished_inferred = 0
                WHERE run_id = ?
                """,
                ("late-box-1", t0.timestamp() + 725, lost_run),
            )
        confirmed_body = client.get(f"/admin/api/runs/{lost_run}").json()
        confirmed = AdminRunDetails.model_validate(confirmed_body)
        assert confirmed.model_dump(mode="json") == confirmed_body
        assert confirmed.overflow is not None
        assert confirmed.overflow.state == "settled"
        assert confirmed.overflow.usage_pending is False
        assert confirmed.overflow.finished_inferred is False
        assert confirmed.overflow.machine == "late-box-1"
        assert confirmed.overflow.minutes == pytest.approx(725.0 / 60.0)
        assert confirmed.overflow.estimated_usd_micros == 211_112

    # AdminRunOverflow defaults finished_inferred to False when omitted,
    # and _run_overflow_view handles a legacy summary object lacking the attribute.
    compat = AdminRunOverflow.model_validate(
        {
            "profile_id": "primary",
            "state": "settled",
            "usage_pending": False,
            "minutes": 3.0,
            "estimated_usd_micros": 40_000,
            "cost_unknown": False,
            "overrun": False,
        }
    )
    assert compat.finished_inferred is False

    legacy_summary = SimpleNamespace(
        profile_id="primary",
        machine="legacy-1",
        state="settled",
        usage_pending=False,
        duration_us=180_000_000,
        minutes=3.0,
        estimated_usd_micros=40_000,
        cost_unknown=False,
        overrun=False,
    )
    view = live_logs._run_overflow_view(legacy_summary)  # type: ignore[arg-type]
    assert view is not None and view["finished_inferred"] is False


# ---- Queue Reason Privacy, Eligibility, Below-Wait and No N+1 Queries ----


def test_queue_reason_respects_admin_boundary_eligibility_below_wait_and_avoids_n_plus_1(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg = _two_profile_overflow(
        after_seconds=120,
        global_max_usd_micros=0,  # Budget exhausted
        primary_repos=("*",),
        backup_repos=("*",),
    )
    app = _make_app(test_settings, overflow=cfg)
    _add_repo(app, "eligible", allow_overflow=True)
    _add_repo(app, "local-only", allow_overflow=False)
    _add_repo(app, "net-exc", allow_overflow=True, job_allowed_networks="10.0.0.0/8")
    _add_repo(app, "custom-build", allow_overflow=True, runner_build="fail")
    _add_repo(
        app,
        "cred-url",
        allow_overflow=True,
        git_url="https://user:pass@example.invalid/cred-url.git",
    )

    _, op_token = app.state.service.create_token(name="op", role="operator")
    _, vw_token = app.state.service.create_token(name="vw", role="viewer")

    # Occupy the sole local slot so queued runs must wait.
    blocker = _create_run(app, "local-only")
    _occupy_local_slot(app, blocker, "slot-0")

    old = datetime.now(UTC) - timedelta(seconds=600)
    fresh = datetime.now(UTC) - timedelta(seconds=5)

    r_eligible = _create_run(app, "eligible", created_at=old)
    r_eligible_2 = _create_run(app, "eligible", created_at=old + timedelta(seconds=1))
    r_below_wait = _create_run(app, "eligible", created_at=fresh)
    r_local_only = _create_run(app, "local-only", created_at=old)
    r_net = _create_run(app, "net-exc", created_at=old)
    r_build = _create_run(app, "custom-build", created_at=old)
    r_cred = _create_run(app, "cred-url", created_at=old)
    r_retried = _create_run(app, "eligible", created_at=old)
    _insert_lease(
        app,
        r_retried,
        profile_id="primary",
        started=old.timestamp(),
        requested=None,
        reserved_until=old.timestamp() + 900,
        finished=old.timestamp(),
    )
    r_fork = _create_run(app, "eligible", created_at=old)
    r_fork_rerun = _create_run(app, "eligible", created_at=old)
    with app.state.db.connection(write=True) as conn:
        repo_id = conn.execute("SELECT id FROM repos WHERE name = 'eligible'").fetchone()[0]
        conn.execute(
            """
            INSERT INTO github_pr_commits(
                repo_id, pr_number, head_sha, head_ref, head_repo, is_fork,
                state, source, run_id, created_at, updated_at
            ) VALUES (?, 7, 'abc123', 'patch', 'other/repo', 1, 'started', 'webhook', ?, ?, ?)
            """,
            (repo_id, r_fork, "2026-06-15T11:00:00Z", "2026-06-15T11:00:00Z"),
        )
        conn.execute(
            "UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (r_fork, r_fork_rerun)
        )

    ledger_calls = 0
    lease_summary_calls = 0
    orig_ledger = overflow_budget.query_month_ledger
    orig_summary = overflow_budget.get_run_lease_summary

    def count_ledger(*args, **kwargs):
        nonlocal ledger_calls
        ledger_calls += 1
        return orig_ledger(*args, **kwargs)

    def count_summary(*args, **kwargs):
        nonlocal lease_summary_calls
        lease_summary_calls += 1
        return orig_summary(*args, **kwargs)

    monkeypatch.setattr(overflow_budget, "query_month_ledger", count_ledger)
    monkeypatch.setattr(overflow_budget, "get_run_lease_summary", count_summary)

    with TestClient(app) as client:
        # Admin runs list performs at most 1 ledger query across all queued runs and 0 per-run lease queries.
        runs_resp = client.get("/admin/api/runs")
        assert runs_resp.status_code == 200
        assert ledger_calls == 1
        assert lease_summary_calls == 0

        by_id = {r["id"]: r for r in runs_resp.json()["runs"]}
        # Eligible waited runs get the budget block reason.
        assert "USD budget" in (by_id[r_eligible]["wait_reason"] or "")
        assert "USD budget" in (by_id[r_eligible_2]["wait_reason"] or "")
        eligible_detail = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_eligible}").json()
        )
        assert eligible_detail.overflow_block_reason == "global_usd_exhausted"
        # Below-wait and ineligible runs keep only the local queue reason.
        for rid in (
            r_below_wait,
            r_local_only,
            r_net,
            r_build,
            r_cred,
            r_retried,
            r_fork,
            r_fork_rerun,
        ):
            assert by_id[rid]["wait_reason"] == "No free slot", (rid, by_id[rid]["wait_reason"])
            detail = AdminRunDetails.model_validate(client.get(f"/admin/api/runs/{rid}").json())
            assert detail.overflow_block_reason is None, rid

        # Public API tokens never learn overflow budget or billing reasons.
        for token in (op_token, vw_token):
            headers = {"Authorization": f"Bearer {token}"}
            pub_one = client.get(f"/api/v1/runs/{r_eligible}", headers=headers)
            assert pub_one.status_code == 200
            pub_one_json = pub_one.json()
            assert pub_one_json["wait_reason"] == "No free slot"
            assert "overflow_block_reason" not in pub_one_json
            assert "global_usd_exhausted" not in pub_one.text
            pub_list = client.get("/api/v1/runs", headers=headers)
            assert pub_list.status_code == 200
            pub_by_id = {r["id"]: r for r in pub_list.json()}
            assert pub_by_id[r_eligible]["wait_reason"] == "No free slot"
            assert "overflow_block_reason" not in pub_list.text
            assert "USD" not in pub_list.text
            assert "budget" not in pub_list.text.lower()
            assert "paused" not in pub_list.text.lower()
            assert "profile_id" not in pub_list.text
            assert "primary" not in pub_list.text and "backup" not in pub_list.text

        # Server-wide private networks disable overflow queue reasons even for admin.
        app.state.settings = dataclasses.replace(
            app.state.settings, job_allowed_networks=("10.0.0.0/8",)
        )
        app.state.service.settings = app.state.settings
        net_detail = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_eligible}").json()
        )
        assert net_detail.run.wait_reason == "No free slot"
        assert net_detail.overflow_block_reason is None

        # Overflow off disables overflow queue reasons for admin too.
        app.state.settings = dataclasses.replace(
            app.state.settings, job_allowed_networks=(), overflow=None
        )
        app.state.service.settings = app.state.settings
        off_detail = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_eligible}").json()
        )
        assert off_detail.run.wait_reason == "No free slot"
        assert off_detail.overflow_block_reason is None


def test_run_details_overflow_block_reason_codes_and_bearer_privacy(
    test_settings: Settings,
) -> None:
    def make_cfg(
        *,
        global_max_usd_micros: int | None,
        primary_max_usd_micros: int | None,
    ) -> Overflow:
        return _two_profile_overflow(
            after_seconds=0,
            global_max_machines=2,
            global_max_hours=10.0,
            global_max_usd_micros=global_max_usd_micros,
            primary_max_machines=1,
            primary_max_hours=None,
            primary_max_usd_micros=primary_max_usd_micros,
            primary_usd_per_hour_micros=400_000,
            primary_usd_per_start_micros=20_000,
            primary_repos=("small-repo", "large-repo"),
            backup_max_machines=1,
            backup_max_hours=None,
            backup_max_usd_micros=None,
            backup_usd_per_hour_micros=800_000,
            backup_usd_per_start_micros=50_000,
            backup_repos=("other-repo",),
        )

    app = _make_app(
        test_settings,
        overflow=make_cfg(global_max_usd_micros=50_000, primary_max_usd_micros=None),
    )
    _add_repo(app, "large-repo", allow_overflow=True, timeout_seconds=720)
    _add_repo(app, "small-repo", allow_overflow=True, timeout_seconds=60)
    _add_repo(app, "local-only", allow_overflow=False, timeout_seconds=720)
    _, op_token = app.state.service.create_token(name="op", role="operator")
    _, vw_token = app.state.service.create_token(name="vw", role="viewer")

    blocker = _create_run(app, "local-only")
    _occupy_local_slot(app, blocker, "slot-0")

    old = datetime.now(UTC) - timedelta(seconds=600)
    r_large = _create_run(app, "large-repo", created_at=old)
    r_small = _create_run(app, "small-repo", created_at=old)
    r_local = _create_run(app, "local-only", created_at=old)

    def set_overflow(cfg: Overflow) -> None:
        app.state.settings = dataclasses.replace(app.state.settings, overflow=cfg)
        app.state.service.settings = app.state.settings

    with TestClient(app) as client:
        # Global $0.05 cap blocks the 720s job even across a month split, while 60s stays ready.
        large_global = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_large}").json()
        )
        assert large_global.overflow_block_reason == "global_usd_insufficient"
        assert "USD budget" in (large_global.run.wait_reason or "")

        small_ready = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_small}").json()
        )
        assert small_ready.overflow_block_reason is None
        assert small_ready.run.wait_reason == "Ready to start on overflow"

        local_detail = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_local}").json()
        )
        assert local_detail.overflow_block_reason is None
        assert local_detail.run.wait_reason == "No free slot"

        for token in (op_token, vw_token):
            headers = {"Authorization": f"Bearer {token}"}
            for rid in (r_large, r_small):
                pub = client.get(f"/api/v1/runs/{rid}", headers=headers)
                assert pub.status_code == 200
                pub_json = pub.json()
                assert "overflow_block_reason" not in pub_json
                assert "global_usd_insufficient" not in pub.text
                assert pub_json["wait_reason"] == "No free slot"

        # Profile-level $0.05 cap reports profile_usd_insufficient while small-repo stays ready.
        set_overflow(make_cfg(global_max_usd_micros=None, primary_max_usd_micros=50_000))
        large_profile = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_large}").json()
        )
        assert large_profile.overflow_block_reason == "profile_usd_insufficient"
        small_still_ready = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_small}").json()
        )
        assert small_still_ready.overflow_block_reason is None

        # Pausing the allowed profile yields profile_paused, and global pause yields global_paused.
        assert (
            _put(client, "/admin/api/overflow/profiles/primary/pause", {"paused": True}).status_code
            == 200
        )
        small_profile_paused = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_small}").json()
        )
        assert small_profile_paused.overflow_block_reason == "profile_paused"
        assert (
            AdminRunDetails.model_validate(
                client.get(f"/admin/api/runs/{r_local}").json()
            ).overflow_block_reason
            is None
        )

        assert _put(client, "/admin/api/overflow/pause", {"paused": True}).status_code == 200
        small_global_paused = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_small}").json()
        )
        assert small_global_paused.overflow_block_reason == "global_paused"

        assert _put(client, "/admin/api/overflow/pause", {"paused": False}).status_code == 200
        assert (
            _put(
                client, "/admin/api/overflow/profiles/primary/pause", {"paused": False}
            ).status_code
            == 200
        )
        assert (
            AdminRunDetails.model_validate(
                client.get(f"/admin/api/runs/{r_small}").json()
            ).overflow_block_reason
            is None
        )

        # Unpriced usage in the current UTC month fails closed for profile and global USD caps.
        month_start = datetime.now(UTC).replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        ).timestamp()
        _insert_lease(
            app,
            "run_unpriced_current_month",
            profile_id="primary",
            started=month_start,
            requested=month_start,
            reserved_until=month_start + 900,
            finished=month_start + 1,
            machine="legacy-unpriced",
            usd_per_hour_micros=None,
            usd_per_start_micros=None,
        )

        small_profile_unknown = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_small}").json()
        )
        assert small_profile_unknown.overflow_block_reason == "profile_usd_unknown"

        set_overflow(make_cfg(global_max_usd_micros=50_000, primary_max_usd_micros=None))
        small_global_unknown = AdminRunDetails.model_validate(
            client.get(f"/admin/api/runs/{r_small}").json()
        )
        assert small_global_unknown.overflow_block_reason == "global_usd_unknown"
        assert (
            AdminRunDetails.model_validate(
                client.get(f"/admin/api/runs/{r_local}").json()
            ).overflow_block_reason
            is None
        )

        for token in (op_token, vw_token):
            headers = {"Authorization": f"Bearer {token}"}
            pub = client.get(f"/api/v1/runs/{r_small}", headers=headers)
            assert pub.status_code == 200
            pub_json = pub.json()
            assert "overflow_block_reason" not in pub_json
            assert "usd_unknown" not in pub.text
            assert pub_json["wait_reason"] == "No free slot"


def test_overflow_api_and_slot_statuses_distinguish_insufficient_drained_and_priority_allocation(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(admin_api_admin, "_utc_now", lambda: now)
    monkeypatch.setattr(runner, "_utc_now", lambda: now)

    # 1. Tiny remaining USD cap ($0.001) on $0.40/h + $0.02/start -> global_usd_insufficient, ok meter.
    tiny_cfg = _two_profile_overflow(
        global_max_machines=2,
        global_max_hours=10.0,
        global_max_usd_micros=1_000,
        primary_max_machines=1,
        primary_max_hours=None,
        primary_max_usd_micros=None,
        primary_usd_per_hour_micros=400_000,
        primary_usd_per_start_micros=20_000,
        primary_repos=("*",),
        backup_max_machines=1,
        backup_max_hours=None,
        backup_max_usd_micros=None,
        backup_usd_per_hour_micros=800_000,
        backup_usd_per_start_micros=0,
        backup_repos=("*",),
    )
    app_tiny = _make_app(test_settings, overflow=tiny_cfg)
    with TestClient(app_tiny) as client:
        data = AdminOverflowBudgets.model_validate(client.get("/admin/api/overflow").json())
        assert data.server is not None
        assert data.server.can_accept_new is False
        assert data.server.block_reason == "global_usd_insufficient"
        assert data.server.usd.remaining_usd_micros == 1_000
        assert data.server.usd.threshold_state == "ok"
        assert [p.block_reason for p in data.profiles] == [
            "global_usd_insufficient",
            "global_usd_insufficient",
        ]

    # 2. Sole drained profile (repos=[]) -> profile_no_repos, 0 ready slots in /admin/api/repos.
    drained_cfg = Overflow.from_profiles(
        (
            OverflowProfile(
                id="drained-only",
                adapter="daytona",
                api_key=PRIMARY_SECRET,
                max_machines=2,
                max_hours=None,
                max_usd_micros=None,
                repos=(),
            ),
        ),
        after_seconds=0,
        max_machines=2,
        max_hours=None,
        max_usd_micros=None,
    )
    app_drained = _make_app(test_settings, overflow=drained_cfg)

    class _RunningTask:
        def done(self) -> bool:
            return False

    app_drained.state.worker._worker_task = _RunningTask()
    app_drained.state.worker.pool = object()
    with TestClient(app_drained) as client:
        ov = AdminOverflowBudgets.model_validate(client.get("/admin/api/overflow").json())
        assert ov.server is not None
        assert ov.server.can_accept_new is False
        assert ov.server.block_reason == "profile_no_repos"
        assert ov.profiles[0].can_accept_new is False
        assert ov.profiles[0].block_reason == "profile_no_repos"

        slots = client.get("/admin/api/repos").json()["slots"]
        remote_slots = [s for s in slots if s["slot_id"].startswith("overflow-")]
        assert len(remote_slots) == 2
        assert all(s["state"] == "unavailable" for s in remote_slots)
        assert all("allowed repositories" in s["detail"].lower() for s in remote_slots)

    # 3. Heterogeneous priority-order allocation in /admin/api/repos and consistent read snapshot.
    hetero_cfg = _two_profile_overflow(
        global_max_machines=2,
        global_max_hours=10.0,
        global_max_usd_micros=100_000,  # $0.10 fits 181s @ $0.40/h (20_112), not + $1.80/h (90_500)
        primary_max_machines=1,
        primary_max_hours=None,
        primary_max_usd_micros=None,
        primary_usd_per_hour_micros=400_000,
        primary_usd_per_start_micros=0,
        primary_repos=("*",),
        backup_max_machines=1,
        backup_max_hours=None,
        backup_max_usd_micros=None,
        backup_usd_per_hour_micros=1_800_000,
        backup_usd_per_start_micros=0,
        backup_repos=("*",),
    )
    app_hetero = _make_app(test_settings, overflow=hetero_cfg)
    app_hetero.state.worker._worker_task = _RunningTask()
    app_hetero.state.worker.pool = object()
    in_tx_states: list[bool] = []
    seen_dts: list[datetime] = []
    orig_idle = overflow_budget.idle_overflow_slots

    def spy_idle(conn, cfg, dt):
        in_tx_states.append(conn.in_transaction)
        seen_dts.append(dt)
        return orig_idle(conn, cfg, dt)

    monkeypatch.setattr(overflow_budget, "idle_overflow_slots", spy_idle)
    with TestClient(app_hetero) as client:
        slots = client.get("/admin/api/repos").json()["slots"]
        remote_slots = [s for s in slots if s["slot_id"].startswith("overflow-")]
        assert [s["state"] for s in remote_slots] == ["ready", "unavailable"]
        assert "USD budget" in remote_slots[1]["detail"]
    assert in_tx_states == [True]
    assert seen_dts == [now]

    # 4. Profile-level hours/USD insufficiency and global hours insufficiency serialize cleanly.
    mixed_cfg = _two_profile_overflow(
        global_max_machines=2,
        global_max_hours=10.0,
        global_max_usd_micros=None,
        primary_max_machines=1,
        primary_max_hours=0.05,  # 180s < 181s -> profile_hours_insufficient
        primary_max_usd_micros=None,
        primary_usd_per_hour_micros=400_000,
        primary_usd_per_start_micros=0,
        primary_repos=("*",),
        backup_max_machines=1,
        backup_max_hours=None,
        backup_max_usd_micros=1_000,  # $0.001 < min quote -> profile_usd_insufficient
        backup_usd_per_hour_micros=400_000,
        backup_usd_per_start_micros=0,
        backup_repos=("*",),
    )
    app_mixed = _make_app(test_settings, overflow=mixed_cfg)
    with TestClient(app_mixed) as client:
        mixed = AdminOverflowBudgets.model_validate(client.get("/admin/api/overflow").json())
        assert mixed.server is not None
        assert mixed.server.can_accept_new is False
        assert mixed.server.block_reason == "all_profiles_blocked"
        assert mixed.profiles[0].block_reason == "profile_hours_insufficient"
        assert mixed.profiles[1].block_reason == "profile_usd_insufficient"
        assert PRIMARY_SECRET not in client.get("/admin/api/overflow").text
        assert BACKUP_SECRET not in client.get("/admin/api/overflow").text

    gh_cfg = dataclasses.replace(mixed_cfg, max_hours=0.05)  # 180s < 181s globally
    app_gh = _make_app(test_settings, overflow=gh_cfg)
    with TestClient(app_gh) as client:
        gh = AdminOverflowBudgets.model_validate(client.get("/admin/api/overflow").json())
        assert gh.server is not None
        assert gh.server.can_accept_new is False
        assert gh.server.block_reason == "global_hours_insufficient"
        assert gh.server.hours.threshold_state == "ok"
        assert gh.server.hours.remaining_hours == pytest.approx(0.05)
