"""Trace external credentials through real Git checkout, act inputs, reuse and overflow."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import os
import stat
import subprocess
import tarfile
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from fastapi.testclient import TestClient

from act_ci import bindings, github_store, infisical, overflow, remote_act
from act_ci.admin_api_repos_models import BindingChange
from act_ci.app import create_app
from act_ci.models import TriggerRunRequest
from act_ci.overflow_config import Overflow
from act_ci.runner import _literal_secret_map
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture
from tests.test_default_branch_secrets import _docker_ok
from tests.test_default_branch_secrets import source as source  # noqa: PLC0414
from tests.test_infisical import (
    ALIAS,
    BEARER,
    BOOTSTRAP,
    ORIGIN,
    SECRET,
    SENSITIVE,
    SSH,
    VALUE,
)
from tests.test_infisical import tls as tls  # noqa: PLC0414
from tests.test_infisical import vault as vault  # noqa: PLC0414
from tests.test_infisical_bindings import DEST, selection
from tests.test_overflow import FakeProvider

CLONE = "clone-value-72b185c"
KEY = "-----BEGIN OPENSSH PRIVATE KEY-----\nsynthetic-ed25519-identity-line\n-----END OPENSSH PRIVATE KEY-----\n"
LOCAL = "local-run-variable"
ROTATED = "rotated-credential-4b4321"
REGULAR = "regular-test-input-32e14"
LITERAL = (
    "my$LOCAL ${LOCAL} café 💡 #yes\nnew line \\\\ \"quotes\" and 'apostrophes'\r\n"
)

# Only synthetic credentials. Exercise act's real command line, log reader and live
# step writes. No job input is written by this test stub.
FAKE_ACT = r"""#!/usr/bin/env python3
import json, os, pathlib, stat, sys, time
args = sys.argv[1:]
if args == ["--version"]:
    print("act version 0.2.98")
    sys.exit(0)
path = pathlib.Path(args[args.index("--secret-file")+1])
assert path.suffix == ".yaml" and stat.S_IMODE(path.stat().st_mode) == 0o600
assert all(not (path.parent / name).exists() for name in ("git-token","deploy_key","git-askpass.sh"))
inputs = json.loads(path.read_text())
assert set(inputs) == {"TEST_TOKEN", "LOCAL"}
assert "TEST_TOKEN" not in os.environ and inputs["TEST_TOKEN"] not in str(os.environ)
assert "KONRO_INFISICAL_CONFIG_FILE" not in os.environ
v = inputs["TEST_TOKEN"]
print(json.dumps({"job":"Job "+v, "step":"Step "+v, "stage":"Main", "msg":"starting "+v, "executionResult":"success"}),flush=True)
print("stdout " + v, flush=True)
if "pause" in v:
    time.sleep(20)
print(json.dumps({"jobID":"test","job":"Test","stepID":"s1","step":"Run","msg":inputs["LOCAL"],"executionResult":"success"}),flush=True)
sys.exit(1 if "failure" in v else 0)
"""


def configure(state, alias=ALIAS, kind="workflow", key="", **changes):
    *_, views = bindings.snapshot(state.db, state.settings.infisical)
    dest = next(r for r in views if r["kind"] == kind and (not key or r["name"] == key))
    update = BindingChange(**selection(dest), alias=alias, **changes)
    bindings.change(
        state.db, state.service.secret_box, state.settings.infisical, update
    )


@pytest.fixture
def setup_runs(test_settings, source, vault, tmp_path, monkeypatch):
    mock, resolver = vault
    values = {"TEST_SECRET": VALUE, "TOKEN": CLONE, "SSH": KEY, "REGULAR": REGULAR}
    reply = mock.reply

    def read(request):
        code, result = reply(request)
        if request.command != "GET" or code != 200:
            return code, result
        name = urlsplit(request.path).path.rsplit("/", 1)[1]
        return code, {"secret": dict(SECRET, secretKey=name, secretValue=values[name])}

    monkeypatch.setattr(mock, "reply", read)
    stub = tmp_path / "fake-act"
    stub.write_text(FAKE_ACT)
    stub.chmod(0o700)

    def start(
        *,
        method="token",
        shared=False,
        workflow=True,
        protected=False,
        remote=False,
        reuse=0,
        local=True,
    ):
        url = SSH if method == "deploy_key" else ORIGIN
        config = resolver.config
        wf = config.aliases[ALIAS]
        git_alias = "shared" if shared else "token"
        git_kind = "shared_git" if shared else "git"
        git = config.aliases["shared" if method == "deploy_key" else "token"]
        aliases = {
            **config.aliases,
            git_alias: dataclasses.replace(
                git, targets=(infisical.Target(git_kind, "docs", url, method),)
            ),
            ALIAS: dataclasses.replace(
                wf, targets=(infisical.Target("workflow", "docs", url, name=DEST),)
            ),
            "regular": dataclasses.replace(
                wf,
                key="REGULAR",
                targets=(infisical.Target("workflow", "docs", url, name="REG"),),
            ),
        }
        cfg = dataclasses.replace(
            test_settings,
            infisical=dataclasses.replace(config, aliases=aliases),
            act_binary=str(stub),
            check_live_host_ram=False,
            metrics_sample_interval_seconds=0.0,
            overflow=Overflow("provider-marker", after_seconds=0) if remote else None,
        )
        app = create_app(cfg)
        state = app.state
        worker = state.worker
        provider = FakeProvider()
        if remote:
            worker.pool = overflow.Pool(state.db, provider)
        monkeypatch.setattr(worker, "_run_short_cmd", _docker_ok)
        worker._act_version_cache = "0.2.98"

        async def fake_image(*args, **kwargs):
            return "sha256:" + "1" * 64

        monkeypatch.setattr(worker, "_image_id", fake_image)
        repo = state.service.create_repo_admin(
            name="docs",
            git_url=url,
            credential_type="global" if shared else "none",
            secrets_dict={"LOCAL": LOCAL} if local else {},
            allow_overflow=remote,
            timeout_seconds=720,
            reuse_max_age_hours=reuse,
        )
        if method:
            configure(state, git_alias, git_kind)
        if workflow:
            configure(state, key=DEST, default_branch_only=protected)

        clones, received, paths = [], [], []
        exec_git = worker._exec_git

        async def watch_git(cmd, cwd, environ, *args):
            if cmd[1] == "init" and clones[-1][1]:
                path = Path(environ["HOME"]) / (
                    "git-token" if method == "token" else "deploy_key"
                )
                assert (
                    stat.S_IMODE(path.stat().st_mode) == 0o600
                    and path.read_text() == clones[-1][1]
                )
                assert (
                    environ["GIT_CONFIG_KEY_0"] == "http.followRedirects"
                    and environ["GIT_CONFIG_VALUE_0"] == "false"
                )
                assert not any(clones[-1][1] in v for v in [*cmd, *environ.values()])
            return await exec_git(cmd, cwd, environ, *args)

        monkeypatch.setattr(worker, "_exec_git", watch_git)
        clone = worker._clone_and_checkout

        async def checkout(**kwargs):
            assert kwargs["git_url"] == url
            # Keep all auth setup and Git commands, swapping only the test transport.
            clones.append((kwargs["credential_type"], kwargs["credential"]))
            kwargs["git_url"] = str(source["path"])
            paths.append(kwargs["run_tmp_dir"])
            sha = await clone(**kwargs)
            assert not any(
                (kwargs["run_tmp_dir"] / f).exists()
                for f in ("git-token", "deploy_key", "git-askpass.sh")
            )
            return sha

        monkeypatch.setattr(worker, "_clone_and_checkout", checkout)

        async def capture(**kwargs):
            assert not any(
                (kwargs["run_tmp_dir"] / f).exists()
                for f in ("git-token", "deploy_key", "git-askpass.sh")
            )
            received.append(kwargs["secrets_dict"].copy())
            return 0

        invoke = worker._invoke_act
        if not remote:
            monkeypatch.setattr(worker, "_invoke_act", capture)
        return SimpleNamespace(
            app=app,
            state=state,
            worker=worker,
            db=state.db,
            svc=state.service,
            repo=repo,
            source=source,
            calls=mock.calls,
            values=values,
            mock=mock,
            clones=clones,
            received=received,
            paths=paths,
            provider=provider,
            invoke=invoke,
            capture=capture,
        )

    return start


def reads(env):
    return [c[1].rsplit("/", 1)[-1] for c in env.calls if c[0] == "GET"]


def enqueue(env, ref="main", **changes):
    return env.svc.trigger_run(
        ADMIN_PRINCIPAL, TriggerRunRequest(repo="docs", ref=ref, **changes)
    ).id


async def execute(env, run_id, *, remote=False):
    row = env.worker._claim_next([]) if remote else env.db.claim_next_queued_run()
    assert row and row["id"] == run_id
    await env.worker.execute_claimed_run(row)
    assert all(not path.exists() for path in env.paths)
    return env.db.get_run(run_id)


async def run(env, *, remote=False, **changes):
    return await execute(env, enqueue(env, **changes), remote=remote)


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize(
    ("method", "key", "value"), [("token", "TOKEN", CLONE), ("deploy_key", "SSH", KEY)]
)
async def test_exact_clone_and_workflow_rotation_once_per_attempt(
    setup_runs, method, key, value, shared
):
    env = setup_runs(method=method, shared=shared)
    first = await run(env)
    assert first["status"] == "passed", first["error_message"]
    env.values[key] = value.replace("clone-value", "next-clone").replace(
        "identity", "next-identity"
    )
    env.values["TEST_SECRET"] = ROTATED
    second = await run(env)
    assert second["status"] == "passed"
    assert env.clones == [(method, value), (method, env.values[key])]
    assert env.received == [
        {"LOCAL": LOCAL, DEST: VALUE},
        {"LOCAL": LOCAL, DEST: ROTATED},
    ]
    assert reads(env) == [key, "TEST_SECRET"] * 2
    assert sum(c[0] == "POST" for c in env.calls) == 1


@pytest.mark.parametrize("change", ["main", "old", "feature", "overlay", "workflow"])
async def test_only_eligible_names_reach_infisical(setup_runs, change):
    env = setup_runs(protected=True)
    configure(env.state, "regular", key="REG")
    changes = {
        "main": {},
        "old": {"ref": env.source["first"]},
        "feature": {"ref": "feature"},
        "overlay": {"overlay": {"extra.txt": "updated"}},
        "workflow": {"replacement_workflow": "on: push\njobs: {}\n"},
    }
    result = await run(env, **changes[change])
    assert result["status"] == "passed", result["error_message"]
    assert reads(env) == ["TOKEN", "REGULAR"] + (
        ["TEST_SECRET"] if change == "main" else []
    )
    expected = {"LOCAL": LOCAL, "REG": REGULAR}
    if change == "main":
        expected[DEST] = VALUE
    assert env.received == [expected]


async def test_rotated_secret_invalidates_pass_no_blank_or_stale_reuse_on_error(
    setup_runs,
):
    env = setup_runs(reuse=24)
    first = await run(env)
    second = await run(env)
    assert second["reused_from_run_id"] == first["id"]
    env.values["TEST_SECRET"] = ROTATED
    third = await run(env)
    assert not third["reused_from_run_id"]
    assert third["status"] == "passed" and third["commit_sha"] == first["commit_sha"]
    assert env.received == [
        {"LOCAL": LOCAL, DEST: VALUE},
        {"LOCAL": LOCAL, DEST: ROTATED},
    ]
    env.values["TEST_SECRET"] = ""
    fourth = await run(env)
    assert fourth["status"] == "failed" and not fourth["reused_from_run_id"]
    assert fourth["error_message"] == str(infisical.Unavailable())
    assert len(env.received) == 2 and reads(env) == ["TOKEN", "TEST_SECRET"] * 4


async def test_approved_fork_makes_no_lookup(setup_runs, monkeypatch):
    env = setup_runs()

    async def firewall(*args, **kwargs):
        return True

    monkeypatch.setattr("act_ci.runner.apply_allowed_networks", firewall)
    github_store.add_pr_commit(
        env.db,
        repo_id=env.repo["id"],
        pr_number=1,
        head_sha=env.source["main"],
        head_ref="external",
        base_ref="main",
        head_repo="stranger/docs",
        is_fork=True,
        state="awaiting_approval",
        source="poll",
    )
    commit = github_store.list_pr_commits(env.db)[0]
    approved = env.state.github.approve_commit_admin(commit["id"], "admin")
    result = await execute(env, approved["id"])
    assert result["status"] == "passed", result["error_message"]
    assert env.clones == [("none", "")] and env.received == [{}]
    assert not env.calls


@pytest.mark.parametrize(
    "bad", ["token", "secret", "wrong_source", "disabled", "collision"]
)
async def test_required_credential_outage_stops_before_operation(setup_runs, bad):
    env = setup_runs()
    if bad == "token":
        env.values["TOKEN"] = "invalid\n" + CLONE
    elif bad == "secret":
        env.values["TEST_SECRET"] = "xy"
    elif bad == "disabled":
        env.worker.resolver = infisical.Resolver(None)
    else:
        with env.db.connection(write=True) as conn:
            data = {DEST: "runner"} if bad == "wrong_source" else {"local": ALIAS}
            conn.execute(
                "UPDATE repos SET external_secrets_json=?", (json.dumps(data),)
            )
    result = await run(env)
    assert result["status"] == "failed" and result["error_message"] == str(
        infisical.Unavailable()
    )
    assert not env.received
    expected = "checkout" if bad in ("disabled", "token") else "credentials"
    assert any(
        step["step_id"] == expected and step["status"] == "failed"
        for step in env.db.list_run_steps(result["id"])
    )
    if bad in ("disabled", "token", "collision"):
        assert not env.clones
    if bad == "wrong_source":
        assert reads(env) == ["TOKEN"]
    if bad in ("collision", "disabled"):
        assert not env.calls


@pytest.mark.parametrize("event", ["cancel", "retarget", "shared", "timeout"])
async def test_abort_during_lookup_hands_nothing_to_git(setup_runs, event):
    env = setup_runs(shared=event == "shared")
    if event == "timeout":
        with env.db.connection(write=True) as conn:
            conn.execute("UPDATE repos SET timeout_seconds=1")
    env.mock.gate.clear()
    rid = enqueue(env)
    task = asyncio.create_task(execute(env, rid))
    try:
        assert await asyncio.to_thread(env.mock.started.wait, 2)
        if event == "cancel":
            env.db.request_cancel_run(rid)
        elif event in ("retarget", "shared"):
            configure(env.state, "", kind="shared_git" if event == "shared" else "git")
        row = await asyncio.wait_for(task, timeout=3)
    finally:
        env.mock.gate.set()
    assert (
        row["status"]
        == {
            "cancel": "cancelled",
            "retarget": "failed",
            "shared": "failed",
            "timeout": "timed_out",
        }[event]
    )
    assert not env.clones and not env.received
    assert not any(env.worker.slot.temp_root.iterdir())


async def test_protected_external_default_branch_must_requeue_before_workflow_lookup(
    setup_runs,
):
    env = setup_runs(protected=True, remote=True)
    configure(env.state, "regular", key="REG")
    result = await run(env, remote=True)
    assert result["status"] == "queued"
    assert (
        reads(env) == ["TOKEN"] and not env.provider.live and not env.provider.deleted
    )
    env.worker._invoke_act = env.capture
    result = await execute(env, result["id"])
    assert result["status"] == "passed" and reads(env) == [
        "TOKEN",
        "TOKEN",
        "REGULAR",
        "TEST_SECRET",
    ]
    assert env.received == [{"LOCAL": LOCAL, DEST: VALUE, "REG": REGULAR}]


async def test_remote_archive_only_contains_regular_inputs_and_no_clone_or_server_key(
    setup_runs, monkeypatch
):
    env = setup_runs(protected=True, remote=True)
    configure(env.state, "regular", key="REG")
    prepare = env.provider.prepare
    inspected = []

    async def inspect_archive(bundle):
        with tarfile.open(bundle) as archive:
            for member in archive:
                if member.isfile():
                    data = archive.extractfile(member).read()
                    for secret in (CLONE, VALUE, BEARER, BOOTSTRAP, "provider-marker"):
                        assert secret.encode() not in data
                    if member.name == "act.secrets":
                        assert member.mode == 0o600
                        assert json.loads(data) == {"LOCAL": LOCAL, "REG": REGULAR}
                        inspected.append(member.name)
        await prepare(bundle)

    monkeypatch.setattr(env.provider, "prepare", inspect_archive)
    result = await run(env, remote=True, ref="feature")
    assert result["status"] == "passed", result["error_message"]
    assert inspected == ["act.secrets"] and reads(env) == ["TOKEN", "REGULAR"]
    assert env.provider.deleted == [env.provider.id]
    argv = env.provider.argv
    assert argv[argv.index("--secret-file") + 1] == str(remote_act.ROOT / "input.yaml")
    assert "mkfifo ../input.yaml" in remote_act.act_argv(argv)[2]
    assert all(v not in str(argv) for v in (CLONE, REGULAR, LOCAL, VALUE))


async def test_fresh_workflow_snapshot_on_local_fallback(setup_runs):
    env = setup_runs(remote=True)
    env.provider.result = "preparation"
    result = await run(env, remote=True)
    assert result["status"] == "queued" and not env.provider.live
    assert reads(env) == ["TOKEN", "TEST_SECRET"]
    env.values["TEST_SECRET"] = ROTATED
    env.worker._invoke_act = env.capture
    assert (await execute(env, result["id"]))["status"] == "passed"
    assert reads(env) == ["TOKEN", "TEST_SECRET"] * 2
    assert env.received == [{"LOCAL": LOCAL, DEST: ROTATED}]


async def test_multiline_masking_preserves_unrelated_runner_metadata(setup_runs):
    env = setup_runs(method="deploy_key")
    env.worker._invoke_act = env.invoke
    marker = "long-synthetic-line-b60ea4"
    env.values["TEST_SECRET"] = "Main\n" + marker + "\n---\nend\n"
    result = await run(env)
    assert result["status"] == "passed"
    steps = env.db.list_run_steps(result["id"])
    assert "starting ***" in str(steps)
    assert marker not in str(steps)
    assert next(row for row in steps if row["step_id"] == "s1")["stage"] == "Main"
    with env.db.connection(snapshot=True) as conn:
        assert all(
            marker not in chunk[0]
            for chunk in conn.execute("SELECT text FROM run_step_log_chunks")
        )


async def test_unmaskable_multiline_input_never_reaches_a_job_or_logs(setup_runs):
    env = setup_runs()
    calls = []

    async def invoke(**kwargs):
        calls.append(True)
        return await env.invoke(**kwargs)

    env.worker._invoke_act = invoke
    # The test runner writes each line separately. Both lines are below the
    # redaction threshold even though the entire value is longer.
    marker = "A8\nB9"
    env.values["TEST_SECRET"] = marker
    result = await run(env)
    with env.db.connection(snapshot=True) as conn:
        logs = conn.execute("SELECT text FROM run_step_log_chunks")
        assert all(marker not in chunk[0] for chunk in logs)
    assert not calls and result["status"] == "failed"
    assert result["error_message"] == str(infisical.Unavailable())


@pytest.mark.parametrize("outcome", ["passed", "failed", "cancelled"])
async def test_mask_live_and_historical_data_and_clean_temporary_inputs(
    setup_runs, caplog, outcome
):
    from tests.test_log_reads import _bearer, _log_requests

    env = setup_runs()
    env.worker._invoke_act = env.invoke
    secret = (
        VALUE
        + {"passed": "-success", "failed": "-failure", "cancelled": "-pause"}[outcome]
    )
    env.values["TEST_SECRET"] = secret
    rid = enqueue(env)
    task = asyncio.create_task(execute(env, rid))

    async def wait_for_log():
        while not task.done():
            rows = env.db.list_run_steps(rid)
            if "starting " in str(rows):
                return rows
            await asyncio.sleep(0.01)
        return env.db.list_run_steps(rid)

    def clean(surface):
        assert all(
            marker not in str(surface) for marker in (*SENSITIVE, CLONE, LOCAL, ROTATED)
        )

    live = await asyncio.wait_for(wait_for_log(), 5)
    assert "starting ***" in str(live)
    clean(live)
    env.values["TEST_SECRET"] = ROTATED
    if outcome == "cancelled":
        env.db.request_cancel_run(rid)
    result = await asyncio.wait_for(task, 10)
    assert result["status"] == outcome, result["error_message"]
    assert not any(env.worker.slot.temp_root.iterdir())
    assert not any(env.worker.slot.workspace_root.iterdir())
    env.mock.read = 403, {"error": secret}
    lookups = len(env.calls)
    clean(env.db.list_run_steps(rid))
    clean(env.svc.get_run_logs(ADMIN_PRINCIPAL, rid).model_dump_json())
    headers = _bearer(env.app)
    with TestClient(env.app) as client:
        for name, request in _log_requests(rid, headers).items():
            response = client.request(**request)
            assert response.status_code == 200
            clean(response.text)
            if name in ("api", "mcp"):
                assert "starting ***" in response.text
        export = client.get(f"/admin/api/runs/{rid}/log.txt")
        assert export.status_code == 200 and "starting ***" in export.text
        clean(export.text)
        repos = client.get("/admin/api/repos")
        assert repos.status_code == 200 and repos.json()["repos"][0]["name"] == "docs"
        clean(repos.text)
        assert client.put(
            "/admin/api/credential-bindings", headers=headers, json={}
        ).status_code in (401, 403)
    assert len(env.calls) == lookups
    clean(caplog.text)
    with env.db.connection(snapshot=True) as conn:
        clean(list(conn.iterdump()))
    for file in env.state.settings.data_dir.glob("*.db*"):
        if file.is_file():
            clean(file.read_bytes())


async def _claim_bound_matrix(env, *, remote=False):
    from act_ci import group_store
    from tests.test_default_branch_secrets import _git

    path = ".github/workflows/ci.yml"
    group_store.set_policy(env.db, env.repo["id"], path, 2, int(remote))
    root = env.source["path"]
    (root / path).write_text("""name: CI
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    timeout-minutes: 1
    strategy:
      fail-fast: false
      matrix:
        group: [a, b]
    steps:
      - run: echo ok
""")
    _git(root, "commit", "-am", "matrix")
    parent = await run(env, workflow=path)
    assert parent["status"] == "running"
    assert reads(env) == ["TOKEN"] and env.received == []
    claimed = env.worker._claim_next([] if remote else ["slot-0"])
    assert claimed and claimed["plan_run_id"] == parent["id"]
    assert claimed["assigned_slot"].startswith("overflow-") == remote
    return parent, claimed


@pytest.mark.parametrize("cancel", [True, False])
async def test_workflow_selection_and_planning_precede_workflow_lookup(
    setup_runs, cancel, monkeypatch
):
    from act_ci import group_store

    env = setup_runs()
    parent, claimed = await _claim_bound_matrix(env)
    if cancel:
        before = group_store.before_execution
        checks = 0

        def cancel_on_second_check(db, run_id, **kwargs):
            nonlocal checks
            checks += 1
            if checks == 2:
                db.request_cancel_run(parent["id"])
            return before(db, run_id, **kwargs)

        monkeypatch.setattr(group_store, "before_execution", cancel_on_second_check)
    await env.worker.execute_claimed_run(claimed)
    if cancel:
        assert env.db.get_worker_run(claimed["id"])["status"] == "cancelled"
        assert reads(env) == ["TOKEN"] and not env.received
        return
    assert reads(env) == ["TOKEN", "TOKEN", "TEST_SECRET"]
    assert env.received == [{"LOCAL": LOCAL, DEST: VALUE}]


@pytest.mark.parametrize("stage", ["wait_ready", "prepare"])
async def test_removing_binding_during_machine_setup_prevents_start(
    setup_runs, monkeypatch, stage
):
    env = setup_runs(remote=True)
    original = getattr(env.provider, stage)
    changed = []

    async def revoke(*args):
        await original(*args)
        configure(env.state, "", key=DEST)
        changed.append(True)

    monkeypatch.setattr(env.provider, stage, revoke)
    row = await run(env, remote=True)
    assert changed == [True] and row["status"] == "queued"
    assert not env.provider.live and env.provider.deleted == [env.provider.id]
    assert not env.provider.ready.is_set()
    assert hasattr(env.provider, "files") == (stage == "prepare")
    assert not env.db.get_run_resources(row["id"])["reservation_active"]


@pytest.mark.parametrize("remote", [False, True])
async def test_group_policy_change_during_resolution_is_not_a_credential_error(
    setup_runs, monkeypatch, remote
):
    from act_ci import group_store

    env = setup_runs(remote=remote)
    parent, claimed = await _claim_bound_matrix(env, remote=remote)
    lookup = env.worker.resolver.resolve
    changes = []

    async def disable(alias, target):
        value = await lookup(alias, target)
        if target.kind == "workflow":
            group_store.set_policy(
                env.db,
                env.repo["id"],
                ".github/workflows/ci.yml",
                2 if remote else 0,
                0,
            )
            changes.append(True)
        return value

    monkeypatch.setattr(env.worker.resolver, "resolve", disable)
    await env.worker.execute_claimed_run(claimed)
    row = env.db.get_worker_run(claimed["id"])
    assert changes == [True] and not env.received
    assert not env.provider.live and not env.provider.ready.is_set()
    assert not env.db.get_run_resources(claimed["id"])["reservation_active"]
    if remote:
        assert row["status"] == "queued"
        assert env.db.get_run(parent["id"])["status"] == "running"
        with env.db.connection() as conn:
            group = conn.execute(
                "SELECT rented,started_act FROM group_attempts WHERE execution_id=?",
                (claimed["id"],),
            ).fetchone()
            assert tuple(group) == (0, None)
        local = env.worker._claim_next(["slot-0"])
        assert local and local["id"] == claimed["id"]
    else:
        assert row["status"] == "failed"
        assert "test group is no longer authorized" in row["error_message"]


@pytest.mark.parametrize("remote", [False, True])
async def test_removal_during_final_group_claim_stops_handoff(
    setup_runs, monkeypatch, remote
):
    """The last policy check can block on a write lock while an admin changes the secret."""
    from act_ci import group_store

    env = setup_runs(remote=remote)
    _, claimed = await _claim_bound_matrix(env, remote=remote)
    env.worker._invoke_act = env.invoke
    before = group_store.before_execution
    changed = []

    def remove_at_claim(db, run_id, *, remote, starting):
        allowed = before(db, run_id, remote=remote, starting=starting)
        if starting:
            assert allowed
            configure(env.state, "", key=DEST)
            changed.append(True)
        return allowed

    monkeypatch.setattr(group_store, "before_execution", remove_at_claim)
    await env.worker.execute_claimed_run(claimed)
    row = env.db.get_worker_run(claimed["id"])
    assert changed == [True]
    assert not env.provider.live and not env.provider.ready.is_set()
    assert row["status"] == "failed"
    assert row["error_message"] == str(infisical.Unavailable())
    assert "starting " not in str(env.db.list_run_steps(claimed["plan_run_id"]))
    assert not env.db.get_run_resources(claimed["id"])["reservation_active"]


@pytest.mark.parametrize("stage", ["git", "workflow", "start"])
async def test_group_deadline_covers_external_inputs_through_act_start(
    setup_runs, monkeypatch, stage
):
    """Late credential delivery must not start a child after its own deadline."""
    from act_ci import group_store

    env = setup_runs()
    parent, claimed = await _claim_bound_matrix(env)
    env.worker._invoke_act = env.invoke
    loop = asyncio.get_running_loop()
    clock = loop.time
    lookup = env.worker.resolver.resolve
    before = group_store.before_execution
    starts = []
    spawn = asyncio.create_subprocess_exec

    async def slow_lookup(alias, target):
        value = await lookup(alias, target)
        if stage == target.kind:
            monkeypatch.setattr(loop, "time", lambda: clock() + 61)
        return value

    def slow_claim(db, run_id, *, remote, starting):
        allowed = before(db, run_id, remote=remote, starting=starting)
        if stage == "start" and starting:
            assert allowed
            monkeypatch.setattr(loop, "time", lambda: clock() + 61)
        return allowed

    async def record_start(*args, **kwargs):
        if args[0] == env.worker.settings.act_binary:
            starts.append(True)
        return await spawn(*args, **kwargs)

    monkeypatch.setattr(env.worker.resolver, "resolve", slow_lookup)
    monkeypatch.setattr(group_store, "before_execution", slow_claim)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", record_start)
    await env.worker.execute_claimed_run(claimed)
    row = env.db.get_worker_run(claimed["id"])
    assert row["status"] == "timed_out" and "60s" in row["error_message"]
    assert reads(env) == ["TOKEN", "TOKEN"] + (
        [] if stage == "git" else ["TEST_SECRET"]
    )
    assert not starts and not any(env.worker.slot.temp_root.iterdir())
    assert env.db.get_run(parent["id"])["status"] == "running"


@pytest.mark.docker
@pytest.mark.parametrize("fifo", [False, True])
def test_pinned_act_does_not_expand_dollar_references(tmp_path, monkeypatch, fifo):
    """A fixed, no-network synthetic job using the shipped act parser."""
    target = tmp_path / "work"
    path = ".github/workflows/ci.yml"
    workflow = """name: CI
on: [push]
jobs:
  test:
    runs-on: ubuntu-latest
    steps:
      - env:
          GOT: ${{ secrets.TEST_TOKEN }}
        run: python3 -c 'import os; print("received-bytes=" + os.environ["GOT"].encode().hex())'
"""
    init_local_git_fixture(target, {path: workflow})
    home = tmp_path / "home"
    home.mkdir()
    data = _literal_secret_map({DEST: LITERAL, "LOCAL": LOCAL})
    if fifo:
        monkeypatch.setattr(remote_act, "ROOT", tmp_path)
        (tmp_path / "act.secrets").write_text(data)
        source_file = tmp_path / "input.yaml"
    else:
        source_file = tmp_path / "act.secrets.yaml"
        source_file.write_text(data)
    command = [
        os.environ.get("KONRO_ACT_BINARY", "act"),
        "push",
        "-W",
        path,
        "--secret-file",
        str(source_file),
        "-P",
        "ubuntu-latest=-self-hosted",
        "--json",
    ]
    if fifo:
        command = remote_act.act_argv(command)
        command[command.index("DOCKER_HOST=unix:///var/run/docker.sock")] = (
            "DOCKER_HOST=unix:///nonexistent"
        )
    proc = subprocess.run(
        command,
        cwd=target,
        env={
            "HOME": str(home),
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "DOCKER_HOST": "unix:///nonexistent",
        },
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0
    assert (
        "received-bytes=" + LITERAL.encode().hex()
    ).encode() in proc.stdout + proc.stderr
    if fifo:
        assert not source_file.exists() and not (tmp_path / "act.secrets").exists()
