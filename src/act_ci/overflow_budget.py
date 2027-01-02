"""Exact UTC monthly overflow accounting, atomic selection, pauses and snapshots."""

from __future__ import annotations

import math
import sqlite3
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Literal, NamedTuple

from act_ci.overflow_config import (
    LEGACY_PROFILE_ID,
    PROFILE_ID_RE,
    US_PER_HOUR,
    US_PER_SECOND,
    Overflow,
    OverflowProfile,
    origin_has_embedded_credentials,
)

# Bound provisioning separately so an unavailable provider cannot hold the queue.
SETUP_SECONDS = 120
CLEANUP_BACKOFF_SECONDS = 5
GRACE_SECONDS = 60

GLOBAL_PAUSE_SCOPE = "*"
_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_UNSET: Any = object()


def lifetime(timeout: int) -> int:
    return timeout + SETUP_SECONDS + GRACE_SECONDS


MIN_OVERFLOW_TIMEOUT_SECONDS = 1
MIN_OVERFLOW_RESERVATION_SECONDS = lifetime(MIN_OVERFLOW_TIMEOUT_SECONDS)


# ---- Schema and Migration 25 ----

# Usage survives deletion of a run or repository. A failed provision or a local-only
# decision also consumes the one overflow attempt, avoiding a requeue loop.
SCHEMA = """
CREATE TABLE IF NOT EXISTS overflow_leases (
    run_id TEXT PRIMARY KEY,
    machine TEXT,
    requested REAL,
    started REAL NOT NULL,
    reserved_until REAL NOT NULL,
    finished REAL,
    profile_id TEXT NOT NULL DEFAULT 'daytona',
    timeout_seconds INTEGER,
    usd_per_hour_micros INTEGER,
    usd_per_start_micros INTEGER,
    last_seen REAL,
    finished_inferred INTEGER NOT NULL DEFAULT 0 CHECK (finished_inferred IN (0, 1))
);
CREATE INDEX IF NOT EXISTS overflow_usage ON overflow_leases(reserved_until);
CREATE INDEX IF NOT EXISTS overflow_leases_end
    ON overflow_leases(COALESCE(finished, reserved_until));

CREATE TABLE IF NOT EXISTS overflow_pauses (
    scope TEXT PRIMARY KEY,
    paused INTEGER NOT NULL DEFAULT 0 CHECK (paused IN (0, 1)),
    updated_at TEXT NOT NULL
);
"""

# Created after Migration 25 adds profile_id so v24 upgrades succeed before indexing it.
OPEN_LEASES_INDEX_SQL = (
    "CREATE INDEX IF NOT EXISTS overflow_leases_open "
    "ON overflow_leases(reserved_until, profile_id) WHERE finished IS NULL"
)

_MIGRATION_25_COLUMNS: tuple[tuple[str, str], ...] = (
    ("profile_id", "TEXT NOT NULL DEFAULT 'daytona'"),
    ("timeout_seconds", "INTEGER"),
    ("usd_per_hour_micros", "INTEGER"),
    ("usd_per_start_micros", "INTEGER"),
    ("last_seen", "REAL"),
    ("finished_inferred", "INTEGER NOT NULL DEFAULT 0 CHECK (finished_inferred IN (0, 1))"),
)


def migrate_overflow_budgets(conn: sqlite3.Connection, now_iso: str) -> None:
    """Migration 25 adds profile attribution, pricing snapshots, reconciliation markers and the open-lease index."""
    existing = {r[1] for r in conn.execute("PRAGMA table_info(overflow_leases)")}
    missing = [col for col, _ in _MIGRATION_25_COLUMNS if col not in existing]
    has_v25 = (
        conn.execute("SELECT 1 FROM schema_migrations WHERE version = 25").fetchone() is not None
    )
    if has_v25 and not missing:
        conn.execute(OPEN_LEASES_INDEX_SQL)
        return
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing = {r[1] for r in conn.execute("PRAGMA table_info(overflow_leases)")}
        for column, definition in _MIGRATION_25_COLUMNS:
            if column not in existing:
                conn.execute(f"ALTER TABLE overflow_leases ADD COLUMN {column} {definition}")
        conn.execute(OPEN_LEASES_INDEX_SQL)
        if not conn.execute("SELECT 1 FROM schema_migrations WHERE version = 25").fetchone():
            conn.execute(
                "INSERT INTO schema_migrations (version, applied_at) VALUES (25, ?)",
                (now_iso,),
            )
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


# ---- Canonical time conversion, UTC month slicing and exact integer pricing ----


def to_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def dt_to_us(dt: datetime) -> int:
    delta = to_utc(dt) - _EPOCH
    return (delta.days * 86_400 + delta.seconds) * US_PER_SECOND + delta.microseconds


def ts_to_us(ts: float | int) -> int:
    """Convert a stored Unix timestamp to integer microseconds without float*1e6 drift."""
    if isinstance(ts, int):
        return ts * US_PER_SECOND
    sec = math.trunc(ts)
    return sec * US_PER_SECOND + round((ts - sec) * US_PER_SECOND)


def utc_month_bounds_ym(year: int, month: int) -> tuple[datetime, datetime]:
    start = datetime(year, month, 1, tzinfo=UTC)
    end = (
        datetime(year + 1, 1, 1, tzinfo=UTC)
        if month == 12
        else datetime(year, month + 1, 1, tzinfo=UTC)
    )
    return start, end


def utc_month_bounds(dt: datetime) -> tuple[datetime, datetime]:
    utc_dt = to_utc(dt)
    return utc_month_bounds_ym(utc_dt.year, utc_dt.month)


def ceil_time_charge_micros(duration_us: int, usd_per_hour_micros: int) -> int:
    """Round a lease's monthly time charge up to the next microdollar using exact integers."""
    return (
        0
        if duration_us <= 0
        else (duration_us * usd_per_hour_micros + US_PER_HOUR - 1) // US_PER_HOUR
    )


@dataclass(frozen=True)
class MonthSlice:
    year: int
    month: int
    month_start_us: int
    month_end_us: int
    duration_us: int
    is_start_month: bool


@dataclass(frozen=True)
class MonthCharge:
    year: int
    month: int
    duration_us: int
    time_usd_micros: int | None
    start_usd_micros: int | None
    total_usd_micros: int | None


@dataclass(frozen=True)
class LeaseQuote:
    profile_id: str
    duration_us: int
    usd_per_hour_micros: int | None
    usd_per_start_micros: int | None
    total_usd_micros: int | None
    months: tuple[MonthCharge, ...]

    @property
    def duration_seconds(self) -> float:
        return self.duration_us / US_PER_SECOND


def split_interval_by_utc_month(start_us: int, end_us: int) -> tuple[MonthSlice, ...]:
    """Split [start_us, end_us) into UTC calendar month slices using exact integers."""
    clamped_end = max(start_us, end_us)
    start_dt = _EPOCH + timedelta(microseconds=start_us)
    year, month = start_dt.year, start_dt.month
    if clamped_end == start_us:
        m_start, m_end = utc_month_bounds_ym(year, month)
        return (MonthSlice(year, month, dt_to_us(m_start), dt_to_us(m_end), 0, True),)

    slices: list[MonthSlice] = []
    cursor, first = start_us, True
    while cursor < clamped_end:
        m_start, m_end = utc_month_bounds_ym(year, month)
        m_start_us, m_end_us = dt_to_us(m_start), dt_to_us(m_end)
        seg_end = min(clamped_end, m_end_us)
        slices.append(MonthSlice(year, month, m_start_us, m_end_us, seg_end - cursor, first))
        first, cursor = False, seg_end
        year, month = (year + 1, 1) if month == 12 else (year, month + 1)
    return tuple(slices)


def _price_month_slice(
    year: int,
    month: int,
    duration_us: int,
    is_start_month: bool,
    rate: int | None,
    start_fee: int | None,
) -> MonthCharge:
    if rate is None:
        return MonthCharge(year, month, duration_us, None, None, None)
    time_charge = ceil_time_charge_micros(duration_us, rate)
    fixed = (start_fee or 0) if is_start_month else 0
    return MonthCharge(year, month, duration_us, time_charge, fixed, time_charge + fixed)


def _price_interval(
    start_us: int, end_us: int, rate: int | None, start_fee: int | None
) -> tuple[tuple[MonthCharge, ...], int | None]:
    charges = tuple(
        _price_month_slice(sl.year, sl.month, sl.duration_us, sl.is_start_month, rate, start_fee)
        for sl in split_interval_by_utc_month(start_us, end_us)
    )
    return charges, (None if rate is None else sum(c.total_usd_micros or 0 for c in charges))


def _quote_priced(
    profile_id: str,
    start: datetime,
    duration_seconds: int,
    rate: int | None,
    start_fee: int | None,
) -> LeaseQuote:
    start_us = dt_to_us(start)
    duration_us = max(0, int(duration_seconds)) * US_PER_SECOND
    norm_start = None if rate is None else (start_fee or 0)
    months, total_usd = _price_interval(start_us, start_us + duration_us, rate, norm_start)
    return LeaseQuote(profile_id, duration_us, rate, norm_start, total_usd, months)


def quote_interval(profile: OverflowProfile, start: datetime, duration_seconds: int) -> LeaseQuote:
    """Compute the exact per-month time and USD quote for a reservation interval."""
    return _quote_priced(
        profile.id,
        start,
        duration_seconds,
        profile.usd_per_hour_micros,
        profile.usd_per_start_micros,
    )


def quote_timeout(profile: OverflowProfile, start: datetime, timeout_seconds: int) -> LeaseQuote:
    """Compute the exact quote for a run timeout including setup and cleanup grace."""
    return quote_interval(profile, start, lifetime(timeout_seconds))


# ---- Durable admin pause/resume state ----


def get_overflow_pauses(conn: sqlite3.Connection) -> tuple[bool, frozenset[str]]:
    """Return (global_paused, paused_profile_ids) from the durable pause table."""
    scopes = {str(r[0]) for r in conn.execute("SELECT scope FROM overflow_pauses WHERE paused = 1")}
    global_paused = GLOBAL_PAUSE_SCOPE in scopes
    scopes.discard(GLOBAL_PAUSE_SCOPE)
    return global_paused, frozenset(scopes)


def is_overflow_paused(conn: sqlite3.Connection, profile_id: str | None = None) -> bool:
    global_paused, paused_profiles = get_overflow_pauses(conn)
    return global_paused if profile_id is None else (global_paused or profile_id in paused_profiles)


def set_overflow_paused(
    conn: sqlite3.Connection,
    *,
    paused: bool,
    profile_id: str | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Persistently pause or resume all overflow or one profile without changing caps."""
    if profile_id is None:
        scope = GLOBAL_PAUSE_SCOPE
    else:
        if not PROFILE_ID_RE.fullmatch(profile_id):
            raise ValueError("Invalid overflow profile ID") from None
        scope = profile_id
    now_iso = (to_utc(now) if now is not None else datetime.now(UTC)).strftime(
        "%Y-%m-%dT%H:%M:%S.%fZ"
    )
    conn.execute(
        """
        INSERT INTO overflow_pauses (scope, paused, updated_at)
        VALUES (?, ?, ?)
        ON CONFLICT(scope) DO UPDATE SET paused = excluded.paused, updated_at = excluded.updated_at
        """,
        (scope, 1 if paused else 0, now_iso),
    )
    return {"scope": scope, "profile_id": profile_id, "paused": bool(paused), "updated_at": now_iso}


# ---- Unified lease evaluation, indexed monthly ledger and capacity ----

LeaseState = Literal["held", "pending", "settled", "released"]


class _ResolvedLease(NamedTuple):
    profile_id: str
    machine: str | None
    state: LeaseState
    started: float
    requested: float | None
    reserved_until: float
    finished: float | None
    eff_start_us: int
    eff_end_us: int
    reserved_end_us: int
    rate: int | None
    start_fee: int | None
    finished_inferred: bool = False


def _resolve_lease(row: Mapping[str, Any], now_us: int | None) -> _ResolvedLease:
    """Resolve one overflow_leases row using the single canonical microsecond path."""
    profile_id = str(row["profile_id"]) if row["profile_id"] is not None else LEGACY_PROFILE_ID
    machine = str(row["machine"]) if row["machine"] is not None else None
    started = float(row["started"])
    requested = float(row["requested"]) if row["requested"] is not None else None
    reserved_until = float(row["reserved_until"])
    finished = float(row["finished"]) if row["finished"] is not None else None
    raw_last_seen = row["last_seen"] if "last_seen" in row.keys() else None
    last_seen = float(raw_last_seen) if raw_last_seen is not None else None
    raw_inferred = row["finished_inferred"] if "finished_inferred" in row.keys() else 0
    rate = int(row["usd_per_hour_micros"]) if row["usd_per_hour_micros"] is not None else None
    start_fee = None if rate is None else int(row["usd_per_start_micros"] or 0)

    if finished is not None and requested is None and machine is None:
        s_us = ts_to_us(started)
        return _ResolvedLease(
            profile_id,
            None,
            "released",
            started,
            None,
            reserved_until,
            finished,
            s_us,
            s_us,
            s_us,
            rate,
            start_fee,
            False,
        )

    eff_start_us = ts_to_us(requested if requested is not None else started)
    reserved_end_us = ts_to_us(reserved_until)
    if finished is not None:
        state: LeaseState = "settled"
        eff_end_us = max(eff_start_us, ts_to_us(finished))
        finished_inferred = bool(raw_inferred)
    else:
        state = "pending" if requested is not None else "held"
        eff_end_us = reserved_end_us
        if last_seen is not None:
            eff_end_us = max(eff_end_us, ts_to_us(last_seen))
        if (
            (machine is not None or last_seen is not None)
            and now_us is not None
            and now_us > eff_end_us
        ):
            eff_end_us = now_us
        eff_end_us = max(eff_start_us, eff_end_us)
        finished_inferred = False
    return _ResolvedLease(
        profile_id,
        machine,
        state,
        started,
        requested,
        reserved_until,
        finished,
        eff_start_us,
        eff_end_us,
        reserved_end_us,
        rate,
        start_fee,
        finished_inferred,
    )


@dataclass(frozen=True)
class UsageTotals:
    settled_us: int = 0
    held_us: int = 0
    settled_usd_micros: int = 0
    held_usd_micros: int = 0
    settled_unknown_leases: int = 0
    held_unknown_leases: int = 0
    settled_unknown_us: int = 0
    held_unknown_us: int = 0
    pending_requested_leases: int = 0

    @property
    def total_us(self) -> int:
        return self.settled_us + self.held_us

    @property
    def total_usd_micros(self) -> int:
        return self.settled_usd_micros + self.held_usd_micros

    @property
    def unknown_leases(self) -> int:
        return self.settled_unknown_leases + self.held_unknown_leases

    @property
    def unknown_us(self) -> int:
        return self.settled_unknown_us + self.held_unknown_us


_EMPTY_USAGE = UsageTotals()


@dataclass(slots=True)
class _UsageAcc:
    settled_us: int = 0
    held_us: int = 0
    settled_usd_micros: int = 0
    held_usd_micros: int = 0
    settled_unknown_leases: int = 0
    held_unknown_leases: int = 0
    settled_unknown_us: int = 0
    held_unknown_us: int = 0
    pending_requested_leases: int = 0

    def add(self, is_settled: bool, is_requested: bool, dur_us: int, usd: int | None) -> None:
        if is_settled:
            self.settled_us += dur_us
            if usd is None:
                self.settled_unknown_leases += 1
                self.settled_unknown_us += dur_us
            else:
                self.settled_usd_micros += usd
        else:
            self.held_us += dur_us
            if is_requested:
                self.pending_requested_leases += 1
            if usd is None:
                self.held_unknown_leases += 1
                self.held_unknown_us += dur_us
            else:
                self.held_usd_micros += usd

    def to_totals(self) -> UsageTotals:
        return UsageTotals(
            settled_us=self.settled_us,
            held_us=self.held_us,
            settled_usd_micros=self.settled_usd_micros,
            held_usd_micros=self.held_usd_micros,
            settled_unknown_leases=self.settled_unknown_leases,
            held_unknown_leases=self.held_unknown_leases,
            settled_unknown_us=self.settled_unknown_us,
            held_unknown_us=self.held_unknown_us,
            pending_requested_leases=self.pending_requested_leases,
        )

    def to_month_ledger(
        self, year: int, month: int, by_profile: Mapping[str, UsageTotals]
    ) -> MonthLedger:
        return MonthLedger(
            settled_us=self.settled_us,
            held_us=self.held_us,
            settled_usd_micros=self.settled_usd_micros,
            held_usd_micros=self.held_usd_micros,
            settled_unknown_leases=self.settled_unknown_leases,
            held_unknown_leases=self.held_unknown_leases,
            settled_unknown_us=self.settled_unknown_us,
            held_unknown_us=self.held_unknown_us,
            pending_requested_leases=self.pending_requested_leases,
            year=year,
            month=month,
            by_profile=by_profile,
        )


@dataclass(frozen=True)
class MonthLedger(UsageTotals):
    year: int = 0
    month: int = 0
    by_profile: Mapping[str, UsageTotals] = field(default_factory=dict)

    def for_profile(self, profile_id: str) -> UsageTotals:
        return self.by_profile.get(profile_id, _EMPTY_USAGE)


_MONTH_CANDIDATES_SQL = """
WITH candidate_ids AS (
    SELECT rowid FROM overflow_leases
    WHERE COALESCE(finished, reserved_until) >= :m_start_bound
    UNION ALL
    SELECT rowid FROM overflow_leases
    WHERE finished IS NULL
      AND reserved_until < :m_start_bound
      AND (
          (machine IS NOT NULL AND :now_s > :m_start_bound)
          OR (last_seen IS NOT NULL AND last_seen >= :m_start_bound)
      )
)
SELECT ol.profile_id, ol.machine, ol.requested, ol.started, ol.reserved_until,
       ol.finished, ol.usd_per_hour_micros, ol.usd_per_start_micros, ol.last_seen
FROM candidate_ids c
JOIN overflow_leases ol ON ol.rowid = c.rowid
WHERE COALESCE(ol.requested, ol.started) < :m_end_s
  AND (ol.finished IS NULL OR ol.requested IS NOT NULL OR ol.machine IS NOT NULL)
  AND (:exclude_run_id IS NULL OR ol.run_id != :exclude_run_id)
"""


def query_month_ledger(
    conn: sqlite3.Connection,
    year: int,
    month: int,
    now: datetime,
    *,
    exclude_run_id: str | None = None,
) -> MonthLedger:
    """Aggregate one UTC calendar month using indexed candidate lookup and exact Python math."""
    m_start_dt, m_end_dt = utc_month_bounds_ym(year, month)
    m_start_us, m_end_us = dt_to_us(m_start_dt), dt_to_us(m_end_dt)
    now_utc = to_utc(now)
    now_us = dt_to_us(now_utc)
    # Pad the indexed lower bound by 1 s so sub-microsecond floats rounding onto m_start_us match.
    rows = conn.execute(
        _MONTH_CANDIDATES_SQL,
        {
            "m_start_bound": m_start_dt.timestamp() - 1.0,
            "m_end_s": m_end_dt.timestamp(),
            "now_s": now_utc.timestamp(),
            "exclude_run_id": exclude_run_id,
        },
    ).fetchall()

    total_acc = _UsageAcc()
    by_profile_acc: dict[str, _UsageAcc] = {}
    for row in rows:
        ev = _resolve_lease(row, now_us)
        if ev.state == "released":
            continue
        starts_in_month = m_start_us <= ev.eff_start_us < m_end_us
        dur_us = max(0, min(ev.eff_end_us, m_end_us) - max(ev.eff_start_us, m_start_us))
        if dur_us == 0 and not starts_in_month:
            continue
        charge = _price_month_slice(year, month, dur_us, starts_in_month, ev.rate, ev.start_fee)
        p_acc = by_profile_acc.setdefault(ev.profile_id, _UsageAcc())
        for bucket in (total_acc, p_acc):
            bucket.add(
                ev.state == "settled",
                ev.requested is not None,
                charge.duration_us,
                charge.total_usd_micros,
            )
    return total_acc.to_month_ledger(
        year=year,
        month=month,
        by_profile={pid: acc.to_totals() for pid, acc in by_profile_acc.items()},
    )


def query_active_machines(
    conn: sqlite3.Connection, now: datetime, *, exclude_run_id: str | None = None
) -> tuple[int, dict[str, int]]:
    """Count open leases holding active machine capacity, globally and per profile."""
    rows = conn.execute(
        """
        SELECT profile_id, COUNT(*) AS cnt
        FROM overflow_leases
        WHERE finished IS NULL
          AND (reserved_until > ? OR machine IS NOT NULL OR last_seen IS NOT NULL)
          AND (? IS NULL OR run_id != ?)
        GROUP BY profile_id
        """,
        (to_utc(now).timestamp(), exclude_run_id, exclude_run_id),
    ).fetchall()
    by_profile = {str(r["profile_id"]): int(r["cnt"]) for r in rows}
    return sum(by_profile.values()), by_profile


def query_absent_profile_open_leases(
    conn: sqlite3.Connection, configured_profile_ids: Collection[str]
) -> list[tuple[str, int]]:
    """Return sorted (profile_id, count) for unresolved open billable leases on absent profiles."""
    configured = set(configured_profile_ids)
    rows = conn.execute(
        """
        SELECT profile_id, COUNT(*) AS cnt
        FROM overflow_leases
        WHERE finished IS NULL
          AND (requested IS NOT NULL OR machine IS NOT NULL)
        GROUP BY profile_id
        ORDER BY profile_id ASC
        """
    ).fetchall()
    return [
        (str(r["profile_id"]), int(r["cnt"]))
        for r in rows
        if str(r["profile_id"]) not in configured
    ]


@dataclass(frozen=True)
class Capacity:
    machines: int
    seconds: float

    def fits(self, timeout: int) -> bool:
        return self.machines > 0 and self.seconds >= lifetime(timeout)


def available(conn: sqlite3.Connection, cfg: Overflow, now: datetime) -> Capacity:
    """Return global machine and current-month time headroom for compatibility."""
    now_utc = to_utc(now)
    global_paused, paused_profiles = get_overflow_pauses(conn)
    if global_paused:
        return Capacity(0, 0.0)
    total_active, active_by_profile = query_active_machines(conn, now_utc)
    if cfg.max_machines is not None:
        machines = max(0, cfg.max_machines - total_active)
    else:
        machines = sum(
            max(0, int(p.max_machines or 0) - active_by_profile.get(p.id, 0))
            for p in cfg.effective_profiles
            if p.id not in paused_profiles
        )
    if cfg.max_hours_us is None:
        return Capacity(machines, math.inf)
    ledger = query_month_ledger(conn, now_utc.year, now_utc.month, now_utc)
    return Capacity(machines, (cfg.max_hours_us - ledger.total_us) / US_PER_SECOND)


def reserve(
    conn: sqlite3.Connection,
    run_id: str,
    now: datetime,
    timeout: int,
    *,
    profile: OverflowProfile | None = None,
) -> None:
    """Insert the single durable lease row with frozen rate snapshot for a claimed run."""
    start = to_utc(now).timestamp()
    if profile is None:
        profile_id = LEGACY_PROFILE_ID
        rate = None
        start_fee = None
    else:
        profile_id = profile.id
        rate = profile.usd_per_hour_micros
        start_fee = None if rate is None else (profile.usd_per_start_micros or 0)
    conn.execute(
        """
        INSERT INTO overflow_leases(
            run_id, started, reserved_until, profile_id,
            timeout_seconds, usd_per_hour_micros, usd_per_start_micros
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (run_id, start, start + lifetime(timeout), profile_id, int(timeout), rate, start_fee),
    )


# ---- Atomic admission context, begin revalidation and reassignment ----


BudgetScope = Literal["global", "profile"]
BudgetBlockKind = Literal[
    "hours_exhausted",
    "hours_insufficient",
    "usd_unknown",
    "usd_exhausted",
    "usd_insufficient",
]
SlotBlockReason = Literal[
    "global_paused",
    "profile_paused",
    "global_machines_full",
    "profile_machines_full",
]
ScopeBudgetBlockReason = Literal[
    "global_hours_exhausted",
    "global_hours_insufficient",
    "global_usd_unknown",
    "global_usd_exhausted",
    "global_usd_insufficient",
    "profile_hours_exhausted",
    "profile_hours_insufficient",
    "profile_usd_unknown",
    "profile_usd_exhausted",
    "profile_usd_insufficient",
]
InternalBudgetBlockReason = ScopeBudgetBlockReason | Literal["no_quote"]

_SCOPE_BUDGET_REASONS: dict[tuple[BudgetScope, BudgetBlockKind], ScopeBudgetBlockReason] = {
    ("global", "hours_exhausted"): "global_hours_exhausted",
    ("global", "hours_insufficient"): "global_hours_insufficient",
    ("global", "usd_unknown"): "global_usd_unknown",
    ("global", "usd_exhausted"): "global_usd_exhausted",
    ("global", "usd_insufficient"): "global_usd_insufficient",
    ("profile", "hours_exhausted"): "profile_hours_exhausted",
    ("profile", "hours_insufficient"): "profile_hours_insufficient",
    ("profile", "usd_unknown"): "profile_usd_unknown",
    ("profile", "usd_exhausted"): "profile_usd_exhausted",
    ("profile", "usd_insufficient"): "profile_usd_insufficient",
}


def _to_block_reason(
    reason: InternalBudgetBlockReason | None,
    *,
    unpriced_fallback: Literal["global_usd_unknown", "profile_usd_unknown"],
) -> BlockReason | None:
    if reason is None:
        return None
    if reason == "no_quote":
        return unpriced_fallback
    return reason


@dataclass(frozen=True)
class FitDecision:
    allowed: bool
    reason: str | None = None


def _check_scope_budget(
    scope: BudgetScope,
    usage: UsageTotals,
    max_hours_us: int | None,
    max_usd_micros: int | None,
    *,
    add_us: int = 0,
    add_usd: int | None = 0,
    preflight: bool = False,
    distinguish_insufficient: bool = False,
) -> InternalBudgetBlockReason | None:
    if max_hours_us is not None:
        if max_hours_us == 0 or (
            usage.total_us >= max_hours_us
            and (preflight or usage.total_us + add_us > max_hours_us)
        ):
            return _SCOPE_BUDGET_REASONS[(scope, "hours_exhausted")]
        if not preflight and usage.total_us + add_us > max_hours_us:
            return _SCOPE_BUDGET_REASONS[
                (scope, "hours_insufficient" if distinguish_insufficient else "hours_exhausted")
            ]
    if max_usd_micros is not None:
        if usage.unknown_leases > 0:
            return _SCOPE_BUDGET_REASONS[(scope, "usd_unknown")]
        if not preflight and add_usd is None:
            return "no_quote"
        # A reached cap pauses the whole scope, even when revalidating a
        # zero-cost profile after another reservation used the last dollar.
        if usage.total_usd_micros >= max_usd_micros:
            return _SCOPE_BUDGET_REASONS[(scope, "usd_exhausted")]
        if not preflight and usage.total_usd_micros + (add_usd or 0) > max_usd_micros:
            return _SCOPE_BUDGET_REASONS[
                (scope, "usd_insufficient" if distinguish_insufficient else "usd_exhausted")
            ]
    return None


class AdmissionContext:
    """Per-transaction cached budget state so claim loops never rescan history."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        cfg: Overflow,
        now: datetime,
        *,
        exclude_run_id: str | None = None,
    ) -> None:
        self.conn = conn
        self.cfg = cfg
        self.now = to_utc(now)
        self.exclude_run_id = exclude_run_id
        self.global_paused, self.paused_profiles = get_overflow_pauses(conn)
        self.global_active, self.active_by_profile = query_active_machines(
            conn, self.now, exclude_run_id=exclude_run_id
        )
        self._months: dict[tuple[int, int], MonthLedger] = {}
        self._min_slices: tuple[MonthSlice, ...] | None = None

    def month_ledger(self, year: int, month: int) -> MonthLedger:
        key = (year, month)
        if key not in self._months:
            self._months[key] = query_month_ledger(
                self.conn, year, month, self.now, exclude_run_id=self.exclude_run_id
            )
        return self._months[key]

    def min_slices(self) -> tuple[MonthSlice, ...]:
        if self._min_slices is None:
            start_us = dt_to_us(self.now)
            self._min_slices = split_interval_by_utc_month(
                start_us, start_us + MIN_OVERFLOW_RESERVATION_SECONDS * US_PER_SECOND
            )
        return self._min_slices

    def min_quote(self, profile: OverflowProfile) -> LeaseQuote:
        rate = profile.usd_per_hour_micros
        norm_start = None if rate is None else (profile.usd_per_start_micros or 0)
        charges = tuple(
            _price_month_slice(
                sl.year, sl.month, sl.duration_us, sl.is_start_month, rate, norm_start
            )
            for sl in self.min_slices()
        )
        total_usd = None if rate is None else sum(c.total_usd_micros or 0 for c in charges)
        return LeaseQuote(
            profile.id,
            MIN_OVERFLOW_RESERVATION_SECONDS * US_PER_SECOND,
            rate,
            norm_start,
            total_usd,
            charges,
        )

    def _slot_block(self, profile: OverflowProfile | None = None) -> SlotBlockReason | None:
        if self.global_paused:
            return "global_paused"
        if profile is not None and profile.id in self.paused_profiles:
            return "profile_paused"
        if self.cfg.max_machines is not None and self.global_active >= self.cfg.max_machines:
            return "global_machines_full"
        if (
            profile is not None
            and profile.max_machines is not None
            and self.active_by_profile.get(profile.id, 0) >= profile.max_machines
        ):
            return "profile_machines_full"
        return None

    def _budget_block(
        self,
        ledger: MonthLedger,
        profile: OverflowProfile | None = None,
        *,
        add_us: int = 0,
        add_usd: int | None = 0,
        preflight: bool = False,
        distinguish_insufficient: bool = False,
    ) -> InternalBudgetBlockReason | None:
        block = _check_scope_budget(
            "global",
            ledger,
            self.cfg.max_hours_us,
            self.cfg.max_usd_micros,
            add_us=add_us,
            add_usd=add_usd,
            preflight=preflight,
            distinguish_insufficient=distinguish_insufficient,
        )
        if block is not None or profile is None:
            return block
        return _check_scope_budget(
            "profile",
            ledger.for_profile(profile.id),
            profile.max_hours_us,
            profile.max_usd_micros,
            add_us=add_us,
            add_usd=add_usd,
            preflight=preflight,
            distinguish_insufficient=distinguish_insufficient,
        )

    def global_preflight_block(self) -> str | None:
        """Fast transaction-level check before scanning queued runs."""
        return self._slot_block() or self._budget_block(
            self.month_ledger(self.now.year, self.now.month), preflight=True
        )

    def profile_preflight_block(self, profile: OverflowProfile) -> str | None:
        if not profile.repos:
            return "profile_no_repos"
        return self._slot_block(profile) or self._budget_block(
            self.month_ledger(self.now.year, self.now.month), profile, preflight=True
        )

    def global_min_block(self) -> BlockReason | None:
        """Check server-wide limits that block every profile for a minimum reservation."""
        slot_block = self._slot_block()
        if slot_block is not None:
            return slot_block
        slices = self.min_slices()
        for sl in slices:
            hard = _to_block_reason(
                _check_scope_budget(
                    "global",
                    self.month_ledger(sl.year, sl.month),
                    self.cfg.max_hours_us,
                    self.cfg.max_usd_micros,
                    preflight=True,
                ),
                unpriced_fallback="global_usd_unknown",
            )
            if hard is not None:
                return hard
        for sl in slices:
            hours_block = _to_block_reason(
                _check_scope_budget(
                    "global",
                    self.month_ledger(sl.year, sl.month),
                    self.cfg.max_hours_us,
                    None,
                    add_us=sl.duration_us,
                    distinguish_insufficient=True,
                ),
                unpriced_fallback="global_usd_unknown",
            )
            if hours_block is not None:
                return hours_block
        return None

    def profile_min_block(
        self, profile: OverflowProfile, *, global_block: BlockReason | None = None
    ) -> BlockReason | None:
        """Check whether one profile can admit a minimum reservation under current limits."""
        g_block = global_block if global_block is not None else self.global_min_block()
        if g_block is not None:
            return g_block
        if profile.id in self.paused_profiles:
            return "profile_paused"
        if not profile.repos:
            return "profile_no_repos"
        if (
            profile.max_machines is not None
            and self.active_by_profile.get(profile.id, 0) >= profile.max_machines
        ):
            return "profile_machines_full"
        slices = self.min_slices()
        for sl in slices:
            hard = _to_block_reason(
                _check_scope_budget(
                    "profile",
                    self.month_ledger(sl.year, sl.month).for_profile(profile.id),
                    profile.max_hours_us,
                    profile.max_usd_micros,
                    preflight=True,
                ),
                unpriced_fallback="profile_usd_unknown",
            )
            if hard is not None:
                return hard
        quote = self.min_quote(profile)
        fallback_usd: Literal["global_usd_unknown", "profile_usd_unknown"] = (
            "global_usd_unknown"
            if self.cfg.max_usd_micros is not None
            else "profile_usd_unknown"
        )
        for charge in quote.months:
            block = _to_block_reason(
                self._budget_block(
                    self.month_ledger(charge.year, charge.month),
                    profile,
                    add_us=charge.duration_us,
                    add_usd=charge.total_usd_micros,
                    distinguish_insufficient=True,
                ),
                unpriced_fallback=fallback_usd,
            )
            if block is not None:
                return block
        return None

    def check_reservation(
        self,
        profile: OverflowProfile,
        duration_seconds: int,
        *,
        start: datetime | None = None,
        usd_per_hour_micros: int | None = _UNSET,
        usd_per_start_micros: int | None = _UNSET,
        distinguish_insufficient: bool = False,
    ) -> FitDecision:
        """Verify machines, pause state, hours and USD across every affected UTC month."""
        slot_block = self._slot_block(profile)
        if slot_block is not None:
            return FitDecision(False, slot_block)
        rate = profile.usd_per_hour_micros if usd_per_hour_micros is _UNSET else usd_per_hour_micros
        start_fee = (
            profile.usd_per_start_micros if usd_per_start_micros is _UNSET else usd_per_start_micros
        )
        quote = _quote_priced(
            profile.id,
            to_utc(start) if start is not None else self.now,
            duration_seconds,
            rate,
            start_fee,
        )
        for charge in quote.months:
            block = self._budget_block(
                self.month_ledger(charge.year, charge.month),
                profile,
                add_us=charge.duration_us,
                add_usd=charge.total_usd_micros,
                distinguish_insufficient=distinguish_insufficient,
            )
            if block is not None:
                return FitDecision(False, block)
        return FitDecision(True, None)

    def select_profile(
        self,
        *,
        repo_name: str,
        timeout_seconds: int,
        req_ram_mb: int | None,
        req_cpus: float | None,
        candidates: tuple[OverflowProfile, ...] | None = None,
        reservation_seconds: int | None = None,
        distinguish_insufficient: bool = False,
    ) -> tuple[OverflowProfile | None, list[tuple[str, str]]]:
        """Pick the first allowed, sized and affordable profile in priority order."""
        pool = candidates if candidates is not None else self.cfg.effective_profiles
        duration = (
            reservation_seconds if reservation_seconds is not None else lifetime(timeout_seconds)
        )
        reasons: list[tuple[str, str]] = []
        for profile in pool:
            if not profile.allows_repo(repo_name):
                reasons.append((profile.id, "repo_not_allowed"))
                continue
            if not profile.fits_resources(req_ram_mb, req_cpus):
                reasons.append((profile.id, "undersized"))
                continue
            fit = self.check_reservation(
                profile, duration, distinguish_insufficient=distinguish_insufficient
            )
            if fit.allowed:
                return profile, reasons
            reasons.append((profile.id, fit.reason or "blocked"))
        return None, reasons


# Correlated predicate matching a fork PR run or any rerun linked back to one.
# This is defense in depth because rerun_failed.py separately forbids creating new
# fork PR reruns. Recursive UNION follows the complete parent chain and stops cycles
# without a depth cutoff, and INDEXED BY pins idx_github_pr_commits_run even before
# ANALYZE runs.
RUN_IS_FORK_SQL = """EXISTS (
    WITH RECURSIVE chain(rid) AS (
        SELECT COALESCE(r.pr_origin_run_id, r.id)
        UNION
        SELECT parent.rerun_of_run_id
        FROM chain
        JOIN runs parent ON parent.id = chain.rid
        WHERE parent.rerun_of_run_id IS NOT NULL
    )
    SELECT 1
    FROM chain
    JOIN github_pr_commits g INDEXED BY idx_github_pr_commits_run
        ON g.run_id = chain.rid
    WHERE g.is_fork = 1
)"""


def _eligible_policy_row(conn: sqlite3.Connection, run_id: str) -> sqlite3.Row | None:
    row = conn.execute(
        f"""
        SELECT r.status, r.cancel_requested,
               rp.name AS repo_name, rp.git_url, rp.timeout_seconds, rp.allow_overflow,
               rp.job_allowed_networks, rp.runner_build,
               rr.requested_ram_mb, rr.requested_cpus,
               {RUN_IS_FORK_SQL} AS is_fork
        FROM runs r
        JOIN repos rp ON rp.id = r.repo_id
        LEFT JOIN run_resources rr ON rr.run_id = r.id
        WHERE r.id = ?
        """,
        (run_id,),
    ).fetchone()
    if (
        row is None
        or row["status"] != "running"
        or row["cancel_requested"]
        or not row["allow_overflow"]
        or row["job_allowed_networks"] != ""
        or row["runner_build"] != "off"
        or row["is_fork"]
        or origin_has_embedded_credentials(row["git_url"])
    ):
        return None
    return row


def release_unrequested_lease(
    conn: sqlite3.Connection, run_id: str, *, profile_id: str | None = None
) -> bool:
    """Release an unrequested or definitively refused lease to zero billed time and cost."""
    if profile_id is None:
        cur = conn.execute(
            "UPDATE overflow_leases SET requested = NULL, finished = started, finished_inferred = 0 "
            "WHERE run_id = ? AND machine IS NULL AND finished IS NULL",
            (run_id,),
        )
    else:
        cur = conn.execute(
            "UPDATE overflow_leases SET requested = NULL, finished = started, finished_inferred = 0 "
            "WHERE run_id = ? AND profile_id = ? AND machine IS NULL AND finished IS NULL",
            (run_id, profile_id),
        )
    return cur.rowcount == 1


@dataclass(frozen=True)
class BeginDecision:
    allowed: bool
    profile_id: str | None = None
    reserved_until: float | None = None
    reason: str | None = None


def revalidate_and_mark_requested(
    conn: sqlite3.Connection,
    cfg: Overflow,
    run_id: str,
    *,
    now: datetime,
    machine_lifetime_seconds: int,
    expected_profile_id: str | None = None,
) -> BeginDecision:
    """Recheck policy, frozen price and capacity inside a write transaction before create.

    Keeps the claim-time rate immutable and refuses stale claims if configured rates changed.
    """
    if machine_lifetime_seconds < 1:
        return BeginDecision(False, reason="invalid_lifetime")
    lease = conn.execute("SELECT * FROM overflow_leases WHERE run_id = ?", (run_id,)).fetchone()
    if lease is None:
        return BeginDecision(False, reason="lease_missing")
    profile_id = str(lease["profile_id"])
    if expected_profile_id is not None and profile_id != expected_profile_id:
        return BeginDecision(False, profile_id=profile_id, reason="lease_state_changed")
    if (
        lease["finished"] is not None
        or lease["requested"] is not None
        or lease["machine"] is not None
    ):
        return BeginDecision(False, profile_id=profile_id, reason="lease_not_open")

    profile = cfg.profile(profile_id)
    if profile is None:
        return BeginDecision(False, profile_id=profile_id, reason="profile_removed")
    policy_row = _eligible_policy_row(conn, run_id)
    if policy_row is None:
        return BeginDecision(False, profile_id=profile_id, reason="policy_revoked")
    if not profile.allows_repo(str(policy_row["repo_name"])):
        return BeginDecision(False, profile_id=profile_id, reason="repo_not_allowed")
    if not profile.fits_resources(policy_row["requested_ram_mb"], policy_row["requested_cpus"]):
        return BeginDecision(False, profile_id=profile_id, reason="undersized")

    frozen_rate = (
        int(lease["usd_per_hour_micros"]) if lease["usd_per_hour_micros"] is not None else None
    )
    frozen_start = None if frozen_rate is None else int(lease["usd_per_start_micros"] or 0)
    profile_rate = profile.usd_per_hour_micros
    profile_start = None if profile_rate is None else (profile.usd_per_start_micros or 0)
    if (frozen_rate, frozen_start) != (profile_rate, profile_start):
        return BeginDecision(False, profile_id=profile_id, reason="rate_changed")

    now_utc = to_utc(now)
    fit = AdmissionContext(conn, cfg, now_utc, exclude_run_id=run_id).check_reservation(
        profile,
        machine_lifetime_seconds,
        start=now_utc,
        usd_per_hour_micros=frozen_rate,
        usd_per_start_micros=frozen_start,
    )
    if not fit.allowed:
        return BeginDecision(False, profile_id=profile_id, reason=fit.reason)

    now_ts = now_utc.timestamp()
    new_end = now_ts + machine_lifetime_seconds
    cur = conn.execute(
        "UPDATE overflow_leases SET requested = ?, reserved_until = ? "
        "WHERE run_id = ? AND requested IS NULL AND machine IS NULL AND finished IS NULL",
        (now_ts, new_end, run_id),
    )
    if cur.rowcount != 1:
        return BeginDecision(False, profile_id=profile_id, reason="lease_state_changed")
    return BeginDecision(True, profile_id=profile_id, reserved_until=new_end)


@dataclass(frozen=True)
class ReassignDecision:
    reassigned: bool
    profile: OverflowProfile | None = None
    released: bool = False
    reason: str | None = None


def reassign_lease(
    conn: sqlite3.Connection,
    cfg: Overflow,
    run_id: str,
    *,
    now: datetime,
    failed_profile_id: str,
    remaining_timeout_seconds: int | None = None,
    reservation_seconds: int | None = None,
) -> ReassignDecision:
    """Atomically move one definitively refused lease to the next eligible later profile.

    The newly selected profile receives its own fresh quote. If no later profile fits,
    the hold is released to zero.
    """
    lease = conn.execute("SELECT * FROM overflow_leases WHERE run_id = ?", (run_id,)).fetchone()
    if lease is None:
        return ReassignDecision(False, reason="lease_missing")
    if (
        lease["machine"] is not None
        or lease["finished"] is not None
        or str(lease["profile_id"]) != failed_profile_id
    ):
        return ReassignDecision(False, reason="lease_not_reassignable")

    def fail_release(reason: str) -> ReassignDecision:
        return ReassignDecision(
            False, released=release_unrequested_lease(conn, run_id), reason=reason
        )

    profiles = cfg.effective_profiles
    failed_idx = next((i for i, p in enumerate(profiles) if p.id == failed_profile_id), None)
    if failed_idx is None:
        return fail_release("profile_removed")
    later_profiles = profiles[failed_idx + 1 :]
    if not later_profiles:
        return fail_release("no_later_profile")
    policy_row = _eligible_policy_row(conn, run_id)
    if policy_row is None:
        return fail_release("policy_revoked")

    timeout_s = (
        remaining_timeout_seconds
        if remaining_timeout_seconds is not None
        else int(
            lease["timeout_seconds"]
            if lease["timeout_seconds"] is not None
            else policy_row["timeout_seconds"]
        )
    )
    reserve_secs = lifetime(timeout_s) if reservation_seconds is None else int(reservation_seconds)
    if (reservation_seconds is None and timeout_s < 1) or reserve_secs < 1:
        return fail_release(
            "timeout_missing" if reservation_seconds is None else "invalid_reservation"
        )

    now_utc = to_utc(now)
    chosen, reasons = AdmissionContext(conn, cfg, now_utc, exclude_run_id=run_id).select_profile(
        repo_name=str(policy_row["repo_name"]),
        timeout_seconds=max(1, timeout_s),
        req_ram_mb=policy_row["requested_ram_mb"],
        req_cpus=policy_row["requested_cpus"],
        candidates=later_profiles,
        reservation_seconds=reserve_secs,
    )
    if chosen is None:
        return fail_release(reasons[-1][1] if reasons else "no_eligible_profile")

    now_ts = now_utc.timestamp()
    start_fee = None if chosen.usd_per_hour_micros is None else (chosen.usd_per_start_micros or 0)
    cur = conn.execute(
        """
        UPDATE overflow_leases
        SET profile_id = ?, started = ?, requested = NULL, reserved_until = ?,
            finished = NULL, finished_inferred = 0, machine = NULL, last_seen = NULL,
            timeout_seconds = ?, usd_per_hour_micros = ?, usd_per_start_micros = ?
        WHERE run_id = ? AND profile_id = ? AND machine IS NULL AND finished IS NULL
        """,
        (
            chosen.id,
            now_ts,
            now_ts + reserve_secs,
            timeout_s,
            chosen.usd_per_hour_micros,
            start_fee,
            run_id,
            failed_profile_id,
        ),
    )
    if cur.rowcount != 1:
        return ReassignDecision(False, reason="lease_state_changed")
    return ReassignDecision(True, profile=chosen)


# ---- Per-run summary ----


@dataclass(frozen=True)
class RunLeaseSummary:
    run_id: str
    profile_id: str
    machine: str | None
    state: LeaseState
    usage_pending: bool
    started: float
    requested: float | None
    reserved_until: float
    finished: float | None
    duration_us: int
    minutes: float | None
    reserved_minutes: float
    usd_per_hour_micros: int | None
    usd_per_start_micros: int | None
    estimated_usd_micros: int | None
    cost_unknown: bool
    overrun: bool
    months: tuple[MonthCharge, ...]
    finished_inferred: bool = False


def summarize_lease(row: Mapping[str, Any], *, now: datetime | None = None) -> RunLeaseSummary:
    """Summarize one overflow_leases row with exact settled, held, pending or unknown cost."""
    run_id = str(row["run_id"])
    ev = _resolve_lease(row, dt_to_us(now) if now is not None else None)
    if ev.state == "released":
        duration_us, reserved_us, months, total_usd, cost_unknown, overrun = (
            0,
            0,
            (),
            0,
            False,
            False,
        )
    else:
        duration_us = ev.eff_end_us - ev.eff_start_us
        reserved_us = max(0, ev.reserved_end_us - ev.eff_start_us)
        months, total_usd = _price_interval(ev.eff_start_us, ev.eff_end_us, ev.rate, ev.start_fee)
        cost_unknown = ev.rate is None
        overrun = ev.eff_end_us > ev.reserved_end_us
    return RunLeaseSummary(
        run_id=run_id,
        profile_id=ev.profile_id,
        machine=ev.machine,
        state=ev.state,
        usage_pending=(ev.state == "pending"),
        started=ev.started,
        requested=ev.requested,
        reserved_until=ev.reserved_until,
        finished=ev.finished,
        duration_us=duration_us,
        minutes=(duration_us / 60_000_000.0) if ev.state == "settled" else None,
        reserved_minutes=reserved_us / 60_000_000.0,
        usd_per_hour_micros=ev.rate,
        usd_per_start_micros=ev.start_fee,
        estimated_usd_micros=total_usd,
        cost_unknown=cost_unknown,
        overrun=overrun,
        months=months,
        finished_inferred=(ev.state == "settled" and ev.finished_inferred),
    )


def get_run_lease_summary(
    conn: sqlite3.Connection, run_id: str, *, now: datetime | None = None
) -> RunLeaseSummary | None:
    row = conn.execute("SELECT * FROM overflow_leases WHERE run_id = ?", (run_id,)).fetchone()
    return None if row is None else summarize_lease(row, now=now)


# ---- Admin budget snapshots and queue explanations ----

ThresholdState = Literal[
    "unlimited", "ok", "warning_50", "warning_80", "exhausted", "unknown_blocked", "no_quote"
]
BlockReason = Literal[
    "global_paused",
    "global_machines_full",
    "global_hours_exhausted",
    "global_hours_insufficient",
    "global_usd_unknown",
    "global_usd_exhausted",
    "global_usd_insufficient",
    "profile_paused",
    "profile_no_repos",
    "profile_machines_full",
    "profile_hours_exhausted",
    "profile_hours_insufficient",
    "profile_usd_unknown",
    "profile_usd_exhausted",
    "profile_usd_insufficient",
    "all_profiles_blocked",
]


@dataclass(frozen=True)
class BudgetMeter:
    limit: int | None
    settled: int
    held: int
    total: int
    remaining: int | None
    projected_month_end: int | None
    percent_used: float | None
    threshold_state: ThresholdState
    has_unknown_cost: bool = False


@dataclass(frozen=True)
class ProfileBudgetSnapshot:
    id: str
    adapter: str
    priority: int
    cpus: int
    ram_mb: int
    image: str | None
    repos: tuple[str, ...]
    usd_per_hour_micros: int | None
    usd_per_start_micros: int | None
    has_quote: bool
    paused: bool
    effectively_paused: bool
    max_machines: int | None
    active_machines: int
    available_machines: int | None
    has_active_hold: bool
    pending_requested_leases: int
    unknown_cost_leases: int
    unknown_cost_us: int
    hours: BudgetMeter
    usd: BudgetMeter
    can_accept_new: bool
    block_reason: BlockReason | None


@dataclass(frozen=True)
class HistoricalProfileUsage(UsageTotals):
    profile_id: str = ""
    active_machines: int = 0

    @classmethod
    def from_totals(
        cls, profile_id: str, active_machines: int, totals: UsageTotals
    ) -> HistoricalProfileUsage:
        return cls(
            settled_us=totals.settled_us,
            held_us=totals.held_us,
            settled_usd_micros=totals.settled_usd_micros,
            held_usd_micros=totals.held_usd_micros,
            settled_unknown_leases=totals.settled_unknown_leases,
            held_unknown_leases=totals.held_unknown_leases,
            settled_unknown_us=totals.settled_unknown_us,
            held_unknown_us=totals.held_unknown_us,
            pending_requested_leases=totals.pending_requested_leases,
            profile_id=profile_id,
            active_machines=active_machines,
        )

    @property
    def unknown_cost_leases(self) -> int:
        return self.unknown_leases

    @property
    def unknown_cost_us(self) -> int:
        return self.unknown_us


@dataclass(frozen=True)
class OverflowBudgetSnapshot:
    period_start: datetime
    next_reset: datetime
    as_of: datetime
    after_seconds: int
    paused: bool
    max_machines: int | None
    active_machines: int
    available_machines: int | None
    has_active_hold: bool
    pending_requested_leases: int
    unknown_cost_leases: int
    unknown_cost_us: int
    hours: BudgetMeter
    usd: BudgetMeter
    profiles: tuple[ProfileBudgetSnapshot, ...]
    removed_profiles: tuple[HistoricalProfileUsage, ...]
    can_accept_new: bool
    block_reason: BlockReason | None


def _build_meter(
    *,
    limit: int | None,
    settled: int,
    held: int,
    elapsed_us: int,
    period_us: int,
    has_quote: bool = True,
    unknown_leases: int = 0,
    is_usd: bool = False,
) -> BudgetMeter:
    total = settled + held
    has_unknown = is_usd and unknown_leases > 0
    if has_unknown or elapsed_us <= 0 or period_us <= 0:
        projected = None
    elif elapsed_us >= period_us:
        projected = total
    else:
        projected = ((settled * period_us + elapsed_us - 1) // elapsed_us) + held
    if has_unknown and limit is not None:
        return BudgetMeter(limit, settled, held, total, None, None, None, "unknown_blocked", True)
    if limit is None:
        state: ThresholdState = "no_quote" if (is_usd and not has_quote) else "unlimited"
        proj = projected if (not is_usd or has_quote or total > 0) else None
        return BudgetMeter(None, settled, held, total, None, proj, None, state, has_unknown)
    remaining = max(0, limit - total)
    if limit == 0:
        pct, state = 100.0, "exhausted"
    else:
        pct = (total / limit) * 100.0
        state = (
            "exhausted"
            if total >= limit
            else "warning_80"
            if total * 5 >= limit * 4
            else "warning_50"
            if total * 2 >= limit
            else "ok"
        )
    return BudgetMeter(limit, settled, held, total, remaining, projected, pct, state, has_unknown)


def _build_scope_meters(
    usage: UsageTotals,
    *,
    max_hours_us: int | None,
    max_usd_micros: int | None,
    has_quote: bool,
    elapsed_us: int,
    period_us: int,
) -> tuple[BudgetMeter, BudgetMeter]:
    hours = _build_meter(
        limit=max_hours_us,
        settled=usage.settled_us,
        held=usage.held_us,
        elapsed_us=elapsed_us,
        period_us=period_us,
    )
    usd = _build_meter(
        limit=max_usd_micros,
        settled=usage.settled_usd_micros,
        held=usage.held_usd_micros,
        elapsed_us=elapsed_us,
        period_us=period_us,
        has_quote=has_quote,
        unknown_leases=usage.unknown_leases,
        is_usd=True,
    )
    return hours, usd


def budget_snapshot(
    conn: sqlite3.Connection, cfg: Overflow, now: datetime
) -> OverflowBudgetSnapshot:
    """Build the complete current-period budget snapshot for server and each profile."""
    now_utc = to_utc(now)
    period_start, next_reset = utc_month_bounds(now_utc)
    period_start_us, period_end_us = dt_to_us(period_start), dt_to_us(next_reset)
    elapsed_us = max(0, min(dt_to_us(now_utc), period_end_us) - period_start_us)
    period_us = period_end_us - period_start_us

    admission = AdmissionContext(conn, cfg, now_utc)
    global_paused, paused_profiles = admission.global_paused, admission.paused_profiles
    global_active, active_by_profile = admission.global_active, admission.active_by_profile
    ledger = admission.month_ledger(now_utc.year, now_utc.month)
    profiles = cfg.effective_profiles

    global_hours, global_usd = _build_scope_meters(
        ledger,
        max_hours_us=cfg.max_hours_us,
        max_usd_micros=cfg.max_usd_micros,
        has_quote=all(p.has_quote for p in profiles),
        elapsed_us=elapsed_us,
        period_us=period_us,
    )
    global_block = admission.global_min_block()

    profile_snapshots: list[ProfileBudgetSnapshot] = []
    for idx, p in enumerate(profiles, start=1):
        u = ledger.for_profile(p.id)
        p_active = active_by_profile.get(p.id, 0)
        p_paused = p.id in paused_profiles
        p_hours, p_usd = _build_scope_meters(
            u,
            max_hours_us=p.max_hours_us,
            max_usd_micros=p.max_usd_micros,
            has_quote=p.has_quote,
            elapsed_us=elapsed_us,
            period_us=period_us,
        )
        p_block = admission.profile_min_block(p, global_block=global_block)
        profile_snapshots.append(
            ProfileBudgetSnapshot(
                id=p.id,
                adapter=p.adapter,
                priority=idx,
                cpus=p.cpus,
                ram_mb=p.ram_mb,
                image=p.image,
                repos=p.repos,
                usd_per_hour_micros=p.usd_per_hour_micros,
                usd_per_start_micros=(
                    None if p.usd_per_hour_micros is None else (p.usd_per_start_micros or 0)
                ),
                has_quote=p.has_quote,
                paused=p_paused,
                effectively_paused=(global_paused or p_paused),
                max_machines=p.max_machines,
                active_machines=p_active,
                available_machines=(
                    None if p.max_machines is None else max(0, p.max_machines - p_active)
                ),
                has_active_hold=(u.held_us > 0 or p_active > 0 or u.pending_requested_leases > 0),
                pending_requested_leases=u.pending_requested_leases,
                unknown_cost_leases=u.unknown_leases,
                unknown_cost_us=u.unknown_us,
                hours=p_hours,
                usd=p_usd,
                can_accept_new=(p_block is None),
                block_reason=p_block,
            )
        )

    configured_ids = {p.id for p in profiles}
    removed = tuple(
        HistoricalProfileUsage.from_totals(
            pid, active_by_profile.get(pid, 0), ledger.for_profile(pid)
        )
        for pid in sorted((set(ledger.by_profile) | set(active_by_profile)) - configured_ids)
    )
    server_block: BlockReason | None = global_block
    if server_block is None and not any(s.can_accept_new for s in profile_snapshots):
        reasons = {s.block_reason for s in profile_snapshots if s.block_reason is not None}
        if len(profile_snapshots) == 1:
            server_block = profile_snapshots[0].block_reason
        elif len(reasons) == 1 and next(iter(reasons)).startswith("global_"):
            server_block = next(iter(reasons))
        else:
            server_block = "all_profiles_blocked"
    return OverflowBudgetSnapshot(
        period_start=period_start,
        next_reset=next_reset,
        as_of=now_utc,
        after_seconds=cfg.after_seconds,
        paused=global_paused,
        max_machines=cfg.max_machines,
        active_machines=global_active,
        available_machines=(
            None if cfg.max_machines is None else max(0, cfg.max_machines - global_active)
        ),
        has_active_hold=(
            ledger.held_us > 0 or global_active > 0 or ledger.pending_requested_leases > 0
        ),
        pending_requested_leases=ledger.pending_requested_leases,
        unknown_cost_leases=ledger.unknown_leases,
        unknown_cost_us=ledger.unknown_us,
        hours=global_hours,
        usd=global_usd,
        profiles=tuple(profile_snapshots),
        removed_profiles=removed,
        can_accept_new=(server_block is None),
        block_reason=server_block,
    )


QueueBlockReason = Literal[
    "global_paused",
    "global_usd_unknown",
    "global_usd_exhausted",
    "global_usd_insufficient",
    "global_hours_exhausted",
    "global_hours_insufficient",
    "global_machines_full",
    "profile_usd_unknown",
    "profile_usd_insufficient",
    "profile_usd_exhausted",
    "profile_hours_insufficient",
    "profile_hours_exhausted",
    "profile_machines_full",
    "profile_paused",
    "profile_no_repos",
    "undersized",
    "repo_not_allowed",
    "no_quote",
]


_BLOCK_MESSAGES: dict[QueueBlockReason, str] = {
    "global_paused": "Overflow rentals are paused by an administrator",
    "global_usd_unknown": "Server monthly USD budget blocked by unpriced usage in this month",
    "global_usd_exhausted": "Monthly server overflow USD budget reached",
    "global_usd_insufficient": "Run would exceed remaining server monthly overflow USD budget",
    "global_hours_exhausted": "Monthly server overflow machine-hour limit reached",
    "global_hours_insufficient": "Run would exceed remaining server monthly overflow machine-hour limit",
    "global_machines_full": "All overflow machine slots are currently reserved",
    "profile_usd_unknown": "Provider monthly USD budget blocked by unpriced usage in this month",
    "profile_usd_insufficient": "Run would exceed remaining provider monthly overflow USD budget",
    "profile_usd_exhausted": "Monthly provider overflow USD budget reached",
    "profile_hours_insufficient": "Run would exceed remaining provider monthly overflow machine-hour limit",
    "profile_hours_exhausted": "Monthly provider machine-hour limit reached",
    "profile_machines_full": "All eligible overflow provider machine slots are reserved",
    "profile_paused": "All eligible overflow providers are paused",
    "profile_no_repos": "No overflow providers have allowed repositories configured",
    "undersized": "No allowed overflow provider fits this run's CPU or RAM requirement",
    "repo_not_allowed": "No overflow provider is configured to accept this repository",
    "no_quote": "Overflow USD budget requires an hourly price on the provider",
}


def remaining_queue_delay(cfg: Overflow, now: datetime, created_at: datetime) -> int:
    """Seconds until eligibility. A clock rollback cannot re-enable a disabled delay."""
    if cfg.after_seconds == 0:
        return 0
    waited = (to_utc(now) - to_utc(created_at)).total_seconds()
    return max(0, math.ceil(cfg.after_seconds - waited))


def explain_run_overflow_block_detail(
    conn: sqlite3.Connection,
    cfg: Overflow,
    *,
    now: datetime,
    repo_name: str,
    timeout_seconds: int,
    req_ram_mb: int | None = None,
    req_cpus: float | None = None,
    created_at: datetime | None = None,
    admission: AdmissionContext | None = None,
) -> tuple[QueueBlockReason | None, str | None]:
    """Return a structured overflow block code and concise queue reason, or (None, None) if ready."""
    now_utc = to_utc(now)
    if created_at is not None:
        remaining = remaining_queue_delay(cfg, now_utc, created_at)
        if remaining:
            return None, f"Waiting {remaining}s before trying overflow providers"

    ctx = admission if admission is not None else AdmissionContext(conn, cfg, now_utc)
    chosen, reasons = ctx.select_profile(
        repo_name=repo_name,
        timeout_seconds=timeout_seconds,
        req_ram_mb=req_ram_mb,
        req_cpus=req_cpus,
        distinguish_insufficient=True,
    )
    if chosen is not None:
        return None, None
    if not reasons:
        return None, "No overflow providers are configured"
    codes = {code for _, code in reasons}
    for priority_code, message in _BLOCK_MESSAGES.items():
        if priority_code in codes:
            return priority_code, message
    return None, "Waiting for a local runner slot"


def explain_run_overflow_block(
    conn: sqlite3.Connection,
    cfg: Overflow,
    *,
    now: datetime,
    repo_name: str,
    timeout_seconds: int,
    req_ram_mb: int | None = None,
    req_cpus: float | None = None,
    created_at: datetime | None = None,
    admission: AdmissionContext | None = None,
) -> str | None:
    """Return a concise queue reason if overflow cannot currently admit a run, or None if ready."""
    _, message = explain_run_overflow_block_detail(
        conn,
        cfg,
        now=now,
        repo_name=repo_name,
        timeout_seconds=timeout_seconds,
        req_ram_mb=req_ram_mb,
        req_cpus=req_cpus,
        created_at=created_at,
        admission=admission,
    )
    return message


def _slots_fitting(remaining: int, unit_cost: int, upper: int) -> int:
    if remaining <= 0:
        return 0
    if unit_cost <= 0:
        return upper
    return min(upper, remaining // unit_cost)


def _slot_limit_message(reason: str, *, all_profiles: bool = False) -> str:
    if reason in ("global_machines_full", "profile_machines_full"):
        return "Waiting for a reserved overflow machine to be released"
    if reason == "global_hours_exhausted":
        return "The server monthly overflow machine-hour limit has been reached"
    if reason == "profile_hours_exhausted":
        return "The provider monthly overflow machine-hour limit has been reached"
    if reason in ("global_hours_insufficient", "profile_hours_insufficient"):
        return "Too little time left in the monthly overflow budget"
    if reason == "global_usd_insufficient":
        return "Remaining server monthly overflow USD budget is below a minimum reservation"
    if reason == "profile_usd_insufficient":
        return "Remaining provider monthly overflow USD budget is below a minimum reservation"
    if reason == "profile_paused":
        return (
            "All overflow providers are paused"
            if all_profiles
            else "Some overflow providers are paused"
        )
    if reason == "profile_no_repos":
        return (
            "No overflow providers have allowed repositories configured"
            if all_profiles
            else "Some overflow providers have no allowed repositories"
        )
    return _BLOCK_MESSAGES.get(reason, "Waiting for a reserved overflow machine to be released")


_SLOT_REASON_PRIORITY: tuple[str, ...] = (
    "global_usd_unknown",
    "global_usd_exhausted",
    "global_usd_insufficient",
    "global_hours_exhausted",
    "global_hours_insufficient",
    "profile_usd_unknown",
    "profile_usd_exhausted",
    "profile_usd_insufficient",
    "profile_hours_exhausted",
    "profile_hours_insufficient",
    "no_quote",
    "profile_paused",
    "profile_no_repos",
    "profile_machines_full",
)


def _next_budget_stop_reason(
    quote: LeaseQuote,
    admission: AdmissionContext,
    profile: OverflowProfile,
    *,
    allocated: int,
    global_rem_hours: Mapping[tuple[int, int], int] | None,
    global_rem_usd: Mapping[tuple[int, int], int] | None,
) -> str:
    for charge in quote.months:
        ym = (charge.year, charge.month)
        if global_rem_hours is not None and global_rem_hours[ym] < charge.duration_us:
            return (
                "global_hours_exhausted"
                if global_rem_hours[ym] == 0
                else "global_hours_insufficient"
            )
        if global_rem_usd is not None:
            if charge.total_usd_micros is None:
                return "no_quote"
            if global_rem_usd[ym] == 0 or global_rem_usd[ym] < charge.total_usd_micros:
                return (
                    "global_usd_exhausted"
                    if global_rem_usd[ym] == 0
                    else "global_usd_insufficient"
                )
        p_usage = admission.month_ledger(charge.year, charge.month).for_profile(profile.id)
        if profile.max_hours_us is not None:
            p_rem_h = max(0, profile.max_hours_us - p_usage.total_us - allocated * charge.duration_us)
            if p_rem_h < charge.duration_us:
                return "profile_hours_exhausted" if p_rem_h == 0 else "profile_hours_insufficient"
        if profile.max_usd_micros is not None:
            if charge.total_usd_micros is None:
                return "no_quote"
            p_rem_u = max(
                0,
                profile.max_usd_micros
                - p_usage.total_usd_micros
                - allocated * charge.total_usd_micros,
            )
            if p_rem_u == 0 or p_rem_u < charge.total_usd_micros:
                return "profile_usd_exhausted" if p_rem_u == 0 else "profile_usd_insufficient"
    return "profile_machines_full"


def idle_overflow_slots(
    conn: sqlite3.Connection, cfg: Overflow, now: datetime
) -> tuple[int, str]:
    """Count idle overflow slots able to admit a minimum run and explain what limits the rest."""
    slot_limit = cfg.slot_limit
    if slot_limit <= 0:
        return 0, "All overflow machine slots are disabled"
    now_utc = to_utc(now)
    admission = AdmissionContext(conn, cfg, now_utc)
    global_block = admission.global_min_block()
    if global_block is not None:
        return 0, _slot_limit_message(global_block, all_profiles=True)

    slices = admission.min_slices()
    global_rem_machines = (
        slot_limit
        if cfg.max_machines is None
        else min(slot_limit, max(0, cfg.max_machines - admission.global_active))
    )
    global_rem_hours: dict[tuple[int, int], int] | None = (
        None
        if cfg.max_hours_us is None
        else {
            (sl.year, sl.month): max(
                0, cfg.max_hours_us - admission.month_ledger(sl.year, sl.month).total_us
            )
            for sl in slices
        }
    )
    global_rem_usd: dict[tuple[int, int], int] | None = (
        None
        if cfg.max_usd_micros is None
        else {
            (sl.year, sl.month): max(
                0,
                cfg.max_usd_micros
                - admission.month_ledger(sl.year, sl.month).total_usd_micros,
            )
            for sl in slices
        }
    )

    ready = 0
    stop_reasons: set[str] = set()

    for profile in cfg.effective_profiles:
        if global_rem_machines <= 0:
            break
        if profile.id in admission.paused_profiles:
            stop_reasons.add("profile_paused")
            continue
        if not profile.repos:
            stop_reasons.add("profile_no_repos")
            continue

        p_mach = (
            global_rem_machines
            if profile.max_machines is None
            else min(
                global_rem_machines,
                max(0, profile.max_machines - admission.active_by_profile.get(profile.id, 0)),
            )
        )
        if p_mach == 0:
            stop_reasons.add("profile_machines_full")
            continue

        hard_block: str | None = None
        for sl in slices:
            hard_block = _check_scope_budget(
                "profile",
                admission.month_ledger(sl.year, sl.month).for_profile(profile.id),
                profile.max_hours_us,
                profile.max_usd_micros,
                preflight=True,
            )
            if hard_block is not None:
                break
        if hard_block is not None:
            stop_reasons.add(hard_block)
            continue

        quote = admission.min_quote(profile)
        cap = p_mach
        for charge in quote.months:
            ym = (charge.year, charge.month)
            p_usage = admission.month_ledger(charge.year, charge.month).for_profile(profile.id)
            if global_rem_hours is not None:
                cap = _slots_fitting(global_rem_hours[ym], charge.duration_us, cap)
            if global_rem_usd is not None:
                cap = (
                    0
                    if charge.total_usd_micros is None
                    else _slots_fitting(global_rem_usd[ym], charge.total_usd_micros, cap)
                )
            if profile.max_hours_us is not None:
                cap = _slots_fitting(
                    max(0, profile.max_hours_us - p_usage.total_us), charge.duration_us, cap
                )
            if profile.max_usd_micros is not None:
                cap = (
                    0
                    if charge.total_usd_micros is None
                    else _slots_fitting(
                        max(0, profile.max_usd_micros - p_usage.total_usd_micros),
                        charge.total_usd_micros,
                        cap,
                    )
                )

        if cap > 0:
            ready += cap
            global_rem_machines -= cap
            for charge in quote.months:
                ym = (charge.year, charge.month)
                if global_rem_hours is not None:
                    global_rem_hours[ym] -= cap * charge.duration_us
                if global_rem_usd is not None and charge.total_usd_micros is not None:
                    global_rem_usd[ym] -= cap * charge.total_usd_micros

        if global_rem_machines > 0:
            if profile.max_machines is not None and cap == p_mach:
                stop_reasons.add("profile_machines_full")
            else:
                stop_reasons.add(
                    _next_budget_stop_reason(
                        quote,
                        admission,
                        profile,
                        allocated=cap,
                        global_rem_hours=global_rem_hours,
                        global_rem_usd=global_rem_usd,
                    )
                )

    if global_rem_machines == 0:
        return ready, "Waiting for a reserved overflow machine to be released"
    if ready == 0 and stop_reasons == {"profile_paused"}:
        return 0, _slot_limit_message("profile_paused", all_profiles=True)
    if ready == 0 and stop_reasons == {"profile_no_repos"}:
        return 0, _slot_limit_message("profile_no_repos", all_profiles=True)
    for code in _SLOT_REASON_PRIORITY:
        if code in stop_reasons:
            return ready, _slot_limit_message(code, all_profiles=False)
    return ready, "Waiting for a reserved overflow machine to be released"
