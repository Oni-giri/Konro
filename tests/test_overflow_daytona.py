"""Adapter contract against a fake SDK. No cloud account is used."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest
from daytona.v2 import errors

from act_ci import daytona_provider as adapter
from act_ci.overflow import BootFailed, NotProvisioned, Overflow
from act_ci.remote_act import START_ACT
from tests.overflow_contract import ProviderContract


@pytest.fixture
def provider(monkeypatch):
    api = AsyncMock()
    api.images.pull.return_value = SimpleNamespace(id="image")
    monkeypatch.setattr(adapter, "AsyncDaytona", lambda config: api)
    monkeypatch.setattr(adapter.platform, "machine", lambda: "x86_64")
    return adapter.DaytonaProvider(Overflow("provider-fixture-credential"))


@pytest.fixture
def ready_provider(provider):
    api = provider.api
    box = api.create.return_value
    box.id = "mine"
    box.state = "queued"
    box.process.run.return_value.exit_code = 0
    job = box.process.start.return_value
    job.wait.return_value.exit_code = 1

    async def events(encoding):
        assert encoding == "base64"
        yield SimpleNamespace(type="log", frame=SimpleNamespace(data="dGVzdA=="))

    async def listing():
        yield SimpleNamespace(labels=None)
        yield SimpleNamespace(labels={"konro": "foreign", "run": "run"})
        if not api.delete.await_count:
            box.labels = api.create.call_args.kwargs["labels"]
            yield box

    job.stream_logs = events
    api.iter = listing
    api.delete.side_effect = [None, errors.NotFoundError("already gone")]
    return provider


class TestDaytona(ProviderContract):
    @pytest.fixture
    def rejected_provider(self, provider, request):
        error = {
            "refused_key": errors.AuthenticationError,
            "no_capacity": errors.LimitExceededError,
            "rate_limit": errors.RateLimitError,
        }[request.param]
        provider.api.create.side_effect = error("denied")
        return provider


async def test_daytona_request_and_readiness(ready_provider, tmp_path):
    provider = ready_provider
    api = provider.api
    box = api.create.return_value
    labels = {"konro": "owner", "run": "run"}
    machine = await provider.create(labels, lambda: 400)
    kwargs = api.create.call_args.kwargs
    assert kwargs["labels"] == labels
    assert kwargs["persistent"] is False
    assert kwargs["create_timeout_seconds"] == 60
    assert kwargs["wait_seconds"] == 0
    box.wait.assert_not_awaited()
    assert kwargs["lifecycle_policy"] == {"timeout_seconds": 400, "on_timeout": "delete"}
    assert kwargs["resources"].cpu == kwargs["resources"].cpu_max == 2
    assert kwargs["resources"].memory_mib == kwargs["resources"].memory_max_mib == 8192
    assert machine.id == "mine"
    await machine.wait_ready()
    box.wait.assert_awaited_once_with(until="started", timeout=60)
    box.docker.wait_until_ready.assert_awaited_once()
    await machine.prepare(tmp_path / "bundle")
    box.fs.upload_file.assert_awaited_once()
    await provider.delete(machine.id)
    await provider.delete(machine.id)
    assert api.delete.await_args_list == [call("mine", timeout=20)] * 2


@pytest.mark.parametrize(
    "error",
    [
        errors.ForbiddenError,
        errors.NotFoundError,
        errors.ProjectBudgetExceededError,
        errors.OrgSuspendedError,
        errors.UnprocessableEntityError,
    ],
)
async def test_rejected_create(provider, error):
    provider.api.create.side_effect = error("denied")
    with pytest.raises(NotProvisioned):
        await provider.create({}, lambda: 200)


@pytest.mark.parametrize(
    "error", [errors.BadRequestError, errors.ServiceUnavailableError, errors.ConnectionError]
)
async def test_ambiguous_allocations_keep_the_reservation(provider, error):
    # Even a successful create with a missing ID is a BadRequestError in the SDK.
    provider.api.create.side_effect = error("unknown outcome")
    with pytest.raises(error):
        await provider.create({}, lambda: 200)


async def test_image_unavailable(provider):
    provider.api.images.pull.side_effect = ConnectionError
    with pytest.raises(NotProvisioned):
        await provider.create({}, lambda: 200)
    provider.api.create.assert_not_awaited()


async def test_stream(ready_provider):
    provider = ready_provider
    box = provider.api.create.return_value
    job = box.process.start.return_value

    async def lost(encoding):
        yield SimpleNamespace(type="warning")

    machine = await provider.create({}, lambda: 200)
    assert [item async for item in machine.execute(["act"])] == [b"test", 1]
    command = box.process.start.call_args.kwargs["argv"]
    assert "-i" in command and provider.config.api_key not in str(command)
    job.stream_logs = lost
    with pytest.raises(RuntimeError):
        await anext(machine.execute(["act"]))


@pytest.mark.parametrize("error", [errors.SandboxTerminalStateError, errors.QueueTimeoutError])
async def test_failed_boot_reports_machine_for_cleanup_and_accounting(provider, error):
    provider.api.create.side_effect = error("failed-id", "error", operation="create")
    with pytest.raises(BootFailed) as err:
        await provider.create({}, lambda: 200)
    assert err.value.machine_id == "failed-id"


def test_secret_pipe_unlinks_file_before_act_and_preserves_input(tmp_path):
    import subprocess
    import sys

    work = tmp_path / "work"
    work.mkdir()
    content = b"FIXTURE=for-tests-only\n" * 8192
    (tmp_path / "act.secrets").write_bytes(content)
    result = subprocess.run(
        [
            "sh",
            "-c",
            START_ACT,
            "konro",
            sys.executable,
            "-c",
            (
                "from pathlib import Path\n"
                "import sys\n"
                "assert not Path('../act.secrets').exists()\n"
                "assert Path('../input').is_fifo()\n"
                "sys.stdout.buffer.write(Path('../input').read_bytes())\n"
            ),
        ],
        cwd=work,
        capture_output=True,
        timeout=5,
        check=True,
    )
    assert result.stdout == content
    assert not (tmp_path / "input").exists()


def test_secret_pipe_closes_when_act_exits_without_reading(tmp_path):
    import subprocess

    work = tmp_path / "work"
    work.mkdir()
    (tmp_path / "act.secrets").write_text("EXAMPLE=fixture")
    result = subprocess.run(
        ["sh", "-c", START_ACT, "konro", "sh", "-c", "echo invalid >&2; exit 42"],
        check=False,
        cwd=work,
        capture_output=True,
        timeout=5,
    )
    assert result.returncode == 42
    assert result.stdout == b"invalid\n"
    assert not (tmp_path / "act.secrets").exists()
    assert not (tmp_path / "input").exists()


def test_remote_files_stay_out_of_shared_tmp_and_keep_long_names(tmp_path):
    import shutil
    import subprocess

    from act_ci.overflow import ROOT, pack

    assert not ROOT.is_relative_to("/tmp")
    workspace = tmp_path / "work"
    workspace.mkdir()
    long_name = "a" * 140 + "-日本語.txt"
    (workspace / long_name).write_text("ok")
    (workspace / "link").symlink_to(long_name)
    secrets = tmp_path / "secrets"
    secrets.touch()
    bundle = tmp_path / "bundle.tar.gz"
    pack(bundle, "/bin/true", workspace, secrets, None)
    destination = tmp_path / "extracted"
    destination.mkdir()
    tar = ["busybox", "tar"] if shutil.which("busybox") else ["tar"]
    subprocess.run([*tar, "xzf", str(bundle)], cwd=destination, check=True)
    assert (destination / "work" / long_name).read_text() == "ok"
    assert (destination / "work/link").readlink().name == long_name


async def test_registered_image_needs_only_sandbox_permissions(provider, monkeypatch):
    monkeypatch.setenv("KONRO_OVERFLOW_PROVIDER", "daytona")
    monkeypatch.setenv("KONRO_OVERFLOW_API_KEY", "example")
    monkeypatch.setenv("KONRO_OVERFLOW_IMAGE", "  trusted-image  ")
    provider.config = Overflow.from_env()
    await provider.create({}, lambda: 200)
    provider.api.images.pull.assert_not_awaited()
    assert provider.api.create.call_args.args == ("trusted-image",)
