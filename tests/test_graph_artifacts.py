"""Declared inputs follow the graph. Every other job keeps an empty artifact namespace."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import io
import json
import os
import stat
import subprocess
import tarfile
import zipfile

import pytest

from act_ci import graph_artifacts, group_store, remote_act
from act_ci.overflow import Overflow, Pool
from act_ci.workflow_yaml import WorkflowRefused
from tests.test_graph_dispatch import calls, prepare, run_all
from tests.test_group_dispatch import claim, plan
from tests.test_overflow import FakeProvider

WORKFLOW = """on: push
jobs:
  frontend:
    runs-on: ubuntu-latest
    steps:
      - run: mkdir -p dist && echo 'one build' > dist/index.html
      - uses: actions/upload-artifact@v4
        with:
          name: frontend-dist
          path: dist
          if-no-files-found: error
  browser:
    runs-on: ubuntu-latest
    needs: frontend
    strategy:
      fail-fast: false
      matrix:
        group: [chromium, firefox, webkit]
    steps:
      - uses: actions/download-artifact@v4
        with:
          name: frontend-dist
          path: dist
      - run: test "$(cat dist/index.html)" = 'one build' && echo "artifact-ok-$GROUP"
        env:
          GROUP: ${{ matrix.group }}
"""
NAME = "frontend-dist"
PATH = "1/frontend-dist/frontend-dist.zip"


def archive(data=b"one build"):
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as payload:
        payload.writestr("index.html", data)
    return out.getvalue()


async def test_one_build_three_browsers_and_one_retained_file(tmp_path, monkeypatch):
    state, parent = prepare(tmp_path, monkeypatch, text=WORKFLOW)
    assert state.worker.artifacts.run_summary(parent) is None
    await run_all(state)
    assert state.db.get_run(parent)["status"] == "passed", state.db.list_run_steps(parent)
    assert calls(tmp_path) == ["frontend", "browserchromium", "browserfirefox", "browserwebkit"]
    kept, = state.worker.artifacts.list_files(parent)
    summary = state.worker.artifacts.run_summary(parent)
    assert summary["run_id"] == parent and summary["file_count"] == 1
    assert summary["total_bytes"] == kept.size_bytes
    assert state.worker.artifacts.run_summary("unknown") is None
    assert kept.artifact == "Group 1 · attempt 1 · frontend-dist"
    with state.worker.artifacts.open_file(kept) as file, zipfile.ZipFile(file) as payload:
        assert payload.read("index.html") == b"one build"


@pytest.mark.parametrize("problem", ["missing", "corrupt", "expired", "evicted"])
async def test_no_consumer_sees_unavailable_or_tampered_data(tmp_path, monkeypatch, problem):
    state, parent = prepare(tmp_path, monkeypatch, text=WORKFLOW)
    await plan(state, parent)
    if problem == "missing":
        (tmp_path / "missing").touch()
    await state.worker.execute_claimed_run(claim(state))
    store = state.worker.artifacts
    if problem != "missing":
        kept, = store.list_files(parent)
        if problem == "corrupt":
            (store.root / kept.run_id / kept.stored_name).write_bytes(archive(b"changed"))
        elif problem == "evicted":
            (store.root / kept.run_id / kept.stored_name).unlink()
        else:
            with state.db.connection(write=True) as conn:
                conn.execute("UPDATE run_artifacts SET created_at='2001-01-01T00:00:00Z'")
    await run_all(state)
    assert calls(tmp_path) == ["frontend"]
    assert state.db.get_run(parent)["status"] == "failed"


@pytest.mark.parametrize("problem", ["traversal", "absolute", "backslash", "duplicate", "link", "large", "directory-link", "notzip"])
def test_verify_before_retaining_or_sending(tmp_path, problem):
    path = tmp_path / "graph" / PATH
    path.parent.mkdir(parents=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as z:
        if problem == "duplicate":
            z.writestr("entry", "one")
            z.writestr("ENTRY", "two")
        elif problem == "link":
            link = zipfile.ZipInfo("shortcut")
            link.external_attr = (stat.S_IFLNK | 0o777) << 16
            z.writestr(link, "../outside")
        elif problem == "large":
            z.writestr("large", b"a" * 100000)
        else:
            z.writestr({"absolute": "/tmp/foo", "traversal": "out/../foo",
                        "backslash": "test\\a"}.get(problem, "ok"), "one build")
    if problem == "directory-link":
        path.parent.rename(tmp_path / "outside")
        path.parent.symlink_to(tmp_path / "outside")
    elif problem == "notzip":
        path.write_bytes(b"not an archive")
    with pytest.raises(WorkflowRefused):
        graph_artifacts.verify_uploads(tmp_path, [NAME], 10000)
    assert not (tmp_path / "artifacts").exists()


@pytest.mark.parametrize("problem", ["", "revoked", "changed", "truncated", "oversize", "link"])
async def test_provider_reader_and_chunk_integrity(tmp_path, monkeypatch, problem):
    root, local = tmp_path / "guest", tmp_path / "local"
    monkeypatch.setattr(remote_act, "ROOT", root)
    path = root / "artifacts" / PATH
    path.parent.mkdir(parents=True)
    contents = archive(os.urandom(580000))
    path.write_bytes(contents)
    if problem == "link":
        path.rename(tmp_path / "other")
        path.symlink_to(tmp_path / "other")
    requests = []

    class Guest:
        async def artifact(self, name, limit, index):
            requests.append(index)
            result = (await asyncio.to_thread(
                subprocess.run, remote_act.artifact_argv(name, limit, index),
                text=True, capture_output=True, check=True, timeout=5,
            )).stdout
            if index == 1 and problem == "changed":
                return base64.b64encode(b"x" * (len(contents) - 512 * 1024)).decode()
            return result[:-12] if index == 1 and problem == "truncated" else result

    def authorized():
        return not (requests and problem == "revoked")

    task = graph_artifacts.pull(Guest(), local, [NAME], 500 if problem == "oversize" else 600000, authorized)
    if problem:
        with pytest.raises((WorkflowRefused, subprocess.CalledProcessError)):
            await task
        if problem == "revoked":
            assert requests == [-1]
    else:
        await task
        assert requests == [-1, 0, 1]
        assert (local / "graph" / PATH).read_bytes() == contents


@pytest.mark.parametrize("remote_producer", [True, False])
async def test_controlled_remote_roundtrip(tmp_path, monkeypatch, remote_producer):
    state, parent = prepare(tmp_path, monkeypatch, text=WORKFLOW, slots=1,
                            overflow=Overflow("fixture", after_seconds=0), rentals=1)
    provider = FakeProvider()
    state.worker.pool = Pool(state.db, provider)
    data = archive()
    transferred = []

    async def artifact(name, limit, index):
        assert name == NAME and len(data) < limit and provider.live
        transferred.append(index)
        if index == -1:
            return f"{len(data)} {hashlib.sha256(data).hexdigest()}\n"
        return base64.b64encode(data).decode()

    async def unpack(bundle):
        with tarfile.open(bundle) as tar:
            paths = [name for name in tar.getnames() if name.endswith(".zip")]
            assert paths == ([] if remote_producer else ["artifacts/" + PATH])
            for path in paths:
                with zipfile.ZipFile(io.BytesIO(tar.extractfile(path).read())) as z:
                    assert z.read("index.html") == b"one build"

    async def execute(argv):
        job = argv[argv.index("-j") + 1]
        assert job == ("frontend" if remote_producer else "browser")
        event = {"jobID": job, "job": job, "matrix": {} if remote_producer else {"group": "chromium"}}
        yield (json.dumps(dict(event, stepID=["1"], stage="Main", msg="test", stepResult="success"))+"\n").encode()
        yield (json.dumps(dict(event, jobResult="success"))+"\n").encode()
        yield 0

    provider.artifact = artifact
    provider.prepare = unpack
    provider.execute = execute
    await plan(state, parent)
    if not remote_producer:
        await state.worker.execute_claimed_run(claim(state))
    remote = state.worker._claim_next([])
    assert remote and remote["assigned_slot"].startswith("overflow-")
    await state.worker.execute_claimed_run(remote)
    await run_all(state)
    assert state.db.get_run(parent)["status"] == "passed", state.db.list_run_steps(parent)
    assert transferred == ([-1, 0] if remote_producer else [])
    assert len(provider.deleted) == 1
    assert len(state.worker.artifacts.list_files(parent)) == 1
    assert group_store.job_states(state.db, parent) == {"frontend": "passed", "browser": "passed"}


async def test_revoked_producer_cannot_retain_an_artifact(tmp_path, monkeypatch):
    from act_ci import graph_store

    state, parent = prepare(tmp_path, monkeypatch, text=WORKFLOW)
    original = graph_store.record_outputs

    def revoke(db, run, *args, **kwargs):
        with db.connection(write=True) as conn:
            conn.execute("UPDATE group_policies SET dependencies=0")
        original(db, run, *args, **kwargs)

    monkeypatch.setattr(graph_store, "record_outputs", revoke)
    await run_all(state)
    assert state.db.get_run(parent)["status"] == "failed"
    assert not state.worker.artifacts.list_files(parent)
    with state.db.connection() as conn:
        assert not conn.execute("SELECT digest FROM graph_files WHERE digest IS NOT NULL").fetchone()


async def test_missing_binding_or_disabled_retention_refuses_download(tmp_path, monkeypatch):
    state, parent = prepare(tmp_path, monkeypatch, text=WORKFLOW)
    await plan(state, parent)
    await state.worker.execute_claimed_run(claim(state))
    store = state.worker.artifacts
    browser = claim(state)
    store.total_max_bytes = 0
    with pytest.raises(WorkflowRefused):
        graph_artifacts.stage(store, browser["id"], tmp_path, {NAME})
    store.total_max_bytes = 1024 * 1024
    with state.db.connection(write=True) as conn:
        conn.execute("DELETE FROM graph_reads")
    await state.worker.execute_claimed_run(browser)
    await run_all(state)
    assert calls(tmp_path) == ["frontend"]
    assert state.db.get_run(parent)["status"] == "failed"


async def test_empty_remote_budget_issues_no_requests(tmp_path):
    with pytest.raises(WorkflowRefused):
        await graph_artifacts.pull(object(), tmp_path, [NAME], 0, lambda: True)


def test_reject_zip64_metadata_before_opening_a_small_archive(tmp_path, monkeypatch):
    destination = tmp_path / "graph" / PATH
    destination.parent.mkdir(parents=True)
    data = bytearray(archive())
    data[-42:-38] = b"PK\x06\x07"
    destination.write_bytes(data)
    monkeypatch.setattr(zipfile, "ZipFile", lambda *a, **k: pytest.fail("directory should not be loaded"))
    with pytest.raises(WorkflowRefused):
        graph_artifacts.verify_uploads(tmp_path, [NAME], 10000)
