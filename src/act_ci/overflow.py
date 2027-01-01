"""One disposable machine per run. Only the provider adapter talks to its API."""

from __future__ import annotations

import asyncio
import fcntl
import gzip
import logging
import math
import os
import re
import shutil
import sqlite3
import tarfile
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol

from act_ci.env import env_setting

if TYPE_CHECKING:
    from typing_extensions import Buffer

    from act_ci.db import Database

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Overflow:
    api_key: str = field(repr=False)
    cpus: int = 4
    ram_mb: int = 8192
    max_machines: int = 2
    after_seconds: int = 120
    max_hours: float = 100
    image: str | None = None

    @classmethod
    def from_env(cls) -> Overflow | None:
        provider = env_setting("OVERFLOW_PROVIDER", "").strip()
        if not provider:
            return None
        if provider != "daytona":
            raise ValueError("KONRO_OVERFLOW_PROVIDER must be daytona or blank")
        cfg = cls(
            api_key=env_setting("OVERFLOW_API_KEY", "").strip(),
            cpus=int(env_setting("OVERFLOW_CPUS", "4")),
            ram_mb=int(env_setting("OVERFLOW_RAM_MB", "8192")),
            max_machines=int(env_setting("OVERFLOW_MAX_MACHINES", "2")),
            after_seconds=int(env_setting("OVERFLOW_AFTER_SECONDS", "120")),
            max_hours=float(env_setting("OVERFLOW_MAX_HOURS", "100")),
            image=env_setting("OVERFLOW_IMAGE", "").strip() or None,
        )
        if not cfg.api_key:
            raise ValueError("KONRO_OVERFLOW_API_KEY is required for Daytona")
        if (
            min(cfg.cpus, cfg.ram_mb, cfg.max_machines) < 1
            or cfg.after_seconds < 0
            or not math.isfinite(cfg.max_hours)
            or cfg.max_hours < 0
        ):
            raise ValueError("Invalid overflow size, machine count, wait or monthly limit")
        return cfg


# Usage survives deletion of a run or repository. A failed provision or a local-only
# decision also consumes the one overflow attempt, avoiding a requeue loop.
SCHEMA = """
CREATE TABLE IF NOT EXISTS overflow_leases (
    run_id TEXT PRIMARY KEY,
    machine TEXT,
    requested REAL,
    started REAL NOT NULL,
    reserved_until REAL NOT NULL,
    finished REAL
);
CREATE INDEX IF NOT EXISTS overflow_usage ON overflow_leases(reserved_until);
"""


# Bound provisioning separately so an unavailable provider can't hold the queue.
SETUP_SECONDS = 120
CLEANUP_BACKOFF_SECONDS = 5
GRACE_SECONDS = 60


def lifetime(timeout: int) -> int:
    return timeout + SETUP_SECONDS + GRACE_SECONDS


@dataclass(frozen=True)
class Capacity:
    machines: int
    seconds: float

    def fits(self, timeout: int) -> bool:
        return self.machines > 0 and self.seconds >= lifetime(timeout)


def available(conn: sqlite3.Connection, cfg: Overflow, now: datetime) -> Capacity:
    """Reserve the full lifetime up front, refund unused seconds on confirmed deletion."""
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0).timestamp()
    used, active = conn.execute(
        """SELECT sum(max(0, coalesce(finished, reserved_until) - max(coalesce(requested, started), ?))),
                  sum(finished IS NULL AND reserved_until > ?)
           FROM overflow_leases WHERE reserved_until > ?""",
        (month, now.timestamp(), month),
    ).fetchone()
    return Capacity(max(0, cfg.max_machines - (active or 0)), cfg.max_hours * 3600 - (used or 0))


def reserve(conn: sqlite3.Connection, run_id: str, now: datetime, timeout: int) -> None:
    start = now.timestamp()
    conn.execute(
        "INSERT INTO overflow_leases(run_id, started, reserved_until) VALUES (?, ?, ?)",
        (run_id, start, start + lifetime(timeout)),
    )


def refund_unused(db: Database, run_id: str) -> None:
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET finished = started WHERE run_id = ? AND requested IS NULL",
            (run_id,),
        )


class Machine(Protocol):
    id: str

    async def wait_ready(self) -> None: ...
    async def prepare(self, bundle: Path) -> None: ...
    def execute(self, argv: list[str]) -> AsyncGenerator[bytes | int, None]: ...


class Provider(Protocol):
    async def create(self, labels: dict[str, str], begin: Callable[[], int]) -> Machine:
        """Call begin immediately before requesting a machine to get its lifetime in seconds."""
        ...

    def machines(self, owner: str) -> AsyncGenerator[tuple[str, str], None]: ...
    async def delete(self, machine_id: str) -> None: ...
    async def close(self) -> None: ...


class NotProvisioned(Exception):
    """The provider definitely did not create a machine."""


class BootFailed(Exception):
    """The provider allocated a machine but could not start it."""

    def __init__(self, machine_id: str):
        super().__init__("Machine failed to boot")
        self.machine_id = machine_id


class LocalOnly(Exception):
    """No job started. Return this run to the local queue."""


class RemoteFailure(Exception):
    """Execution may have begun. Never retry automatically."""


# Docker-enabled job containers share /tmp with the sandbox.
ROOT = Path("/opt/konro")


class _BundleStream(gzip.GzipFile):
    """Check for cancellation at every tar header and data chunk, even in a single large file."""

    def __init__(self, stream: BinaryIO, stop: threading.Event | None):
        self.stop = stop
        super().__init__(fileobj=stream, mode="wb", compresslevel=1)

    def write(self, data: Buffer) -> int:
        if self.stop is not None and self.stop.is_set():
            raise InterruptedError("Overflow packing stopped")
        return super().write(data)


def pack(
    bundle: Path,
    binary: str,
    workspace: Path,
    secrets: Path,
    event: Path | None,
    *,
    stop: threading.Event | None = None,
) -> None:
    """Send only the checkout, executable and explicitly selected job inputs."""
    act = shutil.which(binary)
    if not act:
        raise FileNotFoundError("act unavailable")
    fd = os.open(bundle, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with (
            os.fdopen(fd, "wb") as stream,
            _BundleStream(stream, stop) as compressed,
            tarfile.open(
                fileobj=compressed,
                mode="w",
                dereference=False,
                format=tarfile.GNU_FORMAT,  # BusyBox tar, including long UTF-8 paths
            ) as archive,
        ):
            archive.add(Path(act).resolve(), "act")
            archive.add(secrets, "act.secrets")
            if event:
                archive.add(event, "event.json")
            archive.add(workspace, "work")
    except Exception:
        bundle.unlink(missing_ok=True)
        raise


async def join_cleanup(task: asyncio.Task[None]) -> None:
    """Wait for packing or deletion to finish before propagating cancellation."""
    cancellation = None
    while not task.done():
        try:
            # Unlike awaiting the task directly, wait never cancels the child,
            # even if shutdown interrupts the waiter more than once.
            await asyncio.wait([task])
        except asyncio.CancelledError as exc:
            cancellation = exc
    if not task.cancelled():
        # A simultaneous cancellation and disk error can bypass task.result().
        task.exception()
    if cancellation is not None:
        raise cancellation


class RemoteOutput:
    """Pull frames as the log consumer needs them. Never split a secret across lines."""

    def __init__(self, events: AsyncGenerator[bytes | int, None]):
        self.exit_code: int | None = None
        self.read_failed = False
        self.lines = self._lines(events)

    async def readline(self) -> bytes:
        try:
            return await anext(self.lines, b"")
        except Exception:
            self.read_failed = True
            raise

    async def _lines(
        self, events: AsyncGenerator[bytes | int, None]
    ) -> AsyncGenerator[bytes, None]:
        line = bytearray()
        oversized = False
        async for item in events:
            if isinstance(item, int):
                self.exit_code = item
                break
            for part in item.splitlines(keepends=True):
                if len(line) + len(part) > 2 * 1024 * 1024:
                    oversized = True
                if not oversized:
                    line.extend(part)
                if part.endswith(b"\n"):
                    yield b"[Oversized remote log line omitted]\n" if oversized else bytes(line)
                    line.clear()
                    oversized = False
            await asyncio.sleep(0)
        if oversized:
            yield b"[Oversized remote log line omitted]\n"
        elif line:
            yield bytes(line)


async def _execute(
    run_id: str,
    machine: Machine,
    argv: list[str],
    consume: Callable[[RemoteOutput], Awaitable[None]],
) -> int:
    """Keep the exit code even if the last log flush or stream close fails."""
    failure = "Lost contact with the overflow machine. Check the run before retrying."
    output = None
    try:
        async with aclosing(machine.execute(argv)) as events:
            output = RemoteOutput(events)
            async with aclosing(output.lines):
                try:
                    await consume(output)
                except Exception:
                    if not output.read_failed:
                        failure = "Konro could not process the overflow log. Check the server logs."
                    raise
    except Exception as exc:  # noqa: BLE001 - never include provider or workflow data
        if output is not None and output.exit_code is not None:
            logger.warning("Overflow log error after exit for %s (%s)", run_id, type(exc).__name__)
        else:
            logger.warning(
                "Overflow execution for %s (%s). %s", run_id, type(exc).__name__, failure
            )
    if output is not None and output.exit_code is not None:
        return output.exit_code
    raise RemoteFailure(failure)


def _installation_id(data_dir: Path) -> str:
    # A backup restored on another server must not give it ownership of our machines.
    path = data_dir / "overflow.id"
    fd = os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "r+b") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        value = handle.read(33)
        if not value:
            value = os.urandom(16).hex().encode()
            handle.write(value)
            handle.flush()
            os.fsync(fd)
        if not re.fullmatch(rb"[0-9a-f]{32}", value):
            raise ValueError(f"Invalid overflow installation ID in {path}")
        return value.decode()


class Pool:
    def __init__(self, db: Database, provider: Provider):
        self.db = db
        self.provider = provider
        self.owner = _installation_id(db.db_path.parent)
        self.active: set[str] = set()
        self.cleaning: set[str] = set()
        # A confirmed deletion keeps its original timestamp across write retries.
        # None means the request was definitely rejected and costs nothing.
        self._pending: dict[str, tuple[str, float] | None] = {}
        self._cleanup_needed = asyncio.Event()

    def request_cleanup(self) -> None:
        self._cleanup_needed.set()

    async def close(self) -> None:
        # The periodic cleanup task has already stopped. Give any deferred
        # writes one last chance to retain the provider confirmation times.
        try:
            if self._pending or self._cleanup_needed.is_set():
                self._flush_accounting(recover_unused=True)
        except sqlite3.Error:
            logger.warning("Overflow accounting unavailable at shutdown, will reconcile on restart")
        finally:
            await self.provider.close()

    def _flush_accounting(self, *, recover_unused: bool = False) -> None:
        with self.db.connection(write=True) as conn:
            conn.executemany(
                """UPDATE overflow_leases SET requested = NULL, finished = started
                   WHERE run_id = ? AND machine IS NULL AND finished IS NULL""",
                [(run_id,) for run_id, receipt in self._pending.items() if receipt is None],
            )
            # A sweep can be the first time we learn the ID after a lost create response.
            conn.executemany(
                """UPDATE overflow_leases SET machine = coalesce(machine, ?), finished = ?
                   WHERE run_id = ? AND finished IS NULL""",
                [
                    (*receipt, run_id)
                    for run_id, receipt in self._pending.items()
                    if receipt is not None
                ],
            )
            if recover_unused:
                # A crash during checkout means no provider request was ever made.
                conn.execute(
                    """UPDATE overflow_leases SET finished = started
                       WHERE finished IS NULL AND requested IS NULL AND NOT EXISTS (
                         SELECT 1 FROM run_resources WHERE run_id = overflow_leases.run_id
                         AND reservation_active = 1 AND slot_id LIKE 'overflow-%')"""
                )
        self._pending.clear()

    def _settle(self, run_id: str, machine_id: str | None) -> None:
        if run_id in self._pending:
            return  # A stale provider listing can repeat a confirmed deletion.
        self._pending[run_id] = (machine_id, time.time()) if machine_id is not None else None
        try:
            self._flush_accounting()
        except sqlite3.Error:
            logger.warning("Overflow accounting for %s deferred to cleanup", run_id)
            self.request_cleanup()

    async def release(self, run_id: str, machine_id: str) -> None:
        try:
            # Leave time in Compose's 30s shutdown window for the worker's
            # 3s grace period and saving the result after provider cleanup.
            async with asyncio.timeout(22):
                await self.provider.delete(machine_id)
        except Exception:  # noqa: BLE001 - retry any provider failure without logging API data
            logger.warning("Overflow deletion pending for %s; will retry during cleanup", run_id)
            if run_id in self.active:  # Wake once on release, never loop on sweep failures.
                self.request_cleanup()
        else:
            self._settle(run_id, machine_id)

    async def sweep(self) -> None:
        """Only reclaim this installation's machines. Check active ownership after each await."""
        before = time.time()
        protected = self.active.copy()
        try:
            self._flush_accounting(recover_unused=True)
            accounting_ready = True
        except sqlite3.Error:
            # The provider's labels and the in-memory active set are sufficient
            # to delete orphans even while the database is unavailable.
            logger.warning("Overflow accounting unavailable during cleanup")
            accounting_ready = False
        try:
            # Finish listing before deleting anything: deletions can shift pagination.
            async with asyncio.timeout(60), aclosing(self.provider.machines(self.owner)) as listing:
                machines = [item async for item in listing]
        except Exception:  # noqa: BLE001 - never reconcile a partial listing
            logger.warning("Overflow cleanup unavailable; provider lifetime limits still apply")
            return
        for machine_id, run_id in machines:
            if run_id not in self.active:
                await self.release(run_id, machine_id)
        if not accounting_ready:
            return
        # Reconcile a lost create/delete response or a lifetime expiry only after a
        # complete listing. Allow for eventual consistency and in-flight creates.
        protected.update(self.active)
        protected.update(self._pending)
        protected.update(run_id for _, run_id in machines)
        with self.db.connection(write=True) as conn:
            missing = conn.execute(
                """SELECT run_id FROM overflow_leases WHERE finished IS NULL
                   AND requested IS NOT NULL AND requested < ?""",
                (before - SETUP_SECONDS,),
            ).fetchall()
            conn.executemany(
                """UPDATE overflow_leases SET finished = min(reserved_until, ?)
                   WHERE run_id = ? AND finished IS NULL""",
                [(before, r[0]) for r in missing if r[0] not in protected],
            )

    async def cleanup_loop(self) -> None:
        # A create interrupted by a restart may still be invisible in the
        # first listing. Follow it up once, even if we can't read the ledger.
        try:
            with self.db.connection() as conn:
                retry = (
                    conn.execute(
                        """SELECT 1 FROM overflow_leases WHERE finished IS NULL
                       AND requested IS NOT NULL AND reserved_until > ? LIMIT 1""",
                        (time.time(),),
                    ).fetchone()
                    is not None
                )
        except sqlite3.Error:
            retry = True
        while True:
            try:
                await self.sweep()
            except Exception:  # noqa: BLE001 - the periodic cleanup task must survive
                logger.warning("Overflow cleanup interrupted; will retry")
            # Lost create responses and failed deletions can both be billable.
            # Retry shortly, then again after the provider's queue has settled.
            try:
                async with asyncio.timeout(SETUP_SECONDS if retry else 600):
                    await self._cleanup_needed.wait()
            except TimeoutError:
                retry = False
            else:
                self._cleanup_needed.clear()
                retry = True
                await asyncio.sleep(CLEANUP_BACKOFF_SECONDS)

    async def run(
        self,
        run_id: str,
        deadline: float,
        bundle: Path,
        argv: list[str],
        consume: Callable[[RemoteOutput], Awaitable[None]],
        can_upload: Callable[[], bool],
        on_remote_start: Callable[[], None] | None = None,
    ) -> int:
        machine_id = None
        requested = False

        def begin() -> int:
            nonlocal requested
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0 or not can_upload():
                raise LocalOnly
            with self.db.connection(write=True) as conn:
                conn.execute(
                    "UPDATE overflow_leases SET requested = ? WHERE run_id = ?",
                    (time.time(), run_id),
                )
            requested = True
            return math.ceil(remaining) + GRACE_SECONDS

        self.active.add(run_id)
        try:
            try:
                async with asyncio.timeout(SETUP_SECONDS):
                    if not can_upload():
                        raise LocalOnly
                    try:
                        machine = await self.provider.create(
                            {"konro": self.owner, "run": run_id}, begin
                        )
                        machine_id = machine.id
                    except BootFailed as exc:
                        machine_id = exc.machine_id
                        raise
                    finally:
                        if machine_id is not None:
                            with self.db.connection(write=True) as conn:
                                conn.execute(
                                    "UPDATE overflow_leases SET machine = ? WHERE run_id = ?",
                                    (machine_id, run_id),
                                )
                    if not can_upload():
                        raise LocalOnly
                    await machine.wait_ready()
                    # Waiting for Docker can take a minute. Check the current
                    # repository policy again immediately before sending files.
                    if not can_upload():
                        raise LocalOnly
                    await machine.prepare(bundle)
                    if not can_upload():
                        raise LocalOnly
                    # Save the final revision before starting act. A failure
                    # here is still safe to retry locally, unlike a lost log.
                    if on_remote_start is not None:
                        on_remote_start()
            except LocalOnly:
                raise
            except Exception as exc:  # noqa: BLE001 - fall back on any setup failure
                logger.warning(
                    "Overflow setup failed for %s (%s); waiting for a local slot",
                    run_id,
                    type(exc).__name__,
                )
                if isinstance(exc, NotProvisioned) and requested and machine_id is None:
                    requested = False
                    self._settle(run_id, None)
                # A lost create response may still mean a billable machine. Keep its
                # reservation until swept or its hard lifetime expires.
                raise LocalOnly from None
            return await _execute(run_id, machine, argv, consume)
        finally:
            self.cleaning.add(run_id)
            try:
                if machine_id is not None:
                    cleanup = asyncio.create_task(self.release(run_id, machine_id))
                    await join_cleanup(cleanup)
                    cleanup.result()
            finally:
                self.active.discard(run_id)
                self.cleaning.discard(run_id)
                if requested and machine_id is None:
                    self.request_cleanup()
