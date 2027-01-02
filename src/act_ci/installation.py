"""Installation defaults. Only numeric, reviewed constants cross this boundary.

The identity of a pre-policy database is recorded *before* schema creation.
Opening a database (including a copy during restore) never adopts defaults.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from dataclasses import replace
from typing import TYPE_CHECKING

from act_ci.env import PROFILES, PROTECTED

if TYPE_CHECKING:
    from act_ci.config import Settings
    from act_ci.db import Database

log = logging.getLogger(__name__)
DELAY = "OVERFLOW_AFTER_SECONDS"
DOCKER = "ALLOW_DIND_JOBS"
ATTRS = {
    DELAY: "after_seconds",
    "OVERFLOW_MAX_MACHINES": "max_machines",
    "OVERFLOW_MAX_HOURS": "max_hours",
    DOCKER: "allow_dind_jobs",
    "CONCURRENT_JOBS": "concurrent_jobs",
    "DEFAULT_RUN_RAM_MB": "default_run_ram_mb",
    "DEFAULT_RUN_CPUS": "default_run_cpus",
}
IMPACT = {
    DELAY: "A shorter wait can start paid machines sooner.",
    "OVERFLOW_MAX_MACHINES": "Higher limits allow more simultaneous rentals.",
    "OVERFLOW_MAX_HOURS": "Higher monthly hours can increase rental costs.",
    DOCKER: "Permits trusted workflows to control the job Docker daemon.",
    "CONCURRENT_JOBS": "More jobs per run use more CPU and RAM.",
    "DEFAULT_RUN_RAM_MB": "Default RAM in MiB reserved for each run.",
    "DEFAULT_RUN_CPUS": "Default CPUs reserved for each run.",
}

# Never derive these historic constants from the running build. Both sides
# of the delay change report 0.4.1 and schema 25.
REVISIONS = {
    "7d526e86e6b9de1a02cb9cee3c24e4d36c93c445": 120,
    "442e7e2d5cc93c634c2a2ce84cfaf52166147e9a": 120,
    "bc8cc7b55388c6d0a3b196b4788b6ac03df0f13c": 120,
    "f03e68334607df44e5e373bd1ae3f1850344eb30": 120,
    "6d29f2d066cf01ec502e7d5a2b9d3051e83b82fc": 0,
    "3448b6366cf8a460b57e8faf0bb1400d62349a31": 0,
}
# v1 is frozen for upgrades from before the first baseline. Access remains
# restricted when the old deployment profile is unknown.
V1 = {
    "OVERFLOW_MAX_MACHINES": 2,
    "OVERFLOW_MAX_HOURS": 100.0,
    "CONCURRENT_JOBS": 1,
    "DEFAULT_RUN_RAM_MB": 4096,
    "DEFAULT_RUN_CPUS": 2.0,
}
FORMAT = 1
Number = int | float
Rows = dict[str, tuple[Number, str]]


def current(profile: str) -> dict[str, Number]:
    from act_ci.config import DEFAULT_RUN_CPUS, DEFAULT_RUN_RAM_MB
    from act_ci.overflow_config import (
        DEFAULT_AFTER_SECONDS,
        DEFAULT_MAX_HOURS,
        DEFAULT_MAX_MACHINES,
    )

    return {
        DELAY: DEFAULT_AFTER_SECONDS,
        DOCKER: int(profile == "single"),
        "OVERFLOW_MAX_MACHINES": DEFAULT_MAX_MACHINES,
        "OVERFLOW_MAX_HOURS": DEFAULT_MAX_HOURS,
        "CONCURRENT_JOBS": 1,
        "DEFAULT_RUN_RAM_MB": DEFAULT_RUN_RAM_MB,
        "DEFAULT_RUN_CPUS": DEFAULT_RUN_CPUS,
    }


def generation(conn: sqlite3.Connection) -> str:
    """Called under the migration writer lock, before any schema changes."""
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not tables:
        return "new"
    if "schema_migrations" in tables:
        version = conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0]
        if (
            version
            and version < 24
            and "repos" in tables
            and not any(
                row[1] == "allow_overflow" for row in conn.execute("PRAGMA table_info(repos)")
            )
        ):
            return "pre-overflow"
    return "unknown"


def migrate(conn: sqlite3.Connection) -> None:
    with conn:
        conn.execute("BEGIN IMMEDIATE")
        if conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='installation_defaults'"
        ).fetchone():
            return
        prior = generation(conn)
        conn.execute("""CREATE TABLE installation_defaults (
            id INTEGER PRIMARY KEY CHECK(id=1), generation TEXT NOT NULL,
            format INTEGER NOT NULL, entries TEXT NOT NULL
        )""")
        conn.execute("INSERT INTO installation_defaults VALUES(1, ?, ?, '{}')", (prior, FORMAT))


class UnsupportedDefault(ValueError):
    """Only contain the allowlisted setting name, never operator inputs."""

    def __init__(self, key: str):
        super().__init__(
            f"Unsupported KONRO_{key}. With the server stopped, run konro defaults adopt {key}."
        )


def _validate(key: str, value: Number) -> None:
    import math

    from act_ci.overflow_config import MAX_AFTER_SECONDS, MAX_HOURS, MAX_MACHINES

    if key not in PROTECTED or type(value) not in (int, float):
        raise ValueError("Invalid installation default. Inspect the installation database.")
    limits = {
        DELAY: (0, MAX_AFTER_SECONDS),
        DOCKER: (0, 1),
        "OVERFLOW_MAX_MACHINES": (0, MAX_MACHINES),
        "OVERFLOW_MAX_HOURS": (0, MAX_HOURS),
        "CONCURRENT_JOBS": (1, 2**31 - 1),
        "DEFAULT_RUN_RAM_MB": (64, 2**31 - 1),
        "DEFAULT_RUN_CPUS": (0, 2**31 - 1),
    }
    lo, hi = limits[key]
    if (
        not 0 <= value <= 2**53
        or not math.isfinite(value)
        or not lo <= value <= hi
        or (key == "DEFAULT_RUN_CPUS" and value <= 0)
        or (type(value) is not int and key not in ("OVERFLOW_MAX_HOURS", "DEFAULT_RUN_CPUS"))
    ):
        raise UnsupportedDefault(key)


class InvalidDelay(ValueError):
    """The supplied operator choice is invalid, regardless of the stored value."""


def _check_choice(seconds: int) -> None:
    from act_ci.overflow_config import MAX_AFTER_SECONDS

    if type(seconds) is not int or not 0 <= seconds <= MAX_AFTER_SECONDS:
        raise InvalidDelay(f"Choose a delay between 0 and {MAX_AFTER_SECONDS} seconds.")


def _read(conn: sqlite3.Connection) -> tuple[str, Rows]:
    row = conn.execute(
        "SELECT generation, format, entries FROM installation_defaults WHERE id=1"
    ).fetchone()
    if not row or row[1] != FORMAT or row[0] not in ("new", "pre-overflow", "unknown", "saved"):
        raise ValueError(
            "Unsupported installation defaults. Check the installed version and backup."
        )
    origins = {"common-v1", "restricted", "operator", "introduced-v1"}
    origins.update(
        f"{kind}:{profile}" for profile in PROFILES for kind in ("installed-v1", "adopted-v1")
    )
    origins.update(f"{rev[:7]}:{profile}" for profile in PROFILES for rev in REVISIONS)
    try:
        data = json.loads(row[2])
        if not isinstance(data, dict):
            raise TypeError
        entries: Rows = {}
        for key, pair in data.items():
            if not isinstance(pair, list) or len(pair) != 2 or pair[1] not in origins:
                raise TypeError
            # A support policy can tighten. Keep numeric values readable so an
            # offline administrator can repair them before validating the result.
            if key not in PROTECTED or type(pair[0]) not in (int, float):
                raise TypeError
            entries[key] = (pair[0], pair[1])
    except (TypeError, json.JSONDecodeError):
        raise ValueError("Invalid installation default metadata. Check the backup.") from None
    if row[0] == "saved" and not (set(V1) | {DOCKER}) <= entries.keys():
        raise ValueError("Incomplete installation defaults. Check the backup.")
    return row[0], entries


def _seed(kind: str, rows: Rows, profile: str) -> Rows:
    release = current(profile)
    if kind == "new":
        return {key: (val, f"installed-v1:{profile}") for key, val in release.items()}
    if kind == "saved":
        entries = rows.copy()
    else:
        entries = {key: (val, "common-v1") for key, val in V1.items()}
        entries[DOCKER] = (0, "restricted")
    # Absence of the delay on a v1 installation is a pending decision. A
    # later setting receives its introduction default once, even when masked.
    for key in PROTECTED:
        if key == DELAY and kind != "pre-overflow":
            continue
        entries.setdefault(key, (release[key], "introduced-v1"))
    return entries


def _save(conn: sqlite3.Connection, rows: Rows, action: str, *, web: bool = False) -> None:
    from act_ci.db import utc_now_iso

    conn.execute(
        "UPDATE installation_defaults SET generation='saved', entries=? WHERE id=1",
        (json.dumps(rows, sort_keys=True, allow_nan=False),),
    )
    if action == "defaults.initialize":
        return
    conn.execute(
        """INSERT INTO audit_logs(created_at,source,token_name,role,action,result)
           VALUES(?, 'api', ?, 'admin', ?, 'success')""",
        (utc_now_iso(), "admin-ui" if web else "admin-cli", action),
    )


def resolve(cfg: Settings, entries: Rows) -> Settings:
    """Only omitted fields may change. The provider and its credentials stay in memory."""
    from act_ci.config import validate_scheduler_settings

    # Environment provenance was captured by name, including explicit values
    # equal to the default. Also honor later programmatic changes by embedders.
    overridden = cfg.overridden.union(
        key for key, initial in cfg.loaded_limits if getattr(cfg, ATTRS[key]) != initial
    )
    local, remote = {}, {}
    for key, (value, _) in entries.items():
        _validate(key, value)
        if key in overridden:
            continue
        if key.startswith("OVERFLOW_"):
            remote[ATTRS[key]] = value
        elif key == DOCKER:
            # Switching to a more restrictive deployment never silently grants access.
            local[ATTRS[key]] = bool(value and cfg.deployment_profile == "single")
        else:
            local[ATTRS[key]] = value
    pending = cfg.overflow is not None and DELAY not in entries and DELAY not in cfg.overridden
    overflow = cfg.overflow
    if overflow is not None:
        if pending:
            remote["max_machines"] = 0  # keep provider clients for existing lease cleanup
        overflow = replace(overflow, **remote)
    effective = replace(
        cfg, **local, overflow=overflow, overflow_pending=pending,
        overridden=overridden, loaded_limits=(),
    )
    validate_scheduler_settings(effective)
    return effective


def initialize(db: Database, cfg: Settings) -> Settings:
    """Validate before publishing any selection or starting worker/provider clients."""
    with db.connection(write=True) as conn:
        kind, saved = _read(conn)
        entries = _seed(kind, saved, cfg.deployment_profile)
        effective = resolve(cfg, entries)
        if kind != "saved" or entries != saved:
            _save(conn, entries, "defaults.initialize")
    if effective.overflow_pending and effective.overflow is not None:
        log.warning(
            "Overflow paused: previous delay unknown. Run konro defaults preview and "
            "choose a delay with konro defaults set-delay, or set KONRO_OVERFLOW_AFTER_SECONDS."
        )
    return effective


def _output(cfg: Settings, entries: Rows) -> list[dict]:
    proposed = current(cfg.deployment_profile)
    result = []
    for key in PROTECTED:
        value, origin = entries.get(key, (None, "unknown"))
        target = cfg.overflow if key.startswith("OVERFLOW_") else cfg
        active = getattr(target, ATTRS[key]) if target else None
        if key == DELAY and cfg.overflow_pending:
            active = None
        result.append(
            {
                "name": key,
                "effective": active,
                "saved": value,
                "origin": origin,
                "overridden": key in cfg.overridden,
                "proposed": proposed[key],
                "impact": IMPACT[key],
            }
        )
    return result


def preview(conn: sqlite3.Connection, cfg: Settings, *, live: bool = True) -> list[dict]:
    """The live process keeps its effective values until restart."""
    kind, saved = _read(conn)
    entries = _seed(kind, saved, cfg.deployment_profile)
    return _output(cfg if live else resolve(cfg, entries), entries)


def change(
    conn: sqlite3.Connection,
    cfg: Settings,
    *,
    adopt: tuple[str, ...] = (),
    delay: int | None = None,
    revision: str | None = None,
    profile: str | None = None,
    web: bool = False,
) -> None:
    """One writer transaction for a deliberate decision and its audit entry."""
    if sum((bool(adopt), delay is not None, revision is not None)) != 1:
        raise ValueError("Choose exactly one defaults operation.")
    kind, saved = _read(conn)
    entries = _seed(kind, saved, cfg.deployment_profile)
    if revision is not None:
        if revision not in REVISIONS or profile not in PROFILES:
            raise ValueError(
                "Unknown previous revision or deployment profile. Choose the delay explicitly."
            )
        source = f"{revision[:7]}:{profile}"
        if DELAY in entries and entries[DELAY][1] != source:
            raise ValueError("This installation already has a baseline. Use adopt or set-delay.")
        entries[DELAY] = (REVISIONS[revision], source)
        if entries[DOCKER][1] == "restricted":
            entries[DOCKER] = (int(profile == "single"), source)
        action = "defaults.import." + source
    elif delay is not None:
        _check_choice(delay)
        entries[DELAY] = (delay, "operator")
        action = f"defaults.set-delay.{delay}"
    else:
        if len(set(adopt)) != len(adopt) or not set(adopt) <= set(PROTECTED):
            raise ValueError("Select distinct protected setting names from the preview.")
        for key in adopt:
            value = current(cfg.deployment_profile)[key]
            if key not in entries or entries[key][0] != value:
                entries[key] = (value, f"adopted-v1:{cfg.deployment_profile}")
        action = "defaults.adopt." + ",".join(sorted(adopt))
    resolve(cfg, entries)
    if kind != "saved" or entries != saved:
        _save(conn, entries, action, web=web)


def cli(argv: list[str]) -> int:
    """Local administrator interface. Preview never opens a writable database."""
    import argparse
    import sys

    from act_ci.backup import BackupError, _exclusive_data_dir_lock
    from act_ci.config import load_settings
    from act_ci.db import Database

    parser = argparse.ArgumentParser(prog="konro defaults")
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("preview", help="Print settings and their origins without saving.")
    select = sub.add_parser("adopt", help="Use this release's defaults after restart.")
    select.add_argument("names", metavar="NAME", nargs="+")
    choose = sub.add_parser("set-delay", help="Record a previous or chosen overflow delay.")
    choose.add_argument("seconds", type=int)
    for operation in ("check", "import"):
        prior = sub.add_parser(
            operation, help="Check or import defaults from a known prior deployment."
        )
        prior.add_argument("--revision", required=True)
        prior.add_argument("--profile", required=True, choices=PROFILES)
    args = parser.parse_args(argv)
    try:
        if args.command in ("check", "import"):
            rev = args.revision
            if rev not in REVISIONS:
                raise ValueError(
                    "Unrecognized revision. Choose set-delay or pass a known full revision."
                )
            if args.command == "check":
                values = {**V1, DOCKER: int(args.profile == "single"), DELAY: REVISIONS[rev]}
                print(
                    json.dumps(
                        {"revision": rev, "profile": args.profile, "defaults": values}, indent=2
                    )
                )
                return 0
        # Reject malformed CLI input before opening an old database for migration.
        if args.command == "set-delay":
            _check_choice(args.seconds)
        if args.command == "adopt" and (
            len(set(args.names)) != len(args.names) or not set(args.names) <= set(PROTECTED)
        ):
            raise ValueError("Invalid selection")
        cfg = load_settings()
        if args.command == "preview":
            if not cfg.db_path.exists():
                entries = _seed("new", {}, cfg.deployment_profile)
                result = _output(resolve(cfg, entries), entries)
            else:
                from contextlib import closing

                with closing(sqlite3.connect(cfg.db_path.as_uri() + "?mode=ro", uri=True)) as conn:
                    conn.execute("BEGIN")
                    if conn.execute(
                        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='installation_defaults'"
                    ).fetchone():
                        result = preview(conn, cfg, live=False)
                    else:
                        entries = _seed(generation(conn), {}, cfg.deployment_profile)
                        result = _output(resolve(cfg, entries), entries)
        else:
            if not cfg.db_path.is_file():
                raise ValueError(
                    "No installation found. Check KONRO_DATA_DIR before changing defaults."
                )
            with _exclusive_data_dir_lock(cfg.data_dir):
                db = Database(cfg.db_path)
                with db.connection(write=True) as conn:
                    if args.command == "adopt":
                        change(conn, cfg, adopt=tuple(args.names))
                    elif args.command == "set-delay":
                        change(conn, cfg, delay=args.seconds)
                    else:
                        change(conn, cfg, revision=args.revision, profile=args.profile)
                    result = preview(conn, cfg, live=False)
        print(json.dumps(result, indent=2))
        return 0
    except (OSError, sqlite3.Error, ValueError, RuntimeError, BackupError) as exc:
        # Never reproduce configuration inputs or provider diagnostics.
        if isinstance(exc, (UnsupportedDefault, InvalidDelay)):
            print(exc, file=sys.stderr)
        elif isinstance(exc, BackupError):
            print(
                "Stop Konro before changing defaults. The data folder is locked.", file=sys.stderr
            )
        else:
            print(
                "Cannot resolve installation defaults. Check the revision, setting names, "
                "values and data folder. Use a known revision or set-delay SECONDS.",
                file=sys.stderr,
            )
        return 1
