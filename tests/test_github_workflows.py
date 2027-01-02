"""Entry-point selection for real GitHub shapes, without release actions or credentials."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from act_ci import github_store as store
from act_ci.github import pull_request_head
from act_ci.github_integration import status_context
from act_ci.github_workflows import SelectionRefused, clean_selection, selected_documents
from act_ci.models import TriggerRunRequest, ValidationApiError
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, pull, sha
from tests.test_github_push import _app, _push

TESTS = ".github/workflows/tests.yml"
RELEASE = ".github/workflows/ci-publish.yml"
FRONT = ".github/workflows/frontend.yml"
SUB = ".github/workflows/ci/pr.yaml"


def workflows(markers: Path) -> dict[str, str]:
    def job(name: str) -> str:
        return f"""
    runs-on: ubuntu-latest
    steps:
      - run: echo {name} >> '{markers}'
"""
    return {
        TESTS: f"""name: Tests
on:
  pull_request:
  push:
    branches: [main]
jobs:
  level1-tests:{job('unit')}
  frontend:
    uses: ./{FRONT}
""",
        FRONT: f"""name: Frontend
on: workflow_call
jobs:
  browser:{job('browser')}
""",
        RELEASE: f"""name: Publish
on:
  push:
    tags: ['v*']
  workflow_dispatch:
jobs:
  level1-tests:{job('duplicate')}
  release-guard:{job('guard')}
  publish-multiarch:{job('release')}
""",
    }


@pytest.mark.parametrize("value", [
    " ", "tests.yml", "/" + TESTS, "./" + TESTS, TESTS + "/", TESTS + "\n", TESTS + "\x00",
    TESTS + "/../test.yml", ".github/workflows/**/ci.yml", ".github/workflows/?.yaml",
    ".github/workflows/ci\\pr.yml", ".github/workflows", ".github/workflows//ci.yml",
    ".github/workflows/path/[a].yml", ".github/workflows/ci.txt", ".github/workflows/../../ci.yml",
    ".github/workflows/" + "a" * 250 + ".yml",
])
def test_bad_entry_is_not_a_fallback(value):
    with pytest.raises(ValidationApiError):
        clean_selection(value)


def test_multiline_branch_glob_cannot_silently_match(tmp_path):
    init_local_git_fixture(tmp_path, {
        TESTS: "on: {push: {branches: [\"main\\n\"]}}\njobs: {unit: {runs-on: linux}}"
    })
    with pytest.raises(SelectionRefused):
        selected_documents(tmp_path, TESTS, "push", "main")


def test_require_matching_event_and_branch_and_local_calls(tmp_path):
    init_local_git_fixture(tmp_path, workflows(tmp_path / "output"))
    assert set(selected_documents(tmp_path, TESTS, "push", "main")) == {TESTS, FRONT}
    assert set(selected_documents(tmp_path, TESTS, "pull_request", "dev")) == {TESTS, FRONT}
    for path, event, branch in (
        (RELEASE, "push", "main"), (RELEASE, "pull_request", "main"),
        (TESTS, "push", "other"), (FRONT, "push", "main"), (SUB, "pull_request", "main"),
    ):
        with pytest.raises(SelectionRefused):
            selected_documents(tmp_path, path, event, branch)
    (tmp_path / FRONT).unlink()
    with pytest.raises(SelectionRefused, match=FRONT):
        selected_documents(tmp_path, TESTS, "pull_request", "dev")
    (tmp_path / FRONT).symlink_to(tmp_path / TESTS)
    with pytest.raises(SelectionRefused, match="symbolic link"):
        selected_documents(tmp_path, TESTS, "push", "main")


@pytest.mark.parametrize("rc", [
    "-W .github/workflows", "--workflows=other", "-C .", "-j lint", "--matrix os:mac",
    "--dryrun", "-l", "--detect-event", "-vW foo", "-P ubuntu-latest=x -W foo", "--eventpath x",
    "-P ubuntu-latest=image\x1c# comment", "-v\u2028# comment", "-v\r# comment",
])
def test_path_cannot_be_overridden_by_repository(tmp_path, rc):
    init_local_git_fixture(tmp_path, {**workflows(tmp_path / "out"), ".actrc": rc})
    with pytest.raises(SelectionRefused, match="actrc"):
        selected_documents(tmp_path, TESTS, "push", "main")


def test_nested_workflow_must_be_a_regular_file_without_linked_parents(tmp_path):
    root = tmp_path / "repo"
    init_local_git_fixture(root, {SUB: "on: pull_request\njobs: {lint: {runs-on: linux}}"})
    assert set(selected_documents(root, SUB, "pull_request", "main")) == {SUB}
    folder = (root / SUB).parent
    folder.rename(tmp_path / "outside")
    folder.symlink_to(tmp_path / "outside")
    with pytest.raises(SelectionRefused, match="symbolic link"):
        selected_documents(root, SUB, "pull_request", "main")


@pytest.mark.parametrize("fork", [False, True])
def test_pr_selection_limits_dedup_fork_approval_and_audit(tmp_path, fork):
    app = make_app(tmp_path, FakeGitHub())
    repo = add_github_repo(app)
    gh, db, service = app.state.github, app.state.db, app.state.service
    gh.set_repo_options_admin(repo["id"], pr_workflow=SUB, push_workflow=TESTS)
    service.set_workflow_resource_limit_admin(repo["id"], SUB, ram_mb=512)
    head = pull_request_head(pull(1, sha(1), head_repo="other/app" if fork else "example/app"))
    result = gh.record_pr_head(repo, head, source="poll")
    if fork:
        assert result == "awaiting_approval" and not db.list_runs()
        gh.approve_commit_admin(store.list_pr_commits(db)[0]["id"], "Alice")
    else:
        assert result == "started"
    assert gh.record_pr_head(repo, head, source="webhook") == "seen"
    run, = db.list_runs()
    assert run["workflow_path"] == SUB and db.get_run_resources(run["id"])["requested_ram_mb"] == 512
    assert not run["job_filter"]
    assert any(r["run_id"] == run["id"] and r["result"] == SUB for r in db.list_audit_logs())
    gh.set_repo_options_admin(repo["id"], pr_workflow="")
    assert db.get_run(run["id"])["workflow_path"] == SUB
    assert store.get_repo_settings(db, repo["id"])["push_workflow"] == TESTS
    if not fork:
        db.finish_run(run["id"], status="failed", exit_code=1)
        retry = service.run_again(ADMIN_PRINCIPAL, run["id"])
        assert db.get_run(retry.id)["workflow_path"] == SUB
        assert store.pr_commit_for_run(db, retry.id)["head_sha"] == head.head_sha


def test_push_snapshot_limits_audit_and_rerun(tmp_path):
    app = _app(tmp_path)
    gh, db, service = app.state.github, app.state.db, app.state.service
    repo = db.get_repo_by_name("app")
    gh.set_repo_options_admin(repo["id"], pr_workflow=SUB, push_workflow=TESTS)
    service.set_workflow_resource_limit_admin(repo["id"], TESTS, cpus=1)
    assert gh.handle_webhook_event("push", "delivery", _push())["result"] == "ok"
    assert gh.handle_webhook_event("push", "delivery", _push())["result"] == "duplicate_delivery"
    run, = db.list_runs()
    assert run["workflow_path"] == TESTS and db.get_run_resources(run["id"])["requested_cpus"] == 1
    assert status_context(run, is_pr=False) == "act-ci/tests.yml"
    assert status_context(run, is_pr=True) == "act-ci/pr/tests.yml"
    assert any(row["result"] == TESTS for row in db.list_audit_logs())
    gh.set_repo_options_admin(repo["id"], push_workflow="")
    db.finish_run(run["id"], status="failed", exit_code=1)
    again = service.run_again(ADMIN_PRINCIPAL, run["id"])
    assert db.get_run(again.id)["workflow_path"] == TESTS
    manual = service.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="app", ref="main"))
    assert not db.get_run(manual.id)["workflow_path"]


@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_settings_changed_during_delivery_rolls_back_the_claim(tmp_path, monkeypatch, event):
    app = _app(tmp_path)
    gh, db = app.state.github, app.state.db
    repo = db.get_repo_by_name("app")
    gh.set_repo_options_admin(repo["id"], pr_auto_run=True, pr_workflow=TESTS, push_workflow=TESTS)
    enqueue = db.create_run_and_cancel_outdated

    def changed(**kwargs):
        gh.set_repo_options_admin(repo["id"], pr_workflow=SUB, push_workflow=SUB)
        return enqueue(**kwargs)

    head = pull_request_head(pull(1, sha(1)))
    with monkeypatch.context() as patch:
        patch.setattr(db, "create_run_and_cancel_outdated", changed)
        if event == "push":
            assert gh.handle_webhook_event("push", "id", _push())["result"] == "queue_error"
        else:
            with pytest.raises(ValidationApiError, match="settings changed"):
                gh.record_pr_head(repo, head, source="poll")
    assert not db.list_runs() and not store.pr_commit_exists(db, repo["id"], 1, sha(1))
    if event == "push":
        assert gh.handle_webhook_event("push", "id", _push())["result"] == "ok"
    else:
        assert gh.record_pr_head(repo, head, source="poll") == "started"
    run, = db.list_runs()
    assert run["workflow_path"] == SUB


@pytest.mark.docker
@pytest.mark.parametrize("event", ["push", "pull_request"])
def test_pinned_act_plans_and_executes_only_tests(tmp_path, event):
    """Run the pinned binary from Level 2 with harmless, isolated host marker jobs."""
    act = os.environ.get("KONRO_ACT_BINARY", "act")
    home = tmp_path / "home"
    home.mkdir()
    repo = tmp_path / "repo"
    markers = tmp_path / "markers"
    ref = init_local_git_fixture(repo, workflows(markers))
    data = {"ref": "refs/heads/main", "after": ref}
    if event == "pull_request":
        data.update(action="synchronize", number=1, pull_request=pull(1, ref))
    payload = tmp_path / "event.json"
    payload.write_text(json.dumps(data))
    args = [act, event, "-W", TESTS, "-P", "ubuntu-latest=-self-hosted", "-e", str(payload)]
    env = {"HOME": str(home), "PATH": "/usr/local/bin:/usr/bin:/bin", "DOCKER_HOST": "unix:///nonexistent"}

    def call(command):
        result = subprocess.run(command, cwd=repo, env=env, text=True, capture_output=True, timeout=60)
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    assert "0.2.98" in call([act, "--version"])
    plan = call(args + ["--list"])
    assert "level1-tests" in plan and "frontend" in plan
    assert "publish-multiarch" not in plan and "release-guard" not in plan
    call(args)
    assert sorted(markers.read_text().splitlines()) == ["browser", "unit"]


@pytest.mark.parametrize("event", ["pull_request", "push"])
async def test_selected_entry_is_checked_again_during_full_rerun(tmp_path, monkeypatch, event):
    """The settings have changed since queueing. The pinned checkout still lacks the file."""
    source = tmp_path / "source"
    commit = init_local_git_fixture(source)
    app = _app(tmp_path, act_binary="/bin/true")
    worker, gh, db = app.state.worker, app.state.github, app.state.db
    repo = db.get_repo_by_name("app")
    gh.set_repo_options_admin(repo["id"], pr_workflow=SUB, push_workflow=SUB, pr_auto_run=True)
    if event == "push":
        assert gh.handle_webhook_event("push", "id", _push(commit=commit))["result"] == "ok"
    else:
        assert gh.record_pr_head(repo, pull_request_head(pull(1, commit)), source="poll") == "started"
    run, = db.list_runs()
    db.finish_run(run["id"], status="failed", exit_code=1)
    gh.set_repo_options_admin(repo["id"], push_workflow="", pr_workflow="")
    again = app.state.service.run_again(ADMIN_PRINCIPAL, run["id"])
    clone = worker._clone_and_checkout

    async def local(**kwargs):
        kwargs["git_url"] = str(source)
        return await clone(**kwargs)

    monkeypatch.setattr(worker, "_clone_and_checkout", local)
    await worker.execute_claimed_run(worker._claim_next(["slot-0"]))
    row = db.get_run(again.id)
    assert row["status"] == "failed" and SUB in row["error_message"], row["error_message"]
