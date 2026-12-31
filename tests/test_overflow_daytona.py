"""Adapter contract against a fake SDK. No cloud account is used."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from act_ci import daytona_provider as adapter
from act_ci.overflow import NotProvisioned, Overflow


@pytest.fixture
def provider(monkeypatch):
    api = AsyncMock()
    api.images.pull.return_value = SimpleNamespace(id="image")
    monkeypatch.setattr(adapter, "AsyncDaytona", lambda config: api)
    monkeypatch.setattr(adapter.platform, "machine", lambda: "x86_64")
    return adapter.DaytonaProvider(Overflow("example"))


async def test_adapter_contract(provider, tmp_path):
    api = provider.api
    labels = {"konro": "owner", "run": "run"}
    box = api.create.return_value
    box.id = "mine"
    box.labels = labels
    box.process.run.return_value.exit_code = 0

    async def listing():
        yield SimpleNamespace(labels=None)
        yield SimpleNamespace(labels={"konro": "foreign", "run": "run"})
        yield box

    api.iter = listing
    machine = await provider.create(labels, 400)
    kwargs = api.create.call_args.kwargs
    assert kwargs["persistent"] is False
    assert kwargs["lifecycle_policy"] == {"timeout_seconds": 400, "on_timeout": "delete"}
    assert kwargs["resources"].cpu == kwargs["resources"].cpu_max == 2
    assert kwargs["resources"].memory_mib == kwargs["resources"].memory_max_mib == 8192
    assert [item async for item in provider.machines("owner")] == [("mine", "run")]
    await machine.prepare(tmp_path / "bundle")
    box.fs.upload_file.assert_awaited_once()
    await provider.delete(machine.id)
    api.delete.side_effect = adapter.NotFoundError("already gone")
    await provider.delete(machine.id)
    assert api.delete.await_count == 2


@pytest.mark.parametrize(
    "error", [adapter.AuthenticationError, adapter.ForbiddenError, adapter.RateLimitError]
)
async def test_rejected_create(provider, error):
    provider.api.create.side_effect = error("denied")
    with pytest.raises(NotProvisioned):
        await provider.create({}, 200)


async def test_image_unavailable(provider):
    provider.api.images.pull.side_effect = ConnectionError
    with pytest.raises(NotProvisioned):
        await provider.create({}, 200)
    provider.api.create.assert_not_awaited()


async def test_stream(provider):
    box = provider.api.create.return_value
    job = box.process.start.return_value
    job.wait.return_value.exit_code = 1

    async def events(encoding):
        assert encoding == "base64"
        yield SimpleNamespace(type="log", frame=SimpleNamespace(data="dGVzdA=="))

    async def lost(encoding):
        yield SimpleNamespace(type="warning")

    job.stream_logs = events
    machine = await provider.create({}, 200)
    assert [item async for item in machine.execute(["act"])] == [b"test", 1]
    command = box.process.start.call_args.kwargs["argv"]
    assert "-i" in command and "example" not in str(command)
    job.stream_logs = lost
    with pytest.raises(RuntimeError):
        await anext(machine.execute(["act"]))
