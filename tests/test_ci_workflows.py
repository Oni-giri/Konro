"""The non-blocking CI pilot and GitHub-only recovery must run the same five checks."""

from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from act_ci import group_plan
from act_ci.docker_off import check_docker_off_workspace
from act_ci.github_workflows import selected_documents
from act_ci.workflow_yaml import load_workflow_yaml
from scripts.sync_test_workflows import DIRECTORY, DOWNLOAD, UPLOAD, generated
from tests.conftest import init_local_git_fixture

ENTRY = ".github/workflows/tests.yml"
ROOT = DIRECTORY.parent.parent
ENGINES = ["chromium", "firefox", "webkit"]


def workflow(name):
    return load_workflow_yaml((DIRECTORY / name).read_text())


def test_copies_in_sync_and_release_keeps_its_own_triggers():
    for path, content in generated().items():
        assert path.read_text() == content, "Run python scripts/sync_test_workflows.py"
    assert workflow("tests.yml")["on"] == {"pull_request": None, "push": {"branches": ["main"]}}
    assert workflow("frontend.yml")["on"] == {"workflow_call": None}
    release = workflow("ci-publish.yml")
    assert set(release["on"]) == {"push", "workflow_dispatch"}
    assert release["on"]["push"] == {"tags": ["v*"]}
    assert release["jobs"]["frontend"]["uses"] == "./.github/workflows/frontend.yml"


@pytest.mark.parametrize("event", ["pull_request", "push"])
def test_normal_entry_covers_the_five_jobs_without_privileged_access(event):
    assert set(selected_documents(ROOT, ENTRY, event, "main")) == {ENTRY}
    check_docker_off_workspace(ROOT, ENTRY, event)
    plan = group_plan.checkout_plan(ROOT, ENTRY, event, "main", dependencies=True)
    assert not plan.reason
    assert [(g.job, g.values()) for g in plan.groups] == [
        ("level1-tests", {}), ("frontend", {}), *(("browser", {"browser": e}) for e in ENGINES),
    ]
    python, front, browser = plan.graph
    assert not python.needs and not front.needs and browser.needs == ("frontend",)
    assert front.uploads == browser.downloads == ("frontend-dist",)
    assert not browser.fail_fast
    assert all(n.condition == "success()" and not n.tolerate for n in plan.graph)


def test_manual_dispatch_needs_only_read_access_and_never_uses_automatic_workflows():
    manual, regular = workflow("recovery.yml"), workflow("tests.yml")
    assert set(manual) == {"on", "name", "permissions", "jobs"}
    assert manual["on"].keys() == {"workflow_dispatch"}
    inputs = manual["on"]["workflow_dispatch"]["inputs"]
    assert inputs.keys() == {"revision"} and inputs["revision"]["required"] == "true"
    for doc in (regular, manual):
        assert doc["permissions"] == {"contents": "read"}
        assert set(doc["jobs"]) == {"level1-tests", "frontend", "browser"}
        assert any(s.get("uses") == UPLOAD for s in doc["jobs"]["frontend"]["steps"])
        assert any(s.get("uses") == DOWNLOAD for s in doc["jobs"]["browser"]["steps"])
        assert doc["jobs"]["browser"]["strategy"]["matrix"] == {"browser": ENGINES}
        for job in doc["jobs"].values():
            assert job["runs-on"] == "ubuntu-latest"
            assert not ({"permissions", "environment", "secrets", "uses", "if", "continue-on-error"} & job.keys())
            for step in job["steps"]:
                assert not ({"if", "continue-on-error"} & step.keys())
                assert "secrets." not in str(step) and "konro/api" not in str(step)
                if "uses" in step:
                    assert step["uses"].split("@")[0] in {
                        "actions/checkout", "actions/setup-python", "actions/setup-node",
                        "actions/upload-artifact", "actions/download-artifact",
                    }
            checkout, = [s for s in job["steps"] if s.get("uses", "").startswith("actions/checkout@")]
            assert checkout["with"]["persist-credentials"] == "false"
            if doc is manual:
                validate, actual, verify = job["steps"][:3]
                assert actual == checkout and checkout["with"]["ref"] == "${{ inputs.revision }}"
                assert validate["env"]["REVISION"] == verify["env"]["EXPECTED_REVISION"] == checkout["with"]["ref"]
                assert all("cache" not in s.get("with", {}) for s in job["steps"])
            else:
                assert "ref" not in checkout["with"]
                assert job["steps"][1]["env"]["EXPECTED_REVISION"] == "${{ github.sha }}"
    for name in regular["jobs"]:
        normal = regular["jobs"][name]["steps"][1:]
        fallback = manual["jobs"][name]["steps"][2:]
        assert [(s.get("uses"), s.get("run")) for s in normal] == [
            (s.get("uses"), s.get("run")) for s in fallback
        ]
    browser = regular["jobs"]["browser"]["steps"][-1]
    assert browser["env"]["KONRO_REQUIRE_BROWSER_TESTS"] == "1"
    assert "--browser-name ${{ matrix.browser }}" in browser["run"]
    for doc in (regular, manual):
        assert doc["jobs"]["level1-tests"]["timeout-minutes"] == "20"
        assert doc["jobs"]["frontend"]["timeout-minutes"] == "15"
        assert doc["jobs"]["browser"]["timeout-minutes"] == "25"
        install, run = doc["jobs"]["level1-tests"]["steps"][-2:]
        assert "pytest-xdist==" in install["run"]
        assert 'pytest -m "not docker"' in run["run"]
        assert '-n 2 --dist loadfile --max-worker-restart 0 --junitxml="$report"' in run["run"]
        assert "busybox sh" in run["run"]
        browser = doc["jobs"]["browser"]["steps"]
        packages = next(s["run"] for s in browser if "pip install -e" in s.get("run", ""))
        pinned = re.search(r'"pytest-xdist==[0-9.]+"', install["run"])
        assert pinned and pinned[0] in packages
        assert 'pytest -m browser -v -n 2 --dist loadfile --max-worker-restart 0 ' in browser[-1]["run"]
    assert workflow("frontend.yml")["jobs"]["browser"]["timeout-minutes"] == "15"
    assert "-n " not in workflow("frontend.yml")["jobs"]["browser"]["steps"][-1]["run"]


@pytest.mark.parametrize("ref,valid", [
    ("a" * 40, True), ("main", False), ("", False), ("A" * 40, False),
    ("0" * 41, False), ("b" * 40 + "\n", False), ("$(exit 0)", False),
])
def test_manual_input_is_data_and_checks_out_an_exact_commit(ref, valid):
    validate = workflow("recovery.yml")["jobs"]["level1-tests"]["steps"][0]
    assert "${{" not in validate["run"]
    guard = subprocess.run(["bash", "-ec", validate["run"]], env={"REVISION": ref}, check=False)
    assert (guard.returncode == 0) == valid


def test_checkout_proof_rejects_wrong_revision_and_changed_files(tmp_path):
    sha = init_local_git_fixture(tmp_path, {"file": "original"})
    script = workflow("recovery.yml")["jobs"]["level1-tests"]["steps"][2]["run"]

    def prove(expected):
        return subprocess.run(
            ["bash", "-ec", script], cwd=tmp_path, text=True, capture_output=True, check=False,
            env={**os.environ, "EXPECTED_REVISION": expected, "GITHUB_WORKSPACE": str(tmp_path)},
        )

    result = prove(sha)
    assert result.returncode == 0
    tree = subprocess.check_output(["git", "rev-parse", "HEAD^{tree}"], cwd=tmp_path, text=True).strip()
    assert result.stdout == f"ci-checkout revision={sha} tree={tree}\n"
    assert prove("a" * 40).returncode != 0
    extra = tmp_path / "test_stray.py"
    extra.write_text("pass")
    assert prove(sha).returncode != 0
    extra.unlink()
    (tmp_path / "file").write_text("different")
    assert prove(sha).returncode != 0


@pytest.mark.parametrize("job,body,ok", [
    ("browser", '<testcase name="first"/>', True),
    ("browser", '<testcase name="first"/><testcase name="second"><skipped/></testcase>', False),
    ("browser", "", False),
    ("browser", '<testcase name="first"><failure/></testcase>', False),
    ("level1-tests", '<testcase name="first[sh]"/><testcase name="first[busybox sh]"/>', True),
    ("level1-tests", '<testcase name="first[busybox sh]"/>', False),
    ("level1-tests", '<testcase name="first[sh]"/>', False),
    ("level1-tests", '<testcase classname="a" name="first[sh]"/><testcase classname="b" name="first[busybox sh]"/>', False),
    ("level1-tests", ('<testcase name="first[sh]"/><testcase name="first[busybox sh]"/>'
                      '<testcase name="second[sh]"/><testcase name="second[busybox sh]"><skipped/></testcase>'), False),
])
def test_missing_browser_or_shell_coverage_cannot_pass(tmp_path: Path, job, body, ok):
    result = run_pytest_summary(tmp_path, job, body)
    assert (result.returncode == 0) == ok, result.stderr
    if ok:
        count = 2 if job == "level1-tests" else 1
        digest, totals = result.stdout.splitlines()
        assert re.fullmatch(r"ci-cases sha256=[0-9a-f]{64}", digest)
        assert totals == f"ci-tests passed={count} skipped=0"


def run_pytest_summary(tmp_path, job, body):
    script = workflow("tests.yml")["jobs"][job]["steps"][-1]["run"]
    _, _, check = script.partition("<<'PY'\n")
    report = tmp_path / "report.xml"
    report.write_text(f"<testsuites><testsuite>{body}</testsuite></testsuites>")
    return subprocess.run([sys.executable, "-I", "-", str(report)], text=True, check=False,
                          input=check.removesuffix("PY\n"), capture_output=True)


def test_comparison_ignores_order_and_timing_but_detects_substitutions(tmp_path):
    pair = '<testcase name="first[sh]"/><testcase name="first[busybox sh]"/>'
    case = '<testcase name="synthetic-1" time="0.1"/>'
    skipped = '<testcase name="synthetic-2"><skipped/></testcase>'

    def digest(xml):
        result = run_pytest_summary(tmp_path, "level1-tests", pair + xml)
        assert result.returncode == 0 and "synthetic" not in result.stdout
        return result.stdout.splitlines()[0]

    original = digest(case + skipped)
    assert original == digest(skipped + case.replace("0.1", "1.0"))
    assert original != digest(case.replace("synthetic-1", "other") + skipped)
    assert original != digest(case.replace("synthetic-1", "synthetic-2") + skipped.replace("synthetic-2", "synthetic-1"))
    assert original != digest(case + case + skipped)
