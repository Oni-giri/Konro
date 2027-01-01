"""Opt-in test of the scheduler, checkout, remote act, Compose, logs and teardown."""

from __future__ import annotations

import asyncio
import os
import random
import re
import shutil
import time
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from act_ci.app import create_app
from act_ci.models import TriggerRunRequest
from act_ci.overflow import Overflow
from act_ci.overflow_budget import get_run_lease_summary
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.conftest import init_local_git_fixture

WORKFLOW = """\
name: Overflow smoke
on: push
jobs:
  build:
    runs-on: ubuntu-latest
    defaults:
      run:
        shell: sh
    steps:
      - uses: actions/checkout@v4
      - env:
          FIXTURE_VALUE: ${{ secrets.FIXTURE }}
        run: |
          set -eu
          test "$FIXTURE_VALUE" = fixture-only
          test ! -e /tmp/konro
          test ! -e /tmp/konro.tar.gz
          test ! -e /opt/konro/act.secrets
          test -f "$(cat path.txt)"
          echo "FIXTURE_UID=$(id -u)"
          docker run --rm --user 10001:10001 -v /home/runner/work/_temp:/temp busybox:1.37 touch /temp/nonroot
          test -f /home/runner/work/_temp/nonroot
          test -z "${DAYTONA_API_KEY:-}"
          test -z "${INSTABOX_API_KEY:-}"
          test -z "${KONRO_OVERFLOW_API_KEY:-}"
          test -z "${KONRO_OVERFLOW_API_KEYS:-}"
          test -z "${ACT_CI_OVERFLOW_API_KEY:-}"
          test -z "${ACT_CI_OVERFLOW_API_KEYS:-}"
          docker build -t konro-fixture .
          docker run --rm konro-fixture python -m unittest discover -s checks
          echo FIXTURE_BUILD_PASSED
  integration:
    needs: build
    runs-on: ubuntu-latest
    defaults:
      run:
        shell: sh
    steps:
      - uses: actions/checkout@v4
      - run: |
          set -eu
          trap 'docker compose down -v' EXIT
          docker compose up -d web
          docker compose run --rm client
          echo FIXTURE_HTTP_PASSED
"""

COMPOSE = """\
services:
  web:
    image: konro-fixture
    command: ["python", "-m", "http.server", "8000", "-d", "/app/public"]
  client:
    image: busybox:1.37
    command:
      - sh
      - -ec
      - |
        for i in 1 2 3 4 5; do
          wget -qO- http://web:8000/marker | grep -qx ready && exit 0
          sleep 1
        done
        exit 1
"""


def build_fixture(path: Path) -> None:
    # Non-compressible data forces the checkout and upload to carry a realistic payload.
    path.mkdir()
    (path / "payload").write_bytes(random.Random(74).randbytes(8 * 1024 * 1024))
    long_path = "nested/" + "a" * 115 + "/日本語.txt"
    files = {
        "path.txt": long_path + "\n",
        long_path: "ok\n",
        ".github/workflows/ci.yml": WORKFLOW,
        "Dockerfile": "FROM python:3.12-alpine\nWORKDIR /app\nCOPY checks checks\n"
        "COPY public public\nCOPY payload .\nRUN python -m compileall -q checks\n",
        "compose.yml": COMPOSE,
        "public/marker": "ready\n",
    }
    for i in range(256):
        files[f"checks/test_{i}.py"] = (
            "import unittest, os\nclass TestPayload(unittest.TestCase):\n"
            "    def test_size(self):\n"
            "        self.assertEqual(os.path.getsize('payload'), 8388608)\n"
        )
    init_local_git_fixture(path, files)


@pytest.mark.docker
async def test_live_daytona(request, test_settings, tmp_path, monkeypatch):
    if not request.config.getoption("--daytona-live"):
        pytest.skip("Only --daytona-live authorizes a billed machine")
    await _live_workflow("daytona", test_settings, tmp_path, monkeypatch)


@pytest.mark.docker
async def test_live_instabox(request, test_settings, tmp_path, monkeypatch):
    if not request.config.getoption("--instabox-live"):
        pytest.skip("Only --instabox-live authorizes a Free machine")
    await _live_workflow("instabox", test_settings, tmp_path, monkeypatch)


async def _live_workflow(adapter, test_settings, tmp_path, monkeypatch):
    key_name = f"{adapter.upper()}_API_KEY"
    if not os.environ.get(key_name):
        pytest.fail(f"Supply {key_name} in the test environment")
    binary = shutil.which(os.environ.get("KONRO_ACT_BINARY", "act"))
    if not binary:
        pytest.fail("Supply the pinned act binary via PATH or KONRO_ACT_BINARY")

    source = tmp_path / "source"
    config = replace(
        test_settings,
        act_binary=binary,
        docker_binary="/bin/false",
        allow_dind_jobs=True,
        overflow=Overflow(
            os.environ[key_name],
            adapter=adapter,
            max_machines=1,
            after_seconds=2,
            image=os.environ.get("DAYTONA_TEST_IMAGE") if adapter == "daytona" else None,
        ),
    )
    monkeypatch.delenv(key_name)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    build_fixture(source)
    state = create_app(config).state
    state.service.create_repo_admin(
        name="demo",
        git_url=str(source),
        credential_type="none",
        allow_dind=True,
        allow_overflow=True,
        secrets_dict={"FIXTURE": "fixture-only"},
        default_image=(
            "ghcr.io/catthehacker/ubuntu:runner-24.04" if adapter == "instabox" else "docker:27-cli"
        ),
        timeout_seconds=240,
    )
    worker = state.worker
    # Hold the only local slot without touching any local Docker daemon.
    worker.local_slots[0].active_run_id = "local-holder"
    monkeypatch.setattr(worker, "_cleanup_and_reset_slot", AsyncMock(return_value=True))
    await worker.start()
    pool = worker.pool
    assert pool is not None
    try:
        start = time.monotonic()
        run = state.service.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="demo", ref="main"))
        first_log = None
        async with asyncio.timeout(270):
            while state.db.get_run(run.id)["status"] in {"queued", "running"}:
                if first_log is None and any(
                    step["job_id"] != "__system__" for step in state.db.list_run_steps(run.id)
                ):
                    first_log = time.monotonic() - start
                if state.db.get_run(run.id)["status"] == "queued":
                    with state.db.connection() as conn:
                        if conn.execute(
                            "SELECT 1 FROM overflow_leases WHERE run_id = ?", (run.id,)
                        ).fetchone():
                            pytest.fail(
                                "Remote setup failed and the run returned to the local queue"
                            )
                await asyncio.sleep(0.25)
        elapsed = time.monotonic() - start
        result = state.db.get_run(run.id)
        assert result["status"] == "passed", result["error_message"]
        steps = state.db.list_run_steps(run.id)
        logs = "".join(step["log_text"] for step in steps)
        assert "FIXTURE_BUILD_PASSED" in logs and "FIXTURE_HTTP_PASSED" in logs
        if adapter == "instabox":
            assert re.search(r"\bFIXTURE_UID=[1-9][0-9]*\b", logs)
        assert first_log is not None
        metrics = state.db.get_run_resources(run.id)
        assert metrics["slot_id"] == "overflow-0"
        assert metrics["overflow_minutes"] > 0
        # The list endpoint can briefly include a machine after delete returns.
        async with asyncio.timeout(30):
            while [item async for item in pool.provider.machines(pool.owner_for(adapter))]:
                await asyncio.sleep(1)
        with state.db.connection() as conn:
            lease = get_run_lease_summary(conn, run.id)
        assert lease is not None and lease.profile_id == adapter
        assert lease.state == "settled" and not lease.finished_inferred
        if adapter == "instabox":
            assert lease.estimated_usd_micros == 0 and not lease.cost_unknown
        print(
            f"First log {first_log:.1f}s, completed {elapsed:.1f}s, "
            f"{metrics['overflow_minutes']:.2f} machine minutes, {len(steps)} steps, "
            "no machines remaining"
        )
    finally:
        await worker.stop()
