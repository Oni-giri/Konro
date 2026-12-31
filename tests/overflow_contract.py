"""Inherit these tests for each provider, with only its SDK faked.

The ready_provider fixture lists a foreign machine alongside the new one,
streams b"test" with exit code 1 and reports a missing machine on repeat
deletion. rejected_provider simulates a definite refusal for request.param.
"""

from unittest.mock import Mock

import pytest

from act_ci.overflow import NotProvisioned, Provider


class ProviderContract:
    async def test_machine_lifecycle(self, ready_provider: Provider, tmp_path):
        begin = Mock(return_value=400)
        machine = await ready_provider.create({"konro": "owner", "run": "run"}, begin)
        begin.assert_called_once_with()
        assert machine.id
        assert [m async for m in ready_provider.machines("owner")] == [(machine.id, "run")]
        await machine.wait_ready()
        bundle = tmp_path / "bundle"
        bundle.touch()
        await machine.prepare(bundle)
        *output, status = [item async for item in machine.execute(["act"])]
        assert b"".join(output) == b"test" and status == 1
        await ready_provider.delete(machine.id)
        assert not [m async for m in ready_provider.machines("owner")]
        await ready_provider.delete(machine.id)
        await ready_provider.close()

    @pytest.mark.parametrize(
        "rejected_provider", ["refused_key", "no_capacity", "rate_limit"], indirect=True
    )
    async def test_refused_request(self, rejected_provider: Provider):
        with pytest.raises(NotProvisioned):
            await rejected_provider.create({"konro": "owner", "run": "run"}, lambda: 200)
        await rejected_provider.close()
