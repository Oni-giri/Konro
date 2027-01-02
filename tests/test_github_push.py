"""ACT-57: signed GitHub pushes, deduplication and a real local Git checkout."""

from __future__ import annotations

import asyncio
import json
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest
from fastapi.testclient import TestClient

from act_ci import github_store as store
from act_ci.models import TriggerRunRequest
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, sha
from tests.test_github_webhook import SECRET, _post


def _app(tmp_path: Path, branches: str = "", **kwargs):
    app = make_app(tmp_path, FakeGitHub(), **kwargs)
    repo = add_github_repo(app, auto_run=False)
    app.state.github.save_webhook_admin(enabled=True, secret=SECRET)
    app.state.github.set_repo_options_admin(repo["id"], push_auto_run=True, push_branches=branches)
    return app


def _push(branch="main", commit=None, **changes) -> bytes:
    return json.dumps({
        "repository": {"full_name": "EXAMPLE/App", "default_branch": "main"},
        "ref": f"refs/heads/{branch}",
        "after": commit or sha(branch),
        **changes,
    }).encode()


def test_signed_push_queues_pinned_commit_once(tmp_path: Path, monkeypatch) -> None:
    app = _app(tmp_path)
    db = app.state.db
    with TestClient(app) as client:
        with monkeypatch.context() as m:
            # Settings lookup and failure audit still work, but dispatch is never reached.
            m.setattr(store, "delivery_seen", lambda *_: pytest.fail("unauthenticated delivery"))
            assert _post(client, _push(), event="push", signature="bad").status_code == 401
        assert not store.delivery_seen(db, "d-1")
        assert db.list_runs() == []
        assert _post(client, _push(), event="push").json() == {"ok": True, "result": "ok"}
        assert _post(client, _push(), event="push").json()["result"] == "duplicate_delivery"
    run, = db.list_runs()
    assert run["requested_ref"] == run["commit_sha"] == sha("main")
    assert run["status"] == "queued" and run["event_name"] == "push"
    assert run["push_branch"] == run["push_default_branch"] == "main"
    assert run["run_group"] == "branch:main"
    assert run["triggered_by"] == "github-push (webhook)"
    assert run["skip_reuse"] == 1
    assert store.delivery_seen(db, "d-1")


def test_push_stays_off_for_pr_repositories_and_unmatched_repos(tmp_path: Path) -> None:
    app = make_app(tmp_path, FakeGitHub())
    repo = add_github_repo(app, auto_run=True)
    gh = app.state.github
    gh.save_webhook_admin(enabled=True, secret=SECRET)
    with TestClient(app) as client:
        assert _post(client, _push(), event="push").json()["result"] == "repository_not_enabled"
        gh.set_repo_options_admin(repo["id"], push_auto_run=True)
        other = _push(repository={"full_name": "another/app"})
        assert _post(client, other, event="push", delivery="d-2").json()["result"] == "repository_not_enabled"
        gh.save_webhook_admin(enabled=False)
        assert _post(client, _push(), event="push", delivery="d-3").status_code == 404
    assert app.state.db.list_runs() == []


def test_push_ignores_tags_deletions_other_branches_and_invalid_payloads(tmp_path: Path) -> None:
    app = _app(tmp_path)
    cases = [
        (_push(ref="refs/tags/v1.0.0"), "ignored_tag"),
        (_push(deleted=True), "ignored_deletion"),
        (_push(after="0" * 40), "ignored_deletion"),
        (_push("feature"), "ignored_branch"),
        (_push("Main"), "ignored_branch"),
        (_push("main", repository={"full_name": "example/app", "default_branch": "trunk"}),
         "ignored_branch"),
    ]
    malformed = [
        b"not-json", b"[]", b"{}", _push(repository=[]), _push(repository={}),
        _push(repository={"full_name": "example"}), _push(repository={"full_name": []}),
        _push(repository={"full_name": "example/app", "default_branch": False}),
        _push(ref="main"), _push(ref="refs/heads/"), _push(ref="refs/heads/bad..name"),
        _push(ref="refs/heads/\ud800"), _push(ref=[]), _push(after=False),
        _push(after="a" * 39), _push(after="g" * 40), _push(deleted="false"), _push(before=[]),
    ]
    for key in ("after", "ref", "repository"):
        payload = json.loads(_push())
        del payload[key]
        malformed.append(json.dumps(payload).encode())
    cases.extend((body, "invalid_payload") for body in malformed)
    with TestClient(app) as client:
        for i, (body, expected) in enumerate(cases):
            response = _post(client, body, event="push", delivery=f"d-{i}")
            assert response.json()["result"] == expected, body
    assert app.state.db.list_runs() == []


def test_default_branch_and_branch_replacement(tmp_path: Path) -> None:
    app = _app(tmp_path)
    db, svc, gh = app.state.db, app.state.service, app.state.github
    repo = db.get_repo_by_name("app")
    svc.set_repo_branch_rules_admin(repo["id"], cancel_outdated_branches=True, default_branch="trunk")
    with TestClient(app) as client:
        def push(branch, rev, expected="ok"):
            result = _post(client, _push(branch, sha(rev)), event="push", delivery=rev)
            assert result.json()["result"] == expected

        push("main", "skipped", "ignored_branch")
        push("trunk", "trunk-1")
        gh.set_repo_options_admin(repo["id"], push_branches="trunk, main, feature/fix")
        push("trunk", "trunk-2")
        push("main", "main-1")
        push("main", "main-2")
        push("feature/fix", "f-1")
        manual = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(
            repo="app", group="branch:feature/fix", cancel_outdated=True,
            event="push", ref=sha("manual"),
        ))
        push("feature/fix", "f-2")
        svc.set_repo_branch_rules_admin(repo["id"], cancel_outdated_branches=False, default_branch="trunk")
        push("feature/fix", "f-3")
    runs = {run["requested_ref"]: run for run in db.list_runs()}
    assert len(runs) == 8
    assert runs[sha("f-1")]["status"] == "cancelled"
    assert runs[sha("f-1")]["replaced_by_run_id"] == runs[sha("f-2")]["id"]
    assert db.get_run(manual.id)["push_branch"] == ""
    assert all(r["status"] == "queued" for rev, r in runs.items() if rev != sha("f-1"))
    assert runs[sha("f-2")]["run_group"] == "branch:feature/fix"


def test_delayed_push_never_replaces_a_newer_tip(tmp_path: Path) -> None:
    app = _app(tmp_path, branches="dev")
    db = app.state.db
    app.state.service.set_repo_branch_rules_admin(
        db.get_repo_by_name("app")["id"], cancel_outdated_branches=True, default_branch="main",
    )
    with TestClient(app) as client:
        for before, after in (("a", "b"), ("zero", "a"), ("b", "c")):
            body = _push("dev", sha(after), before=sha(before))
            assert _post(client, body, event="push", delivery=after).json()["result"] == "ok"
            if after == "a":
                assert all(row["status"] == "queued" for row in db.list_runs())
    runs = {r["requested_ref"]: r for r in db.list_runs()}
    assert runs[sha("b")]["replaced_by_run_id"] == runs[sha("c")]["id"]
    assert runs[sha("c")]["status"] == "queued"


def test_duplicate_delivery_cannot_race_run_creation(tmp_path: Path, monkeypatch) -> None:
    app = _app(tmp_path)
    ready = Barrier(2, timeout=5)

    def both_unseen(*_):
        ready.wait()
        return False

    monkeypatch.setattr(store, "delivery_seen", both_unseen)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(
            lambda _: app.state.github.handle_webhook_event("push", "shared", _push())["result"],
            range(2),
        ))
    assert sorted(results) == ["duplicate_delivery", "ok"]
    assert len(app.state.db.list_runs()) == 1


def test_push_context_survives_rerun_and_is_never_merged_with_a_manual_run(tmp_path: Path) -> None:
    app = _app(tmp_path)
    db, svc = app.state.db, app.state.service
    repo = db.get_repo_by_name("app")
    svc.set_repo_branch_rules_admin(repo["id"], cancel_outdated_branches=True, default_branch="main")
    app.state.github.handle_webhook_event("push", "first", _push())
    push, = db.list_runs()
    manual = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(
        repo="app", event="push", ref=sha("main"), group="branch:main", reuse=False,
    ))
    assert manual.id != push["id"] and not db.get_run(manual.id)["push_branch"]
    db.upsert_step_log(
        push["id"], job_id="lint", job_name="Lint", step_id="check", step_name="Check",
        status="failed", exit_code=1,
    )
    db.finish_run(push["id"], status="failed", exit_code=1)
    with TestClient(app) as client:
        assert client.get(f"/admin/api/runs/{push['id']}/actions").json()["rerun_push"]
    again = svc.run_again(ADMIN_PRINCIPAL, push["id"])
    rerun, = svc.rerun_failed_jobs(ADMIN_PRINCIPAL, push["id"]).runs
    for retry in (again, rerun):
        row = db.get_run(retry.id)
        assert row["push_branch"] == row["push_default_branch"] == "main"
        assert row["requested_ref"] == row["commit_sha"] == sha("main")


def test_partial_failure_can_be_redelivered_without_repeating_other_runs(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    app = _app(tmp_path)
    second = add_github_repo(app, name="second")
    app.state.github.set_repo_options_admin(second["id"], push_auto_run=True)
    real_trigger = app.state.service.trigger_run

    def trigger(actor, req, **kwargs):
        if req.repo == "second":
            raise RuntimeError(f"failure with {SECRET}")
        return real_trigger(actor, req, **kwargs)

    with TestClient(app) as client:
        with monkeypatch.context() as m:
            m.setattr(app.state.service, "trigger_run", trigger)
            response = _post(client, _push(), event="push")
            assert response.status_code == 503
            assert SECRET not in caplog.text + response.text
        assert not store.delivery_seen(app.state.db, "d-1")
        assert _post(client, _push(), event="push").json()["result"] == "ok"
    assert sorted(r["repo_name"] for r in app.state.db.list_runs()) == ["app", "second"]


@pytest.mark.parametrize("scenario", ["ok", "wrong_checkout", "unmerged_fork"])
async def test_worker_checks_out_push_commit_after_branch_moves(
    tmp_path: Path, monkeypatch, scenario: str
) -> None:
    source = tmp_path / "source"
    pushed = init_local_git_fixture(source)
    subprocess.run(["git", "commit", "--allow-empty", "-m", "later"], cwd=source, check=True)
    output = tmp_path / "event.json"
    stub = tmp_path / "act"
    stub.write_text(
        "#!/usr/bin/env python3\n"
        "import json, pathlib, sys, subprocess\n"
        "args = sys.argv[1:]\n"
        "assert 'push' in args\n"
        "assert args.count('-W') == 1 and '-j' not in args\n"
        "assert args[args.index('-W')+1] == '.github/workflows/ci.yml'\n"
        "event = json.loads(pathlib.Path(args[args.index('--eventpath')+1]).read_text())\n"
        "ws = args[args.index('-C')+1]\n"
        "def git(*args): return subprocess.check_output(['git', *args], cwd=ws, text=True).strip()\n"
        "assert git('rev-parse', 'HEAD') == event['after']\n"
        "assert git('symbolic-ref', 'HEAD') == event['ref']\n"
        f"pathlib.Path({str(output)!r}).write_text(json.dumps(event))\n"
    )
    stub.chmod(0o755)
    app = _app(tmp_path, act_binary=str(stub), enable_worker=True)
    worker = app.state.worker
    clone = worker._clone_and_checkout

    async def local_clone(**kwargs):
        kwargs["git_url"] = str(source)
        if scenario == "wrong_checkout":
            kwargs["requested_ref"] = "HEAD"
        return await clone(**kwargs)

    monkeypatch.setattr(worker, "_clone_and_checkout", local_clone)
    gh = app.state.github
    gh.set_repo_options_admin(
        app.state.db.get_repo_by_name("app")["id"], push_workflow=".github/workflows/ci.yml"
    )
    if scenario == "unmerged_fork":
        db = app.state.db
        store.add_pr_commit(
            db, repo_id=db.get_repo_by_name("app")["id"], pr_number=1, head_sha=pushed,
            head_ref="external", base_ref="main", head_repo="stranger/app", is_fork=True,
            state="awaiting_approval", source="poll",
        )
    assert gh.handle_webhook_event("push", "checkout", _push(commit=pushed))["result"] == "ok"
    run, = app.state.db.list_runs()
    await worker.start()
    try:
        async with asyncio.timeout(15):
            while (row := app.state.db.get_run(run["id"]))["status"] in ("queued", "running"):
                await asyncio.sleep(.05)
    finally:
        await worker.stop()
    if scenario != "ok":
        assert row["status"] == "failed"
        reason = "does not match" if scenario == "wrong_checkout" else "fork pull request"
        assert reason in row["error_message"]
        assert not output.exists()
        return
    assert row["status"] == "passed", row
    assert json.loads(output.read_text()) == {
        "ref": "refs/heads/main", "after": pushed,
        "repository": {"full_name": "example/app", "default_branch": "main"},
    }
