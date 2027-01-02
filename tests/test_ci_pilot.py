"""Schedule the actual five-job workflow using local Git and simulated GitHub and act."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from act_ci import github_store, group_store
from act_ci.ui_routes import ADMIN_PRINCIPAL as ADMIN
from scripts import ci_compare as ci
from tests.github_fakes import FakeGitHub
from tests.test_ci_compare import pilot
from tests.test_github_merge import git, snapshot
from tests.test_graph_dispatch import calls, run_all
from tests.test_group_deadlines import age
from tests.test_group_dispatch import claim, plan


class StatusAPI(FakeGitHub):
    refuse = False

    def handler(self, request: httpx.Request) -> httpx.Response:
        if self.refuse and request.method == "POST" and "/statuses/" in request.url.path:
            return httpx.Response(401, json={"message": "Test credential rejected"})
        return super().handler(request)


def commit(repo: Path, name: str) -> None:
    (repo / name).write_text(name)
    git(repo, "add", name)
    git(repo, "commit", "-m", name)


def proposed(repo: Path, *, fork=False):
    base = git(repo, "rev-parse", "main")
    head = git(repo, "rev-parse", "feature")
    git(repo, "checkout", "--detach", "main")
    git(repo, "merge", "--no-ff", "feature", "-m", "Proposed merge")
    merge = git(repo, "rev-parse", "HEAD")
    git(repo, "update-ref", "refs/pull/1/merge", merge)
    return snapshot(head=head, base=base, merge=merge, fork=fork)


@pytest.fixture
async def project(tmp_path, monkeypatch):
    state, manual = pilot(tmp_path, monkeypatch)
    # The pilot fixture creates a manual run. Only subsequent PRs should get a status.
    state.service.cancel_run(ADMIN, manual)
    gh, db = state.github, state.db
    api = StatusAPI()
    gh.client = api.client()
    gh.save_tokens_admin(read_token="demo-read", status_token="demo-status")
    gh.set_repo_options_admin(
        db.get_run(manual)["repo_id"], pr_auto_run=True, pr_workflow=ci.ENTRY, test_merge=True,
        post_statuses=True, post_job_statuses=False,
    )
    assert (await gh.poll_once())["app"] == "baseline"
    repo = tmp_path / "repo"
    git(repo, "checkout", "-b", "feature")
    commit(repo, "feature1")
    git(repo, "checkout", "main")
    commit(repo, "base1")
    return state, api, repo, manual


async def poll(project, *, fork=False):
    state, api, repo, _ = project
    pr = proposed(repo, fork=fork)
    api.pulls["example/app"] = [pr]
    for _ in range(2):
        assert (await state.github.poll_once())["app"] == "ok"
    return pr["merge_commit_sha"]


def runs(project):
    state, _, _, manual = project
    return [r for r in state.db.list_runs() if r["id"] != manual]


async def start(project):
    state, api, _, _ = project
    merge = await poll(project)
    row, = runs(project)
    assert row["workflow_path"] == ci.ENTRY and row["requested_ref"] == merge
    # Without a worker only a pending result is possible.
    state.worker.queue_control.set_draining(True, by="drill")
    assert not claim(state)
    assert await state.github.publish_statuses_once() == 1
    assert [(s["state"], s["sha"], s["context"]) for s in api.statuses] == [("pending", merge, ci.STATUS)]
    state.worker.queue_control.set_draining(False, by="drill")
    await plan(state, row["id"])
    return row["id"], merge


async def test_fork_cannot_publish_or_start_before_approval(project):
    state, api, _, _ = project
    await poll(project, fork=True)
    assert not runs(project) and not claim(state)
    assert not await state.github.publish_statuses_once() and not api.statuses


@pytest.mark.parametrize("branch", ["main", "feature"])
async def test_replacing_either_parent_retires_the_old_groups(project, tmp_path, branch):
    state, api, repo, _ = project
    stale, old_merge = await start(project)
    git(repo, "checkout", branch)
    commit(repo, f"{branch}2")
    merge = await poll(project)
    assert old_merge != merge
    row, = [r for r in runs(project) if r["id"] != stale]
    group_store.reconcile(state.db)
    assert state.db.get_run(stale)["status"] == "cancelled"
    await state.github.publish_statuses_once()
    await run_all(state)
    assert state.db.get_run(row["id"])["commit_sha"] == merge
    assert sorted(calls(tmp_path)) == sorted([ci.PYTHON, ci.FRONTEND, *("browser" + b for b in ci.BROWSERS)])
    assert await state.github.publish_statuses_once() == 1
    assert [s["sha"] for s in api.statuses if s["state"] == "success"] == [merge]
    assert all(s["context"] == ci.STATUS and not s.get("target_url") for s in api.statuses)


@pytest.mark.parametrize(("incident", "outcome", "posted"), [
    ("timeout", "timed_out", "failure"), ("restart", "failed", "failure"),
    ("cancel", "cancelled", "error"), ("browser", "failed", "failure"),
    ("credential", "passed", "success"),
])
async def test_only_the_full_result_can_satisfy_the_merge_check(project, tmp_path, incident, outcome, posted):
    state, api, _, _ = project
    parent, merge = await start(project)
    db, gh = state.db, state.github
    if incident == "timeout":
        child = claim(state)
        assert child["job_filter"] == ci.PYTHON
        limit = group_store.execution(db, child).group.timeout_seconds
        assert limit
        await state.worker.execute_claimed_run(age(child, limit + 1))
        assert not db.get_run_resources(child["id"])["reservation_active"]
    elif incident == "restart":
        assert claim(state)
        assert db.recover_interrupted_runs() == [parent]
        assert not claim(state)
    elif incident == "cancel":
        state.service.cancel_run(ADMIN, parent)
        group_store.reconcile(db)
    elif incident == "browser":
        (tmp_path / "browserfirefox.fail").touch()
    await run_all(state)
    assert db.get_run(parent)["status"] == outcome
    if incident in ("timeout", "browser"):
        assert all("browser" + b in calls(tmp_path) for b in ci.BROWSERS)
    if incident == "credential":
        api.refuse = True
        assert not await gh.publish_statuses_once()
        result = github_store.get_commit_status(db, parent)
        assert result["posted_state"] != "success" and result["attempts"] == 1
        assert [s["state"] for s in api.statuses] == ["pending"]
        # Simulate the credential being fixed and the retry delay elapsing.
        api.refuse = False
        with db.connection(write=True) as conn:
            conn.execute("UPDATE github_commit_statuses SET next_attempt_at = NULL WHERE run_id=?", (parent,))
    assert await gh.publish_statuses_once() == 1
    assert not await gh.publish_statuses_once()
    assert github_store.get_commit_status(db, parent)["posted_state"] == posted
    assert [(s["sha"], s["state"]) for s in api.statuses] == [(merge, "pending"), (merge, posted)]
    assert all(s["context"] == ci.STATUS and not s.get("target_url") for s in api.statuses)
    assert db.count_active_and_queued_runs() == {"running": 0, "queued": 0}
