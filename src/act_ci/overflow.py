"""One disposable machine per run. Only the provider adapter talks to its API."""

from __future__ import annotations

import asyncio
import fcntl
import gzip
import hashlib
import logging
import math
import os
import re
import shutil
import sqlite3
import tarfile
import threading
import time
from collections.abc import AsyncGenerator, Awaitable, Callable, Collection, Mapping
from contextlib import AsyncExitStack, aclosing, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, BinaryIO, Protocol

from act_ci import infisical
from act_ci.overflow_budget import (
    CLEANUP_BACKOFF_SECONDS,
    GRACE_SECONDS,
    SETUP_SECONDS,
    query_absent_profile_open_leases,
    reassign_lease,
    release_unrequested_lease,
    revalidate_and_mark_requested,
)
from act_ci.overflow_budget import (
    SCHEMA as SCHEMA,
)
from act_ci.overflow_budget import (
    available as available,
)
from act_ci.overflow_budget import (
    lifetime as lifetime,
)
from act_ci.overflow_budget import (
    reserve as reserve,
)
from act_ci.overflow_config import LEGACY_PROFILE_ID, PROFILE_ID_RE, OverflowProfile
from act_ci.overflow_config import Overflow as Overflow
from act_ci.remote_act import ROOT as ROOT

if TYPE_CHECKING:
    from typing_extensions import Buffer

    from act_ci.db import Database

logger = logging.getLogger(__name__)

# Original claimed profile plus at most one backup reassignment per run.
MAX_BACKUP_ATTEMPTS = 1
CLEANUP_INTERVAL_SECONDS = 600


def _safe_profile_label(profile_id: str) -> str:
    return profile_id if PROFILE_ID_RE.fullmatch(profile_id) else "<invalid-profile-id>"


def warn_absent_profile_leases(
    db: Database, configured_profile_ids: Collection[str]
) -> list[tuple[str, int]]:
    """Warn once at startup for unresolved open billable leases on unconfigured profiles."""
    try:
        with db.connection() as conn:
            missing = query_absent_profile_open_leases(conn, configured_profile_ids)
    except sqlite3.Error:
        logger.warning("Could not check for open overflow leases on unconfigured profiles")
        return []
    for profile_id, count in missing:
        safe_id = _safe_profile_label(profile_id)
        noun = "lease" if count == 1 else "leases"
        logger.warning(
            "Found %d unresolved open billable overflow %s for unconfigured profile %s. "
            "Holds remain active and cannot settle automatically until you restore profile %s "
            "with a matching API key for the same provider project and repos set to [] to drain safely.",
            count,
            noun,
            safe_id,
            safe_id,
        )
    return missing


def refund_unused(db: Database, run_id: str) -> None:
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET finished = started, finished_inferred = 0 "
            "WHERE run_id = ? AND requested IS NULL AND finished IS NULL",
            (run_id,),
        )


def create_provider(profile: OverflowProfile) -> Provider:
    """Instantiate the isolated adapter client for one configured profile."""
    if profile.api_key_alias is not None:
        raise infisical.Unavailable
    if profile.adapter == "daytona":
        from act_ci.daytona_provider import DaytonaProvider

        return DaytonaProvider(profile)
    if profile.adapter == "instabox":
        from act_ci.instabox_provider import InstaBoxProvider

        return InstaBoxProvider(profile)
    raise ValueError("Unsupported overflow adapter")


@dataclass(frozen=True, repr=False)
class BoundProvider:
    """An unopened profile. No key or live client is shared between attempts."""

    profile: OverflowProfile
    resolver: infisical.Resolver
    factory: Callable[[OverflowProfile], Provider]
    gate: asyncio.Lock

    async def open(self) -> Provider:
        target = infisical.Target("overflow", profile=self.profile.id, adapter=self.profile.adapter)
        key = await self.resolver.resolve(self.profile.api_key_alias or "", target)
        try:
            if not re.fullmatch(r"[!-~]+", key):
                raise ValueError
            # Reuse the adapter's normal key shape checks before any provider I/O.
            profile = replace(self.profile, api_key_alias=None, api_key=key)
            return _make_client(profile, self.factory, self.gate)
        except Exception:  # noqa: BLE001, S110 - adapter errors can contain credentials
            pass
        raise infisical.Unavailable

    async def close(self) -> None:
        """Only sessions own live clients."""


def _make_client(profile: OverflowProfile, factory: Callable[[OverflowProfile], Provider], gate: asyncio.Lock) -> Provider:
    provider = factory(profile)
    if profile.adapter == "instabox":
        from act_ci.instabox_provider import InstaBoxProvider

        # Different keys can refer to the same Free workspace. Serialize only admission.
        if isinstance(provider, InstaBoxProvider):
            provider.admission_gate = gate
    return provider


@asynccontextmanager
async def _session(source: Provider | BoundProvider) -> AsyncGenerator[Provider, None]:
    if not isinstance(source, BoundProvider):
        yield source
        return
    client = await source.open()
    try:
        yield client
    finally:
        try:
            async with asyncio.timeout(2):
                await client.close()
        except Exception:  # noqa: BLE001 - never include adapter error text
            logger.warning("Overflow session could not close cleanly")


async def build_providers(
    cfg: Overflow,
    factory: Callable[[OverflowProfile], Provider] | None = None,
    *, resolver: infisical.Resolver | None = None,
) -> dict[str, Provider | BoundProvider]:
    """Create all profile clients and close already-opened ones on partial startup failure."""
    make = factory if factory is not None else create_provider
    instabox_gate = asyncio.Lock()
    providers: dict[str, Provider | BoundProvider] = {}
    try:
        for profile in cfg.effective_profiles:
            if profile.api_key_alias:
                providers[profile.id] = BoundProvider(profile, resolver or infisical.Resolver(None), make, instabox_gate)
            else:
                providers[profile.id] = _make_client(profile, make, instabox_gate)
    except Exception:
        for provider in providers.values():
            try:
                await provider.close()
            except Exception:  # noqa: BLE001 - never log provider credentials or raw errors
                logger.warning("Overflow provider could not close after partial startup")
        raise
    return providers


class Machine(Protocol):
    id: str

    async def wait_ready(self) -> None: ...
    async def prepare(self, bundle: Path) -> None: ...
    async def artifact(self, name: str, limit: int, index: int) -> str: ...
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
    inputs: Path | None = None,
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
            if inputs is not None:
                archive.add(inputs, "artifacts")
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


class _BeginRefused(Exception):
    """Atomic pre-request validation rejected this profile before calling the provider."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


_NON_REASSIGNABLE_BEGIN_REASONS = frozenset(
    {
        "policy_revoked",
        "lease_missing",
        "lease_not_open",
        "invalid_lifetime",
        "lease_state_changed",
    }
)


class Pool:
    def __init__(self, db: Database, provider: Provider | Mapping[str, Provider | BoundProvider]):
        self.db = db
        if isinstance(provider, Mapping):
            self.providers: dict[str, Provider | BoundProvider] = dict(provider)
        else:
            self.providers = {LEGACY_PROFILE_ID: provider}
        self.owner = _installation_id(db.db_path.parent)
        self.active: dict[str, str] = {}
        self.cleaning: set[str] = set()
        # Keyed by (profile_id, run_id, machine_id). Confirmed deletions store their
        # original confirmation timestamp across write retries. A machine_id of None
        # means a definite refusal costing nothing.
        self._pending: dict[tuple[str, str, str | None], float | None] = {}
        # Observed live machines keyed by (profile_id, run_id, machine_id) -> seen_at.
        self._observed: dict[tuple[str, str, str], float] = {}
        self._warned_absent_profiles = False
        self._cleanup_needed = asyncio.Event()
        self._urgent_cleanup = asyncio.Event()
        self._sweep_db_failed = False

    @property
    def provider(self) -> Provider | BoundProvider:
        if LEGACY_PROFILE_ID in self.providers:
            return self.providers[LEGACY_PROFILE_ID]
        if len(self.providers) == 1:
            return next(iter(self.providers.values()))
        raise AttributeError("Pool manages multiple providers")

    @provider.setter
    def provider(self, value: Provider) -> None:
        if LEGACY_PROFILE_ID in self.providers or not self.providers:
            self.providers[LEGACY_PROFILE_ID] = value
        elif len(self.providers) == 1:
            sole_id = next(iter(self.providers))
            self.providers[sole_id] = value
        else:
            raise AttributeError("Pool manages multiple providers")

    def _sole_profile_id(self) -> str:
        if LEGACY_PROFILE_ID in self.providers:
            return LEGACY_PROFILE_ID
        if len(self.providers) == 1:
            return next(iter(self.providers))
        raise ValueError("Overflow profile ID is required when multiple providers exist")

    def owner_for(self, profile_id: str) -> str:
        """Stable non-secret ownership label tied to this installation and profile."""
        if profile_id == LEGACY_PROFILE_ID:
            return self.owner
        return hashlib.sha256(f"{self.owner}\0{profile_id}".encode()).hexdigest()[:32]

    def request_cleanup(self) -> None:
        self._urgent_cleanup.set()
        self._cleanup_needed.set()

    def _note_sweep_db_failure(self) -> None:
        self._sweep_db_failed = True
        self._cleanup_needed.set()

    def warn_absent_profile_leases(self) -> list[tuple[str, int]]:
        self._warned_absent_profiles = True
        return warn_absent_profile_leases(self.db, self.providers)

    async def close(self) -> None:
        # The periodic cleanup task has already stopped. Give any deferred
        # writes one last chance to retain the provider confirmation times.
        try:
            if self._pending or self._observed or self._cleanup_needed.is_set():
                self._flush_accounting(recover_unused=True)
        except sqlite3.Error:
            logger.warning("Overflow accounting unavailable at shutdown, will reconcile on restart")
        finally:
            for pid, provider in list(self.providers.items()):
                try:
                    await provider.close()
                except Exception:  # noqa: BLE001 - close every remaining client cleanly
                    logger.warning("Overflow provider %s could not close cleanly", pid)

    @staticmethod
    def _write_observed(
        conn: sqlite3.Connection, entries: Collection[tuple[tuple[str, str, str], float]]
    ) -> None:
        if not entries:
            return
        conn.executemany(
            """UPDATE overflow_leases
               SET machine = coalesce(machine, ?),
                   last_seen = CASE
                       WHEN last_seen IS NULL THEN ?
                       ELSE max(last_seen, ?)
                   END
               WHERE run_id = ? AND profile_id = ? AND finished IS NULL
                 AND requested IS NOT NULL
                 AND (machine IS NULL OR machine = ?)""",
            [
                (mid, seen_at, seen_at, run_id, pid, mid)
                for (pid, run_id, mid), seen_at in entries
            ],
        )
        # Reopen an inferred absence settlement if a later complete scoped listing
        # observes a matching machine (attaching an unknown ID or matching a known ID).
        conn.executemany(
            """UPDATE overflow_leases
               SET machine = coalesce(machine, ?),
                   last_seen = max(coalesce(last_seen, finished), finished, ?),
                   finished = NULL,
                   finished_inferred = 0
               WHERE run_id = ? AND profile_id = ?
                 AND finished IS NOT NULL
                 AND finished_inferred = 1
                 AND requested IS NOT NULL
                 AND (machine IS NULL OR machine = ?)""",
            [
                (mid, seen_at, run_id, pid, mid)
                for (pid, run_id, mid), seen_at in entries
            ],
        )

    def _flush_accounting(self, *, recover_unused: bool = False) -> None:
        with self.db.connection(write=True) as conn:
            observations = [
                item for item in self._observed.items() if self._pending.get(item[0]) is None
            ]
            self._write_observed(conn, observations)
            refusals = [
                (run_id, pid)
                for (pid, run_id, mid), finished_ts in self._pending.items()
                if mid is None and finished_ts is None
            ]
            if refusals:
                conn.executemany(
                    """UPDATE overflow_leases SET requested = NULL, finished = started, finished_inferred = 0
                       WHERE run_id = ? AND profile_id = ? AND machine IS NULL AND finished IS NULL""",
                    refusals,
                )
            deletions = [
                (mid, finished_ts, finished_ts, finished_ts, run_id, pid, mid)
                for (pid, run_id, mid), finished_ts in self._pending.items()
                if mid is not None and finished_ts is not None
            ]
            if deletions:
                # A sweep can confirm deletion for an open lease or directly supersede an
                # inferred absence settlement for either an unknown or known machine ID.
                conn.executemany(
                    """UPDATE overflow_leases
                       SET machine = coalesce(machine, ?),
                           finished = CASE
                               WHEN finished IS NOT NULL THEN max(?, finished, coalesce(last_seen, finished))
                               WHEN last_seen IS NOT NULL THEN max(?, last_seen)
                               ELSE ?
                           END,
                           finished_inferred = 0
                       WHERE run_id = ? AND profile_id = ?
                         AND (machine IS NULL OR machine = ?)
                         AND (
                             (finished IS NULL AND (requested IS NOT NULL OR machine IS NOT NULL))
                             OR (finished IS NOT NULL AND finished_inferred = 1 AND requested IS NOT NULL)
                         )""",
                    deletions,
                )
            if recover_unused:
                # A crash during checkout means no provider request was ever made.
                conn.execute(
                    """UPDATE overflow_leases SET finished = started, finished_inferred = 0
                       WHERE finished IS NULL AND requested IS NULL AND NOT EXISTS (
                         SELECT 1 FROM run_resources WHERE run_id = overflow_leases.run_id
                         AND reservation_active = 1 AND slot_id LIKE 'overflow-%')"""
                )
        self._observed.clear()
        self._pending.clear()

    def _settle(
        self,
        run_id: str,
        machine_id: str | None,
        *,
        profile_id: str | None = None,
        from_sweep: bool = False,
    ) -> None:
        pid = profile_id or self._sole_profile_id()
        key = (pid, run_id, machine_id)
        if key in self._pending:
            return  # A stale provider listing can repeat a confirmed deletion.
        if machine_id is not None:
            seen_at = self._observed.pop((pid, run_id, machine_id), None)
            confirmed_at = time.time()
            self._pending[key] = (
                max(confirmed_at, seen_at) if seen_at is not None else confirmed_at
            )
        else:
            self._pending[key] = None
        try:
            self._flush_accounting()
        except sqlite3.Error:
            logger.warning("Overflow accounting for %s deferred to cleanup", run_id)
            if from_sweep:
                self._note_sweep_db_failure()
            else:
                self.request_cleanup()

    def _release_refused(self, run_id: str, profile_id: str) -> None:
        try:
            with self.db.connection(write=True) as conn:
                release_unrequested_lease(conn, run_id, profile_id=profile_id)
        except sqlite3.Error:
            logger.warning("Overflow refusal accounting for %s deferred to cleanup", run_id)
            self._pending[(profile_id, run_id, None)] = None
            self.request_cleanup()

    async def release(
        self,
        run_id: str,
        machine_id: str,
        *,
        profile_id: str | None = None,
        from_sweep: bool = False,
        client: Provider | None = None,
    ) -> None:
        pid = profile_id or self._sole_profile_id()
        # Delete only with the same client that created or observed the machine.
        provider = client if client is not None else self.providers.get(pid)
        if provider is None or isinstance(provider, BoundProvider):
            logger.warning("Overflow provider %s unavailable for deleting %s", pid, run_id)
            return
        try:
            # Leave time in Compose's 30s shutdown window for the worker's
            # 3s grace period and saving the result after provider cleanup.
            async with asyncio.timeout(22):
                await provider.delete(machine_id)
        except Exception:  # noqa: BLE001 - retry any provider failure without logging API data
            logger.warning("Overflow deletion pending for %s, will retry during cleanup", run_id)
            if not from_sweep and self.active.get(run_id) == pid:
                # Wake once on release, never loop on sweep failures.
                self.request_cleanup()
        else:
            self._settle(run_id, machine_id, profile_id=pid, from_sweep=from_sweep)

    async def _sweep_profile(
        self, profile_id: str, provider: Provider, *, accounting_ready: bool
    ) -> None:
        before = time.time()
        protected = {rid for rid, pid in self.active.items() if pid == profile_id}
        protected.update(rid for pid, rid, _ in self._pending if pid == profile_id)
        owner = self.owner_for(profile_id)
        try:
            # Finish listing before deleting anything because deletions can shift pagination.
            async with asyncio.timeout(60), aclosing(provider.machines(owner)) as listing:
                machines = [
                    (machine_id, run_id)
                    async for machine_id, run_id in listing
                    if machine_id and run_id
                ]
        except Exception:  # noqa: BLE001 - never reconcile a partial listing
            logger.warning(
                "Overflow cleanup unavailable for %s, provider lifetime limits still apply",
                profile_id,
            )
            return

        # Persist observed machines in one batch before awaiting deletes so lost-create IDs
        # and overrun lower bounds stay durable and hold capacity immediately.
        # Skip keys that already have a confirmed deletion receipt pending so stale listings
        # cannot postpone settlement or spill usage into a later UTC month.
        for machine_id, run_id in machines:
            key = (profile_id, run_id, machine_id)
            if self._pending.get(key) is not None:
                continue
            prev = self._observed.get(key)
            if prev is None or before > prev:
                self._observed[key] = before
        profile_accounting_ready = accounting_ready
        if self._observed:
            try:
                with self.db.connection(write=True) as conn:
                    self._write_observed(conn, list(self._observed.items()))
                self._observed.clear()
            except sqlite3.Error:
                logger.warning(
                    "Overflow observation accounting unavailable for %s during cleanup",
                    profile_id,
                )
                profile_accounting_ready = False
                self._note_sweep_db_failure()

        for machine_id, run_id in machines:
            if self.active.get(run_id) != profile_id:
                await self.release(run_id, machine_id, profile_id=profile_id, from_sweep=True, client=provider)
        if not profile_accounting_ready:
            return
        # Reconcile a lost create/delete response or a lifetime expiry only after a
        # complete listing. Allow for eventual consistency and in-flight creates.
        protected.update(rid for rid, pid in self.active.items() if pid == profile_id)
        protected.update(rid for pid, rid, _ in self._pending if pid == profile_id)
        protected.update(run_id for _, run_id in machines)
        try:
            with self.db.connection(write=True) as conn:
                missing = conn.execute(
                    """SELECT run_id FROM overflow_leases
                       WHERE profile_id = ? AND finished IS NULL
                         AND requested IS NOT NULL AND requested < ?
                         AND (?=0 OR reserved_until <= ?)""",
                    # A rotated identity may see a different account. Absence must not
                    # release a reservation early when ownership could have changed.
                    (profile_id, before - SETUP_SECONDS,
                     int(isinstance(self.providers.get(profile_id), BoundProvider)), before),
                ).fetchall()
                to_settle = [
                    (before, before, r[0], profile_id)
                    for r in missing
                    if r[0] not in protected
                ]
                if to_settle:
                    conn.executemany(
                        """UPDATE overflow_leases
                           SET finished = CASE
                               WHEN last_seen IS NOT NULL THEN max(min(reserved_until, ?), last_seen)
                               ELSE min(reserved_until, ?)
                           END,
                               finished_inferred = 1
                           WHERE run_id = ? AND profile_id = ? AND finished IS NULL""",
                        to_settle,
                    )
        except sqlite3.Error:
            logger.warning("Overflow settlement unavailable for %s during cleanup", profile_id)
            self._note_sweep_db_failure()

    async def sweep(self) -> None:
        """Only reclaim this installation's machines. Check active ownership after each await."""
        self._sweep_db_failed = False
        try:
            self._flush_accounting(recover_unused=True)
            accounting_ready = True
        except sqlite3.Error:
            # The provider's labels and the in-memory active set are sufficient
            # to delete orphans even while the database is unavailable.
            logger.warning("Overflow accounting unavailable during cleanup")
            accounting_ready = False
            self._note_sweep_db_failure()
        for profile_id, source in list(self.providers.items()):
            try:
                async with _session(source) as provider:
                    await self._sweep_profile(profile_id, provider, accounting_ready=accounting_ready)
            except infisical.Unavailable:
                logger.warning("External overflow credential unavailable for %s, cleanup pending", profile_id)

    @staticmethod
    def _cleanup_db_backoff(failures: int) -> float:
        scale = 1 << min(max(failures - 1, 0), 20)
        return min(CLEANUP_BACKOFF_SECONDS * scale, CLEANUP_INTERVAL_SECONDS)

    async def _wait_urgent_cleanup(self, timeout: float) -> bool:
        try:
            async with asyncio.timeout(timeout):
                await self._urgent_cleanup.wait()
        except TimeoutError:
            return False
        return True

    async def _sleep_cleanup_backoff(self, delay: float) -> None:
        await asyncio.sleep(delay)

    async def cleanup_loop(self) -> None:
        if not self._warned_absent_profiles:
            self.warn_absent_profile_leases()
        # A create interrupted by a restart may still be invisible in the
        # first listing. Follow it up once, even if we can't read the ledger.
        try:
            with self.db.connection() as conn:
                retry = (
                    conn.execute(
                        """SELECT 1 FROM overflow_leases WHERE finished IS NULL
                       AND requested IS NOT NULL
                       AND (reserved_until > ? OR machine IS NOT NULL OR last_seen IS NOT NULL)
                       LIMIT 1""",
                        (time.time(),),
                    ).fetchone()
                    is not None
                )
        except sqlite3.Error:
            retry = True
        followup_remaining = float(SETUP_SECONDS) if retry else 0.0
        db_failures = 0
        while True:
            self._sweep_db_failed = False
            try:
                await self.sweep()
            except Exception:  # noqa: BLE001 - the periodic cleanup task must survive
                logger.warning("Overflow cleanup interrupted, will retry")
                wait_seconds = float(CLEANUP_INTERVAL_SECONDS)
            else:
                if self._sweep_db_failed:
                    db_failures += 1
                    wait_seconds = self._cleanup_db_backoff(db_failures)
                else:
                    db_failures = 0
                    if not self._urgent_cleanup.is_set():
                        self._cleanup_needed.clear()
                    wait_seconds = float(CLEANUP_INTERVAL_SECONDS)
            if followup_remaining > 0:
                wait_seconds = min(wait_seconds, followup_remaining)
            # Lost create responses and failed deletions can both be billable.
            # Retry shortly, then again after the provider's queue has settled.
            if await self._wait_urgent_cleanup(wait_seconds):
                self._urgent_cleanup.clear()
                followup_remaining = float(SETUP_SECONDS)
                await self._sleep_cleanup_backoff(CLEANUP_BACKOFF_SECONDS)
            elif not self._sweep_db_failed or wait_seconds >= followup_remaining:
                followup_remaining = 0.0
            else:
                followup_remaining -= wait_seconds

    def _initial_profile_id(self, run_id: str, profile_id: str | None) -> str:
        if profile_id is not None:
            return profile_id
        if LEGACY_PROFILE_ID in self.providers and len(self.providers) == 1:
            return LEGACY_PROFILE_ID
        if len(self.providers) == 1:
            return next(iter(self.providers))
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT profile_id FROM overflow_leases WHERE run_id = ?", (run_id,)
            ).fetchone()
        return str(row["profile_id"]) if row is not None else LEGACY_PROFILE_ID

    def _try_reassign(
        self,
        run_id: str,
        cfg: Overflow,
        failed_profile_id: str,
        deadline: float,
        timeout_seconds: int | None,
        can_upload: Callable[[], bool],
    ) -> str | None:
        loop = asyncio.get_running_loop()
        try:
            if deadline - loop.time() <= 0 or not can_upload():
                with self.db.connection(write=True) as conn:
                    release_unrequested_lease(conn, run_id, profile_id=failed_profile_id)
                return None
            with self.db.connection(write=True) as conn:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    release_unrequested_lease(conn, run_id, profile_id=failed_profile_id)
                    return None
                rem_secs = math.ceil(remaining)
                if timeout_seconds is not None:
                    rem_secs = min(rem_secs, timeout_seconds)
                now_dt = datetime.fromtimestamp(time.time(), tz=UTC)
                decision = reassign_lease(
                    conn,
                    cfg,
                    run_id,
                    now=now_dt,
                    failed_profile_id=failed_profile_id,
                    remaining_timeout_seconds=rem_secs,
                    reservation_seconds=lifetime(rem_secs),
                )
        except sqlite3.Error:
            logger.warning("Overflow refusal accounting for %s deferred to cleanup", run_id)
            self._pending[(failed_profile_id, run_id, None)] = None
            self.request_cleanup()
            return None
        if decision.reassigned and decision.profile is not None:
            return decision.profile.id
        return None

    async def run(
        self,
        run_id: str,
        deadline: float,
        bundle: Path,
        argv: list[str],
        consume: Callable[[RemoteOutput], Awaitable[None]],
        can_upload: Callable[[], bool],
        on_remote_start: Callable[[], None] | None = None,
        *,
        collect: Callable[[Machine, Callable[[], bool]], Awaitable[None]] | None = None,
        metrics: dict[str, int] | None = None,
        profile_id: str | None = None,
        config: Overflow | Callable[[], Overflow | None] | None = None,
        timeout_seconds: int | None = None,
        repo_name: str | None = None,
        req_ram_mb: int | None = None,
        req_cpus: float | None = None,
    ) -> int:
        current_profile_id = self._initial_profile_id(run_id, profile_id)
        machine: Machine | None = None
        machine_id: str | None = None
        requested = False
        reassignments = 0

        def current_config() -> Overflow | None:
            if config is None or isinstance(config, Overflow):
                return config
            return config()

        def check_can_upload(pid: str) -> bool:
            if not can_upload():
                return False
            cfg = current_config()
            if cfg is None:
                return True
            prof = cfg.profile(pid)
            if prof is None:
                return False
            source = self.providers.get(pid)
            if isinstance(source, BoundProvider) and (
                prof.api_key_alias != source.profile.api_key_alias or prof.adapter != source.profile.adapter
            ):
                return False
            if repo_name is not None and not prof.allows_repo(repo_name):
                return False
            return prof.fits_resources(req_ram_mb, req_cpus)

        clients = AsyncExitStack()
        provider: Provider | None = None
        self.active[run_id] = current_profile_id
        clock = asyncio.get_running_loop().time
        acquiring = clock()
        try:
            try:
                async with asyncio.timeout(SETUP_SECONDS):
                    while True:
                        if provider is not None:
                            # A definite refusal can switch profiles. Dispose of the
                            # previous credential before opening the next session.
                            provider = None
                            await clients.aclose()
                        source = self.providers.get(current_profile_id)
                        if source is None or not check_can_upload(current_profile_id):
                            raise LocalOnly
                        try:
                            provider = await clients.enter_async_context(_session(source))
                        except infisical.Unavailable:
                            self._release_refused(run_id, current_profile_id)
                            logger.warning("External overflow credential unavailable, waiting for local capacity")
                            raise LocalOnly from None
                        if not check_can_upload(current_profile_id):
                            raise LocalOnly

                        def begin(pid: str = current_profile_id) -> int:
                            nonlocal requested
                            loop = asyncio.get_running_loop()
                            if deadline - loop.time() <= 0 or not check_can_upload(pid):
                                raise LocalOnly
                            with self.db.connection(write=True) as conn:
                                remaining = deadline - loop.time()
                                if remaining <= 0:
                                    raise LocalOnly
                                rem_secs = math.ceil(remaining)
                                if timeout_seconds is not None:
                                    rem_secs = min(rem_secs, timeout_seconds)
                                provider_lifetime = rem_secs + GRACE_SECONDS
                                reserve_secs = lifetime(rem_secs)
                                now_ts = time.time()
                                cfg = current_config()
                                if cfg is not None:
                                    prof = cfg.profile(pid)
                                    if prof is None:
                                        raise _BeginRefused("profile_removed")
                                    if repo_name is not None and not prof.allows_repo(repo_name):
                                        raise _BeginRefused("repo_not_allowed")
                                    if not prof.fits_resources(req_ram_mb, req_cpus):
                                        raise _BeginRefused("undersized")
                                    now_dt = datetime.fromtimestamp(now_ts, tz=UTC)
                                    decision = revalidate_and_mark_requested(
                                        conn,
                                        cfg,
                                        run_id,
                                        now=now_dt,
                                        machine_lifetime_seconds=reserve_secs,
                                        expected_profile_id=pid,
                                    )
                                    if not decision.allowed:
                                        raise _BeginRefused(decision.reason or "blocked")
                                else:
                                    conn.execute(
                                        "UPDATE overflow_leases SET requested = ?, reserved_until = ? "
                                        "WHERE run_id = ? AND profile_id = ? "
                                        "AND requested IS NULL AND machine IS NULL AND finished IS NULL",
                                        (now_ts, now_ts + reserve_secs, run_id, pid),
                                    )
                            requested = True
                            return provider_lifetime

                        try:
                            machine = await provider.create(
                                {"konro": self.owner_for(current_profile_id), "run": run_id},
                                begin,
                            )
                            machine_id = machine.id
                            break
                        except _BeginRefused as refused:
                            cfg = current_config()
                            if (
                                cfg is None
                                or refused.reason in _NON_REASSIGNABLE_BEGIN_REASONS
                                or reassignments >= MAX_BACKUP_ATTEMPTS
                            ):
                                if refused.reason not in {
                                    "lease_missing",
                                    "lease_not_open",
                                    "lease_state_changed",
                                }:
                                    self._release_refused(run_id, current_profile_id)
                                raise LocalOnly from None
                            next_profile = self._try_reassign(
                                run_id,
                                cfg,
                                current_profile_id,
                                deadline,
                                timeout_seconds,
                                can_upload,
                            )
                            if next_profile is None:
                                raise LocalOnly from None
                            reassignments += 1
                            current_profile_id = next_profile
                            self.active[run_id] = current_profile_id
                            continue
                        except NotProvisioned:
                            if machine_id is not None:
                                raise
                            cfg = current_config()
                            if cfg is not None and reassignments < MAX_BACKUP_ATTEMPTS:
                                next_profile = self._try_reassign(
                                    run_id,
                                    cfg,
                                    current_profile_id,
                                    deadline,
                                    timeout_seconds,
                                    can_upload,
                                )
                                requested = False
                                if next_profile is not None:
                                    reassignments += 1
                                    current_profile_id = next_profile
                                    self.active[run_id] = current_profile_id
                                    continue
                                raise LocalOnly from None
                            requested = False
                            self._release_refused(run_id, current_profile_id)
                            raise LocalOnly from None
                        except BootFailed as exc:
                            machine_id = exc.machine_id
                            raise
                        finally:
                            if machine_id is not None:
                                with self.db.connection(write=True) as conn:
                                    conn.execute(
                                        "UPDATE overflow_leases SET machine = coalesce(machine, ?) "
                                        "WHERE run_id = ? AND profile_id = ? AND finished IS NULL",
                                        (machine_id, run_id, current_profile_id),
                                    )

                    assert machine is not None
                    if not check_can_upload(current_profile_id):
                        raise LocalOnly
                    await machine.wait_ready()
                    # Waiting for Docker can take a minute. Check the current
                    # repository policy and profile allowlist again before sending files.
                    if not check_can_upload(current_profile_id):
                        raise LocalOnly
                    sending = clock()
                    if metrics is not None:
                        metrics["provisioning"] = round((sending - acquiring) * 1000)
                    try:
                        await machine.prepare(bundle)
                    finally:
                        if metrics is not None:
                            metrics["transfer"] = round((clock() - sending) * 1000)
                    if not check_can_upload(current_profile_id):
                        raise LocalOnly
                    # Save the final revision before starting act. A failure
                    # here is still safe to retry locally, unlike a lost log.
                    if on_remote_start is not None:
                        on_remote_start()
            except (LocalOnly, infisical.Unavailable):
                # Provider lookups above fall back locally. A workflow binding
                # revoked at the final handoff invalidates this execution.
                raise
            except Exception as exc:  # noqa: BLE001 - fall back on any setup failure
                logger.warning(
                    "Overflow setup failed for %s (%s), waiting for a local slot",
                    run_id,
                    type(exc).__name__,
                )
                if isinstance(exc, NotProvisioned) and requested and machine_id is None:
                    requested = False
                    self._settle(run_id, None, profile_id=current_profile_id)
                # A lost create response may still mean a billable machine. Keep its
                # reservation until swept or its hard lifetime expires.
                raise LocalOnly from None
            assert machine is not None
            code = await _execute(run_id, machine, argv, consume)
            if code == 0 and collect is not None:
                try:
                    if not check_can_upload(current_profile_id):
                        raise RuntimeError
                    async with asyncio.timeout_at(deadline):
                        receiving = clock()
                        try:
                            await collect(machine, lambda: check_can_upload(current_profile_id))
                        finally:
                            if metrics is not None:
                                metrics["transfer"] += round((clock() - receiving) * 1000)
                except TimeoutError:
                    raise
                except Exception:
                    raise RemoteFailure("Could not retrieve or verify a required workflow artifact.") from None
            return code
        finally:
            if metrics is not None and "provisioning" not in metrics:
                metrics["provisioning"] = round((clock() - acquiring) * 1000)
            self.cleaning.add(run_id)
            try:
                if machine_id is not None:
                    cleanup = asyncio.create_task(
                        self.release(run_id, machine_id, profile_id=current_profile_id, client=provider)
                    )
                    await join_cleanup(cleanup)
                    cleanup.result()
            finally:
                self.active.pop(run_id, None)
                self.cleaning.discard(run_id)
                if requested and machine_id is None:
                    self.request_cleanup()
                await join_cleanup(asyncio.create_task(clients.aclose()))
