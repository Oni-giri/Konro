"""Daytona v2 adapter. The SDK runs on Konro, never inside a workflow."""

from __future__ import annotations

import base64
import platform
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

from daytona.v2.daytona import AsyncDaytona
from daytona.v2.errors import (
    AuthenticationError,
    ForbiddenError,
    NotFoundError,
    RateLimitError,
)
from daytona.v2.types import DaytonaConfig, Resources

from act_ci.overflow import ROOT, NotProvisioned, Overflow


class DaytonaMachine:
    def __init__(self, sandbox: Any):
        self.sandbox = sandbox
        self.id: str = sandbox.id

    async def prepare(self, bundle: Path) -> None:
        await self.sandbox.docker.wait_until_ready(timeout=60)
        await self.sandbox.fs.upload_file(bundle, "/tmp/konro.tar.gz")
        result = await self.sandbox.process.run(
            f"mkdir -m 0700 {ROOT} && cd {ROOT} && tar xzf /tmp/konro.tar.gz "
            "&& chmod 600 act.secrets && rm /tmp/konro.tar.gz && mkdir home cache && ./act --version"
        )
        if result.exit_code != 0:
            raise RuntimeError("Could not prepare remote act")

    async def execute(self, argv: list[str]) -> AsyncGenerator[bytes | int, None]:
        # Merge stdout/stderr before framing so a JSON line can't be split by stderr.
        proc = await self.sandbox.process.start(
            argv=[
                "sh",
                "-c",
                'exec "$@" 2>&1',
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
    def __init__(self, config: Overflow):
        self.config = config
        self.api = AsyncDaytona(DaytonaConfig(api_key=config.api_key, request_timeout=60))

    async def create(self, labels: dict[str, str], lifetime: int) -> DaytonaMachine:
        arch = {"aarch64": "arm64", "arm64": "arm64", "x86_64": "amd64", "amd64": "amd64"}.get(
            platform.machine().lower()
        )
        if not arch:
            raise NotProvisioned("Unsupported architecture")
        try:
            image = await self.api.images.pull(
                "docker:27-dind", idle_expiry_seconds=600, cpu_arch=arch
            )
        except Exception:  # noqa: BLE001 - no machine requested if the image pull fails
            raise NotProvisioned from None
        # Daytona CPU units are cores, with two vCPUs per core.
        cores = self.config.cpus / 2
        ram = self.config.ram_mb
        try:
            sandbox = await self.api.create(
                image.id,
                labels=labels,
                persistent=False,
                cpu_arch=arch,
                resources=Resources(cpu=cores, cpu_max=cores, memory_mib=ram, memory_max_mib=ram),
                lifecycle_policy={"timeout_seconds": lifetime, "on_timeout": "delete"},
            )
        except (AuthenticationError, ForbiddenError, RateLimitError):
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
