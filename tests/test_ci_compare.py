"""The pilot collector keeps failed and incomplete attempts and never votes to merge."""

from __future__ import annotations

import base64
import hashlib
import json
import sys
from copy import deepcopy

import pytest

from scripts import ci_compare as ci
from scripts.sync_test_workflows import DIRECTORY
from tests.test_graph_dispatch import calls, prepare, run_all
from tests.test_group_dispatch import plan

SOURCE = (DIRECTORY / "tests.yml").read_text()
BASE, HEAD, MERGE, TREE, SERVER, BUILD = ("a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40, "f" * 64)
DATE = "2026-01-02T03:04:"
MARKER = "private-example-do-not-forward"


def log(name, revision=MERGE):
    lines = [MARKER, "Current runner version: '2.338.2'", f"ci-checkout revision={revision} tree={TREE}"]
    lines.append("ci-cases sha256=" + hashlib.sha256(name.encode()).hexdigest())
    if name == ci.FRONTEND:
        lines.append("    Tests  \x1b[32m510 passed\x1b[39m (510)")
    else:
        lines.append(f"ci-tests passed=123 skipped={10 if name == ci.PYTHON else 0}")
    if name != ci.PYTHON:
        lines.append(f"{BUILD}  frontend/dist/index.html")
    return "\n".join(lines) + "\n"


def github(monkeypatch, revision=MERGE, *, attempt=1, parents=(BASE, HEAD), origin=ci.REPO, missing_steps=False):
    jobs = [
        {"id": 100 + i, "name": label, "conclusion": "success",
         "started_at": DATE + "02Z", "completed_at": DATE + "19Z",
         "steps": None if missing_steps else [{"name": "Verify the tested revision", "completed_at": DATE + "04Z"}]}
        for i, label in enumerate(ci.NAMES)
    ]

    def fake(path, *, raw=False):
        if raw:
            name = ci.JOBS[int(path.split("/")[2]) - 100]
            return "".join(f"{DATE}01.0000123Z {line}\n" for line in log(name, revision).splitlines())
        if path == "actions/runs/99":
            return {"repository": {"full_name": ci.REPO}, "head_repository": {"full_name": origin},
                    "path": ci.ENTRY, "head_sha": HEAD,
                    "event": "pull_request", "run_attempt": attempt, "status": "completed", "conclusion": "success",
                    "created_at": DATE + "00Z", "updated_at": DATE + "20Z",
                    "pull_requests": [{"number": 123, "head": {"sha": HEAD}, "base": {"sha": BASE, "ref": "main"}}]}
        if path.startswith("actions/runs/99/jobs?"):
            return {"jobs": jobs, "total_count": len(jobs)}
        if path == "git/commits/" + revision:
            return {"sha": revision, "tree": {"sha": TREE}, "parents": [{"sha": s} for s in parents]}
        if path == "commits/" + revision + "/status?per_page=100":
            return {"sha": revision, "statuses": [{"context": ci.STATUS, "state": "success", "target_url": MARKER}]}
        assert path == f"contents/{ci.ENTRY}?ref={revision}"
        return {"encoding": "base64", "content": base64.b64encode(SOURCE.encode()).decode()}

    monkeypatch.setattr(ci, "gh", fake)
    return ci.actions(99)


def test_refuse_head_only_outdated_and_retried_evidence(monkeypatch):
    assert not github(monkeypatch, parents=(HEAD,))["eligible"]
    assert not github(monkeypatch, parents=(HEAD, BASE))["eligible"]
    assert not github(monkeypatch, parents=(TREE, HEAD))["eligible"]
    assert not github(monkeypatch, attempt=2)["eligible"]
    assert not github(monkeypatch, origin="outside/Konro")["eligible"]
    assert not github(monkeypatch, origin=None)["eligible"]
    assert not github(monkeypatch, missing_steps=True)["eligible"]


@pytest.mark.parametrize("reason", [
    "revision", "head", "digest", "tree", "base", "missing", "no-tests", "failed", "copy", "duplicates",
    "artifact", "cases", "no-cases", "double-cases", "delivery", "cancelled", "timeout", "partial", "reuse", "queued", "skip", "rentals",
])
def test_one_missing_result_or_revision_is_enough_to_hold(monkeypatch, reason):
    a = github(monkeypatch)
    assert a["digest"] == hashlib.sha256(SOURCE.encode()).hexdigest()
    assert a["runner"] == ["2.338.2"] and a["elapsed_ms"] == 20000 and a["queue_ms"] == 2000
    k = deepcopy(a)
    k.update(source="konro", runner="0.2.98", server=SERVER, rental_usd=0, rentals=0)
    for job in k["jobs"].values():
        job["timeout_seconds"] = 60
    browser = k["jobs"]["webkit"]
    assert not ci.differences(a, k)
    if reason in ("revision", "head", "digest", "tree", "base"):
        k[reason] = None
    elif reason == "missing":
        del k["jobs"]["firefox"]
    elif reason == "no-tests":
        browser.update(passed=0)
    elif reason == "failed":
        browser.update(outcome="failed", failed=1)
    elif reason == "copy":
        browser.update(revision=BASE)
    elif reason == "duplicates":
        browser.update(ci.observations("webkit", log("webkit") * 2, "passed"))
    elif reason == "artifact":
        browser.update(build="1" * 64)
    elif reason == "cases":
        browser.update(cases="1" * 64)
    elif reason == "no-cases":
        for record in (a, k):
            del record["jobs"]["frontend"]["cases"]
    elif reason == "double-cases":
        duplicated = log(ci.PYTHON) + "ci-cases sha256=" + "a" * 64 + "\n"
        assert ci.observations(ci.PYTHON, duplicated, "passed")["cases"] is None
        k["jobs"][ci.PYTHON].update(ci.observations(ci.PYTHON, duplicated, "passed"))
    elif reason == "delivery":
        a["status_verified"] = False
    elif reason == "cancelled":
        k.update(outcome="cancelled")
    elif reason == "timeout":
        k.update(outcome="timed_out")
    elif reason == "queued":
        k.update(outcome="incomplete", eligible=False)
    elif reason == "rentals":
        k.update(rentals=1)
    elif reason == "skip":
        browser.update(skipped=1)
    else:
        k.update(eligible=False)
    assert ci.differences(a, k)
    report = ci.summary([a, k])
    assert "Distinct clean PRs 0" in report and MARKER not in report


@pytest.mark.parametrize("limit,ms", [
    (None, 1), (0, 1000), (False, 1), (90, 1000), ("60", 1), (60, 0), (60, None), (60, 60001),
])
def test_require_measured_job_limits_even_when_every_check_passes(monkeypatch, limit, ms):
    a = github(monkeypatch)
    k = deepcopy(a)
    k.update(source="konro", runner="0.2.98", server=SERVER, rental_usd=0, rentals=0)
    for job in k["jobs"].values():
        job.update(timeout_seconds=60, worker_ms=60000)
    assert not ci.differences(a, k)
    k["jobs"]["firefox"].update(timeout_seconds=limit, worker_ms=ms)
    report = ci.summary([a, k])
    assert "Distinct clean PRs 0" in report
    assert ("konro firefox over time limit" if ms == 60001 else "konro firefox unverified timeout") in report


def pilot(tmp_path, monkeypatch):
    state, parent = prepare(tmp_path, monkeypatch, text=SOURCE, ref="main")
    binary = tmp_path / "act"
    binary.write_text(binary.read_text().replace('job + data.get("group", "")', 'job + data.get("browser", "")')
                      .replace("if not action.startswith('actions/'):", "if '-artifact@' not in action:"))
    return state, parent


@pytest.mark.parametrize("fault", ["level1-tests.fail", "browserfirefox.fail", "browserwebkit.silent", "missing"])
async def test_real_graph_rejects_deliberate_python_browser_and_artifact_faults(tmp_path, monkeypatch, fault):
    state, parent = pilot(tmp_path, monkeypatch)
    (tmp_path / fault).touch()
    await run_all(state)
    assert state.db.get_run(parent)["status"] == "failed"
    done = calls(tmp_path)
    assert done.count("level1-tests") == done.count("frontend") == 1
    if fault == "missing":
        assert set(done) == {"level1-tests", "frontend"}
    else:
        assert all(done.count("browser" + name) == 1 for name in ci.BROWSERS)


async def test_readonly_grouped_run_evidence_and_unmatched_repeats(tmp_path, monkeypatch, capsys):
    state, parent = pilot(tmp_path, monkeypatch)
    db = state.db
    await plan(state, parent)
    await run_all(state)
    assert db.get_run(parent)["status"] == "passed"
    revision = db.get_run(parent)["commit_sha"]
    # Supply a synthetic PR snapshot and verified delivery to the real group tables.
    with db.connection(write=True) as conn:
        repo = db.get_run(parent)["repo_id"]
        conn.execute("UPDATE repos SET name='konro',git_url=? WHERE id=?", (f"https://github.com/{ci.REPO}.git", repo))
        conn.execute("UPDATE runs SET repo_name='konro',event_name='pull_request' WHERE id=?", (parent,))
        conn.execute("""INSERT INTO github_pr_commits(repo_id,pr_number,head_sha,is_fork,state,source,created_at,
                        updated_at,run_id,mode,base_sha,merge_sha,base_ref,base_repo,head_repo,workflow_path)
                        VALUES(?,123,?,0,'started','poll','','',?,'merge',?,?,'main',?,?,?)""",
                     (repo, HEAD, parent, BASE, revision, ci.REPO, ci.REPO, ci.ENTRY))
        conn.execute("""INSERT INTO github_commit_statuses(run_id,repo_id,run_created_at,context,commit_sha,done,
                        posted_state,updated_at) VALUES(?,?,'',?,?,1,'success','')""", (parent, repo, ci.STATUS, revision))
        attempts = conn.execute("SELECT position,job,group_json FROM group_attempts WHERE parent_id=?", (parent,)).fetchall()
    for pos, job, raw in attempts:
        name = json.loads(raw)["value"] or job
        for index, line in enumerate(log(name, revision).splitlines()):
            db.upsert_step_log(parent, job_id=f"g{pos}_a1__{job}", job_name=job, step_id=f"check{index}",
                               step_name="proof", append_text=line, status="passed")

    a = github(monkeypatch, revision)
    with db.connection() as conn:
        conn.execute("PRAGMA query_only=ON")
        k = ci.konro(conn, parent, SERVER, "0.2.98")
    assert MARKER not in json.dumps([a, k])
    assert k["rentals"] == k["rental_usd"] == 0
    assert k["jobs"][ci.PYTHON]["timeout_seconds"] == 1200
    assert k["jobs"][ci.FRONTEND]["timeout_seconds"] == 900
    for browser in ci.BROWSERS:
        assert k["jobs"][browser]["timeout_seconds"] == 1500
    assert not ci.differences(a, k), k
    assert "Distinct clean PRs 1" in ci.summary([k, a])
    assert "Distinct clean PRs 0" in ci.summary([k, k, a])
    repeated = ci.summary([a, k, dict(a, revision=HEAD)])
    assert "Distinct clean PRs 0" in repeated and repeated.count("repeated PR") == 2 and "| match |" not in repeated
    assert "repeated PR" not in ci.summary([dict(a, pr=None), dict(a, pr=None, revision=HEAD)])
    assert "missing or duplicate run" in ci.summary([k])

    capsys.readouterr()
    monkeypatch.setattr(sys, "argv", ["report", "konro", parent, "--db", str(db.db_path),
                                     "--server", SERVER, "--act", "0.2.98"])
    ci.main()
    assert json.loads(capsys.readouterr().out) == k
    path = tmp_path / "pilot.jsonl"
    path.write_text("\n".join(json.dumps(row) for row in (k, a)))
    monkeypatch.setattr(sys, "argv", ["report", "compare", str(path)])
    ci.main()
    assert "Distinct clean PRs 1" in capsys.readouterr().out
    path.write_text(MARKER)
    with pytest.raises(SystemExit) as exc:
        ci.main()
    assert MARKER not in str(exc.value) + capsys.readouterr().out

    with db.connection(write=True) as conn:
        for query in (
            "UPDATE runs SET job_filter='frontend' WHERE id=?",
            "UPDATE runs SET reused_from_run_id='old' WHERE id=?",
            "UPDATE runs SET reused_from_run_id='old' WHERE plan_run_id=?",
            "UPDATE runs SET has_overlay=1 WHERE id=?",
            "UPDATE runs SET has_replacement_workflow=1 WHERE id=?",
            "UPDATE runs SET rerun_of_run_id='old' WHERE id=?",
            "UPDATE runs SET replaced_by_run_id='new' WHERE id=?",
            "UPDATE run_resources SET reservation_active=1 WHERE run_id IN (SELECT id FROM runs WHERE plan_run_id=?)",
            "UPDATE group_attempts SET attempt=2 WHERE parent_id=?",
            "INSERT INTO overflow_leases(run_id,started,reserved_until) SELECT id,0,1 FROM runs WHERE plan_run_id=?",
            """INSERT INTO group_attempts(execution_id,parent_id,position,attempt,job,group_json,parallel,ready_at)
               SELECT NULL,parent_id,99,1,job,group_json,parallel,ready_at FROM group_attempts WHERE parent_id=? LIMIT 1""",
        ):
            conn.execute("SAVEPOINT change")
            assert conn.execute(query, (parent,)).rowcount
            assert not ci.konro(conn, parent, SERVER, "0.2.98")["eligible"], query
            conn.execute("ROLLBACK TO change")
            conn.execute("RELEASE change")
        assert ci.konro(conn, parent, SERVER, "0.2.98")["eligible"]
        conn.execute("UPDATE runs SET is_private=1 WHERE id=?", (parent,))
        with pytest.raises(ValueError):
            ci.konro(conn, parent, SERVER, "0.2.98")
