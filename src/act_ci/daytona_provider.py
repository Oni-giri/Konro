"""Daytona v2 adapter. The SDK runs on Konro, never inside a workflow."""

from __future__ import annotations

import base64
import platform
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any

from daytona.v2.daytona import AsyncDaytona
from daytona.v2.errors import (
    AuthenticationError,
    ForbiddenError,
    NotFoundError,
    OrgSuspendedError,
    ProjectBudgetExceededError,
    RateLimitError,
    SandboxTerminalStateError,
    UnprocessableEntityError,
)
from daytona.v2.types import CpuArch, DaytonaConfig, Resources

from act_ci.overflow import ROOT, BootFailed, NotProvisioned
from act_ci.overflow_config import Overflow, OverflowProfile

_ARCHITECTURES: dict[str, CpuArch] = {
    "aarch64": "arm64",
    "arm64": "arm64",
    "x86_64": "amd64",
    "amd64": "amd64",
}

# Feed act through a one-use pipe. Unlink the regular file before starting
# act so even a job that can mount the sandbox disk won't find it there.
_START_ACT = """\
set -eu
exec 3<../act.secrets
rm ../act.secrets
mkfifo ../input
# Open the FIFO in the background shell itself so it can be stopped
# if act exits without reading it (for example, on an invalid option).
(exec >../input; cat <&3; rm -f ../input) >/dev/null 2>&1 &
writer=$!
exec 3<&-
trap '
    if [ -p ../input ]; then kill "$writer" 2>/dev/null || :; fi
    wait "$writer" 2>/dev/null || :
    rm -f ../input
' EXIT
"$@" 2>&1
"""


class DaytonaMachine:
    def __init__(self, sandbox: Any):
        self.sandbox = sandbox
        self.id: str = sandbox.id

    async def wait_ready(self) -> None:
        if self.sandbox.state != "started":
            await self.sandbox.wait(until="started", timeout=60)
        await self.sandbox.docker.wait_until_ready(timeout=60)

    async def prepare(self, bundle: Path) -> None:
        await self.sandbox.fs.upload_file(bundle, "/tmp/konro.tar.gz")
        result = await self.sandbox.process.run(
            f"mkdir -m 0700 {ROOT} && cd {ROOT} && tar xzf /tmp/konro.tar.gz "
            "&& chmod 600 act.secrets && rm /tmp/konro.tar.gz && mkdir home cache artifacts "
            "&& mkdir -p /home/runner/work/_temp && chmod 1777 /home/runner/work/_temp "
            "&& ./act --version"
        )
        if result.exit_code != 0:
            raise RuntimeError("Could not prepare remote act")

    async def execute(self, argv: list[str]) -> AsyncGenerator[bytes | int, None]:
        # Merge stdout/stderr before framing so a JSON line can't be split by stderr.
        proc = await self.sandbox.process.start(
            argv=[
                "sh",
                "-c",
                _START_ACT,
                "konro",
                "env",
                "-i",
                "PATH=/usr/local/bin:/usr/bin:/bin",
                f"HOME={ROOT}/home",
                f"XDG_CONFIG_HOME={ROOT}/home/.config",
                "LC_ALL=C.UTF-8",
                f"XDG_CACHE_HOME={ROOT}/cache",
                "DOCKER_HOST=unix:///var/run/docker.sock",
                *argv,
            ],
            cwd=str(ROOT / "work"),
        )
        async for event in proc.stream_logs(encoding="base64"):
            if event.type == "log":
                yield base64.b64decode(event.frame.data)
            elif event.type == "warning":
                raise RuntimeError("Missing process output")
        result = await proc.wait()
        if result.exit_code is not None:
            yield result.exit_code


class DaytonaProvider:
    def __init__(self, config: Overflow | OverflowProfile):
        self.config = config
        self.api = AsyncDaytona(DaytonaConfig(api_key=config.api_key, request_timeout=60))

    async def create(self, labels: dict[str, str], begin: Callable[[], int]) -> DaytonaMachine:
        arch = _ARCHITECTURES.get(platform.machine().lower())
        if not arch:
            raise NotProvisioned("Unsupported architecture")
        # A registered base image lets the server use a sandbox-only key.
        image = self.config.image
        if not image:
            try:
                pulled = await self.api.images.pull(
                    "docker:27-dind", idle_expiry_seconds=600, cpu_arch=arch
                )
            except Exception:  # noqa: BLE001 - no machine requested if the image pull fails
                raise NotProvisioned from None
            image = pulled.id
        # Daytona CPU units are cores, with two vCPUs per core.
        cores = self.config.cpus / 2
        ram = self.config.ram_mb
        lifetime = begin()
        try:
            sandbox = await self.api.create(
                image,
                labels=labels,
                persistent=False,
                # Get the ID before waiting for boot so cancellation and
                # failed status checks can immediately delete the machine.
                wait_seconds=0,
                # Also bound queueing at Daytona. The lifetime policy only
                # limits a running machine if the create response is lost.
                create_timeout_seconds=60,
                cpu_arch=arch,
                resources=Resources(cpu=cores, cpu_max=cores, memory_mib=ram, memory_max_mib=ram),
                lifecycle_policy={"timeout_seconds": lifetime, "on_timeout": "delete"},
            )
        except SandboxTerminalStateError as exc:
            # A terminal boot still has a machine ID and can use billed time.
            raise BootFailed(exc.sandbox_id) from None
        except (
            AuthenticationError,
            ForbiddenError,
            NotFoundError,
            OrgSuspendedError,
            ProjectBudgetExceededError,
            RateLimitError,
            UnprocessableEntityError,
        ):
            # Only definite refusals. Even a BadRequestError can mean an
            # accepted allocation whose response was missing the machine ID.
            raise NotProvisioned from None
        return DaytonaMachine(sandbox)

    async def machines(self, owner: str) -> AsyncGenerator[tuple[str, str], None]:
        async for box in self.api.iter():
            labels = box.labels or {}
            if labels.get("konro") == owner and labels.get("run"):
                yield box.id, labels["run"]

    async def delete(self, machine_id: str) -> None:
        try:
            await self.api.delete(machine_id, timeout=20)
        except NotFoundError:
            pass

    async def close(self) -> None:
        await self.api.close()
