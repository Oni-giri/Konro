"""Failure alerts through the admin API and persisted queue. No live webhooks or DNS."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
import socket
import time
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from fastapi.testclient import TestClient

from act_ci import failure_alerts as alerts, schedules
from act_ci.app import create_app
from act_ci.models import TriggerRunRequest
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.admin_api_client import AdminApi

URL = "https://hooks.example:8443/secret-path?key=hidden"
TOKEN = "alert-token-for-tests"
SECRET = "workflow-secret-for-tests"
SHA = "a" * 40
PATH = "/repos/1/alerts"


class Endpoint:
    def __init__(self) -> None:
        self.addresses = ["192.0.2.34"]
        self.requests: list[httpx.Request] = []
        self.status = 204

    def resolve(self, host, port, *args, **kwargs):
        assert host == "hooks.example"
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (ip, port)) for ip in self.addresses]

    @property
    def payloads(self):
        return [json.loads(r.content) for r in self.requests]


@pytest.fixture
def endpoint(monkeypatch):
    destination = Endpoint()

    async def accept(self, request):
        destination.requests.append(request)
        if destination.status == 0:
            raise httpx.ConnectTimeout(f"Failed to reach {URL} with {TOKEN}")
        return httpx.Response(destination.status)

    monkeypatch.setattr(socket, "getaddrinfo", destination.resolve)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", accept)
    return destination


@pytest.fixture
def api(app_instance, client, endpoint):
    app_instance.state.service.create_repo_admin(
        name="app", git_url="https://github.com/test/app.git", credential_type="none",
        secrets_dict={"WORKFLOW": SECRET},
    )
    return AdminApi(client)


def _save(api, **changes):
    response = api.send("PUT", PATH, {"url": URL, "bearer_token": TOKEN, **changes})
    assert response.status_code == 200, response.text
    return response.json()


def _run(svc, status="failed", ref="main", event="push", private=False):
    request = TriggerRunRequest(repo="app", ref=ref, event=event, private=private)
    run_id = svc.trigger_run(ADMIN_PRINCIPAL, request).id
    db = svc.db
    db.set_run_commit_sha(run_id, SHA)
    if status in ("failed", "timed_out"):
        for job in ("test", "__act__", "__workflow__", "__system__"):
            db.upsert_step_log(
                run_id, job_id=job, job_name=job, step_id="1", step_name="test", status="running",
            )
    db.finish_run(
        run_id, status=status,
        error_message=f"Do not leak {SECRET} {URL} {TOKEN}" if status == "failed" else None,
    )
    return run_id


def _delivery(db, run_id):
    with db.connection() as conn:
        return dict(conn.execute(
            "SELECT * FROM failure_alert_deliveries WHERE run_id = ?", (run_id,)
        ).fetchone())


def test_settings_are_admin_only(test_settings):
    app = create_app(dataclasses.replace(test_settings, admin_password_env="test-password-for-alerts"))
    with TestClient(app) as client:
        for method, suffix in (("GET", ""), ("PUT", ""), ("DELETE", ""), ("POST", "/test")):
            response = client.request(method, "/admin/api" + PATH + suffix)
            assert response.status_code == 401


def test_settings_encryption_csrf_test_and_remove(app_instance, api, endpoint, caplog):
    caplog.set_level(logging.INFO)
    assert not api.get(PATH).json()["configured"]
    assert api.send("POST", PATH + "/test").status_code == 422
    for method, suffix in (("PUT", ""), ("DELETE", ""), ("POST", "/test")):
        assert api.send(method, PATH + suffix, csrf=False).status_code == 403
    assert _save(api)["has_token"]
    assert not endpoint.requests
    svc = app_instance.state.service
    with svc.db.connection() as conn:
        row = dict(conn.execute("SELECT * FROM failure_alert_rules").fetchone())
    assert svc.secret_box.decrypt_str(row["encrypted_url"]) == URL
    assert svc.secret_box.decrypt_str(row["encrypted_token"]) == TOKEN
    response = api.send("POST", PATH + "/test")
    assert response.json() == {"sent": True}
    assert endpoint.payloads[0]["event"] == "test"
    assert endpoint.requests[0].headers["Authorization"] == f"Bearer {TOKEN}"
    assert api.send("PUT", PATH, {"branches": "dev, stable"}).json()["has_token"]
    assert api.get(PATH).json()["branches"] == "dev,stable"
    endpoint.status = 0
    failed = api.send("POST", PATH + "/test")
    assert failed.status_code == 503
    for text in (failed.text, response.text, api.get(PATH).text, api.get("/repos").text,
                 str(row), caplog.text, str(endpoint.payloads), svc.build_global_masker().mask(URL + TOKEN)):
        assert "secret-path" not in text and TOKEN not in text
    # A new URL must never inherit a token that was saved for another destination.
    assert not api.send("PUT", PATH, {"url": URL + "2"}).json()["has_token"]
    _save(api)
    assert not api.send("PUT", PATH, {"clear_token": True}).json()["has_token"]
    assert not api.send("DELETE", PATH).json()["configured"]
    assert api.send("POST", PATH + "/test").status_code == 422


@pytest.mark.parametrize("target", [
    "http://127.0.0.1", "http://[::1]", "http://[::ffff:169.254.169.254]",
    "http://169.254.169.254/metadata", "http://[fe80::1]", "http://localhost",
    "http://user:password@hooks.example", "ftp://hooks.example", "https://hooks.example:99999",
])
def test_bad_alert_url_never_saved_or_echoed(api, target):
    response = api.send("PUT", PATH, {"url": target + "/secret-path", "bearer_token": TOKEN})
    assert response.status_code == 422
    assert "secret-path" not in response.text and TOKEN not in response.text
    assert not api.get(PATH).json()["configured"]


@pytest.mark.parametrize("address", ["::1", "127.0.0.1", "169.254.169.254", "fe80::1"])
async def test_dns_checked_at_save_and_again_on_every_post(app_instance, api, endpoint, address):
    endpoint.addresses.append(address)
    assert api.send("PUT", PATH, {"url": URL}).status_code == 422
    endpoint.addresses.pop()
    _save(api)
    endpoint.addresses.append(address)
    assert api.send("POST", PATH + "/test").status_code == 503
    svc = app_instance.state.service
    run = _run(svc)
    assert await alerts.deliver_once(svc)
    assert not endpoint.requests and _delivery(svc.db, run)["state"] == "retry"


@pytest.mark.parametrize("status", ["failed", "timed_out"])
async def test_one_masked_failure_per_run_across_restart(
    app_instance, test_settings, api, endpoint, status, caplog,
):
    caplog.set_level(logging.INFO)
    svc = app_instance.state.service
    app_instance.state.github.save_tokens_admin(public_base_url="https://ci.example")
    _run(svc)  # No replay when first enabled.
    _save(api)
    for skip in ({"event": "pull_request"}, {"event": None}, {"ref": "dev"}, {"status": "passed"},
                 {"status": "cancelled"}, {"private": True}):
        _run(svc, **skip)
    run_id = _run(svc, status)
    assert not endpoint.requests
    await asyncio.gather(alerts.deliver_once(svc), alerts.deliver_once(svc))
    assert not await alerts.deliver_once(create_app(test_settings).state.service)
    request, = endpoint.requests
    payload, = endpoint.payloads
    assert request.headers["Idempotency-Key"] == run_id
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.url.host == "192.0.2.34" and request.url.path == "/secret-path"
    assert request.headers["Host"] == "hooks.example:8443"
    assert request.extensions["sni_hostname"] == "hooks.example"
    assert payload["run_url"] == f"https://ci.example/runs/{run_id}"
    assert payload["run_id"] == run_id and payload["repo"] == "app" and payload["event"] == "push"
    assert payload["status"] == status and payload["commit_sha"] == SHA and payload["ref"] == "main"
    assert payload["failed_jobs"] == ["test"]
    if status == "failed":
        assert payload["error_message"] == "Do not leak *** *** ***"
    for secret in (TOKEN, "secret-path", SECRET):
        assert secret not in request.content.decode() and secret not in caplog.text
    assert _delivery(svc.db, run_id)["state"] == "sent"


async def test_recovery_is_per_branch_or_schedule_and_only_once(api, app_instance, endpoint):
    _save(api, notify_on_recovery=True, branches="dev,main")
    svc = app_instance.state.service
    fail = _run(svc, ref="refs/heads/dev")
    _run(svc, "passed")
    fixed = _run(svc, "passed", ref="dev")
    _run(svc, "passed", ref="dev")
    manual = _run(svc, event="schedule", ref="nightly")
    # Real schedules can select any workflow event or none. Two schedules on the
    # same branch must not report each other's recoveries.
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    for event in (None, "push"):
        schedules.create_schedule_admin(
            svc, 1, cron="0 * * * *", ref="nightly", now=now, event=event,
        )
    for hour in (1, 2, 3):
        first, second = app_instance.state.schedules.tick(now + timedelta(hours=hour))
        svc.db.finish_run(first["run_id"], status="failed" if hour == 1 else "passed")
        svc.db.finish_run(second["run_id"], status="passed")
    while await alerts.deliver_once(svc):
        pass
    payloads = endpoint.payloads
    assert [r["run_id"] for r in payloads[:3]] == [fail, fixed, manual]
    assert [r["event"] for r in payloads] == ["push", "push", "schedule", "schedule", "schedule"]
    assert [r["status"] for r in payloads] == ["failed", "passed", "failed", "failed", "passed"]
    assert all("run_url" not in payload for payload in payloads)


async def test_filters_and_removal(api, app_instance, endpoint):
    svc = app_instance.state.service
    _save(api, on_push=False, on_failed=False)
    _run(svc, "timed_out")
    _run(svc, event="schedule")
    accepted = _run(svc, "timed_out", event="schedule")
    assert await alerts.deliver_once(svc)
    _run(svc, "timed_out", event="schedule")
    api.send("DELETE", PATH)
    assert not await alerts.deliver_once(svc)
    assert [p["run_id"] for p in endpoint.payloads] == [accepted]


async def test_merged_schedule_still_alerts_and_recovers(api, app_instance, endpoint):
    svc = app_instance.state.service
    _save(api, notify_on_recovery=True)
    svc.set_repo_branch_rules_admin(1, cancel_outdated_branches=True, default_branch="main")
    manual = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main", reuse=False))
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    schedules.create_schedule_admin(svc, 1, cron="0 * * * *", ref="main", now=now)
    joined, = app_instance.state.schedules.tick(now + timedelta(hours=1))
    assert joined["result"] == "merged" and joined["run_id"] == manual.id
    assert svc.db.get_run(manual.id)["schedule_id"] is None
    svc.db.finish_run(manual.id, status="failed")
    fixed, = app_instance.state.schedules.tick(now + timedelta(hours=2))
    svc.db.finish_run(fixed["run_id"], status="passed")
    while await alerts.deliver_once(svc):
        pass
    assert [(p["event"], p["status"]) for p in endpoint.payloads] == [
        ("schedule", "failed"), ("schedule", "passed"),
    ]


async def test_lost_reply_is_not_replayed(api, app_instance, endpoint, test_settings, monkeypatch):
    async def lost_reply(self, request):
        endpoint.requests.append(request)
        raise httpx.ReadTimeout("Lost reply")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", lost_reply)
    svc = app_instance.state.service
    _save(api)
    run = _run(svc)
    assert await alerts.deliver_once(svc)
    row = _delivery(svc.db, run)
    assert row["state"] == "unknown" and row["next_attempt"] is None
    assert not await alerts.deliver_once(create_app(test_settings).state.service)
    assert len(endpoint.requests) == 1


async def test_backoff_is_bounded_and_survives_restart(api, app_instance, endpoint, test_settings, caplog):
    svc = app_instance.state.service
    _save(api)
    run = _run(svc)
    for i, status in enumerate([500, 0, 429, 503]):
        endpoint.status = status
        assert await alerts.deliver_once(svc)
        svc = create_app(test_settings).state.service
        assert not await alerts.deliver_once(svc)
        row = _delivery(svc.db, run)
        assert row["attempts"] == i + 1 and svc.db.get_run(run)["status"] == "failed"
        if i < 3:
            assert row["state"] == "retry"
            assert row["next_attempt"] - time.time() == pytest.approx(alerts.RETRY_DELAYS[i], abs=3)
            with svc.db.connection(write=True) as conn:
                conn.execute("UPDATE failure_alert_deliveries SET next_attempt = 0 WHERE run_id = ?", (run,))
    assert row["state"] == "failed" and row["next_attempt"] is None
    assert len(endpoint.requests) == 4 and TOKEN not in caplog.text and "secret-path" not in caplog.text


async def test_slow_webhook_never_holds_a_run_or_replays_an_inflight_post(
    api, app_instance, test_settings, monkeypatch,
):
    _save(api)
    svc = app_instance.state.service
    run = _run(svc)
    waiting = asyncio.Event()

    async def slow(self, request):
        waiting.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", slow)
    task = asyncio.create_task(alerts.deliver_alerts(svc))
    await asyncio.wait_for(waiting.wait(), timeout=3)
    assert svc.db.get_run(run)["status"] == "failed"
    other = _run(svc, status="passed")
    assert svc.db.get_run(other)["status"] == "passed"
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not await alerts.deliver_once(create_app(test_settings).state.service)


async def test_partial_runs_never_change_branch_recovery(app_instance, api, endpoint):
    _save(api, notify_on_recovery=True)
    svc = app_instance.state.service
    original = _run(svc)
    with svc.db.connection(write=True) as conn:
        conn.execute(
            "UPDATE runs SET push_branch = 'main', push_default_branch = 'main' WHERE id = ?",
            (original,),
        )
    job = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, original).runs[0]
    svc.db.finish_run(job.id, status="passed")
    partial = svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", event="push", ref="main", job="test"),
    )
    svc.db.finish_run(partial.id, status="failed")
    for modified in ({"overlay": {"test.txt": "override"}}, {"replacement_workflow": "name: example"}):
        trial = svc.trigger_run(
            ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", event="push", ref="main", **modified),
        )
        svc.db.finish_run(trial.id, status="passed")
    fixed = _run(svc, "passed")
    while await alerts.deliver_once(svc):
        pass
    assert [r["run_id"] for r in endpoint.payloads] == [original, fixed]


@pytest.mark.parametrize("drain_before_enabling", [False, True])
async def test_enabling_recovery_does_not_replay_a_previous_pass(
    app_instance, api, endpoint, drain_before_enabling,
):
    svc = app_instance.state.service
    _save(api)
    original = _run(svc)
    assert await alerts.deliver_once(svc)
    _run(svc, "passed")
    if drain_before_enabling:
        assert not await alerts.deliver_once(svc)
    assert api.send("PUT", PATH, {"notify_on_recovery": True}).status_code == 200
    _run(svc, "passed")
    assert not await alerts.deliver_once(svc)
    assert [r["run_id"] for r in endpoint.payloads] == [original]


async def test_recovery_stops_stale_failure_retries(app_instance, api, endpoint):
    _save(api, notify_on_recovery=True)
    svc = app_instance.state.service
    endpoint.status = 500
    original = _run(svc)
    assert await alerts.deliver_once(svc)
    endpoint.status = 200
    fixed = _run(svc, "passed")
    assert await alerts.deliver_once(svc)
    assert _delivery(svc.db, original)["state"] == "superseded"
    assert _delivery(svc.db, fixed)["state"] == "sent"
