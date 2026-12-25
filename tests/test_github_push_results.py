"""One signed push through the queue, status publisher and failure alert worker."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from act_ci import failure_alerts
from act_ci.admin_api_repos_models import AlertUpdate
from act_ci.runner import map_act_json_event
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, sha, sign


async def test_push_reports_the_same_run_to_github_and_the_alert_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    repo = add_github_repo(app, auto_run=False, statuses=True)
    gh, db = app.state.github, app.state.db
    secret = "webhook-secret-0123456789"
    gh.save_webhook_admin(enabled=True, secret=secret)
    gh.save_tokens_admin(status_token="github-token-for-tests", public_base_url="https://ci.example")
    gh.set_repo_options_admin(repo["id"], push_auto_run=True, post_job_statuses=True)

    delivered = []

    async def accept(self, request: httpx.Request) -> httpx.Response:
        delivered.append(json.loads(request.content))
        return httpx.Response(204)

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", accept)
    await failure_alerts.save_rule(
        app.state.service, repo["id"], AlertUpdate(url="https://192.0.2.1/notify"),
    )
    commit = sha("new default branch commit")
    body = json.dumps({
        "repository": {"full_name": "example/app", "default_branch": "trunk"},
        "ref": "refs/heads/trunk", "after": commit,
    }).encode()
    headers = {
        "X-GitHub-Event": "push", "X-GitHub-Delivery": "push-1",
        "X-Hub-Signature-256": sign(secret, body),
    }
    with TestClient(app) as client:
        response = client.post("/api/v1/github/webhook", content=body, headers=headers)
        assert response.json() == {"ok": True, "result": "ok"}
        run, = db.list_runs()
        run_id = run["id"]
        assert await gh.publish_statuses_once() == 1
        assert fake.statuses[0]["state"] == "pending"
        with db.connection(write=True) as conn:
            conn.execute("UPDATE runs SET status = 'running' WHERE id = ?", (run_id,))
        for job, result in (("lint", "success"), ("test", "failure")):
            db.upsert_step_log(run_id, **map_act_json_event({
                "jobID": job, "job": f"Display name for {job}", "jobResult": result,
            }))
        db.finish_run(run_id, status="failed", exit_code=1, error_message=f"masked {secret}")

    # The returning worker reads only persisted state. Redelivery cannot duplicate the run.
    restarted = make_app(tmp_path, fake)
    gh = restarted.state.github
    with TestClient(restarted) as client:
        again = client.post("/api/v1/github/webhook", content=body, headers=headers)
        assert again.json()["result"] == "duplicate_delivery"
        assert await gh.publish_statuses_once() == 3
        assert await failure_alerts.deliver_once(restarted.state.service)
        assert await gh.publish_statuses_once() == 0
        assert not await failure_alerts.deliver_once(restarted.state.service)

    url = f"https://ci.example/runs/{run_id}"
    assert {s["context"]: s["state"] for s in fake.statuses[1:]} == {
        "act-ci/all": "failure", "konro/lint": "success", "konro/test": "failure",
    }
    assert all(s["sha"] == commit and s["target_url"] == url for s in fake.statuses)
    alert, = delivered
    assert (alert["ref"], alert["event"], alert["commit_sha"]) == ("trunk", "push", commit)
    assert alert["run_id"] == run_id and alert["run_url"] == url
    assert alert["failed_jobs"] == ["test"] and alert["error_message"] == "masked ***"
