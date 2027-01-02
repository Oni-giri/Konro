"""Proposed-merge fixtures. Tests never access a live GitHub repository."""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from act_ci import github_merge, github_store as store
from act_ci.github import GitHubError, GitHubRateLimited
from act_ci.mcp_server import _dispatch_tool_call
from act_ci.ui_routes import ADMIN_PRINCIPAL as ADMIN
from tests.conftest import init_local_git_fixture
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, pull, sha

ENTRY = ".github/workflows/tests.yml"


def snapshot(n=1, *, head=None, base=None, merge=None, fork=False, mergeable=True):
    pr = pull(n, head or sha("head"), head_repo="contributor/fork" if fork else "example/app")
    pr["base"]["sha"] = base or sha("base")
    pr.update(merge_commit_sha=merge or sha("merge"), mergeable=mergeable)
    return pr


async def merge_app(tmp_path, *, test_merge=True, **kwargs):
    fake = FakeGitHub()
    app = make_app(tmp_path, fake, **kwargs)
    repo = add_github_repo(app, statuses=True)
    gh = app.state.github
    gh.save_tokens_admin(read_token="fake-read", status_token="fake-status")
    gh.set_repo_options_admin(repo["id"], pr_workflow=ENTRY, test_merge=test_merge)
    assert (await gh.poll_once())["app"] == "baseline"
    return app.state, fake, repo


def git(repo, *args):
    return subprocess.check_output(["git", *args], cwd=repo, text=True, stderr=subprocess.PIPE).strip()


def proposed_merge(root: Path):
    init_local_git_fixture(root, {
        ENTRY: "on: pull_request\njobs: {ci: {runs-on: ubuntu-latest, steps: [{run: 'echo test'}]}}\n"
    })
    git(root, "checkout", "-b", "feature")
    (root / "feature").write_text("yes")
    git(root, "add", "feature")
    git(root, "commit", "-m", "New feature")
    head = git(root, "rev-parse", "HEAD")
    git(root, "checkout", "main")
    (root / "incompatible").write_text("yes")
    git(root, "add", "incompatible")
    git(root, "commit", "-m", "Base changed")
    base = git(root, "rev-parse", "HEAD")
    git(root, "merge", "--no-ff", "feature", "-m", "Test merge")
    merge = git(root, "rev-parse", "HEAD")
    git(root, "update-ref", "refs/pull/1/merge", merge)
    git(root, "checkout", "--detach", base)
    git(root, "branch", "-f", "main", base)
    return snapshot(head=head, base=base, merge=merge)


def stub_runner(tmp_path):
    record = tmp_path / "tested.json"
    executable = tmp_path / "act"
    executable.write_text(
        "#!/usr/bin/env python3\n"
        "import sys, pathlib, json, subprocess\n"
        "a = sys.argv[1:]\n"
        "workspace = pathlib.Path(a[a.index('-C')+1])\n"
        "event = json.loads(pathlib.Path(a[a.index('--eventpath')+1]).read_text())\n"
        "sha = subprocess.check_output(['git', 'rev-parse', 'HEAD'], cwd=workspace, text=True).strip()\n"
        "assert (workspace / 'feature').is_file()\n"
        f"assert a[a.index('-W')+1] == {ENTRY!r}\n"
        f"pathlib.Path({str(record)!r}).write_text(json.dumps([sha, event]))\n"
        "sys.exit(int((workspace / 'incompatible').exists()))\n"
    )
    executable.chmod(0o755)
    return executable, record


def use_local_checkout(worker, monkeypatch, source):
    clone = worker._clone_and_checkout

    async def local(**kwargs):
        kwargs["git_url"] = str(source)
        return await clone(**kwargs)

    monkeypatch.setattr(worker, "_clone_and_checkout", local)


@pytest.mark.parametrize("test_merge", [False, True])
async def test_real_merge_checkout_and_status_targets(tmp_path, monkeypatch, test_merge):
    source = tmp_path / "source"
    pr = proposed_merge(source)
    binary, record = stub_runner(tmp_path)
    state, fake, repo = await merge_app(tmp_path, test_merge=test_merge, act_binary=str(binary))
    use_local_checkout(state.worker, monkeypatch, source)
    fake.pulls["example/app"] = [pr]
    assert (await state.github.poll_once())["app"] == "ok"
    run, = state.db.list_runs()
    expected = pr["merge_commit_sha"] if test_merge else pr["head"]["sha"]
    context = "konro/merge/tests.yml" if test_merge else "act-ci/pr/tests.yml"
    assert run["requested_ref"] == expected
    assert await state.github.publish_statuses_once() == 1
    assert fake.statuses[-1]["sha"] == expected and fake.statuses[-1]["context"] == context
    await state.worker.execute_claimed_run(state.worker._claim_next(["slot-0"]))
    row = state.db.get_run(run["id"])
    assert row["commit_sha"] == expected, row["error_message"]
    assert row["status"] == ("failed" if test_merge else "passed"), row["error_message"]
    actual, event = json.loads(record.read_text())
    assert actual == expected and event["pull_request"]["head"]["sha"] == pr["head"]["sha"]
    if test_merge:
        assert event["pull_request"]["base"]["sha"] == pr["base"]["sha"]
        assert event["ref"] == "refs/pull/1/merge" and event["after"] == expected
    assert await state.github.publish_statuses_once() == 1
    assert fake.statuses[-1]["state"] == ("failure" if test_merge else "success")
    assert fake.statuses[-1]["sha"] == expected and fake.statuses[-1]["context"] == context
    view = state.service.get_run_status(ADMIN, run["id"])
    revision = view.pull_request
    assert revision.mode == ("merge" if test_merge else "head")
    assert revision.tested_sha == expected and revision.head_sha == pr["head"]["sha"]
    assert state.service.list_runs(ADMIN)[0].pull_request == revision
    mcp = _dispatch_tool_call(state.service, ADMIN, "get_run_status", {"run_id": run["id"]})
    assert mcp["pull_request"]["tested_sha"] == expected


@pytest.mark.parametrize("scenario", ["missing", "stale", "parents", "historical"])
async def test_ref_unavailable_or_different_never_runs_head(tmp_path, monkeypatch, scenario):
    source = tmp_path / "source"
    pr = proposed_merge(source)
    binary, record = stub_runner(tmp_path)
    state, fake, _ = await merge_app(tmp_path, act_binary=str(binary))
    use_local_checkout(state.worker, monkeypatch, source)
    if scenario == "missing":
        git(source, "update-ref", "-d", "refs/pull/1/merge")
    elif scenario == "stale":
        git(source, "update-ref", "refs/pull/1/merge", pr["head"]["sha"])
    elif scenario == "parents":
        pr["head"]["sha"], pr["base"]["sha"] = pr["base"]["sha"], pr["head"]["sha"]
    else:
        pr["merge_commit_sha"] = sha("never-existed")
    fake.pulls["example/app"] = [pr]
    await state.github.poll_once()
    run, = state.db.list_runs()
    if scenario == "historical":
        state.db.finish_run(run["id"], status="failed", exit_code=1)
        again = state.service.run_again(ADMIN, run["id"])
        run = state.db.get_run(again.id)
    await state.worker.execute_claimed_run(state.worker._claim_next(["slot-0"]))
    row = state.db.get_run(run["id"])
    assert row["status"] == "failed" and "Proposed merge" in row["error_message"]
    assert not record.exists()
    if scenario == "historical":
        assert "historical object" in row["error_message"]


async def test_delayed_detail_conflict_inaccessible_and_rate_limit(tmp_path, monkeypatch):
    state, fake, repo = await merge_app(tmp_path)
    gh = state.github
    clock = [1000.0]
    monkeypatch.setattr("act_ci.github_integration.time.time", lambda: clock[0])
    pr = snapshot(mergeable=None)
    fake.pulls["example/app"] = [pr]
    await gh.poll_once()
    current = lambda: github_merge.current(state.db, repo["id"], 1)
    assert current()["state"] == "pending" and not state.db.list_runs()
    await gh.poll_once()
    assert len([r for r in fake.requests if r.url.path.endswith("/pulls/1")]) == 1
    clock[0] += 10
    pr["mergeable"] = False
    await gh.poll_once()
    assert current()["state"] == "conflicted" and not state.db.list_runs()

    async def unavailable(*args):
        raise GitHubError("Unavailable", status_code=404)

    async def limited(*args):
        raise GitHubRateLimited("slow down", clock[0] + 120)

    with monkeypatch.context() as patch:
        patch.setattr(gh.client, "get_test_merge", unavailable)
        await gh.poll_once()
        assert current()["state"] == "conflicted"
        clock[0] += 10
        await gh.poll_once()
        assert current()["state"] == "inaccessible"
        clock[0] += 10
        patch.setattr(gh.client, "get_test_merge", limited)
        assert (await gh.poll_once())["app"] == "rate_limited"
        count = len(fake.requests)
        assert (await gh.poll_once())["app"] == "rate_limited"
        assert count == len(fake.requests) and not state.db.list_runs()
    clock[0] += 130
    pr["mergeable"] = True
    await asyncio.gather(gh.poll_once(), gh.poll_once())
    assert current()["state"] == "started" and len(state.db.list_runs()) == 1


@pytest.mark.parametrize("fail_setup", [True, False])
async def test_trusted_merge_uses_verified_commit_on_overflow_and_fallback(tmp_path, monkeypatch, fail_setup):
    from act_ci.overflow import Overflow, Pool
    from tests.test_overflow import FakeProvider

    source = tmp_path / "source"
    pr = proposed_merge(source)
    binary, record = stub_runner(tmp_path)
    state, fake, repo = await merge_app(
        tmp_path, act_binary=str(binary), overflow=Overflow("fixture", after_seconds=0)
    )
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET allow_overflow=1 WHERE id=?", (repo["id"],))
    worker = state.worker
    use_local_checkout(worker, monkeypatch, source)
    provider = FakeProvider()
    worker.pool = Pool(state.db, provider)
    provider.result = "preparation" if fail_setup else 0
    fake.pulls["example/app"] = [pr]
    await state.github.poll_once()
    run, = state.db.list_runs()
    await worker.execute_claimed_run(worker._claim_next([]))
    if fail_setup:
        assert state.db.get_run(run["id"])["status"] == "queued"
        await worker.execute_claimed_run(worker._claim_next(["slot-0"]))
        actual, event = json.loads(record.read_text())
        assert actual == event["after"] == pr["merge_commit_sha"]
        assert state.db.get_run(run["id"])["status"] == "failed"
    else:
        assert state.db.get_run(run["id"])["status"] == "passed"
        assert provider.event["after"] == pr["merge_commit_sha"]
        assert provider.event["pull_request"]["head"]["sha"] == pr["head"]["sha"]
        assert not record.exists()
    assert state.db.get_run(run["id"])["commit_sha"] == pr["merge_commit_sha"]


def test_old_head_rows_keep_their_ids_and_dedup_constraints(tmp_path):
    import sqlite3

    from act_ci.db import Database
    from act_ci.github import pull_request_head

    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    state = app.state
    repo = add_github_repo(app)
    head = pull_request_head(snapshot())
    assert state.github.record_pr_head(repo, head, source="poll") == "started"
    before, = store.list_pr_commits(state.db)
    source = Path(state.db.db_path)
    backup = tmp_path / "v27.db"
    with state.db.connection(write=True) as c:
        c.execute("DELETE FROM schema_migrations WHERE version>=28")
        c.execute("ALTER TABLE github_repo_settings DROP COLUMN test_merge")
        c.execute("DROP INDEX idx_pr_current_merges")
        c.execute("DROP INDEX idx_pr_heads")
        for column in ("base_sha", "merge_sha", "workflow_path", "retries", "retry_at", "base_repo", "mode"):
            c.execute("ALTER TABLE github_pr_commits DROP COLUMN " + column)
        c.execute("CREATE UNIQUE INDEX old_heads ON github_pr_commits(repo_id,pr_number,head_sha)")
    with sqlite3.connect(backup) as copy, sqlite3.connect(source) as original:
        original.backup(copy)
    migrated = Database(source)
    row = store.get_pr_commit(migrated, before["id"])
    assert row["mode"] == "head" and row["run_id"] == before["run_id"]
    assert store.pr_commit_exists(migrated, repo["id"], head.number, head.head_sha)
    assert not store.get_repo_settings(migrated, repo["id"])["test_merge"]
    assert state.github.record_pr_head(repo, head, source="webhook") == "seen"
    with sqlite3.connect(backup) as old:
        assert old.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 27
        assert old.execute("SELECT run_id FROM github_pr_commits").fetchone()[0] == before["run_id"]


@pytest.mark.parametrize("fork", [True, False])
async def test_cached_merge_survives_temporary_read_failures(tmp_path, monkeypatch, fork):
    state, fake, repo = await merge_app(tmp_path)
    gh, db = state.github, state.db
    clock = [1000.0]
    monkeypatch.setattr("act_ci.github_integration.time.time", lambda: clock[0])
    pr = snapshot(fork=fork)
    fake.pulls["example/app"] = [pr]
    await gh.poll_once()
    initial = github_merge.current(db, repo["id"], 1)
    if fork:
        gh.approve_commit_admin(initial["id"], "Alice")
    run, = db.list_runs()
    pr["mergeable"] = None
    await gh.poll_once()
    assert github_merge.current(db, repo["id"], 1)["retry_at"] > clock[0]
    clock[0] += 15

    async def unavailable(*args):
        raise GitHubError("Unavailable", status_code=503)

    with monkeypatch.context() as patch:
        patch.setattr(gh.client, "get_test_merge", unavailable)
        await gh.poll_once()
    latest = github_merge.current(db, repo["id"], 1)
    assert latest["id"] == initial["id"] and latest["run_id"] == run["id"]
    assert latest["state"] == ("approved" if fork else "started")
    assert latest["retries"] == 2
    pr["mergeable"] = True
    clock[0] += 25
    await gh.poll_once()
    assert github_merge.current(db, repo["id"], 1)["retry_at"] == 0
    assert [(r["id"], r["status"]) for r in db.list_runs()] == [(run["id"], "queued")]
    # An actual conflict with the same parents still invalidates the run.
    pr["mergeable"] = False
    await gh.poll_once()
    assert db.get_run(run["id"])["status"] == "cancelled"


async def test_reconfigured_repo_cannot_receive_another_repos_status(tmp_path):
    state, fake, repo = await merge_app(tmp_path)
    fake.pulls["example/app"] = [snapshot()]
    await state.github.poll_once()
    run, = state.db.list_runs()
    state.db.set_run_commit_sha(run["id"], sha("merge"))
    state.db.finish_run(run["id"], status="passed", exit_code=0)
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET git_url='https://github.com/other/app' WHERE id=?", (repo["id"],))
    assert await state.github.publish_statuses_once() == 0
    assert not fake.statuses and not store.list_status_candidates(state.db)
