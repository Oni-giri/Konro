"""Dependency scheduling against real worker slots and transactional storage."""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import pytest

from act_ci import group_store
from act_ci.ui_routes import ADMIN_PRINCIPAL as ADMIN
from tests.test_group_dispatch import claim, plan, setup, wait_for
from tests.test_group_graph import PATH, WORKFLOW

DROP = """
  slow:
    runs-on: ubuntu-latest
    steps: [{run: 'echo look busy'}]
"""
DIAMOND = WORKFLOW.replace(
    "  summary:\n    needs: [build, tests]", """  lint:
    runs-on: ubuntu-latest
    needs: build
    steps: [{run: 'echo lint'}]
  summary:
    needs: [lint, tests]""",
) + DROP


def prepare(tmp_path, monkeypatch, *, text=WORKFLOW, slots=3, rentals=0, **kwargs):
    state, parent, _ = setup(tmp_path, monkeypatch, slots=slots, workflow=text, rentals=rentals, **kwargs)
    repo_id = state.db.get_run(parent)["repo_id"]
    group_store.set_policy(state.db, repo_id, PATH, slots, rentals, dependencies=True)
    (tmp_path / "act").write_text(f"#!{sys.executable}\n" + r"""
import json, sys, pathlib, yaml, time
args = sys.argv[1:]
def flag(name):
    return args[args.index(name)+1]
root = pathlib.Path(__file__).parent
doc = yaml.safe_load((pathlib.Path(flag('-C')) / flag('-W')).read_text())
job = flag('-j')
assert list(doc["jobs"]) == [job]
spec = doc["jobs"][job]
assert not (set(spec) & {'needs', 'if', 'continue-on-error', 'outputs'})
data = {k:v[0] for k,v in spec.get("strategy",{}).get("matrix",{}).items()}
key = job + data.get("group", "")
with (root / "calls").open("a") as out:
    out.write(key + "\n")
(root / (key + ".started")).write_text(json.dumps(spec))
while (root / (key + ".wait")).exists():
    time.sleep(.025)
event = dict(jobID=job, job=job, matrix=data, dryrun=False)
if job == 'build':
    for name,value in [('selection',(root / 'rows').read_text()), ('revision','version1')]:
        print(json.dumps(dict(event, command='set-output', name=name, arg=value, stage='Main',
                              stepID=['list'], msg='raw-output:' + value)))
if '-W' in args and '--artifact-server-path' in args:
    import zipfile
    for step in spec['steps']:
        action = step.get('uses', '')
        if not action.startswith('actions/'):
            continue
        name = step['with']['name'].replace('${{ matrix.group }}', data.get('group', ''))
        path = pathlib.Path(flag('--artifact-server-path')) / '1' / name / (name + '.zip')
        if 'upload-artifact' in action and not (root / "missing").exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            with zipfile.ZipFile(path, 'w') as archive:
                if name.startswith('timings-'):
                    ids = json.loads(spec['env']['KONRO_TEST_IDS'])
                    if (root / (key + '.omit')).exists():
                        ids.pop()
                    if (root / (key + '.extra')).exists():
                        ids.append('private-extra')
                    time.sleep(.025)
                    report = dict(version=1, tests=[dict(id=i, ms=1) for i in ids])
                    archive.writestr('konro-timings.json', json.dumps(report))
                else:
                    archive.writestr('index.html', 'one build')
        if 'download-artifact' in action:
            with zipfile.ZipFile(path) as archive:
                assert archive.read('index.html') == b'one build'
failed = (root / (key + '.fail')).exists()
status = "failure" if failed else "success"
if not (root / (key + '.silent')).exists():
    print(json.dumps(dict(event, stepID=['1'], step='test', stage='Main', stepResult=status, msg=key)))
    print(json.dumps(dict(event, jobResult=status)))
sys.exit(int(failed))
""")
    (tmp_path / "rows").write_text('{"group":["api","cli"]}')
    return state, parent


async def run_all(state):
    while row := claim(state):
        await state.worker.execute_claimed_run(row)


def calls(root: Path):
    return (root / "calls").read_text().splitlines()


async def test_diamond_advances_without_waiting_for_unrelated_work(tmp_path, monkeypatch):
    state, parent = prepare(tmp_path, monkeypatch, text=DIAMOND, slots=4)
    db, worker = state.db, state.worker
    await plan(state, parent)
    assert group_store.job_states(db, parent) == {
        "build": "running", "tests": "queued", "lint": "queued", "summary": "queued", "slow": "running",
    }
    build, slow = claim(state), claim(state)
    assert build["job_filter"] == "build" and slow["job_filter"] == "slow"
    assert not claim(state)
    (tmp_path / "slow.wait").touch()
    task = asyncio.create_task(worker.execute_claimed_run(slow))
    try:
        await wait_for(tmp_path / "slow.started")
        await worker.execute_claimed_run(build)
        assert db.get_worker_run(build["id"])["status"] == "passed", db.list_run_steps(parent)
        api, cli, lint = claim(state), claim(state), claim(state)
        assert [row["job_filter"] for row in (api, cli, lint)] == ["tests", "tests", "lint"]
        assert api["created_at"] > build["created_at"]
        await asyncio.gather(worker.execute_claimed_run(api), worker.execute_claimed_run(lint))
        assert not claim(state)
        await worker.execute_claimed_run(cli)
        summary = claim(state)
        assert summary["job_filter"] == "summary" and not task.done()
        await worker.execute_claimed_run(summary)
        assert db.get_run(parent)["status"] == "running"
    finally:
        (tmp_path / "slow.wait").unlink()
        await task
    assert db.get_run(parent)["status"] == "passed"
    assert sorted(calls(tmp_path)) == sorted(["build", "slow", "lint", "testsapi", "testscli", "summary"])
    for index, name in enumerate(("api", "cli")):
        spec = json.loads((tmp_path / f"tests{name}.started").read_text())
        assert spec["env"] == {"PRODUCER": "success", "REVISION": "version1"}
        assert spec["steps"][0]["env"]["INDEX"] == str(index)
    assert "raw-output:" not in str(db.list_run_steps(parent))


@pytest.mark.parametrize("fail_fast,allowed", [(True, False), (False, False), (True, True)])
async def test_failure_policy_and_always_finalizer(tmp_path, monkeypatch, fail_fast, allowed):
    text = WORKFLOW.replace("fail-fast: false", f"fail-fast: {str(fail_fast).lower()}").replace(
        "    needs: build", f"    needs: build\n    continue-on-error: {str(allowed).lower()}"
    )
    state, parent = prepare(tmp_path, monkeypatch, text=text)
    (tmp_path / "testsapi.fail").touch()
    await run_all(state)
    assert state.db.get_run(parent)["status"] == ("passed" if allowed else "failed")
    assert ("testscli" in calls(tmp_path)) == (not fail_fast or allowed)
    final = json.loads((tmp_path / "summary.started").read_text())
    assert final["steps"][0]["env"]["RESULT"] == ("success" if allowed else "failure")


@pytest.mark.parametrize("reason", ["failure", "malformed", "silent", "partial"])
async def test_missing_and_failed_producers_fail_closed(tmp_path, monkeypatch, reason):
    state, parent = prepare(tmp_path, monkeypatch)
    if reason == "malformed":
        (tmp_path / "rows").write_text('{"group":["api","Api"]}')
    elif reason == "partial":
        (tmp_path / "rows").write_text('{"group":["api","x;id"]}')
    else:
        (tmp_path / ("build.fail" if reason == "failure" else "build.silent")).touch()
    await run_all(state)
    assert state.db.get_run(parent)["status"] == "failed"
    assert calls(tmp_path) == ["build", "summary"]
    final = json.loads((tmp_path / "summary.started").read_text())
    assert final["steps"][0]["env"]["RESULT"] == "skipped"
    assert group_store.job_states(state.db, parent)["tests"] == "skipped"


async def test_frozen_splitter_retry_runs_exact_partial_or_rejects_drift(tmp_path, monkeypatch):
    state, parent = prepare(tmp_path, monkeypatch)
    (tmp_path / "testscli.fail").touch()
    await run_all(state)
    assert state.db.get_run(parent)["status"] == "failed"
    (tmp_path / "testscli.fail").unlink()
    (tmp_path / "rows").write_text('{"group":["new"]}')
    retry, = state.service.rerun_failed_jobs(ADMIN, parent).runs
    await run_all(state)
    assert calls(tmp_path)[-1] == "testscli" and calls(tmp_path).count("build") == 1
    group, = state.service.get_run_status(ADMIN, retry.id).groups
    assert (group.value, group.index, group.total, group.attempt) == ("cli", 1, 2, 2)
    assert state.db.get_run(retry.id)["status"] == "passed"
    repeat = state.service.run_again(ADMIN, parent)
    await run_all(state)
    assert state.db.get_run(repeat.id)["status"] == "failed"
    assert "changed its output" in state.db.get_run(repeat.id)["error_message"]
    assert "testsnew" not in calls(tmp_path)


async def test_failure_is_still_seen_through_successful_cleanup(tmp_path, monkeypatch):
    from act_ci.github_integration import status_for_run

    text = WORKFLOW + """
  after:
    needs: summary
    runs-on: ubuntu-latest
    steps: [{run: 'echo after'}]
  report:
    needs: summary
    if: failure()
    runs-on: ubuntu-latest
    steps: [{run: 'echo report'}]
"""
    state, parent = prepare(tmp_path, monkeypatch, text=text)
    (tmp_path / "build.fail").touch()
    await run_all(state)
    assert calls(tmp_path) == ["build", "summary", "report"]
    statuses = group_store.job_states(state.db, parent, github=True)
    assert statuses["after"] == statuses["tests"] == "blocked"
    assert group_store.job_states(state.db, parent)["after"] == "skipped"
    assert status_for_run({"status": statuses["after"]})[0] == "failure"


@pytest.mark.parametrize("reason", ["disabled", "timeout", "repo"])
@pytest.mark.parametrize("extra", ["", """
  report:
    needs: summary
    if: failure()
    runs-on: ubuntu-latest
    steps: [{run: 'echo failure'}]
"""])
async def test_policy_change_after_last_completion_cannot_fail_finished_graph(tmp_path, monkeypatch, reason, extra):
    state, parent = prepare(tmp_path, monkeypatch, text=WORKFLOW + extra)
    await plan(state, parent)
    for _ in range(3):
        await state.worker.execute_claimed_run(claim(state))
    last = claim(state)
    assert last["job_filter"] == "summary"
    state.db.finish_run(last["id"], status="passed")
    with state.db.connection(write=True) as conn:
        conn.execute({
            "disabled": "UPDATE group_policies SET dependencies=0",
            "timeout": "UPDATE group_plans SET deadline='2000-01-01T00:00:00.000000Z'",
            "repo": "UPDATE repos SET updated_at='changed'",
        }[reason])
    state.worker._settle_groups()
    assert state.db.get_run(parent)["status"] == "passed"


async def test_cancel_racing_output_commit_never_publishes_values(tmp_path, monkeypatch):
    from act_ci import graph_store

    state, parent = prepare(tmp_path, monkeypatch)
    await plan(state, parent)
    original = graph_store.record_outputs

    def cancel(db, *args, **kwargs):
        db.request_cancel_run(parent)
        original(db, *args, **kwargs)

    monkeypatch.setattr(graph_store, "record_outputs", cancel)
    build = claim(state)
    await state.worker.execute_claimed_run(build)
    assert state.db.get_worker_run(build["id"])["status"] == "cancelled"
    assert state.db.get_run(parent)["status"] == "cancelled"
    with state.db.connection() as conn:
        assert not conn.execute("SELECT 1 FROM graph_jobs WHERE outputs<>'{}'").fetchone()
    assert not claim(state)


async def test_partial_cannot_import_inputs_under_a_different_event(tmp_path, monkeypatch):
    text = WORKFLOW.replace("on: push", "on: [push, workflow_dispatch]")
    state, parent = prepare(tmp_path, monkeypatch, text=text)
    (tmp_path / "testscli.fail").touch()
    await run_all(state)
    retry, = state.service.rerun_failed_jobs(ADMIN, parent).runs
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET event_name='workflow_dispatch' WHERE id=?", (retry.id,))
    await run_all(state)
    assert state.db.get_run(retry.id)["status"] == "failed"
    assert "no longer authorized" in state.db.get_run(retry.id)["error_message"]
    assert calls(tmp_path).count("testscli") == 1


async def test_successful_join_after_legitimate_skip_can_continue(tmp_path, monkeypatch):
    workflow = WORKFLOW.replace("    needs: build", "    needs: build\n    if: failure()") + """
  after:
    needs: summary
    runs-on: ubuntu-latest
    steps: [{run: 'echo after'}]
"""
    state, parent = prepare(tmp_path, monkeypatch, text=workflow)
    await run_all(state)
    assert calls(tmp_path) == ["build", "summary", "after"]
    assert state.db.get_run(parent)["status"] == "passed"


async def test_reason_survives_policy_change_and_delayed_cancellation(tmp_path, monkeypatch):
    state, parent = prepare(tmp_path, monkeypatch)
    await plan(state, parent)
    build = claim(state)
    group_store.set_policy(state.db, build["repo_id"], PATH, 2, 0)
    state.worker._settle_groups()
    state.db.finish_run(build["id"], status="cancelled")
    state.worker._settle_groups()
    view = state.service.get_run_status(ADMIN, parent)
    assert "disabled" in view.error_message
    assert all("disabled" in node.reason for node in view.dependency_jobs)


async def test_failed_partial_replay_keeps_frozen_selection_error(tmp_path, monkeypatch):
    state, parent = prepare(tmp_path, monkeypatch)
    (tmp_path / "testscli.fail").touch()
    await run_all(state)
    retry, = state.service.rerun_failed_jobs(ADMIN, parent).runs
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE group_retries SET groups_json='[]' WHERE run_id=?", (retry.id,))
    await run_all(state)
    assert "original test groups are missing" in state.db.get_run(retry.id)["error_message"]
