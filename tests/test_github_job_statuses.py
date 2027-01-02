"""ACT-58. Exercise the status loop and real database against a fake GitHub."""

from pathlib import Path

import pytest

from act_ci import github_store as store
from act_ci.github import GitHubError
from act_ci.github_integration import STATUS_MAX_ATTEMPTS
from act_ci.models import TriggerRunRequest
from act_ci.runner import map_act_json_event
from act_ci.ui_routes import ADMIN_PRINCIPAL as ADMIN
from tests.github_fakes import FakeGitHub, add_github_repo, make_app, pull, sha

TOKEN = "github_pat_test_status_only_0123456789"


def _setup(tmp_path: Path, *, runs: bool = False, jobs: bool = True):
    fake = FakeGitHub()
    app = make_app(tmp_path, fake)
    repo = add_github_repo(app, statuses=runs)
    app.state.github.set_repo_options_admin(repo["id"], post_job_statuses=jobs)
    app.state.github.save_tokens_admin(status_token=TOKEN, public_base_url="https://ci.example/")
    return app.state, fake


def _run(state, **kwargs):
    run = state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main", **kwargs))
    state.db.set_run_commit_sha(run.id, sha("main"))
    return run.id


def _step(state, run, job, result="", step="1"):
    event = {"jobID": job, "job": "Display name", "msg": "output"}
    if step:
        event.update(stepID=step, executionResult=result)
    else:
        event.update(jobResult=result)
    state.db.upsert_step_log(run, **map_act_json_event(event))


def _posted(fake):
    return [(s["context"], s["state"]) for s in fake.statuses]


async def test_real_job_ids_pending_until_summary_or_finish_and_only_once(tmp_path: Path):
    state, fake = _setup(tmp_path)
    run = _run(state, workflow=".github/workflows/renamed.yml")
    state.db.claim_next_queued_run()
    for job in ("__act__", "__workflow__", "__system__", "lint", "test", "e2e"):
        _step(state, run, job)
    publish = state.github.publish_statuses_once
    assert await publish() == 3
    assert _posted(fake) == [
        ("konro/lint", "pending"), ("konro/test", "pending"), ("konro/e2e", "pending"),
    ]
    _step(state, run, "test", "success")  # Between steps, more may follow.
    assert await publish() == 0
    _step(state, run, "lint", "success")
    _step(state, run, "lint", "success", step=None)
    assert await publish() == 1
    assert _posted(fake)[-1] == ("konro/lint", "success")
    _step(state, run, "test", "failure", step="2")
    _step(state, run, "e2e", "skipped")
    state.db.finish_run(run, status="failed", exit_code=1)
    assert await publish() == 2
    assert _posted(fake)[-2:] == [("konro/test", "failure"), ("konro/e2e", "success")]
    assert "Skipped" in fake.statuses[-1]["description"]
    assert all(s["target_url"] == f"https://ci.example/runs/{run}" for s in fake.statuses)
    assert all(s["sha"] == sha("main") and TOKEN not in s["description"] for s in fake.statuses)
    assert store.list_status_candidates(state.db) == []
    assert await make_app(tmp_path, fake).state.github.publish_statuses_once() == 0


@pytest.mark.parametrize("final,expected", [
    ("timed_out", "failure"), ("cancelled", "error"), ("restart", "failure")
])
async def test_interrupted_jobs_never_stay_pending(tmp_path: Path, final, expected):
    state, fake = _setup(tmp_path)
    run = _run(state)
    state.db.claim_next_queued_run()
    _step(state, run, "build", "success")
    _step(state, run, "test")
    assert await state.github.publish_statuses_once() == 2
    if final == "restart":
        assert state.db.recover_interrupted_runs() == [run]
    else:
        state.db.finish_run(run, status=final)
    assert await state.github.publish_statuses_once() == 2
    assert _posted(fake)[-2:] == [("konro/build", "success"), ("konro/test", expected)]
    assert await state.github.publish_statuses_once() == 0


async def test_pr_rerun_overwrites_only_the_selected_job_on_the_original_commit(tmp_path: Path):
    state, fake = _setup(tmp_path)
    await state.github.poll_once()
    fake.pulls["example/app"] = [pull(42, sha("pr"))]
    await state.github.poll_once()
    original = state.db.list_runs()[0]["id"]
    state.db.set_run_commit_sha(original, sha("pr"))
    _step(state, original, "build", "success")
    _step(state, original, "test", "failure")
    state.db.finish_run(original, status="failed")
    assert await state.github.publish_statuses_once() == 2
    rerun = state.service.rerun_failed_jobs(ADMIN, original).runs[0]
    assert await state.github.publish_statuses_once() == 1  # queued, SHA already known
    _step(state, rerun.id, "build", "success")  # act also runs dependencies
    _step(state, rerun.id, "test", "success")
    state.db.finish_run(rerun.id, status="passed")
    assert await state.github.publish_statuses_once() == 1
    assert _posted(fake) == [
        ("konro/build", "success"), ("konro/test", "failure"),
        ("konro/test", "pending"), ("konro/test", "success"),
    ]
    assert {s["sha"] for s in fake.statuses} == {sha("pr")}
    assert fake.statuses[-1]["target_url"].endswith(rerun.id)


async def test_job_statuses_are_independent_and_obey_run_eligibility(tmp_path: Path):
    state, fake = _setup(tmp_path, runs=True, jobs=False)
    before = _run(state)
    _step(state, before, "lint", "success")
    state.db.finish_run(before, status="passed")
    state.github.set_repo_options_admin(state.db.get_repo_by_name("app")["id"], post_job_statuses=True)
    for options in ({"private": True}, {"overlay": {"file.txt": "ok"}}, {}):
        run = _run(state, **options)
        _step(state, run, "test", "success")
        state.db.finish_run(run, status="passed")
    assert await state.github.publish_statuses_once() == 3
    assert _posted(fake) == [
        ("act-ci/all", "success"), ("act-ci/all", "success"), ("konro/test", "success"),
    ]


async def test_older_job_cannot_clobber_a_newer_result(tmp_path: Path):
    state, fake = _setup(tmp_path)
    earlier, later = _run(state), _run(state)
    _step(state, earlier, "test")
    _step(state, later, "test", "failure")
    state.db.finish_run(later, status="failed")
    assert await state.github.publish_statuses_once() == 2
    state.db.finish_run(earlier, status="passed")
    assert await state.github.publish_statuses_once() == 0
    assert _posted(fake) == [("konro/test", "pending"), ("konro/test", "failure")]
    assert store.list_status_candidates(state.db) == []


async def test_outage_and_rate_limit_back_off_without_reposting_siblings(tmp_path: Path):
    state, fake = _setup(tmp_path)
    run = _run(state)
    _step(state, run, "test", "success")
    _step(state, run, "lint", "success")
    state.db.finish_run(run, status="passed")
    fake.rate_limited = True
    assert await state.github.publish_statuses_once() == 0
    assert await state.github.publish_statuses_once() == 0
    assert len(fake.requests) == 1
    fake.rate_limited = False
    state.github._status_retry_at = 0
    assert await state.github.publish_statuses_once() == 1  # test still in backoff
    assert _posted(fake) == [("konro/lint", "success")]
    row = store.list_job_statuses(state.db, run)["konro/test"]
    assert row["attempts"] == 1 and row["next_attempt_at"]
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE github_job_statuses SET next_attempt_at = NULL")
    assert await make_app(tmp_path, fake).state.github.publish_statuses_once() == 1
    assert _posted(fake) == [("konro/lint", "success"), ("konro/test", "success")]
    assert state.db.get_run(run)["status"] == "passed"


async def test_retry_limit_is_per_state_errors_are_masked_and_run_is_unaffected(tmp_path: Path, caplog):
    state, fake = _setup(tmp_path)
    run = _run(state)
    state.db.claim_next_queued_run()
    _step(state, run, "test")
    _step(state, run, TOKEN)
    attempts = 0

    async def fail(*args, **kwargs):
        nonlocal attempts
        attempts += 1
        raise GitHubError(f"server unavailable {TOKEN}")

    state.github.client.create_commit_status = fail
    for _ in range(STATUS_MAX_ATTEMPTS + 1):
        assert await state.github.publish_statuses_once() == 0
        with state.db.connection(write=True) as conn:
            conn.execute("UPDATE github_job_statuses SET next_attempt_at = NULL")
    assert attempts == STATUS_MAX_ATTEMPTS
    records = store.list_job_statuses(state.db, run)
    assert records["konro/test"]["done"] and TOKEN not in str(records)
    assert TOKEN not in caplog.text
    assert state.db.get_run(run)["status"] == "running"
    state.db.finish_run(run, status="failed")
    state.github.client = fake.client()
    assert await state.github.publish_statuses_once() == 1
    assert _posted(fake) == [("konro/test", "failure")]


async def test_long_queued_job_still_gets_a_terminal_status(tmp_path: Path):
    state, fake = _setup(tmp_path)
    run = _run(state, job="lint")
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE github_repo_settings SET job_statuses_since = ?", (store._iso_ago(10),))
        conn.execute("UPDATE runs SET created_at = ?", (store._iso_ago(8),))
    assert await state.github.publish_statuses_once() == 1
    state.db.request_cancel_run(run)
    assert await state.github.publish_statuses_once() == 1
    assert _posted(fake) == [("konro/lint", "pending"), ("konro/lint", "error")]
    assert store.list_status_candidates(state.db) == []


async def test_display_name_fallback_cannot_publish_a_repo_secret(tmp_path: Path):
    state, fake = _setup(tmp_path)
    repo = state.db.get_repo_by_name("app")
    secret = "sensitive-deployment-value"
    state.service.update_repo_admin(
        repo["id"], name="app", git_url=repo["git_url"], credential_type="none",
        secrets_updates={"DEPLOY": secret},
    )
    run = _run(state)
    state.db.upsert_step_log(run, **map_act_json_event({
        "job": f"deploy {secret}", "jobResult": "success",
    }))
    _step(state, run, "lint", "success")
    state.db.finish_run(run, status="passed")
    assert await state.github.publish_statuses_once() == 1
    assert _posted(fake) == [("konro/lint", "success")]
    assert secret not in str(store.list_job_statuses(state.db, run))


@pytest.mark.parametrize("final,result,expected", [
    ("failed", "skipped", "failure"), ("timed_out", "success", "failure"),
    ("cancelled", "success", "error"),
])
async def test_unfinished_filtered_job_cannot_go_green(tmp_path: Path, final, result, expected):
    state, fake = _setup(tmp_path)
    run = _run(state, job="lint")
    state.db.claim_next_queued_run()
    if final == "failed":
        _step(state, run, "dependency", "failure")
        _step(state, run, "lint", result, step=None)
    else:
        _step(state, run, "lint", result)
    assert await state.github.publish_statuses_once() == 1
    state.db.finish_run(run, status=final)
    assert await state.github.publish_statuses_once() == 1
    assert _posted(fake) == [("konro/lint", "pending"), ("konro/lint", expected)]


async def test_only_real_job_summary_can_finish_a_job_early(tmp_path: Path):
    state, fake = _setup(tmp_path)
    run = _run(state)
    state.db.claim_next_queued_run()
    _step(state, run, "lint", "success", step="__job__")
    assert await state.github.publish_statuses_once() == 1
    assert _posted(fake) == [("konro/lint", "pending")]
    _step(state, run, "lint", "failure", step="optional")
    _step(state, run, "lint", "success", step=None)  # allowed failure
    assert await state.github.publish_statuses_once() == 1
    assert _posted(fake)[-1] == ("konro/lint", "success")


async def test_queued_jobs_cannot_starve_finished_statuses(tmp_path: Path):
    state, fake = _setup(tmp_path)
    queued = state.service.trigger_run(ADMIN, TriggerRunRequest(repo="app", ref="main", job="test"))
    assert store.list_status_candidates(state.db) == []
    state.db.set_run_commit_sha(queued.id, sha("queued"))
    assert await state.github.publish_statuses_once() == 1
    done = _run(state)
    _step(state, done, "lint", "success")
    state.db.finish_run(done, status="passed")
    assert [r["id"] for r in store.list_status_candidates(state.db, limit=1)] == [done]


async def test_partial_merge_rerun_cannot_pass_the_whole_revision(tmp_path):
    from tests.test_github_merge import merge_app, snapshot

    state, fake, repo = await merge_app(tmp_path)
    gh, db = state.github, state.db
    gh.set_repo_options_admin(repo["id"], post_job_statuses=True)
    pr = snapshot()
    fake.pulls["example/app"] = [pr]
    await gh.poll_once()
    original = db.list_runs()[0]["id"]
    db.set_run_commit_sha(original, pr["merge_commit_sha"])
    _step(state, original, "build", "failure")
    db.finish_run(original, status="failed", exit_code=1)
    await gh.publish_statuses_once()
    rerun, = state.service.rerun_failed_jobs(ADMIN, original).runs
    db.set_run_commit_sha(rerun.id, pr["merge_commit_sha"])
    _step(state, rerun.id, "build", "success")
    db.finish_run(rerun.id, status="passed", exit_code=0)
    await gh.publish_statuses_once()
    assert all(s["sha"] == pr["merge_commit_sha"] for s in fake.statuses)
    assert ("konro/merge/tests.yml/build", "success") in _posted(fake)
    assert ("konro/merge/tests.yml", "failure") in _posted(fake)
    assert ("konro/merge/tests.yml", "success") not in _posted(fake)


async def test_discarded_merge_retries_neither_run_nor_starve_live_statuses(tmp_path):
    from tests.test_github_merge import merge_app, snapshot

    state, fake, repo = await merge_app(tmp_path)
    gh, db = state.github, state.db
    pr = snapshot()
    fake.pulls["example/app"] = [pr]
    await gh.poll_once()
    original = db.list_runs()[0]["id"]
    db.set_run_commit_sha(original, pr["merge_commit_sha"])
    _step(state, original, "build", "failure")
    db.finish_run(original, status="failed", exit_code=1)
    partial, = state.service.rerun_failed_jobs(ADMIN, original).runs
    full = state.service.run_again(ADMIN, original)
    for retry in [partial, full]:
        assert db.get_run(retry.id)["pr_origin_run_id"] == original
        assert retry.pull_request.merge_sha == pr["merge_commit_sha"]
    fake.pulls["example/app"] = []
    await gh.poll_once()
    assert not store.list_status_candidates(db)
    for retry in [partial, full]:
        assert db.get_run(retry.id)["status"] == "cancelled"
    later = state.service.run_again(ADMIN, original)
    fresh = snapshot(n=2, head=sha("another"), merge=sha("second"))
    fake.pulls["example/app"] = [fresh]
    await gh.poll_once()
    assert db.get_run(later.id)["status"] == "queued"
    candidate, = store.list_status_candidates(db, limit=1)
    assert candidate["pr_number"] == 2
    await gh.publish_statuses_once()
    assert [s["sha"] for s in fake.statuses] == [fresh["merge_commit_sha"]]
    gh.set_repo_options_admin(repo["id"], test_merge=False)
    assert db.get_run(later.id)["status"] == "cancelled"
