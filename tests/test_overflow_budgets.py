"""Unit, migration, boundary and real SQLite concurrency tests for overflow budgets."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

from act_ci.db import Database
from act_ci.overflow_budget import (
    _MONTH_CANDIDATES_SQL,
    RUN_IS_FORK_SQL,
    SCHEMA,
    AdmissionContext,
    available,
    budget_snapshot,
    explain_run_overflow_block,
    get_run_lease_summary,
    idle_overflow_slots,
    migrate_overflow_budgets,
    query_active_machines,
    query_month_ledger,
    quote_timeout,
    reassign_lease,
    release_unrequested_lease,
    reserve,
    revalidate_and_mark_requested,
    set_overflow_paused,
    summarize_lease,
)
from act_ci.overflow_config import (
    LEGACY_PROFILE_ID,
    Overflow,
    OverflowProfile,
    parse_usd_micros,
)
from tests.test_schema_upgrade import _schema

SECRET_MARKER = "SYNTHETIC_SECRET_MARKER_9f8a7b6c"


def _clear_overflow_env(monkeypatch: pytest.MonkeyPatch) -> None:
    import os

    for key in list(os.environ):
        if key.startswith(("KONRO_OVERFLOW_", "ACT_CI_OVERFLOW_")):
            monkeypatch.delenv(key, raising=False)


def _assert_error_is_safe(exc_info: pytest.ExceptionInfo[ValueError], *forbidden: str) -> None:
    exc = exc_info.value
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True or exc.__context__ is None
    text = f"{exc} {repr(exc)}"
    for marker in forbidden:
        assert marker not in text


def _make_repo(
    db: Database,
    name: str,
    *,
    timeout_seconds: int = 720,
    allow_overflow: bool = True,
    job_allowed_networks: str = "",
    runner_build: str = "off",
) -> dict:
    repo = db.create_repo(
        name=name,
        git_url=f"https://example.invalid/{name}.git",
        credential_type="none",
        encrypted_credential="",
        default_image="img",
        timeout_seconds=timeout_seconds,
        encrypted_secrets="",
        secret_keys_json="[]",
        allow_overflow=allow_overflow,
    )
    if job_allowed_networks or runner_build != "off":
        with db.connection(write=True) as conn:
            conn.execute(
                "UPDATE repos SET job_allowed_networks = ?, runner_build = ? WHERE id = ?",
                (job_allowed_networks, runner_build, repo["id"]),
            )
    return repo


def _enqueue_run(
    db: Database,
    repo: dict,
    *,
    created_at: datetime,
    req_ram_mb: int | None = None,
    req_cpus: float | None = None,
    cancel_requested: bool = False,
    is_fork: bool = False,
    token_id: int | None = None,
) -> str:
    run = db.create_run(
        repo_id=repo["id"],
        repo_name=repo["name"],
        requested_ref="main",
        workflow_path=".github/workflows/ci.yml",
        event_name="push",
        is_private=False,
        has_overlay=False,
        has_replacement_workflow=False,
        encrypted_payload="",
        callback_url=None,
        triggered_by="admin",
    )
    run_id = str(run["id"])
    created_iso = created_at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE runs SET created_at = ?, cancel_requested = ?, token_id = ? WHERE id = ?",
            (created_iso, 1 if cancel_requested else 0, token_id, run_id),
        )
        if req_ram_mb is not None or req_cpus is not None:
            conn.execute(
                """
                INSERT INTO run_resources (
                    run_id, requested_ram_mb, requested_cpus,
                    ram_limit_source, cpu_limit_source, reservation_active, updated_at
                ) VALUES (?, ?, ?, 'request', 'request', 0, ?)
                """,
                (run_id, req_ram_mb, req_cpus, created_iso),
            )
        if is_fork:
            conn.execute(
                """
                INSERT INTO github_pr_commits (
                    run_id, repo_id, pr_number, head_sha, is_fork, state, source, created_at, updated_at
                ) VALUES (?, ?, 1, ?, 1, 'started', 'webhook', ?, ?)
                """,
                (run_id, repo["id"], "a" * 40, created_iso, created_iso),
            )
    return run_id


def _claim(
    db: Database,
    cfg: Overflow,
    now: datetime,
    slots: list[str] | None = None,
) -> dict | None:
    return db.claim_next_run(
        healthy_slots=slots if slots is not None else ["overflow-0", "overflow-1", "overflow-2"],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=now,
        remote=cfg,
    )


# ---- Configuration, validation and secret hygiene ----

SECRET_ID_MARKER = "secret-profile-9f8a7b6c"


def _profile_dict(**overrides: object) -> dict[str, object]:
    base: dict[str, object] = {
        "id": "a",
        "adapter": "daytona",
        "cpus": 2,
        "ram_mb": 2048,
        "repos": ["*"],
    }
    base.update(overrides)
    return base


def _legacy_env(**extra: str) -> dict[str, str]:
    return {
        "KONRO_OVERFLOW_PROVIDER": "daytona",
        "KONRO_OVERFLOW_API_KEY": SECRET_MARKER,
        **extra,
    }


def _multi_env(
    profiles: list[dict[str, object]] | None = None,
    keys: dict[str, object] | None = None,
    **extra: str,
) -> dict[str, str]:
    items = [_profile_dict()] if profiles is None else profiles
    key_map = {"a": SECRET_MARKER} if keys is None else keys
    return {
        "KONRO_OVERFLOW_PROVIDERS": json.dumps(items),
        "KONRO_OVERFLOW_API_KEYS": json.dumps(key_map),
        **extra,
    }


def test_config_off_by_default_and_legacy_single_provider_with_usd(monkeypatch):
    _clear_overflow_env(monkeypatch)
    assert Overflow.from_env() is None

    # Extra overflow settings stay inert while both PROVIDER and PROVIDERS are unset.
    for key, val in {
        "KONRO_OVERFLOW_API_KEY": SECRET_MARKER,
        "KONRO_OVERFLOW_API_KEYS": json.dumps({"a": SECRET_MARKER}),
        "KONRO_OVERFLOW_MAX_USD": "20",
        "KONRO_OVERFLOW_USD_PER_HOUR": "0.40",
        "KONRO_OVERFLOW_MAX_HOURS": "50",
        "KONRO_OVERFLOW_MAX_MACHINES": "4",
    }.items():
        monkeypatch.setenv(key, val)
    assert Overflow.from_env() is None

    _clear_overflow_env(monkeypatch)
    monkeypatch.setenv("ACT_CI_OVERFLOW_PROVIDER", "daytona")
    monkeypatch.setenv("ACT_CI_OVERFLOW_API_KEY", SECRET_MARKER)
    monkeypatch.setenv("ACT_CI_OVERFLOW_USD_PER_HOUR", "0.40")
    monkeypatch.setenv("ACT_CI_OVERFLOW_USD_PER_START", "0.02")
    monkeypatch.setenv("ACT_CI_OVERFLOW_MAX_USD", "20.50")

    cfg = Overflow.from_env()
    assert cfg is not None
    assert not cfg.is_multi_profile
    assert cfg.max_hours == 100.0
    assert cfg.max_machines == 2
    assert cfg.after_seconds == 0
    assert cfg.usd_per_hour_micros == 400_000
    assert cfg.usd_per_start_micros == 20_000
    assert cfg.max_usd_micros == 20_500_000
    assert SECRET_MARKER not in repr(cfg)

    (profile,) = cfg.effective_profiles
    assert profile.id == LEGACY_PROFILE_ID
    assert profile.adapter == "daytona"
    assert profile.repos == ("*",)
    assert profile.usd_per_hour_micros == 400_000
    assert profile.usd_per_start_micros == 20_000
    assert profile.max_usd_micros == 20_500_000
    assert SECRET_MARKER not in repr(profile)

    # dataclasses.replace keeps single-provider effective_profiles in sync.
    paused = replace(cfg, max_hours=0, max_usd_micros=0, max_machines=0)
    assert paused.effective_profiles[0].max_hours == 0
    assert paused.effective_profiles[0].max_usd_micros == 0
    assert paused.effective_profiles[0].max_machines == 0
    assert paused.slot_limit == 0


def test_config_multi_profile_preserves_safe_server_defaults_and_aliases(monkeypatch):
    _clear_overflow_env(monkeypatch)
    # Two minimal profiles with omitted per-profile caps inherit the safe 2-slot / 100h defaults.
    minimal = [
        _profile_dict(id="primary", cpus=4, ram_mb=8192, repos=["alpha", "beta"]),
        _profile_dict(id="backup", cpus=8, ram_mb=16384, repos=["*"]),
    ]
    keys = {"primary": f"{SECRET_MARKER}-1", "backup": f"{SECRET_MARKER}-2"}
    monkeypatch.setenv("KONRO_OVERFLOW_PROVIDERS", json.dumps(minimal))
    monkeypatch.setenv("KONRO_OVERFLOW_API_KEYS", json.dumps(keys))

    base = Overflow.from_env()
    assert base is not None
    assert base.is_multi_profile
    assert base.max_machines == 2
    assert base.max_hours == 100.0
    assert base.after_seconds == 0
    assert base.max_usd_micros is None
    assert base.slot_limit == 2
    assert all(p.max_machines is None and p.max_hours is None for p in base.effective_profiles)

    # Adding a profile permitting 8 machines must not raise the 2-slot ceiling or drop 100h.
    wide = [
        _profile_dict(
            id="primary",
            cpus=4,
            ram_mb=8192,
            max_machines=8,
            max_hours=50,
            max_usd=20,
            usd_per_hour=0.40,
            usd_per_start=0.02,
            repos=["alpha", "beta"],
        ),
        _profile_dict(
            id="backup",
            cpus=8,
            ram_mb=16384,
            image="trusted-backup:1",
            max_machines=1,
            max_usd="50.00",
            usd_per_hour="0.80",
            repos=["*"],
        ),
    ]
    _clear_overflow_env(monkeypatch)
    monkeypatch.setenv("ACT_CI_OVERFLOW_PROVIDERS", json.dumps(wide))
    monkeypatch.setenv("ACT_CI_OVERFLOW_API_KEYS", json.dumps(keys))
    monkeypatch.setenv("ACT_CI_OVERFLOW_MAX_USD", "60")
    monkeypatch.setenv("ACT_CI_OVERFLOW_AFTER_SECONDS", "30")

    cfg = Overflow.from_env()
    assert cfg is not None
    assert cfg.is_multi_profile
    assert cfg.max_usd_micros == 60_000_000
    assert cfg.max_hours == 100.0
    assert cfg.max_machines == 2
    assert cfg.slot_limit == 2
    assert cfg.after_seconds == 30
    assert SECRET_MARKER not in repr(cfg)
    assert [p.id for p in cfg.effective_profiles] == ["primary", "backup"]
    p1, p2 = cfg.effective_profiles
    assert p1.allows_repo("alpha") and not p1.allows_repo("gamma")
    assert p2.allows_repo("gamma") and p2.image == "trusted-backup:1"
    assert p2.max_hours is None and p2.usd_per_start_micros is None
    assert SECRET_MARKER not in repr(p1) and SECRET_MARKER not in repr(p2)

    # Raising global slots explicitly lets combined profiles use more than 2, and 0 pauses.
    monkeypatch.setenv("KONRO_OVERFLOW_MAX_MACHINES", "10")
    monkeypatch.setenv("ACT_CI_OVERFLOW_MAX_HOURS", "50")
    monkeypatch.setenv("KONRO_OVERFLOW_MAX_HOURS", "   ")  # blank falls through to ACT_CI_
    raised = Overflow.from_env()
    assert raised is not None
    assert raised.max_machines == 10 and raised.slot_limit == 9 and raised.max_hours == 50.0

    monkeypatch.setenv("KONRO_OVERFLOW_MAX_HOURS", "0")
    monkeypatch.setenv("KONRO_OVERFLOW_MAX_MACHINES", "0")
    monkeypatch.setenv("KONRO_OVERFLOW_MAX_USD", "0")
    paused = Overflow.from_env()
    assert paused is not None
    assert paused.max_hours == 0.0 and paused.max_machines == 0 and paused.slot_limit == 0
    assert paused.max_usd_micros == 0


def test_config_profile_scoped_usd_cap_allows_unpriced_sibling(monkeypatch):
    _clear_overflow_env(monkeypatch)
    providers = [
        _profile_dict(id="priced", max_machines=1, max_usd=20, usd_per_hour=0.40),
        _profile_dict(id=SECRET_ID_MARKER, max_machines=1, max_hours=10),
    ]
    monkeypatch.setenv("KONRO_OVERFLOW_PROVIDERS", json.dumps(providers))
    monkeypatch.setenv(
        "KONRO_OVERFLOW_API_KEYS",
        json.dumps({"priced": "k1", SECRET_ID_MARKER: "k2"}),
    )
    cfg = Overflow.from_env()
    assert cfg is not None
    assert cfg.max_usd_micros is None
    assert cfg.effective_profiles[0].has_quote is True
    assert cfg.effective_profiles[1].has_quote is False

    # Adding a global USD cap puts every profile in scope without leaking keys or profile IDs.
    monkeypatch.setenv("KONRO_OVERFLOW_MAX_USD", "30")
    with pytest.raises(ValueError, match="KONRO_OVERFLOW_MAX_USD") as exc_info:
        Overflow.from_env()
    _assert_error_is_safe(exc_info, "k1", "k2", SECRET_ID_MARKER)


@pytest.mark.parametrize(
    "env_updates,expected_field",
    [
        # Ambiguous legacy and multi-profile mix-ups.
        (
            {"KONRO_OVERFLOW_PROVIDER": "daytona", "KONRO_OVERFLOW_PROVIDERS": "[]"},
            "KONRO_OVERFLOW_PROVIDERS",
        ),
        (_multi_env(KONRO_OVERFLOW_API_KEY=SECRET_MARKER), "KONRO_OVERFLOW_API_KEY"),
        (_multi_env(KONRO_OVERFLOW_IMAGE="img"), "KONRO_OVERFLOW_IMAGE"),
        (_multi_env(KONRO_OVERFLOW_CPUS="4"), "KONRO_OVERFLOW_CPUS"),
        (_multi_env(KONRO_OVERFLOW_RAM_MB="4096"), "KONRO_OVERFLOW_RAM_MB"),
        (_multi_env(KONRO_OVERFLOW_USD_PER_HOUR="0.40"), "KONRO_OVERFLOW_USD_PER_HOUR"),
        (_multi_env(KONRO_OVERFLOW_USD_PER_START="0.02"), "KONRO_OVERFLOW_USD_PER_START"),
        (
            _legacy_env(KONRO_OVERFLOW_API_KEYS=json.dumps({"daytona": SECRET_MARKER})),
            "KONRO_OVERFLOW_API_KEYS",
        ),
        # Malformed JSON, duplicate JSON keys, deep nesting and non-finite JSON constants.
        (
            {
                "KONRO_OVERFLOW_PROVIDERS": f'{{"bad": "{SECRET_MARKER}"',
                "KONRO_OVERFLOW_API_KEYS": "{}",
            },
            "KONRO_OVERFLOW_PROVIDERS",
        ),
        (
            _multi_env(
                KONRO_OVERFLOW_API_KEYS=f'{{"a": "{SECRET_MARKER}", "a": "{SECRET_MARKER}"}}'
            ),
            "KONRO_OVERFLOW_API_KEYS",
        ),
        (
            {
                "KONRO_OVERFLOW_PROVIDERS": '[{"id": "a", "id": "b", "adapter": "daytona", "cpus": 2, "ram_mb": 2048, "repos": ["*"]}]',
                "KONRO_OVERFLOW_API_KEYS": json.dumps({"b": SECRET_MARKER}),
            },
            "KONRO_OVERFLOW_PROVIDERS",
        ),
        (
            {
                "KONRO_OVERFLOW_PROVIDERS": "[" * 1500 + "]" * 1500,
                "KONRO_OVERFLOW_API_KEYS": "{}",
            },
            "KONRO_OVERFLOW_PROVIDERS",
        ),
        (
            {
                "KONRO_OVERFLOW_PROVIDERS": '[{"id": "a", "adapter": "daytona", "cpus": 2, "ram_mb": 2048, "max_usd": NaN, "usd_per_hour": 0.4, "repos": ["*"]}]',
                "KONRO_OVERFLOW_API_KEYS": json.dumps({"a": SECRET_MARKER}),
            },
            "KONRO_OVERFLOW_PROVIDERS",
        ),
        (
            {
                "KONRO_OVERFLOW_PROVIDERS": '[{"id": "a", "adapter": "daytona", "cpus": 2, "ram_mb": 2048, "max_hours": Infinity, "repos": ["*"]}]',
                "KONRO_OVERFLOW_API_KEYS": json.dumps({"a": SECRET_MARKER}),
            },
            "KONRO_OVERFLOW_PROVIDERS",
        ),
        # Overflow and huge decimal exponents in JSON and env.
        (
            {
                "KONRO_OVERFLOW_PROVIDERS": '[{"id": "a", "adapter": "daytona", "cpus": 2, "ram_mb": 2048, "usd_per_hour": 1e9999999999999999999, "repos": ["*"]}]',
                "KONRO_OVERFLOW_API_KEYS": json.dumps({"a": SECRET_MARKER}),
            },
            "KONRO_OVERFLOW_PROVIDERS",
        ),
        (
            {
                "KONRO_OVERFLOW_PROVIDERS": '[{"id": "a", "adapter": "daytona", "cpus": 2, "ram_mb": 2048, "usd_per_hour": 1e-9999999999999999999, "repos": ["*"]}]',
                "KONRO_OVERFLOW_API_KEYS": json.dumps({"a": SECRET_MARKER}),
            },
            "KONRO_OVERFLOW_PROVIDERS",
        ),
        (
            {
                "KONRO_OVERFLOW_PROVIDERS": '[{"id": "a", "adapter": "daytona", "cpus": 2, "ram_mb": 2048, "max_hours": 0e999999999, "repos": ["*"]}]',
                "KONRO_OVERFLOW_API_KEYS": json.dumps({"a": SECRET_MARKER}),
            },
            "KONRO_OVERFLOW_PROVIDERS[0].max_hours",
        ),
        (
            {
                "KONRO_OVERFLOW_PROVIDERS": '[{"id": "a", "adapter": "daytona", "cpus": 2, "ram_mb": 2048, "max_hours": 0e-999999999, "repos": ["*"]}]',
                "KONRO_OVERFLOW_API_KEYS": json.dumps({"a": SECRET_MARKER}),
            },
            "KONRO_OVERFLOW_PROVIDERS[0].max_hours",
        ),
        (_legacy_env(KONRO_OVERFLOW_CPUS="9" * 5000), "KONRO_OVERFLOW_CPUS"),
        # Unknown field, duplicate IDs, unknown adapter, repos, separate key map hygiene.
        (_multi_env([_profile_dict(api_key=SECRET_MARKER)]), "KONRO_OVERFLOW_PROVIDERS[0]"),
        (
            _multi_env(
                [_profile_dict(id=SECRET_ID_MARKER), _profile_dict(id=SECRET_ID_MARKER)],
                {SECRET_ID_MARKER: SECRET_MARKER},
            ),
            "KONRO_OVERFLOW_PROVIDERS[1].id",
        ),
        (_multi_env([_profile_dict(adapter=SECRET_MARKER)]), "KONRO_OVERFLOW_PROVIDERS[0].adapter"),
        (
            _multi_env([_profile_dict(id=SECRET_MARKER)], {SECRET_MARKER: "k"}),
            "KONRO_OVERFLOW_PROVIDERS[0].id",
        ),
        (
            _multi_env([{k: v for k, v in _profile_dict().items() if k != "repos"}]),
            "KONRO_OVERFLOW_PROVIDERS[0].repos",
        ),
        (_multi_env([_profile_dict(repos=["*", "demo"])]), "KONRO_OVERFLOW_PROVIDERS[0].repos"),
        (_multi_env([_profile_dict(repos=["demo", "demo"])]), "KONRO_OVERFLOW_PROVIDERS[0].repos"),
        (_multi_env(keys={"a": "ok-key", SECRET_MARKER: "extra"}), "KONRO_OVERFLOW_API_KEYS"),
        (_multi_env([_profile_dict(id=SECRET_ID_MARKER)], {}), "KONRO_OVERFLOW_API_KEYS"),
        (
            _multi_env([_profile_dict(id=SECRET_ID_MARKER)], {SECRET_ID_MARKER: "bad\nkey"}),
            "KONRO_OVERFLOW_API_KEYS",
        ),
        # Invalid sizes, booleans, negative, precision, zero hourly rate, missing hourly rate.
        (_multi_env([_profile_dict(cpus=True)]), "KONRO_OVERFLOW_PROVIDERS[0].cpus"),
        (_multi_env([_profile_dict(ram_mb=0)]), "KONRO_OVERFLOW_PROVIDERS[0].ram_mb"),
        (_multi_env([_profile_dict(max_machines=-1)]), "KONRO_OVERFLOW_PROVIDERS[0].max_machines"),
        (_legacy_env(KONRO_OVERFLOW_USD_PER_HOUR="0.1234567"), "KONRO_OVERFLOW_USD_PER_HOUR"),
        (_legacy_env(KONRO_OVERFLOW_USD_PER_HOUR="0"), "KONRO_OVERFLOW_USD_PER_HOUR"),
        (_legacy_env(KONRO_OVERFLOW_USD_PER_START="0.02"), "KONRO_OVERFLOW_USD_PER_START"),
        (_legacy_env(KONRO_OVERFLOW_MAX_USD="0"), "KONRO_OVERFLOW_MAX_USD"),
        (
            _legacy_env(KONRO_OVERFLOW_MAX_USD="-1", KONRO_OVERFLOW_USD_PER_HOUR="0.40"),
            "KONRO_OVERFLOW_MAX_USD",
        ),
        (
            _legacy_env(KONRO_OVERFLOW_MAX_USD="1000000.01", KONRO_OVERFLOW_USD_PER_HOUR="0.40"),
            "KONRO_OVERFLOW_MAX_USD",
        ),
        (_legacy_env(KONRO_OVERFLOW_MAX_HOURS="NaN"), "KONRO_OVERFLOW_MAX_HOURS"),
        (_legacy_env(KONRO_OVERFLOW_MAX_HOURS="-0"), "KONRO_OVERFLOW_MAX_HOURS"),
        (_legacy_env(KONRO_OVERFLOW_CPUS=SECRET_MARKER), "KONRO_OVERFLOW_CPUS"),
    ],
)
def test_config_rejects_invalid_settings_without_leaking_values(
    monkeypatch, env_updates, expected_field
):
    _clear_overflow_env(monkeypatch)
    for k, v in env_updates.items():
        monkeypatch.setenv(k, v)
    pattern = expected_field.replace("[", r"\[").replace("]", r"\]")
    with pytest.raises(ValueError, match=pattern) as exc_info:
        Overflow.from_env()
    _assert_error_is_safe(exc_info, SECRET_MARKER, SECRET_ID_MARKER)


def test_config_python_constructors_reject_nonfinite_and_never_reflect_ids():
    for bad in (
        float("nan"),
        float("inf"),
        -0.0,
        Decimal("sNaN"),
        Decimal("-0"),
        Decimal("0E+999999999"),
        10**100,
    ):
        with pytest.raises(ValueError, match="KONRO_OVERFLOW_MAX_HOURS") as exc_info:
            Overflow("key", max_hours=bad)  # type: ignore[arg-type]
        _assert_error_is_safe(exc_info, SECRET_MARKER)

    with pytest.raises(ValueError, match="profile.adapter") as exc_info:
        OverflowProfile(id=SECRET_ID_MARKER, adapter="bad", api_key=SECRET_MARKER)
    _assert_error_is_safe(exc_info, SECRET_MARKER, SECRET_ID_MARKER)

    p = OverflowProfile(id=SECRET_ID_MARKER, api_key=SECRET_MARKER)
    with pytest.raises(ValueError, match=r"KONRO_OVERFLOW_PROVIDERS\[1\]\.id") as exc_info:
        Overflow.from_profiles((p, p))
    _assert_error_is_safe(exc_info, SECRET_MARKER, SECRET_ID_MARKER)


@pytest.mark.parametrize("prefix", ["KONRO_", "ACT_CI_"])
def test_config_legacy_trims_outer_whitespace_and_preserves_alias_precedence(monkeypatch, prefix):
    _clear_overflow_env(monkeypatch)
    monkeypatch.setenv(f"{prefix}OVERFLOW_PROVIDER", " daytona\r\n")
    monkeypatch.setenv(f"{prefix}OVERFLOW_API_KEY", f" \t{SECRET_MARKER}\r\n")
    monkeypatch.setenv(f"{prefix}OVERFLOW_IMAGE", "  registry.invalid/ci:1\n")

    cfg = Overflow.from_env()
    assert cfg is not None
    assert cfg.api_key == SECRET_MARKER
    assert cfg.image == "registry.invalid/ci:1"
    assert cfg.effective_profiles[0].api_key == SECRET_MARKER
    assert cfg.effective_profiles[0].image == "registry.invalid/ci:1"
    assert SECRET_MARKER not in repr(cfg)

    # Exact maximum image length fits after trimming surrounding whitespace.
    max_image = "i" * 512
    monkeypatch.setenv(f"{prefix}OVERFLOW_IMAGE", f"  {max_image}\r\n")
    exact_cfg = Overflow.from_env()
    assert exact_cfg is not None and exact_cfg.image == max_image

    # Blank KONRO_ values fall through to trimmed ACT_CI_ aliases.
    _clear_overflow_env(monkeypatch)
    monkeypatch.setenv("KONRO_OVERFLOW_PROVIDER", " \n ")
    monkeypatch.setenv("ACT_CI_OVERFLOW_PROVIDER", "daytona\n")
    monkeypatch.setenv("KONRO_OVERFLOW_API_KEY", " \t\r\n ")
    monkeypatch.setenv("ACT_CI_OVERFLOW_API_KEY", f"  {SECRET_MARKER}\n")
    monkeypatch.setenv("KONRO_OVERFLOW_IMAGE", " \n ")
    monkeypatch.setenv("ACT_CI_OVERFLOW_IMAGE", "  fallback-img:2\r\n")
    fallthrough = Overflow.from_env()
    assert fallthrough is not None
    assert fallthrough.api_key == SECRET_MARKER
    assert fallthrough.image == "fallback-img:2"

    # Non-blank KONRO_ values take precedence over ACT_CI_ aliases.
    monkeypatch.setenv("KONRO_OVERFLOW_API_KEY", "  konro-key\n")
    monkeypatch.setenv("KONRO_OVERFLOW_IMAGE", "  konro-img:3\r\n")
    preferred = Overflow.from_env()
    assert preferred is not None
    assert preferred.api_key == "konro-key"
    assert preferred.image == "konro-img:3"

    # Whitespace-only image leaves image unset, while whitespace-only required key fails.
    _clear_overflow_env(monkeypatch)
    monkeypatch.setenv(f"{prefix}OVERFLOW_PROVIDER", "daytona")
    monkeypatch.setenv(f"{prefix}OVERFLOW_API_KEY", f"{SECRET_MARKER}\n")
    monkeypatch.setenv(f"{prefix}OVERFLOW_IMAGE", " \t\r\n ")
    no_img = Overflow.from_env()
    assert no_img is not None and no_img.image is None

    monkeypatch.setenv(f"{prefix}OVERFLOW_API_KEY", " \t\r\n ")
    with pytest.raises(ValueError, match="KONRO_OVERFLOW_API_KEY") as exc_info:
        Overflow.from_env()
    _assert_error_is_safe(exc_info, SECRET_MARKER)


@pytest.mark.parametrize(
    "field_name,bad_value",
    [
        ("OVERFLOW_API_KEY", f"bad\n{SECRET_MARKER}"),
        ("OVERFLOW_API_KEY", f"bad\r{SECRET_MARKER}"),
        ("OVERFLOW_API_KEY", f"bad\t{SECRET_MARKER}"),
        ("OVERFLOW_API_KEY", f"\x07{SECRET_MARKER}"),
        ("OVERFLOW_API_KEY", f"{SECRET_MARKER}\x7f"),
        ("OVERFLOW_IMAGE", f"img\n{SECRET_MARKER}"),
        ("OVERFLOW_IMAGE", f"img\x1b{SECRET_MARKER}"),
        ("OVERFLOW_IMAGE", f"  {'x' * 513}\n"),
    ],
)
@pytest.mark.parametrize("prefix", ["KONRO_", "ACT_CI_"])
def test_config_legacy_rejects_embedded_control_chars_and_oversize_image(
    monkeypatch, prefix, field_name, bad_value
):
    _clear_overflow_env(monkeypatch)
    monkeypatch.setenv(f"{prefix}OVERFLOW_PROVIDER", "daytona")
    monkeypatch.setenv(f"{prefix}OVERFLOW_API_KEY", SECRET_MARKER)
    monkeypatch.setenv(f"{prefix}{field_name}", bad_value)
    with pytest.raises(ValueError, match=f"KONRO_{field_name}") as exc_info:
        Overflow.from_env()
    _assert_error_is_safe(exc_info, SECRET_MARKER, "bad", "img", "xxx")


@pytest.mark.parametrize("prefix", ["KONRO_", "ACT_CI_"])
@pytest.mark.parametrize(
    "raw_hours,expected",
    [
        (".5", 0.5),
        ("1.", 1.0),
        ("+1", 1.0),
        ("1e2", 100.0),
        ("1e-1", 0.1),
        ("1E+2", 100.0),
        ("+.5", 0.5),
        ("+1.", 1.0),
        ("1.234567e1", 12.34567),
        ("1e-6", 1e-06),
        ("1e6", 1_000_000.0),
        ("  +0e0\r\n", 0.0),
    ],
)
def test_config_legacy_accepts_compatible_max_hours_spellings(
    monkeypatch, prefix, raw_hours, expected
):
    _clear_overflow_env(monkeypatch)
    monkeypatch.setenv(f"{prefix}OVERFLOW_PROVIDER", "daytona")
    monkeypatch.setenv(f"{prefix}OVERFLOW_API_KEY", SECRET_MARKER)
    monkeypatch.setenv(f"{prefix}OVERFLOW_MAX_HOURS", raw_hours)

    cfg = Overflow.from_env()
    assert cfg is not None
    assert cfg.max_hours == expected
    assert cfg.effective_profiles[0].max_hours == expected


@pytest.mark.parametrize("prefix", ["KONRO_", "ACT_CI_"])
def test_config_legacy_hours_alias_precedence_and_leading_plus_integers(monkeypatch, prefix):
    _clear_overflow_env(monkeypatch)
    monkeypatch.setenv(f"{prefix}OVERFLOW_PROVIDER", "daytona")
    monkeypatch.setenv(f"{prefix}OVERFLOW_API_KEY", SECRET_MARKER)
    monkeypatch.setenv(f"{prefix}OVERFLOW_CPUS", " +4\n")
    monkeypatch.setenv(f"{prefix}OVERFLOW_RAM_MB", "+4096")
    monkeypatch.setenv(f"{prefix}OVERFLOW_MAX_MACHINES", "+3")
    monkeypatch.setenv(f"{prefix}OVERFLOW_AFTER_SECONDS", "+30")
    cfg = Overflow.from_env()
    assert cfg is not None
    assert cfg.cpus == 4
    assert cfg.ram_mb == 4096
    assert cfg.max_machines == 3
    assert cfg.after_seconds == 30

    # Blank KONRO_ max hours falls through to ACT_CI_, while non-blank KONRO_ wins.
    _clear_overflow_env(monkeypatch)
    monkeypatch.setenv("KONRO_OVERFLOW_PROVIDER", "daytona")
    monkeypatch.setenv("KONRO_OVERFLOW_API_KEY", SECRET_MARKER)
    monkeypatch.setenv("KONRO_OVERFLOW_MAX_HOURS", " \n ")
    monkeypatch.setenv("ACT_CI_OVERFLOW_MAX_HOURS", "1e-1")
    fallthrough = Overflow.from_env()
    assert fallthrough is not None and fallthrough.max_hours == 0.1

    monkeypatch.setenv("KONRO_OVERFLOW_MAX_HOURS", ".5")
    preferred = Overflow.from_env()
    assert preferred is not None and preferred.max_hours == 0.5


@pytest.mark.parametrize(
    "field_name,bad_value",
    [
        ("OVERFLOW_MAX_HOURS", "-0"),
        ("OVERFLOW_MAX_HOURS", "-0.0"),
        ("OVERFLOW_MAX_HOURS", "-0e0"),
        ("OVERFLOW_MAX_HOURS", "-.5"),
        ("OVERFLOW_MAX_HOURS", "-1e-1"),
        ("OVERFLOW_MAX_HOURS", "0.0000001"),
        ("OVERFLOW_MAX_HOURS", ".0000001"),
        ("OVERFLOW_MAX_HOURS", "1e-7"),
        ("OVERFLOW_MAX_HOURS", "1.2e-6"),
        ("OVERFLOW_MAX_HOURS", "1.0000000"),
        ("OVERFLOW_MAX_HOURS", "1.234567891e2"),
        ("OVERFLOW_MAX_HOURS", "1e7"),
        ("OVERFLOW_MAX_HOURS", "1000000.000001"),
        ("OVERFLOW_MAX_HOURS", "+1000001"),
        ("OVERFLOW_MAX_HOURS", "1e99999999999999999999"),
        ("OVERFLOW_MAX_HOURS", "1e-99999999999999999999"),
        ("OVERFLOW_MAX_HOURS", "0e999999999"),
        ("OVERFLOW_MAX_HOURS", "0e-999999999"),
        ("OVERFLOW_MAX_HOURS", "0e7"),
        ("OVERFLOW_MAX_HOURS", "0e-7"),
        ("OVERFLOW_MAX_HOURS", "1e309"),
        ("OVERFLOW_MAX_HOURS", "1" + "0" * 64),
        ("OVERFLOW_MAX_HOURS", "inf"),
        ("OVERFLOW_MAX_HOURS", "+inf"),
        ("OVERFLOW_MAX_HOURS", "."),
        ("OVERFLOW_MAX_HOURS", "+."),
        ("OVERFLOW_MAX_HOURS", "++1"),
        ("OVERFLOW_MAX_HOURS", "+ 1"),
        ("OVERFLOW_MAX_HOURS", "1 0"),
        ("OVERFLOW_MAX_HOURS", "1e 2"),
        ("OVERFLOW_MAX_HOURS", "1_000"),
        ("OVERFLOW_MAX_HOURS", "1e1_0"),
        ("OVERFLOW_MAX_HOURS", "1e"),
        ("OVERFLOW_MAX_HOURS", f"+{SECRET_MARKER}"),
        ("OVERFLOW_CPUS", "+0"),
        ("OVERFLOW_CPUS", "+1025"),
        ("OVERFLOW_CPUS", "++4"),
        ("OVERFLOW_CPUS", "+ 4"),
        ("OVERFLOW_CPUS", "+1_0"),
        ("OVERFLOW_CPUS", "+"),
        ("OVERFLOW_CPUS", "4.0"),
        ("OVERFLOW_CPUS", "+" + "9" * 64),
        ("OVERFLOW_CPUS", f"+{SECRET_MARKER}"),
    ],
)
def test_config_legacy_rejects_invalid_numeric_forms_without_leaking(
    monkeypatch, field_name, bad_value
):
    _clear_overflow_env(monkeypatch)
    monkeypatch.setenv("KONRO_OVERFLOW_PROVIDER", "daytona")
    monkeypatch.setenv("KONRO_OVERFLOW_API_KEY", SECRET_MARKER)
    monkeypatch.setenv(f"KONRO_{field_name}", bad_value)
    with pytest.raises(ValueError, match=f"KONRO_{field_name}") as exc_info:
        Overflow.from_env()
    _assert_error_is_safe(exc_info, SECRET_MARKER, bad_value.strip())


@pytest.mark.parametrize(
    "env_updates,expected_field",
    [
        # USD fields stay strict even in single-provider mode.
        (_legacy_env(KONRO_OVERFLOW_USD_PER_HOUR=".5"), "KONRO_OVERFLOW_USD_PER_HOUR"),
        (_legacy_env(KONRO_OVERFLOW_USD_PER_HOUR="1."), "KONRO_OVERFLOW_USD_PER_HOUR"),
        (_legacy_env(KONRO_OVERFLOW_USD_PER_HOUR="+1"), "KONRO_OVERFLOW_USD_PER_HOUR"),
        (_legacy_env(KONRO_OVERFLOW_USD_PER_HOUR="1e2"), "KONRO_OVERFLOW_USD_PER_HOUR"),
        (_legacy_env(KONRO_OVERFLOW_USD_PER_HOUR="1e-1"), "KONRO_OVERFLOW_USD_PER_HOUR"),
        (
            _legacy_env(KONRO_OVERFLOW_USD_PER_HOUR="0.40", KONRO_OVERFLOW_USD_PER_START=".02"),
            "KONRO_OVERFLOW_USD_PER_START",
        ),
        (
            _legacy_env(KONRO_OVERFLOW_USD_PER_HOUR="0.40", KONRO_OVERFLOW_MAX_USD="+20"),
            "KONRO_OVERFLOW_MAX_USD",
        ),
        (
            _legacy_env(KONRO_OVERFLOW_USD_PER_HOUR="0.40", ACT_CI_OVERFLOW_MAX_USD="2e1"),
            "KONRO_OVERFLOW_MAX_USD",
        ),
        # Multi-profile validation stays strict for keys, images, hours and integers.
        (_multi_env(keys={"a": f"{SECRET_MARKER}\n"}), "KONRO_OVERFLOW_API_KEYS"),
        (
            _multi_env([_profile_dict(image=f"img-{SECRET_MARKER}\n")]),
            "KONRO_OVERFLOW_PROVIDERS[0].image",
        ),
        (_multi_env(KONRO_OVERFLOW_MAX_HOURS=".5"), "KONRO_OVERFLOW_MAX_HOURS"),
        (_multi_env(KONRO_OVERFLOW_MAX_HOURS="1."), "KONRO_OVERFLOW_MAX_HOURS"),
        (_multi_env(KONRO_OVERFLOW_MAX_HOURS="+1"), "KONRO_OVERFLOW_MAX_HOURS"),
        (_multi_env(KONRO_OVERFLOW_MAX_HOURS="1e2"), "KONRO_OVERFLOW_MAX_HOURS"),
        (_multi_env(ACT_CI_OVERFLOW_MAX_HOURS="1e-1"), "KONRO_OVERFLOW_MAX_HOURS"),
        (
            _multi_env([_profile_dict(max_hours=".5")]),
            "KONRO_OVERFLOW_PROVIDERS[0].max_hours",
        ),
        (
            _multi_env([_profile_dict(max_hours="1e2")]),
            "KONRO_OVERFLOW_PROVIDERS[0].max_hours",
        ),
        (_multi_env(KONRO_OVERFLOW_MAX_MACHINES="+2"), "KONRO_OVERFLOW_MAX_MACHINES"),
        (_multi_env(KONRO_OVERFLOW_AFTER_SECONDS="+30"), "KONRO_OVERFLOW_AFTER_SECONDS"),
    ],
)
def test_config_strict_money_and_multi_profile_validation_unchanged(
    monkeypatch, env_updates, expected_field
):
    _clear_overflow_env(monkeypatch)
    for k, v in env_updates.items():
        monkeypatch.setenv(k, v)
    pattern = expected_field.replace("[", r"\[").replace("]", r"\]")
    with pytest.raises(ValueError, match=pattern) as exc_info:
        Overflow.from_env()
    _assert_error_is_safe(exc_info, SECRET_MARKER, SECRET_ID_MARKER)

    # Direct Python constructors still reject control characters.
    with pytest.raises(ValueError, match="KONRO_OVERFLOW_API_KEY") as exc_info:
        Overflow(api_key=f"{SECRET_MARKER}\n")
    _assert_error_is_safe(exc_info, SECRET_MARKER)
    with pytest.raises(ValueError, match="KONRO_OVERFLOW_IMAGE") as exc_info:
        Overflow(api_key="k", image=f"{SECRET_MARKER}\n")
    _assert_error_is_safe(exc_info, SECRET_MARKER)


# ---- Worked numbers, exact microdollars and UTC month boundaries ----


def test_worked_example_one_exact_quote_fit_and_settlement(tmp_path: Path):
    """720s timeout + 180s allowance at $0.40/hr + $0.02/start -> $0.12 reserve, $0.04 on 180s."""
    db = Database(tmp_path / "worked1.db")
    repo = _make_repo(db, "demo", timeout_seconds=720)
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    run_id = _enqueue_run(db, repo, created_at=t0)

    exact_cfg = Overflow(
        "key",
        after_seconds=0,
        max_hours=10,
        max_usd_micros=parse_usd_micros("0.12", "cap"),
        usd_per_hour_micros=parse_usd_micros("0.40", "rate"),
        usd_per_start_micros=parse_usd_micros("0.02", "start"),
    )
    under_cfg = replace(exact_cfg, max_usd_micros=parse_usd_micros("0.119999", "cap"))

    quote = quote_timeout(exact_cfg.effective_profiles[0], t0, 720)
    assert quote.duration_seconds == 900.0
    assert quote.total_usd_micros == 120_000
    assert len(quote.months) == 1
    assert quote.months[0].time_usd_micros == 100_000
    assert quote.months[0].start_usd_micros == 20_000

    # $0.119999 does NOT fit.
    assert _claim(db, under_cfg, t0) is None
    assert db.get_run(run_id)["status"] == "queued"

    # $0.12 fits EXACTLY.
    claimed = _claim(db, exact_cfg, t0)
    assert claimed is not None
    assert claimed["id"] == run_id
    assert claimed["overflow_profile_id"] == LEGACY_PROFILE_ID

    with db.connection() as conn:
        snap = budget_snapshot(conn, exact_cfg, t0)
        assert snap.usd.held == 120_000
        assert snap.usd.settled == 0
        assert snap.usd.remaining == 0
        assert snap.usd.threshold_state == "exhausted"
        assert snap.hours.held == 900_000_000

    # Confirm deletion after 180s -> retain $0.04 and 180s.
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'm1', finished = ? WHERE run_id = ?",
            (t0.timestamp(), (t0 + timedelta(seconds=180)).timestamp(), run_id),
        )
    with db.connection() as conn:
        ledger = query_month_ledger(conn, 2026, 12, t0 + timedelta(seconds=180))
        assert ledger.settled_us == 180_000_000
        assert ledger.held_us == 0
        assert ledger.settled_usd_micros == 40_000
        assert ledger.held_usd_micros == 0
        summary = get_run_lease_summary(conn, run_id)
        assert summary is not None
        assert summary.state == "settled"
        assert summary.minutes == 3.0
        assert summary.estimated_usd_micros == 40_000
        assert not summary.cost_unknown
        assert not summary.overrun


def test_fractional_consumption_rounds_up_conservatively_while_exact_seconds_stay_exact(
    tmp_path: Path,
):
    db = Database(tmp_path / "frac.db")
    t0 = datetime(2026, 12, 10, 0, 0, 0, tzinfo=UTC)
    profile = OverflowProfile(
        id="p1",
        api_key="k",
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
    )
    with db.connection(write=True) as conn:
        reserve(conn, "exact", t0, 720, profile=profile)
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, finished = ? WHERE run_id = 'exact'",
            (t0.timestamp(), t0.timestamp() + 180.0),
        )
        reserve(conn, "fractional", t0, 720, profile=profile)
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, finished = ? WHERE run_id = 'fractional'",
            (t0.timestamp(), t0.timestamp() + 180.001),
        )
    with db.connection() as conn:
        s_exact = get_run_lease_summary(conn, "exact")
        s_frac = get_run_lease_summary(conn, "fractional")
        assert s_exact is not None and s_frac is not None
        assert s_exact.estimated_usd_micros == 40_000
        assert s_frac.estimated_usd_micros == 40_001
        ledger = query_month_ledger(conn, 2026, 12, t0 + timedelta(seconds=200))
        assert ledger.settled_usd_micros == 80_001
        assert ledger.settled_us == 360_001_000


def test_worked_example_two_utc_boundary_dec_to_jan_midnight_delay_and_settlement(tmp_path: Path):
    """23:55 UTC on Dec 31, 900s quote -> $0.053334 in Dec and $0.066667 in Jan."""
    db = Database(tmp_path / "boundary.db")
    repo = _make_repo(db, "demo", timeout_seconds=720)
    t_start = datetime(2026, 12, 31, 23, 55, 0, tzinfo=UTC)
    profile = OverflowProfile(
        id="p1",
        api_key="k",
        max_machines=2,
        max_hours=None,
        max_usd_micros=None,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )

    q = quote_timeout(profile, t_start, 720)
    assert len(q.months) == 2
    dec_q, jan_q = q.months
    assert (dec_q.year, dec_q.month) == (2026, 12)
    assert dec_q.duration_us == 300_000_000
    assert dec_q.time_usd_micros == 33_334
    assert dec_q.start_usd_micros == 20_000
    assert dec_q.total_usd_micros == 53_334

    assert (jan_q.year, jan_q.month) == (2027, 1)
    assert jan_q.duration_us == 600_000_000
    assert jan_q.time_usd_micros == 66_667
    assert jan_q.start_usd_micros == 0
    assert jan_q.total_usd_micros == 66_667

    run_id = _enqueue_run(db, repo, created_at=t_start)

    # Next month (Jan) cap $0.066666 blocks even though Dec fits.
    jan_tight = Overflow.from_profiles((replace(profile, max_usd_micros=66_666),), after_seconds=0)
    assert _claim(db, jan_tight, t_start) is None

    # Pre-seed Dec so only $0.053333 remains in Dec -> blocked even if Jan has plenty.
    cap_cfg = Overflow.from_profiles((replace(profile, max_usd_micros=100_000),), after_seconds=0)
    with db.connection(write=True) as conn:
        # 420s at $0.40/hr = 46_667 micros (0 start fee) -> leaves 53_333 in Dec.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, requested, started, reserved_until, finished, profile_id,
                usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('seed-dec', ?, ?, ?, ?, 'p1', 400000, 0)
            """,
            (
                datetime(2026, 12, 10, 0, 0, 0, tzinfo=UTC).timestamp(),
                datetime(2026, 12, 10, 0, 0, 0, tzinfo=UTC).timestamp(),
                datetime(2026, 12, 10, 0, 10, 0, tzinfo=UTC).timestamp(),
                datetime(2026, 12, 10, 0, 7, 0, tzinfo=UTC).timestamp(),
            ),
        )
    assert _claim(db, cap_cfg, t_start) is None

    # Raising cap by 1 microdollar to 100_001 leaves 53_334 in Dec and 100_001 in Jan -> fits!
    fit_cfg = Overflow.from_profiles((replace(profile, max_usd_micros=100_001),), after_seconds=0)
    claimed = _claim(db, fit_cfg, t_start)
    assert claimed is not None and claimed["id"] == run_id

    # Rollover at 00:01 UTC keeps live hold intact without resetting or double-counting start.
    t_after_midnight = datetime(2027, 1, 1, 0, 1, 0, tzinfo=UTC)
    with db.connection() as conn:
        dec_l = query_month_ledger(conn, 2026, 12, t_after_midnight)
        jan_l = query_month_ledger(conn, 2027, 1, t_after_midnight)
        assert dec_l.held_us == 300_000_000 and dec_l.held_usd_micros == 53_334
        assert jan_l.held_us == 600_000_000 and jan_l.held_usd_micros == 66_667
        jan_snap = budget_snapshot(conn, fit_cfg, t_after_midnight)
        assert jan_snap.active_machines == 1
        assert jan_snap.usd.held == 66_667
        assert jan_snap.usd.remaining is None  # global USD cap is unlimited
        assert jan_snap.profiles[0].usd.held == 66_667
        assert jan_snap.profiles[0].usd.remaining == 100_001 - 66_667

    # Settle across boundary at 00:02 UTC -> Dec retains 300s+$0.053334, Jan retains 120s+$0.013334.
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'm1', finished = ? WHERE run_id = ?",
            (t_start.timestamp(), datetime(2027, 1, 1, 0, 2, 0, tzinfo=UTC).timestamp(), run_id),
        )
    with db.connection() as conn:
        dec_done = query_month_ledger(conn, 2026, 12, t_after_midnight + timedelta(minutes=5))
        jan_done = query_month_ledger(conn, 2027, 1, t_after_midnight + timedelta(minutes=5))
        assert dec_done.held_us == 0 and dec_done.settled_usd_micros == 46_667 + 53_334
        assert jan_done.held_us == 0 and jan_done.settled_us == 120_000_000
        assert jan_done.settled_usd_micros == 13_334


def test_exact_midnight_start_end_zero_duration_and_delayed_request_crossing_boundary(
    tmp_path: Path,
):
    db = Database(tmp_path / "midnight.db")
    repo = _make_repo(db, "demo", timeout_seconds=720)
    profile = OverflowProfile(
        id="p1",
        api_key="k",
        max_machines=2,
        max_hours=None,
        max_usd_micros=120_000,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    cfg = Overflow.from_profiles((profile,), after_seconds=0)

    # Exact midnight end (23:45 -> 00:00) touches ONLY Dec.
    t_end_midnight = datetime(2026, 12, 31, 23, 45, 0, tzinfo=UTC)
    q_end = quote_timeout(profile, t_end_midnight, 720)
    assert [(m.year, m.month, m.total_usd_micros) for m in q_end.months] == [(2026, 12, 120_000)]

    # Exact midnight start (00:00 -> 00:15) touches ONLY Jan.
    t_midnight = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC)
    q_start = quote_timeout(profile, t_midnight, 720)
    assert [(m.year, m.month, m.total_usd_micros) for m in q_start.months] == [(2027, 1, 120_000)]

    # Zero-second billable lease at exact midnight counts 1 start charge in Jan and 0 in Dec.
    with db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, requested, started, reserved_until, finished, profile_id,
                usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('instant-midnight', ?, ?, ?, ?, 'p1', 400000, 20000)
            """,
            (
                t_midnight.timestamp(),
                t_midnight.timestamp(),
                t_midnight.timestamp() + 900,
                t_midnight.timestamp(),
            ),
        )
    with db.connection() as conn:
        assert query_month_ledger(conn, 2026, 12, t_midnight).settled_usd_micros == 0
        jan = query_month_ledger(conn, 2027, 1, t_midnight)
        assert jan.settled_us == 0
        assert jan.settled_usd_micros == 20_000

    # Claim at 23:59:30 with a delayed begin at 00:00:10 -> Jan only has $0.10 left so a 900s
    # request ($0.12) must be rejected at begin revalidation, while a 720s lifetime ($0.10) fits!
    t_pre = datetime(2026, 12, 31, 23, 59, 30, tzinfo=UTC)
    run_id = _enqueue_run(db, repo, created_at=t_pre)
    claimed = _claim(db, cfg, t_pre)
    assert claimed is not None and claimed["id"] == run_id

    t_delayed = datetime(2027, 1, 1, 0, 0, 10, tzinfo=UTC)
    with db.connection(write=True) as conn:
        denied = revalidate_and_mark_requested(
            conn, cfg, run_id, now=t_delayed, machine_lifetime_seconds=900
        )
        assert not denied.allowed and denied.reason == "profile_usd_exhausted"

        ok = revalidate_and_mark_requested(
            conn, cfg, run_id, now=t_delayed, machine_lifetime_seconds=720
        )
        assert ok.allowed and ok.profile_id == "p1"

    # Dec must have zero ghost hold after request shifted into Jan!
    with db.connection() as conn:
        assert query_month_ledger(conn, 2026, 12, t_delayed).held_usd_micros == 0
        jan_after = query_month_ledger(conn, 2027, 1, t_delayed)
        assert jan_after.settled_usd_micros == 20_000
        assert jan_after.held_usd_micros == 100_000  # 720s*0.40/3600 ($0.08) + $0.02 start = $0.10


def test_overrun_reflected_while_live_and_after_settlement(tmp_path: Path):
    db = Database(tmp_path / "overrun.db")
    repo = _make_repo(db, "demo", timeout_seconds=120)
    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    cfg = Overflow(
        "key",
        after_seconds=0,
        max_machines=2,
        max_hours=10,
        max_usd_micros=100_000,  # $0.10 cap
        usd_per_hour_micros=360_000,  # $0.36/hr = $0.0001/s = 100 micros/s
        usd_per_start_micros=0,
    )
    run_id = _enqueue_run(db, repo, created_at=t0)
    assert _claim(db, cfg, t0) is not None  # reserves 300s = $0.03

    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'm1' WHERE run_id = ?",
            (t0.timestamp(), run_id),
        )

    # Deletion fails and clock reaches t0 + 1100s ($0.11 > $0.10 cap).
    t_overrun = t0 + timedelta(seconds=1100)
    run2 = _enqueue_run(db, repo, created_at=t_overrun)
    with db.connection() as conn:
        snap = budget_snapshot(conn, cfg, t_overrun)
        assert snap.usd.held == 110_000
        assert snap.usd.remaining == 0
        assert snap.usd.threshold_state == "exhausted"
        assert snap.active_machines == 1
        summary = get_run_lease_summary(conn, run_id, now=t_overrun)
        assert summary is not None and summary.overrun and summary.usage_pending
    # Further reservations are blocked while overrun exhausts budget.
    assert _claim(db, cfg, t_overrun) is None

    # Settle at t0 + 1100s -> overrun permanently blocks rest of month.
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET finished = ? WHERE run_id = ?",
            (t_overrun.timestamp(), run_id),
        )
    assert _claim(db, cfg, t_overrun + timedelta(seconds=10)) is None
    assert db.get_run(run2)["status"] == "queued"


# ---- Multi-profile selection, priority, fairness and anti-starvation ----


def test_multi_profile_failover_and_anti_starvation(tmp_path: Path):
    db = Database(tmp_path / "multi.db")
    repo_big = _make_repo(db, "big-repo", timeout_seconds=720)
    repo_small = _make_repo(db, "small-repo", timeout_seconds=120)
    t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)

    p1 = OverflowProfile(
        id="preferred",
        api_key="k1",
        cpus=4,
        ram_mb=8192,
        max_machines=1,
        max_hours=10,
        max_usd_micros=200_000,  # $0.20
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    p2 = OverflowProfile(
        id="backup",
        api_key="k2",
        cpus=8,
        ram_mb=16384,
        max_machines=2,
        max_hours=50,
        max_usd_micros=500_000,  # $0.50
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    cfg = Overflow.from_profiles((p1, p2), after_seconds=0, max_machines=3, max_usd_micros=600_000)

    # 1. Oversized run skips 4-vCPU preferred and goes to 8-vCPU backup.
    r_big_cpu = _enqueue_run(db, repo_big, created_at=t0, req_cpus=6.0, req_ram_mb=12288)
    claimed_big = _claim(db, cfg, t0)
    assert claimed_big is not None
    assert claimed_big["id"] == r_big_cpu
    assert claimed_big["overflow_profile_id"] == "backup"

    # 2. Normal run picks preferred first.
    r_normal = _enqueue_run(db, repo_small, created_at=t0 + timedelta(seconds=1))
    claimed_normal = _claim(db, cfg, t0 + timedelta(seconds=2))
    assert claimed_normal is not None
    assert claimed_normal["id"] == r_normal
    assert claimed_normal["overflow_profile_id"] == "preferred"

    # 3. Preferred is now full (max_machines=1) -> next run goes to backup.
    r_next = _enqueue_run(db, repo_small, created_at=t0 + timedelta(seconds=2))
    claimed_next = _claim(db, cfg, t0 + timedelta(seconds=3))
    assert claimed_next is not None
    assert claimed_next["id"] == r_next
    assert claimed_next["overflow_profile_id"] == "backup"

    # 4. Now test anti-starvation on budget: release existing holds and set global cap to $0.06.
    with db.connection(write=True) as conn:
        conn.execute("UPDATE overflow_leases SET finished = started")
        conn.execute("UPDATE run_resources SET reservation_active = 0")
        conn.execute("UPDATE runs SET status = 'passed'")
    tight_cfg = replace(cfg, max_usd_micros=60_000)  # $0.06 left
    # Older expensive run needs $0.12 (timeout 720 -> 900s -> $0.12), cannot fit $0.06.
    r_expensive = _enqueue_run(db, repo_big, created_at=t0 + timedelta(minutes=1))
    # Newer cheaper run needs 300s -> $0.033334 + $0.02 = $0.053334, DOES fit $0.06!
    r_cheap = _enqueue_run(db, repo_small, created_at=t0 + timedelta(minutes=2))
    claimed_cheap = _claim(db, tight_cfg, t0 + timedelta(minutes=3))
    assert claimed_cheap is not None
    assert claimed_cheap["id"] == r_cheap
    assert db.get_run(r_expensive)["status"] == "queued"


def test_repo_allowlist_and_pause_and_local_only_protections(tmp_path: Path):
    db = Database(tmp_path / "trust.db")
    r_allowed = _make_repo(db, "trusted-a", timeout_seconds=120, allow_overflow=True)
    r_only_p1 = _make_repo(db, "only-p1", timeout_seconds=120, allow_overflow=True)
    r_not_opted = _make_repo(db, "not-opted", timeout_seconds=120, allow_overflow=False)
    r_net = _make_repo(
        db,
        "private-net",
        timeout_seconds=120,
        allow_overflow=True,
        job_allowed_networks="10.0.0.0/8",
    )
    r_build = _make_repo(
        db, "custom-build", timeout_seconds=120, allow_overflow=True, runner_build="fail"
    )
    t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)

    p1 = OverflowProfile(
        id="p1",
        api_key="k1",
        max_machines=1,
        max_hours=10,
        repos=("only-p1", "trusted-a"),
    )
    p2 = OverflowProfile(
        id="p2",
        api_key="k2",
        max_machines=1,
        max_hours=10,
        repos=("trusted-a",),
    )
    p_wild = OverflowProfile(
        id="wild",
        api_key="k3",
        max_machines=1,
        max_hours=10,
        repos=("*",),
    )
    cfg = Overflow.from_profiles((p1, p2), after_seconds=0)

    # Not opted-in, network exception, custom build and fork stay local even with wildcard profile.
    _enqueue_run(db, r_not_opted, created_at=t0)
    _enqueue_run(db, r_net, created_at=t0)
    _enqueue_run(db, r_build, created_at=t0)
    _enqueue_run(db, r_allowed, created_at=t0, is_fork=True)
    assert _claim(db, Overflow.from_profiles((p_wild,), after_seconds=0), t0) is None

    # Pause p1 -> only-p1 cannot fail over to p2 (not in p2.repos), while trusted-a uses p2!
    db.set_overflow_paused(paused=True, profile_id="p1", now_dt=t0)
    run_only_p1 = _enqueue_run(db, r_only_p1, created_at=t0)
    run_trusted_a = _enqueue_run(db, r_allowed, created_at=t0 + timedelta(seconds=1))
    claimed = _claim(db, cfg, t0 + timedelta(seconds=2))
    assert claimed is not None
    assert claimed["id"] == run_trusted_a
    assert claimed["overflow_profile_id"] == "p2"
    assert db.get_run(run_only_p1)["status"] == "queued"

    # Global pause persists across reopening Database and blocks everything.
    db.set_overflow_paused(paused=True, profile_id=None, now_dt=t0)
    reopened = Database(tmp_path / "trust.db")
    assert reopened.is_overflow_paused() is True
    assert reopened.is_overflow_paused("p1") is True
    assert reopened.is_overflow_paused("p2") is True
    assert _claim(reopened, cfg, t0 + timedelta(seconds=3)) is None

    # Resuming cannot bypass a zero configured cap.
    reopened.set_overflow_paused(paused=False, profile_id=None, now_dt=t0)
    reopened.set_overflow_paused(paused=False, profile_id="p1", now_dt=t0)
    zero_cfg = Overflow.from_profiles(
        (replace(p1, max_hours=0), replace(p2, max_machines=0)), after_seconds=0
    )
    assert _claim(reopened, zero_cfg, t0 + timedelta(seconds=4)) is None


# ---- Begin revalidation and atomic reassignment on definitive refusal ----


def test_revalidate_begin_and_atomic_reassignment_to_later_profile(tmp_path: Path):
    db = Database(tmp_path / "reassign.db")
    repo = _make_repo(db, "demo", timeout_seconds=720)
    t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)

    p1 = OverflowProfile(
        id="p1",
        api_key="k1",
        cpus=4,
        ram_mb=8192,
        max_machines=1,
        max_hours=10,
        max_usd_micros=200_000,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    p2_small = OverflowProfile(
        id="p2-small",
        api_key="k2",
        cpus=2,
        ram_mb=4096,
        max_machines=1,
        max_hours=10,
        max_usd_micros=200_000,
        usd_per_hour_micros=200_000,
        usd_per_start_micros=0,
        repos=("*",),
    )
    p3_backup = OverflowProfile(
        id="p3-backup",
        api_key="k3",
        cpus=8,
        ram_mb=16384,
        max_machines=1,
        max_hours=10,
        max_usd_micros=500_000,
        usd_per_hour_micros=800_000,
        usd_per_start_micros=50_000,
        repos=("*",),
    )
    cfg = Overflow.from_profiles((p1, p2_small, p3_backup), after_seconds=0)

    run_id = _enqueue_run(db, repo, created_at=t0, req_cpus=4.0, req_ram_mb=8192)
    claimed = _claim(db, cfg, t0)
    assert claimed is not None and claimed["overflow_profile_id"] == "p1"

    # Begin revalidation excludes self and marks requested on p1.
    t1 = t0 + timedelta(seconds=10)
    with db.connection(write=True) as conn:
        beg = revalidate_and_mark_requested(conn, cfg, run_id, now=t1, machine_lifetime_seconds=780)
        assert beg.allowed and beg.profile_id == "p1"

    # p1 definitively refuses (NotProvisioned, machine IS NULL).
    # Reassignment skips undersized p2-small and moves the single lease to p3-backup.
    t2 = t1 + timedelta(seconds=5)
    with db.connection(write=True) as conn:
        res = reassign_lease(conn, cfg, run_id, now=t2, failed_profile_id="p1")
        assert res.reassigned and res.profile is not None and res.profile.id == "p3-backup"
        row = conn.execute("SELECT * FROM overflow_leases WHERE run_id = ?", (run_id,)).fetchone()
        assert row["profile_id"] == "p3-backup"
        assert row["requested"] is None
        assert row["machine"] is None
        assert row["usd_per_hour_micros"] == 800_000
        assert row["usd_per_start_micros"] == 50_000
        # p1 now has zero held usage (old hold replaced cleanly).
        ledger = query_month_ledger(conn, 2026, 12, t2)
        assert ledger.for_profile("p1").total_us == 0
        assert ledger.for_profile("p3-backup").held_us == 900_000_000

    # If p3-backup ALSO definitively refuses, there is no later profile -> hold released to zero!
    t3 = t2 + timedelta(seconds=5)
    with db.connection(write=True) as conn:
        beg2 = revalidate_and_mark_requested(
            conn, cfg, run_id, now=t3, machine_lifetime_seconds=780
        )
        assert beg2.allowed and beg2.profile_id == "p3-backup"
        res2 = reassign_lease(
            conn, cfg, run_id, now=t3 + timedelta(seconds=2), failed_profile_id="p3-backup"
        )
        assert not res2.reassigned and res2.released and res2.reason == "no_later_profile"
        summary = get_run_lease_summary(conn, run_id)
        assert summary is not None and summary.state == "released"
        assert summary.duration_us == 0 and summary.estimated_usd_micros == 0
        assert query_month_ledger(conn, 2026, 12, t3 + timedelta(seconds=2)).total_us == 0


def test_uncertain_allocation_with_machine_cannot_be_reassigned(tmp_path: Path):
    db = Database(tmp_path / "uncertain.db")
    repo = _make_repo(db, "demo", timeout_seconds=120)
    t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    p1 = OverflowProfile(id="p1", api_key="k1", max_machines=1, repos=("*",))
    p2 = OverflowProfile(id="p2", api_key="k2", max_machines=1, repos=("*",))
    cfg = Overflow.from_profiles((p1, p2), after_seconds=0)
    run_id = _enqueue_run(db, repo, created_at=t0)
    assert _claim(db, cfg, t0) is not None
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'm-allocated' WHERE run_id = ?",
            (t0.timestamp(), run_id),
        )
        res = reassign_lease(
            conn, cfg, run_id, now=t0 + timedelta(seconds=5), failed_profile_id="p1"
        )
        assert not res.reassigned and not res.released and res.reason == "lease_not_reassignable"
        row = conn.execute(
            "SELECT profile_id, machine, finished FROM overflow_leases WHERE run_id = ?", (run_id,)
        ).fetchone()
        assert (
            row["profile_id"] == "p1"
            and row["machine"] == "m-allocated"
            and row["finished"] is None
        )


def test_revalidate_blocks_on_revoked_opt_in_or_pause(tmp_path: Path):
    db = Database(tmp_path / "revoked.db")
    repo = _make_repo(db, "demo", timeout_seconds=120)
    t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    cfg = Overflow("key", after_seconds=0)
    run_id = _enqueue_run(db, repo, created_at=t0)
    assert _claim(db, cfg, t0) is not None

    with db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET allow_overflow = 0 WHERE id = ?", (repo["id"],))
        dec = revalidate_and_mark_requested(
            conn, cfg, run_id, now=t0 + timedelta(seconds=5), machine_lifetime_seconds=180
        )
        assert not dec.allowed and dec.reason == "policy_revoked"
        assert (
            conn.execute(
                "SELECT requested FROM overflow_leases WHERE run_id = ?", (run_id,)
            ).fetchone()[0]
            is None
        )


# ---- Migration from #74 (v24), unknown costs, rate changes, removed profile, deleted repo ----


def _downgrade_to_v24(path: Path) -> None:
    """Create a fresh database and downgrade its overflow tables to the exact v24 schema."""
    Database(path)
    with sqlite3.connect(path) as conn:
        conn.execute("DROP TABLE overflow_pauses")
        conn.execute("DROP TABLE overflow_leases")
        conn.execute(
            """
            CREATE TABLE overflow_leases (
                run_id TEXT PRIMARY KEY,
                machine TEXT,
                requested REAL,
                started REAL NOT NULL,
                reserved_until REAL NOT NULL,
                finished REAL
            )
            """
        )
        conn.execute("CREATE INDEX overflow_usage ON overflow_leases(reserved_until)")
        conn.execute("DELETE FROM schema_migrations WHERE version = 25")
        conn.commit()


def test_upgrade_from_v24_preserves_open_and_finished_leases_and_fails_closed_on_unknown_cost(
    tmp_path: Path,
):
    old_path = tmp_path / "v24.db"
    fresh_path = tmp_path / "fresh.db"
    Database(fresh_path)
    _downgrade_to_v24(old_path)
    t_dec = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC)
    with sqlite3.connect(old_path) as conn:
        # 1. Legacy settled billable lease (180s).
        conn.execute(
            "INSERT INTO overflow_leases VALUES ('legacy-done', 'm-old', ?, ?, ?, ?)",
            (
                t_dec.timestamp(),
                t_dec.timestamp(),
                t_dec.timestamp() + 900,
                t_dec.timestamp() + 180,
            ),
        )
        # 2. Legacy open lease (still running!).
        conn.execute(
            "INSERT INTO overflow_leases VALUES ('legacy-open', 'm-live', ?, ?, ?, NULL)",
            (t_dec.timestamp() + 300, t_dec.timestamp() + 300, t_dec.timestamp() + 1200),
        )
        # 3. Legacy unrequested/refused lease (must count zero and NOT count as unknown cost).
        conn.execute(
            "INSERT INTO overflow_leases VALUES ('legacy-refused', NULL, NULL, ?, ?, ?)",
            (
                datetime(2027, 1, 5, 12, 0, 0, tzinfo=UTC).timestamp(),
                datetime(2027, 1, 5, 12, 15, 0, tzinfo=UTC).timestamp(),
                datetime(2027, 1, 5, 12, 0, 0, tzinfo=UTC).timestamp(),
            ),
        )
        # 4. Legacy closed lease with no machine ID (must migrate conservatively as closed).
        t_nov = datetime(2026, 11, 10, 12, 0, 0, tzinfo=UTC)
        conn.execute(
            "INSERT INTO overflow_leases VALUES ('legacy-closed-nomid', NULL, ?, ?, ?, ?)",
            (
                t_nov.timestamp(),
                t_nov.timestamp(),
                t_nov.timestamp() + 900,
                t_nov.timestamp() + 180,
            ),
        )
        conn.commit()

    upgraded = Database(old_path)
    assert _schema(old_path) == _schema(fresh_path)

    # Reopening is idempotent.
    Database(old_path)
    assert _schema(old_path) == _schema(fresh_path)

    with upgraded.connection() as conn:
        inferred_flags = {
            r["run_id"]: r["finished_inferred"]
            for r in conn.execute("SELECT run_id, finished_inferred FROM overflow_leases")
        }
        assert inferred_flags == {
            "legacy-done": 0,
            "legacy-open": 0,
            "legacy-refused": 0,
            "legacy-closed-nomid": 0,
        }
        done = get_run_lease_summary(conn, "legacy-done")
        live = get_run_lease_summary(conn, "legacy-open")
        refused = get_run_lease_summary(conn, "legacy-refused")
        closed_nomid = get_run_lease_summary(conn, "legacy-closed-nomid")
        assert done is not None and done.profile_id == "daytona" and done.cost_unknown
        assert (
            live is not None
            and live.profile_id == "daytona"
            and live.usage_pending
            and live.cost_unknown
        )
        assert refused is not None and refused.state == "released" and not refused.cost_unknown
        assert refused.estimated_usd_micros == 0 and refused.duration_us == 0
        assert (
            closed_nomid is not None
            and closed_nomid.profile_id == "daytona"
            and closed_nomid.state == "settled"
            and closed_nomid.machine is None
        )

    # Adding a new USD cap on daytona fails closed in Dec (unknown billable usage),
    # while a priced backup with no global USD cap can still run, and Jan (only a refused
    # unpriced lease) is NOT blocked!
    repo = _make_repo(upgraded, "demo", timeout_seconds=120)
    t_now = t_dec + timedelta(seconds=600)
    run_dec = _enqueue_run(upgraded, repo, created_at=t_now)

    p_daytona = OverflowProfile(
        id="daytona",
        api_key="k1",
        max_machines=2,
        max_hours=10,
        max_usd_micros=50_000_000,
        usd_per_hour_micros=400_000,
        repos=("*",),
    )
    p_backup = OverflowProfile(
        id="backup",
        api_key="k2",
        max_machines=2,
        max_hours=10,
        max_usd_micros=50_000_000,
        usd_per_hour_micros=400_000,
        repos=("*",),
    )

    # Global USD cap blocks BOTH daytona and backup in Dec.
    global_usd_cfg = Overflow.from_profiles(
        (p_daytona, p_backup), after_seconds=0, max_usd_micros=100_000_000
    )
    assert _claim(upgraded, global_usd_cfg, t_now) is None
    with upgraded.connection() as conn:
        snap = budget_snapshot(conn, global_usd_cfg, t_now)
        assert snap.usd.threshold_state == "unknown_blocked"
        assert snap.unknown_cost_leases == 2
        assert snap.profiles[0].usd.threshold_state == "unknown_blocked"

    # Without a global USD cap, daytona fails closed in Dec and backup takes the run.
    per_profile_only = Overflow.from_profiles((p_daytona, p_backup), after_seconds=0)
    claimed_dec = _claim(upgraded, per_profile_only, t_now)
    assert claimed_dec is not None
    assert claimed_dec["id"] == run_dec
    assert claimed_dec["overflow_profile_id"] == "backup"

    # While legacy-open is STILL unconfirmed deleted (machine='m-live', finished IS NULL),
    # its live overrun extends into Jan so Jan ALSO fails closed on unknown cost!
    t_jan = datetime(2027, 1, 6, 12, 0, 0, tzinfo=UTC)
    run_jan = _enqueue_run(upgraded, repo, created_at=t_jan)
    assert _claim(upgraded, global_usd_cfg, t_jan) is None

    # Once legacy-open is confirmed deleted in Dec, Jan has ONLY legacy-refused
    # (requested IS NULL, finished = started) which counts zero and does NOT block Jan!
    with upgraded.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET finished = ? WHERE run_id = 'legacy-open'",
            ((t_dec + timedelta(seconds=600)).timestamp(),),
        )
    claimed_jan = _claim(upgraded, global_usd_cfg, t_jan)
    assert claimed_jan is not None
    assert claimed_jan["id"] == run_jan
    assert claimed_jan["overflow_profile_id"] == "daytona"


def test_rate_change_removed_profile_and_deleted_repo_preserve_history(tmp_path: Path):
    db = Database(tmp_path / "history.db")
    repo = _make_repo(db, "ephemeral-repo", timeout_seconds=720)
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)

    old_profile = OverflowProfile(
        id="retired",
        api_key="k1",
        max_machines=1,
        max_hours=10,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    cfg_v1 = Overflow.from_profiles((old_profile,), after_seconds=0, max_usd_micros=200_000)
    run_id = _enqueue_run(db, repo, created_at=t0)
    assert _claim(db, cfg_v1, t0) is not None
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'm1', finished = ? WHERE run_id = ?",
            (t0.timestamp(), (t0 + timedelta(seconds=180)).timestamp(), run_id),
        )

    # Delete the repository (cascading runs) -> lease usage MUST survive.
    db.delete_repo(repo["id"])
    assert db.get_run(run_id) is None

    # Change rate on the same profile ID -> historical lease MUST NOT be repriced!
    repriced_profile = replace(
        old_profile, usd_per_hour_micros=1_200_000, usd_per_start_micros=100_000
    )
    cfg_v2 = Overflow.from_profiles((repriced_profile,), after_seconds=0, max_usd_micros=200_000)
    with db.connection() as conn:
        snap_v2 = budget_snapshot(conn, cfg_v2, t0 + timedelta(minutes=10))
        assert snap_v2.usd.settled == 40_000  # still $0.04, never repriced!
        assert snap_v2.hours.settled == 180_000_000

    # Remove the profile completely and configure a different profile -> global total still counts it!
    new_profile = OverflowProfile(
        id="fresh",
        api_key="k2",
        max_machines=1,
        max_hours=10,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    cfg_v3 = Overflow.from_profiles((new_profile,), after_seconds=0, max_usd_micros=150_000)
    with db.connection() as conn:
        snap_v3 = budget_snapshot(conn, cfg_v3, t0 + timedelta(minutes=10))
        assert snap_v3.usd.settled == 40_000
        assert snap_v3.usd.remaining == 110_000  # $0.15 - $0.04 = $0.11
        assert len(snap_v3.removed_profiles) == 1
        assert snap_v3.removed_profiles[0].profile_id == "retired"
        assert snap_v3.removed_profiles[0].settled_usd_micros == 40_000

    # New run needing $0.12 cannot fit remaining $0.11 global budget!
    repo2 = _make_repo(db, "new-repo", timeout_seconds=720)
    _enqueue_run(db, repo2, created_at=t0 + timedelta(minutes=10))
    assert _claim(db, cfg_v3, t0 + timedelta(minutes=11)) is None


# ---- Snapshot thresholds, projections and queue reasons ----


def test_snapshot_thresholds_projection_and_queue_block_reasons(tmp_path: Path):
    db = Database(tmp_path / "snap.db")
    p_priced = OverflowProfile(
        id="priced",
        api_key="k1",
        max_machines=2,
        max_hours=10,
        max_usd_micros=1_000_000,  # $1.00
        usd_per_hour_micros=400_000,
        usd_per_start_micros=0,
        repos=("demo",),
    )
    p_unpriced = OverflowProfile(
        id="unpriced",
        api_key="k2",
        max_machines=1,
        max_hours=None,
        max_usd_micros=None,
        usd_per_hour_micros=None,
        repos=("demo",),
    )
    cfg = Overflow.from_profiles((p_priced, p_unpriced), after_seconds=60, max_hours=None)

    # Exact start of month -> projection is None.
    m_start = datetime(2026, 11, 1, 0, 0, 0, tzinfo=UTC)
    with db.connection() as conn:
        s0 = budget_snapshot(conn, cfg, m_start)
        assert s0.period_start == m_start
        assert s0.next_reset == datetime(2026, 12, 1, 0, 0, 0, tzinfo=UTC)
        assert s0.hours.threshold_state == "unlimited"
        assert s0.usd.threshold_state == "no_quote"
        assert s0.profiles[0].usd.projected_month_end is None
        assert s0.profiles[0].usd.threshold_state == "ok"
        assert s0.profiles[1].usd.threshold_state == "no_quote"
        assert s0.profiles[1].hours.threshold_state == "unlimited"

    # Halfway through 30-day month (Nov 16 00:00 UTC) with $0.50 settled -> 50% warning and $1.00 projection.
    half = datetime(2026, 11, 16, 0, 0, 0, tzinfo=UTC)
    with db.connection(write=True) as conn:
        # 4500s at $0.40/hr = $0.50 (500_000 micros).
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, requested, started, reserved_until, finished, profile_id,
                usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('r50', ?, ?, ?, ?, 'priced', 400000, 0)
            """,
            (
                m_start.timestamp(),
                m_start.timestamp(),
                m_start.timestamp() + 5000,
                m_start.timestamp() + 4500,
            ),
        )
    with db.connection() as conn:
        s50 = budget_snapshot(conn, cfg, half)
        assert s50.profiles[0].usd.threshold_state == "warning_50"
        assert s50.profiles[0].usd.projected_month_end == 1_000_000

    # Add $0.30 held (2700s) -> total $0.80 -> 80% warning, projection = $1.00 + $0.30 = $1.30.
    with db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, requested, started, reserved_until, finished, profile_id,
                usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('r80', NULL, ?, ?, NULL, 'priced', 400000, 0)
            """,
            (half.timestamp(), half.timestamp() + 2700),
        )
    with db.connection() as conn:
        s80 = budget_snapshot(conn, cfg, half)
        assert s80.profiles[0].usd.threshold_state == "warning_80"
        assert s80.profiles[0].has_active_hold is True
        assert s80.profiles[0].usd.projected_month_end == 1_300_000

        # Queue block explanations.
        assert "Waiting" in (
            explain_run_overflow_block(
                conn,
                cfg,
                now=half,
                repo_name="demo",
                timeout_seconds=120,
                created_at=half - timedelta(seconds=10),
            )
            or ""
        )
        assert "repository" in (
            explain_run_overflow_block(conn, cfg, now=half, repo_name="other", timeout_seconds=120)
            or ""
        )
        assert "CPU or RAM" in (
            explain_run_overflow_block(
                conn, cfg, now=half, repo_name="demo", timeout_seconds=120, req_ram_mb=32768
            )
            or ""
        )


# ---- Real multi-connection SQLite concurrency races ----


def _race_two_connections(
    db_path: Path,
    cfg: Overflow,
    now: datetime,
    slots_a: list[str],
    slots_b: list[str],
) -> list[dict | None]:
    db_a = Database(db_path)
    db_b = Database(db_path)
    barrier = threading.Barrier(2)
    results: list[dict | None] = [None, None]
    errors: list[BaseException] = []

    def worker(idx: int, db_inst: Database, slots: list[str]) -> None:
        try:
            barrier.wait(timeout=5)
            results[idx] = _claim(db_inst, cfg, now, slots=slots)
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=worker, args=(0, db_a, slots_a))
    t2 = threading.Thread(target=worker, args=(1, db_b, slots_b))
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert not errors, errors
    return results


def test_concurrent_claims_for_last_12_cents_single_profile(tmp_path: Path):
    db_path = tmp_path / "race_single_usd.db"
    db = Database(db_path)
    repo = _make_repo(db, "demo", timeout_seconds=720)
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    _enqueue_run(db, repo, created_at=t0)
    _enqueue_run(db, repo, created_at=t0 + timedelta(seconds=1))

    cfg = Overflow(
        "key",
        after_seconds=0,
        max_machines=4,
        max_hours=100,
        max_usd_micros=120_000,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
    )
    results = _race_two_connections(
        db_path, cfg, t0 + timedelta(seconds=2), ["overflow-0"], ["overflow-1"]
    )
    winners = [r for r in results if r is not None]
    assert len(winners) == 1
    with db.connection() as conn:
        snap = budget_snapshot(conn, cfg, t0 + timedelta(seconds=2))
        assert snap.usd.held == 120_000
        assert snap.usd.remaining == 0
        assert snap.active_machines == 1


def test_concurrent_claims_across_two_profiles_sharing_global_caps(tmp_path: Path):
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)

    # 1. Shared $0.12 global USD cap across two independent profiles (each allowed on a distinct repo).
    p_usd = tmp_path / "race_global_usd.db"
    db_usd = Database(p_usd)
    r1 = _make_repo(db_usd, "repo-a", timeout_seconds=720)
    r2 = _make_repo(db_usd, "repo-b", timeout_seconds=720)
    _enqueue_run(db_usd, r1, created_at=t0)
    _enqueue_run(db_usd, r2, created_at=t0 + timedelta(seconds=1))

    cfg_usd = Overflow.from_profiles(
        (
            OverflowProfile(
                id="p1",
                api_key="k1",
                max_machines=2,
                max_usd_micros=500_000,
                usd_per_hour_micros=400_000,
                usd_per_start_micros=20_000,
                repos=("repo-a",),
            ),
            OverflowProfile(
                id="p2",
                api_key="k2",
                max_machines=2,
                max_usd_micros=500_000,
                usd_per_hour_micros=400_000,
                usd_per_start_micros=20_000,
                repos=("repo-b",),
            ),
        ),
        after_seconds=0,
        max_usd_micros=120_000,
    )
    winners_usd = [
        r
        for r in _race_two_connections(
            p_usd, cfg_usd, t0 + timedelta(seconds=2), ["overflow-0"], ["overflow-1"]
        )
        if r is not None
    ]
    assert len(winners_usd) == 1
    with db_usd.connection() as conn:
        snap = budget_snapshot(conn, cfg_usd, t0 + timedelta(seconds=2))
        assert snap.usd.held == 120_000 and snap.usd.remaining == 0

    # 2. Shared last machine slot (global max_machines = 1).
    p_mach = tmp_path / "race_global_machines.db"
    db_mach = Database(p_mach)
    rm1 = _make_repo(db_mach, "repo-a", timeout_seconds=120)
    rm2 = _make_repo(db_mach, "repo-b", timeout_seconds=120)
    _enqueue_run(db_mach, rm1, created_at=t0)
    _enqueue_run(db_mach, rm2, created_at=t0 + timedelta(seconds=1))
    cfg_mach = Overflow.from_profiles(
        (
            OverflowProfile(id="p1", api_key="k1", max_machines=2, repos=("repo-a",)),
            OverflowProfile(id="p2", api_key="k2", max_machines=2, repos=("repo-b",)),
        ),
        after_seconds=0,
        max_machines=1,
    )
    winners_mach = [
        r
        for r in _race_two_connections(
            p_mach, cfg_mach, t0 + timedelta(seconds=2), ["overflow-0"], ["overflow-1"]
        )
        if r is not None
    ]
    assert len(winners_mach) == 1
    with db_mach.connection() as conn:
        snap = budget_snapshot(conn, cfg_mach, t0 + timedelta(seconds=2))
        assert snap.active_machines == 1 and snap.available_machines == 0

    # 3. Shared last hour allowance (global max_hours = 0.25 = 900s).
    p_hr = tmp_path / "race_global_hours.db"
    db_hr = Database(p_hr)
    rh1 = _make_repo(db_hr, "repo-a", timeout_seconds=720)
    rh2 = _make_repo(db_hr, "repo-b", timeout_seconds=720)
    _enqueue_run(db_hr, rh1, created_at=t0)
    _enqueue_run(db_hr, rh2, created_at=t0 + timedelta(seconds=1))
    cfg_hr = Overflow.from_profiles(
        (
            OverflowProfile(id="p1", api_key="k1", max_machines=2, max_hours=10, repos=("repo-a",)),
            OverflowProfile(id="p2", api_key="k2", max_machines=2, max_hours=10, repos=("repo-b",)),
        ),
        after_seconds=0,
        max_hours=0.25,
    )
    winners_hr = [
        r
        for r in _race_two_connections(
            p_hr, cfg_hr, t0 + timedelta(seconds=2), ["overflow-0"], ["overflow-1"]
        )
        if r is not None
    ]
    assert len(winners_hr) == 1
    with db_hr.connection() as conn:
        snap = budget_snapshot(conn, cfg_hr, t0 + timedelta(seconds=2))
        assert snap.hours.held == 900_000_000 and snap.hours.remaining == 0


def test_queue_fairness_limits_cancellation_and_indexed_month_plan(tmp_path: Path):
    db = Database(tmp_path / "fair.db")
    r_low = _make_repo(db, "low-prio", timeout_seconds=120)
    r_high = _make_repo(db, "high-prio", timeout_seconds=120)
    t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE repos SET queue_priority = 5, max_active_runs = 1 WHERE id = ?", (r_high["id"],)
        )
        conn.execute("UPDATE repos SET queue_priority = 0 WHERE id = ?", (r_low["id"],))

    cfg = Overflow.from_profiles(
        (OverflowProfile(id="p1", api_key="k1", max_machines=3, max_hours=10, repos=("*",)),),
        after_seconds=0,
    )

    r_cancelled = _enqueue_run(db, r_high, created_at=t0, cancel_requested=True)
    r_low_1 = _enqueue_run(db, r_low, created_at=t0 + timedelta(seconds=1))
    r_high_1 = _enqueue_run(db, r_high, created_at=t0 + timedelta(seconds=2))
    r_high_2 = _enqueue_run(db, r_high, created_at=t0 + timedelta(seconds=3))

    # First claim cancels r_cancelled and picks r_high_1 by queue priority.
    c1 = _claim(db, cfg, t0 + timedelta(seconds=10))
    assert c1 is not None and c1["id"] == r_high_1
    assert db.get_run(r_cancelled)["status"] == "cancelled"

    # r_high has max_active_runs = 1, so r_high_2 is skipped and r_low_1 is claimed next.
    c2 = _claim(db, cfg, t0 + timedelta(seconds=11))
    assert c2 is not None and c2["id"] == r_low_1
    assert db.get_run(r_high_2)["status"] == "queued"

    # Verify SQLite uses targeted indexes rather than scanning historical months.
    with db.connection(write=True) as conn:
        for idx in range(50):
            ts = datetime(2025, 1, 1, tzinfo=UTC).timestamp() + idx * 100
            conn.execute(
                "INSERT INTO overflow_leases(run_id, started, reserved_until, finished) VALUES (?, ?, ?, ?)",
                (f"old-{idx}", ts, ts + 900, ts + 60),
            )
    with db.connection() as conn:
        plan = [
            str(r["detail"])
            for r in conn.execute(
                "EXPLAIN QUERY PLAN " + _MONTH_CANDIDATES_SQL,
                {
                    "m_start_bound": datetime(2026, 12, 1, tzinfo=UTC).timestamp() - 1.0,
                    "m_end_s": datetime(2027, 1, 1, tzinfo=UTC).timestamp(),
                    "now_s": t0.timestamp(),
                    "exclude_run_id": None,
                },
            )
        ]
    assert any("overflow_leases_end" in line for line in plan), plan
    assert any("overflow_leases_open" in line for line in plan), plan
    assert not any(line == "SCAN overflow_leases" for line in plan), plan


def test_real_timestamp_rounding_agreement_zero_duration_start_fee_and_utc_boundaries(
    tmp_path: Path,
):
    """summarize_lease and query_month_ledger must agree on every REAL timestamp."""
    db = Database(tmp_path / "rounding.db")
    t_req = 1828834253.2346206
    t_fin = 1828834433.234621
    dt_req = datetime.fromtimestamp(t_req, tz=UTC)
    dt_after = dt_req + timedelta(minutes=10)

    with db.connection(write=True) as conn:
        # Exact reproduced float pair with rate=$0.40/hr + $0.02/start, plus legacy unpriced pair.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('repro-priced', 'm1', ?, ?, ?, ?, 'p1', 400000, 20000)
            """,
            (t_req, t_req, t_req + 900.0, t_fin),
        )
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('repro-legacy', 'm2', ?, ?, ?, ?, 'daytona', NULL, NULL)
            """,
            (t_req, t_req, t_req + 900.0, t_fin),
        )
        # Zero measured time when requested counts the start fee once.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('zero-requested', 'm3', ?, ?, ?, ?, 'zero-p', 400000, 20000)
            """,
            (t_req, t_req, t_req + 900.0, t_req),
        )
        # Unrequested refund never counts a start fee.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('refunded', NULL, NULL, ?, ?, ?, 'refund-p', 400000, 20000)
            """,
            (t_req, t_req + 900.0, t_req),
        )
        assert release_unrequested_lease(conn, "refunded") is False  # already finished

    with db.connection() as conn:
        ledger = query_month_ledger(conn, dt_req.year, dt_req.month, dt_after)
        s_priced = get_run_lease_summary(conn, "repro-priced", now=dt_after)
        s_legacy = get_run_lease_summary(conn, "repro-legacy", now=dt_after)
        s_zero = get_run_lease_summary(conn, "zero-requested", now=dt_after)
        s_ref = get_run_lease_summary(conn, "refunded", now=dt_after)
        assert s_priced is not None and s_legacy is not None
        assert s_zero is not None and s_ref is not None

        assert s_priced.duration_us == 180_000_000
        assert s_priced.estimated_usd_micros == 40_000
        assert ledger.for_profile("p1").settled_us == s_priced.duration_us
        assert ledger.for_profile("p1").settled_usd_micros == s_priced.estimated_usd_micros

        assert s_legacy.duration_us == 180_000_000 and s_legacy.cost_unknown
        assert ledger.for_profile("daytona").settled_us == s_legacy.duration_us
        assert ledger.for_profile("daytona").settled_unknown_us == s_legacy.duration_us
        assert ledger.for_profile("daytona").settled_unknown_leases == 1

        assert s_zero.duration_us == 0 and s_zero.estimated_usd_micros == 20_000
        assert ledger.for_profile("zero-p").settled_us == 0
        assert ledger.for_profile("zero-p").settled_usd_micros == 20_000

        assert s_ref.state == "released" and s_ref.duration_us == 0
        assert s_ref.estimated_usd_micros == 0
        assert ledger.for_profile("refund-p").total_us == 0
        assert ledger.for_profile("refund-p").total_usd_micros == 0

    # Differential check over close float fractions, realistic rates and exact UTC boundaries.
    diff_db = Database(tmp_path / "differential.db")
    midnight_ts = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC).timestamp()
    cases: list[tuple[str, float, float, int | None, int | None]] = [
        # Sub-microsecond float rounding onto exact Jan 1 midnight at zero duration.
        ("edge-round-midnight", midnight_ts - 3e-7, midnight_ts - 3e-7, 400_000, 20_000),
        # Cross-midnight fractional lease with per-month round-up.
        ("edge-cross-frac", midnight_ts - 1.000001, midnight_ts + 0.000001, 400_000, 20_000),
    ]
    rates = (400_000, 730_000, 1_250_000, None)
    for idx in range(250):
        start_s = 1828834253.0 + idx * 0.00000037
        dur_s = 180.0 + (idx % 7) * 0.00000041
        rate = rates[idx % len(rates)]
        start_fee = None if rate is None else (20_000 if idx % 2 == 0 else 0)
        cases.append((f"diff-{idx}", start_s, start_s + dur_s, rate, start_fee))

    with diff_db.connection(write=True) as conn:
        conn.executemany(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES (?, 'm', ?, ?, ?, ?, ?, ?, ?)
            """,
            [(rid, s, s, s + 900.0, f, rid, rate, fee) for rid, s, f, rate, fee in cases],
        )

    check_now = datetime(2028, 2, 1, 0, 0, 0, tzinfo=UTC)
    with diff_db.connection() as conn:
        rows = conn.execute("SELECT * FROM overflow_leases").fetchall()
        ledgers: dict[tuple[int, int], object] = {}
        for row in rows:
            summary = summarize_lease(row, now=check_now)
            for m in summary.months:
                key = (m.year, m.month)
                if key not in ledgers:
                    ledgers[key] = query_month_ledger(conn, m.year, m.month, check_now)
                p_usage = ledgers[key].for_profile(summary.profile_id)  # type: ignore[attr-defined]
                assert p_usage.settled_us == m.duration_us, summary.run_id
                if m.total_usd_micros is None:
                    assert p_usage.settled_unknown_leases == 1, summary.run_id
                else:
                    assert p_usage.settled_usd_micros == m.total_usd_micros, summary.run_id

        # Specifically verify edge-round-midnight counts start fee in Jan 2027 only, not Dec 2026.
        dec_l = query_month_ledger(conn, 2026, 12, check_now)
        jan_l = query_month_ledger(conn, 2027, 1, check_now)
        assert dec_l.for_profile("edge-round-midnight").settled_usd_micros == 0
        assert jan_l.for_profile("edge-round-midnight").settled_usd_micros == 20_000
        # Cross-midnight fractional lease rounds up in both Dec and Jan separately.
        assert dec_l.for_profile("edge-cross-frac").settled_usd_micros == 20_112
        assert jan_l.for_profile("edge-cross-frac").settled_usd_micros == 1


def test_revalidate_refuses_stale_claim_on_rate_change_without_overwriting_price(tmp_path: Path):
    db = Database(tmp_path / "frozen_rate.db")
    repo = _make_repo(db, "demo", timeout_seconds=720)
    t0 = datetime(2026, 12, 15, 10, 0, 0, tzinfo=UTC)

    p1 = OverflowProfile(
        id="p1",
        api_key="k1",
        max_machines=2,
        max_usd_micros=500_000,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    p2 = OverflowProfile(
        id="p2",
        api_key="k2",
        max_machines=2,
        max_usd_micros=500_000,
        usd_per_hour_micros=600_000,
        usd_per_start_micros=30_000,
        repos=("*",),
    )
    cfg_v1 = Overflow.from_profiles((p1, p2), after_seconds=0)
    run_id = _enqueue_run(db, repo, created_at=t0)
    claimed = _claim(db, cfg_v1, t0)
    assert claimed is not None and claimed["overflow_profile_id"] == "p1"

    # Change p1's hourly rate or start fee before begin -> revalidate must refuse without repricing.
    for mutated_p1 in (
        replace(p1, usd_per_hour_micros=800_000),
        replace(p1, usd_per_start_micros=50_000),
        replace(p1, max_usd_micros=None, usd_per_hour_micros=None, usd_per_start_micros=None),
    ):
        cfg_changed = Overflow.from_profiles((mutated_p1, p2), after_seconds=0)
        with db.connection(write=True) as conn:
            dec = revalidate_and_mark_requested(
                conn,
                cfg_changed,
                run_id,
                now=t0 + timedelta(seconds=5),
                machine_lifetime_seconds=900,
            )
            assert not dec.allowed and dec.reason == "rate_changed"
            row = conn.execute(
                "SELECT requested, usd_per_hour_micros, usd_per_start_micros FROM overflow_leases WHERE run_id = ?",
                (run_id,),
            ).fetchone()
            assert row["requested"] is None
            assert row["usd_per_hour_micros"] == 400_000
            assert row["usd_per_start_micros"] == 20_000

    # Reassignment to p2 gets p2's own new quote and passes begin under p2's rate.
    with db.connection(write=True) as conn:
        reassigned = reassign_lease(
            conn, cfg_v1, run_id, now=t0 + timedelta(seconds=10), failed_profile_id="p1"
        )
        assert reassigned.reassigned and reassigned.profile is not None
        assert reassigned.profile.id == "p2"
        beg = revalidate_and_mark_requested(
            conn, cfg_v1, run_id, now=t0 + timedelta(seconds=12), machine_lifetime_seconds=900
        )
        assert beg.allowed and beg.profile_id == "p2"
        row = conn.execute(
            "SELECT usd_per_hour_micros, usd_per_start_micros FROM overflow_leases WHERE run_id = ?",
            (run_id,),
        ).fetchone()
        assert row["usd_per_hour_micros"] == 600_000
        assert row["usd_per_start_micros"] == 30_000


def test_concurrent_v24_migration_25_with_barrier_before_begin_immediate(tmp_path: Path):
    """Two connections racing Migration 25 on a v24 database must both succeed cleanly."""
    v24_path = tmp_path / "v24_race.db"
    fresh_path = tmp_path / "fresh.db"
    Database(fresh_path)
    _downgrade_to_v24(v24_path)

    t0 = datetime(2026, 12, 10, 12, 0, 0, tzinfo=UTC).timestamp()
    with sqlite3.connect(v24_path) as conn:
        conn.execute(
            "INSERT INTO overflow_leases VALUES ('legacy-open', 'm-1', ?, ?, ?, NULL)",
            (t0, t0, t0 + 900.0),
        )
        conn.commit()

    # Run SCHEMA once as Database._migrate does, then synchronize both connections right before
    # BEGIN IMMEDIATE inside migrate_overflow_budgets using set_trace_callback + Barrier(2).
    with sqlite3.connect(v24_path) as prep:
        prep.executescript(SCHEMA)

    barrier = threading.Barrier(2)
    errors: list[BaseException] = []

    def upgrade_worker() -> None:
        conn = sqlite3.connect(v24_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        hit_begin = False

        def trace(sql: str) -> None:
            nonlocal hit_begin
            if not hit_begin and sql.strip().upper().startswith("BEGIN IMMEDIATE"):
                hit_begin = True
                barrier.wait(timeout=5)

        conn.set_trace_callback(trace)
        try:
            migrate_overflow_budgets(conn, "2026-12-10T12:00:00.000000Z")
        except BaseException as exc:  # noqa: BLE001
            errors.append(exc)
        finally:
            conn.close()

    t1 = threading.Thread(target=upgrade_worker)
    t2 = threading.Thread(target=upgrade_worker)
    t1.start()
    t2.start()
    t1.join(timeout=10)
    t2.join(timeout=10)
    assert not errors, errors
    assert _schema(v24_path) == _schema(fresh_path)
    upgraded = Database(v24_path)
    with upgraded.connection() as conn:
        summary = get_run_lease_summary(conn, "legacy-open")
        assert summary is not None
        assert summary.profile_id == "daytona"
        assert summary.cost_unknown and summary.usage_pending


def test_backup_and_restore_preserve_leases_and_pause_state(tmp_path: Path):
    src_path = tmp_path / "source.db"
    dst_path = tmp_path / "restored.db"
    db = Database(src_path)
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
    profile = OverflowProfile(
        id="primary",
        api_key="k1",
        max_machines=2,
        max_usd_micros=500_000,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    cfg = Overflow.from_profiles((profile,), after_seconds=0, max_machines=None)
    with db.connection(write=True) as conn:
        reserve(conn, "run-saved", t0, 720, profile=profile)
        conn.execute(
            "UPDATE overflow_leases SET requested = ?, machine = 'm1', finished = ? WHERE run_id = 'run-saved'",
            (t0.timestamp(), (t0 + timedelta(seconds=180)).timestamp()),
        )
    db.set_overflow_paused(paused=True, profile_id="primary", now_dt=t0)

    with sqlite3.connect(src_path) as src_conn, sqlite3.connect(dst_path) as dst_conn:
        src_conn.backup(dst_conn)

    restored = Database(dst_path)
    assert restored.is_overflow_paused("primary") is True
    assert restored.is_overflow_paused() is False
    with restored.connection() as conn:
        snap = budget_snapshot(conn, cfg, t0 + timedelta(minutes=5))
        assert snap.usd.settled == 40_000
        assert snap.profiles[0].paused is True
        assert available(conn, cfg, t0 + timedelta(minutes=5)).machines == 0


def test_prerelease_v25_database_without_last_seen_reopens_safely(tmp_path: Path):
    """A pre-release v25 DB missing last_seen gains the column and matches fresh schema."""
    old_path = tmp_path / "prerelease_v25.db"
    fresh_path = tmp_path / "fresh.db"
    Database(fresh_path)
    Database(old_path)
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC).timestamp()

    with sqlite3.connect(old_path) as conn:
        conn.execute("DROP TABLE overflow_leases")
        conn.execute(
            """
            CREATE TABLE overflow_leases (
                run_id TEXT PRIMARY KEY,
                machine TEXT,
                requested REAL,
                started REAL NOT NULL,
                reserved_until REAL NOT NULL,
                finished REAL,
                profile_id TEXT NOT NULL DEFAULT 'daytona',
                timeout_seconds INTEGER,
                usd_per_hour_micros INTEGER,
                usd_per_start_micros INTEGER
            )
            """
        )
        conn.execute("CREATE INDEX overflow_usage ON overflow_leases(reserved_until)")
        conn.execute(
            "CREATE INDEX overflow_leases_end ON overflow_leases(COALESCE(finished, reserved_until))"
        )
        conn.execute(
            "CREATE INDEX overflow_leases_open ON overflow_leases(reserved_until, profile_id) "
            "WHERE finished IS NULL"
        )
        conn.execute(
            """
            INSERT INTO overflow_leases VALUES (
                'existing-open', 'm1', ?, ?, ?, NULL, 'primary', 720, 400000, 20000
            )
            """,
            (t0, t0, t0 + 900.0),
        )
        conn.commit()

    reopened = Database(old_path)
    assert _schema(old_path) == _schema(fresh_path)
    # Second open is a clean no-op.
    Database(old_path)
    assert _schema(old_path) == _schema(fresh_path)
    with reopened.connection() as conn:
        summary = get_run_lease_summary(
            conn, "existing-open", now=datetime.fromtimestamp(t0 + 100.0, tz=UTC)
        )
        assert summary is not None
        assert summary.profile_id == "primary"
        assert summary.machine == "m1"
        assert summary.estimated_usd_micros == 120_000
        assert (
            conn.execute(
                "SELECT finished_inferred FROM overflow_leases WHERE run_id = 'existing-open'"
            ).fetchone()[0]
            == 0
        )


def test_prerelease_v25_database_without_finished_inferred_reopens_safely(tmp_path: Path):
    """A pre-release v25 DB missing finished_inferred gains the default 0 marker and CHECK."""
    old_path = tmp_path / "prerelease_v25_no_inferred.db"
    fresh_path = tmp_path / "fresh.db"
    Database(fresh_path)
    Database(old_path)
    t0 = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC).timestamp()

    with sqlite3.connect(old_path) as conn:
        conn.execute("DROP TABLE overflow_leases")
        conn.execute(
            """
            CREATE TABLE overflow_leases (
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
                last_seen REAL
            )
            """
        )
        conn.execute("CREATE INDEX overflow_usage ON overflow_leases(reserved_until)")
        conn.execute(
            "CREATE INDEX overflow_leases_end ON overflow_leases(COALESCE(finished, reserved_until))"
        )
        conn.execute(
            "CREATE INDEX overflow_leases_open ON overflow_leases(reserved_until, profile_id) "
            "WHERE finished IS NULL"
        )
        conn.execute(
            """
            INSERT INTO overflow_leases VALUES
                ('open-row', 'm1', ?, ?, ?, NULL, 'primary', 720, 400000, 20000, ?),
                ('closed-known', 'm2', ?, ?, ?, ?, 'primary', 720, 400000, 20000, ?),
                ('closed-unknown', NULL, ?, ?, ?, ?, 'primary', 720, 400000, 20000, NULL)
            """,
            (
                t0,
                t0,
                t0 + 900.0,
                t0 + 100.0,
                t0,
                t0,
                t0 + 900.0,
                t0 + 180.0,
                t0 + 150.0,
                t0,
                t0,
                t0 + 900.0,
                t0 + 125.0,
            ),
        )
        conn.commit()

    reopened = Database(old_path)
    assert _schema(old_path) == _schema(fresh_path)
    Database(old_path)
    assert _schema(old_path) == _schema(fresh_path)

    with reopened.connection(write=True) as conn:
        flags = {
            r["run_id"]: r["finished_inferred"]
            for r in conn.execute("SELECT run_id, finished_inferred FROM overflow_leases")
        }
        assert flags == {"open-row": 0, "closed-known": 0, "closed-unknown": 0}
        reserve(conn, "fresh-row", datetime.fromtimestamp(t0, tz=UTC), 720)
        assert (
            conn.execute(
                "SELECT finished_inferred FROM overflow_leases WHERE run_id = 'fresh-row'"
            ).fetchone()[0]
            == 0
        )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE overflow_leases SET finished_inferred = 2 WHERE run_id = 'fresh-row'"
            )
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE overflow_leases SET finished_inferred = -1 WHERE run_id = 'fresh-row'"
            )


def test_claim_next_run_samples_wall_clock_after_acquiring_write_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """If acquiring the SQLite writer crosses UTC midnight, claim evaluates the new month."""
    db = Database(tmp_path / "claim_rollover.db")
    repo = _make_repo(db, "demo", timeout_seconds=720)
    pre_midnight = datetime(2027, 12, 31, 23, 59, 59, tzinfo=UTC)
    _enqueue_run(db, repo, created_at=pre_midnight - timedelta(seconds=10))

    cfg = Overflow.from_profiles(
        (
            OverflowProfile(
                id="p1",
                api_key="k1",
                max_machines=1,
                usd_per_hour_micros=400_000,
                usd_per_start_micros=20_000,
                repos=("*",),
            ),
        ),
        after_seconds=0,
        max_machines=1,
        max_usd_micros=100_000,  # $0.10 fits Dec/Jan split (1s+start in Dec, 899s in Jan)
    )

    clock = [pre_midnight]
    monkeypatch.setattr(
        db,
        "_normalize_utc_dt",
        staticmethod(lambda dt: clock[0] if dt is None else dt),
    )
    orig_conn = db.connection

    @contextlib.contextmanager
    def delayed_connection(write: bool = False, *, snapshot: bool = False):
        with orig_conn(write=write, snapshot=snapshot) as conn:
            if write:
                # Simulate a 2-second wait to acquire BEGIN IMMEDIATE across UTC midnight.
                clock[0] = clock[0] + timedelta(seconds=2)
            yield conn

    monkeypatch.setattr(db, "connection", delayed_connection)

    # Now at 2028-01-01 00:00:01 UTC, the entire $0.12 falls in January and exceeds $0.10.
    claimed = db.claim_next_run(
        healthy_slots=["overflow-0"],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=None,
        remote=cfg,
    )
    assert claimed is None
    with orig_conn() as conn:
        assert conn.execute("SELECT COUNT(*) FROM overflow_leases").fetchone()[0] == 0
        total_active, _ = query_active_machines(conn, clock[0])
        assert total_active == 0

    # Without delay at 23:59:59 UTC (explicit clock or no lock advance), the split fits cleanly.
    monkeypatch.setattr(db, "connection", orig_conn)
    clock[0] = pre_midnight
    claimed_ok = db.claim_next_run(
        healthy_slots=["overflow-0"],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=None,
        remote=cfg,
    )
    assert claimed_ok is not None
    with orig_conn() as conn:
        dec = query_month_ledger(conn, 2027, 12, pre_midnight)
        jan = query_month_ledger(conn, 2028, 1, pre_midnight)
        assert dec.held_usd_micros == 20_112
        assert jan.held_usd_micros == 99_889


def test_fork_rerun_and_embedded_credential_skipped_at_admission_begin_and_reassign(
    tmp_path: Path,
):
    """Admission, queue explanation, begin and reassign all skip fork reruns and credential URLs."""
    db = Database(tmp_path / "preflight_trust.db")
    t0 = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    r_fork_repo = _make_repo(db, "fork-repo", timeout_seconds=720, allow_overflow=True)
    r_cred_repo = _make_repo(db, "cred-repo", timeout_seconds=720, allow_overflow=True)
    r_ssh_repo = _make_repo(db, "ssh-repo", timeout_seconds=720, allow_overflow=True)
    r_ok_repo = _make_repo(db, "ok-repo", timeout_seconds=720, allow_overflow=True)
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE repos SET git_url = 'https://user:fixture@example.invalid/cred.git' WHERE id = ?",
            (r_cred_repo["id"],),
        )
        conn.execute(
            "UPDATE repos SET git_url = 'ssh://git@example.invalid/ssh-repo.git' WHERE id = ?",
            (r_ssh_repo["id"],),
        )

    cfg = Overflow.from_profiles(
        (
            OverflowProfile(
                id="p1",
                api_key="k1",
                max_machines=1,
                usd_per_hour_micros=400_000,
                usd_per_start_micros=20_000,
                repos=("*",),
            ),
            OverflowProfile(
                id="p2",
                api_key="k2",
                max_machines=1,
                usd_per_hour_micros=400_000,
                usd_per_start_micros=20_000,
                repos=("*",),
            ),
        ),
        after_seconds=0,
        max_machines=1,
        max_usd_micros=120_000,  # Exactly one 720s run ($0.12)
    )

    # Queue fork reruns (1-hop and 2-hop) and embedded-credential run ahead of the eligible run.
    orig_fork = _enqueue_run(db, r_fork_repo, created_at=t0 - timedelta(seconds=50), is_fork=True)
    db.finish_run(orig_fork, status="failed", exit_code=1)
    fork_rerun_1 = _enqueue_run(db, r_fork_repo, created_at=t0 - timedelta(seconds=40))
    fork_rerun_2 = _enqueue_run(db, r_fork_repo, created_at=t0 - timedelta(seconds=30))
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (orig_fork, fork_rerun_1))
        conn.execute(
            "UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (fork_rerun_1, fork_rerun_2)
        )
    cred_run = _enqueue_run(db, r_cred_repo, created_at=t0 - timedelta(seconds=20))
    ok_run = _enqueue_run(db, r_ok_repo, created_at=t0 - timedelta(seconds=10))

    # Queue explanation keeps local-only wait reasons for fork reruns and credential URLs.
    reasons = db.explain_queued_runs(
        healthy_slots=[],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=t0,
        remote=cfg,
    )
    assert reasons[fork_rerun_1] == "No free slot"
    assert reasons[fork_rerun_2] == "No free slot"
    assert reasons[cred_run] == "No free slot"
    assert reasons[ok_run] == "Ready to start on overflow"

    # Admission gives the sole slot and $0.12 budget to ok_run, leaving zero leases on skipped runs.
    claimed = _claim(db, cfg, t0, slots=["overflow-0"])
    assert claimed is not None and claimed["id"] == ok_run
    assert claimed["overflow_profile_id"] == "p1"
    with db.connection() as conn:
        leased_ids = [r[0] for r in conn.execute("SELECT run_id FROM overflow_leases").fetchall()]
        assert leased_ids == [ok_run]

    # Begin and reassign both reject late fork-rerun linkage and late embedded-credential edits.
    with db.connection(write=True) as conn:
        conn.execute("UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (orig_fork, ok_run))
        begin_fork = revalidate_and_mark_requested(
            conn, cfg, ok_run, now=t0, machine_lifetime_seconds=900, expected_profile_id="p1"
        )
        assert not begin_fork.allowed and begin_fork.reason == "policy_revoked"
        reassign_fork = reassign_lease(
            conn, cfg, ok_run, now=t0, failed_profile_id="p1", remaining_timeout_seconds=720
        )
        assert not reassign_fork.reassigned and reassign_fork.released
        assert reassign_fork.reason == "policy_revoked"
        # Reset lease open and clear fork link to test late embedded-credential edit.
        conn.execute("UPDATE runs SET rerun_of_run_id = NULL WHERE id = ?", (ok_run,))
        conn.execute("UPDATE overflow_leases SET finished = NULL WHERE run_id = ?", (ok_run,))
        conn.execute(
            "UPDATE repos SET git_url = 'https://token@example.invalid/ok.git' WHERE id = ?",
            (r_ok_repo["id"],),
        )
        begin_cred = revalidate_and_mark_requested(
            conn, cfg, ok_run, now=t0, machine_lifetime_seconds=900, expected_profile_id="p1"
        )
        assert not begin_cred.allowed and begin_cred.reason == "policy_revoked"
        reassign_cred = reassign_lease(
            conn, cfg, ok_run, now=t0, failed_profile_id="p1", remaining_timeout_seconds=720
        )
        assert not reassign_cred.reassigned and reassign_cred.released
        assert reassign_cred.reason == "policy_revoked"

    # ssh://git@... origins without password, query or fragment remain eligible for overflow.
    db.release_run_reservation(ok_run)
    ssh_run = _enqueue_run(db, r_ssh_repo, created_at=t0 - timedelta(seconds=5))
    claimed_ssh = _claim(db, cfg, t0, slots=["overflow-0"])
    assert claimed_ssh is not None and claimed_ssh["id"] == ssh_run


# ---- Pass 1C availability, minimum-job affordability, boundary splits and fork query plan ----


def test_idle_slots_allocates_global_usd_in_priority_order_across_heterogeneous_profiles(
    tmp_path: Path,
):
    """Two 1-machine profiles ($0.40/h and $1.80/h) under a $0.10 server cap fit only 1 slot."""
    db = Database(tmp_path / "hetero.db")
    t0 = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    repo = _make_repo(db, "demo", timeout_seconds=1)
    _enqueue_run(db, repo, created_at=t0)
    _enqueue_run(db, repo, created_at=t0)

    p1 = OverflowProfile(
        id="cheap",
        api_key="k1",
        max_machines=1,
        usd_per_hour_micros=400_000,  # 181s -> 20_112 micros
        usd_per_start_micros=0,
        repos=("*",),
    )
    p2 = OverflowProfile(
        id="expensive",
        api_key="k2",
        max_machines=1,
        usd_per_hour_micros=1_800_000,  # 181s -> 90_500 micros
        usd_per_start_micros=0,
        repos=("*",),
    )
    cfg = Overflow.from_profiles(
        (p1, p2),
        after_seconds=0,
        max_machines=2,
        max_hours=10.0,
        max_usd_micros=100_000,  # $0.10 fits 20_112 + 0, not 20_112 + 90_500
    )

    with db.connection() as conn:
        ready, detail = idle_overflow_slots(conn, cfg, t0)
        snap = budget_snapshot(conn, cfg, t0)
    assert ready == 1
    assert "USD budget" in detail
    # Both profiles are individually eligible under current shared limits before priority claims.
    assert snap.can_accept_new is True and snap.block_reason is None
    assert snap.profiles[0].can_accept_new is True and snap.profiles[1].can_accept_new is True

    # Real sequential claims match exactly 1 claim on cheap, then 0 on expensive.
    c1 = _claim(db, cfg, t0, slots=["overflow-0", "overflow-1"])
    assert c1 is not None and c1["overflow_profile_id"] == "cheap"
    assert _claim(db, cfg, t0, slots=["overflow-0", "overflow-1"]) is None

    with db.connection() as conn:
        ready_after, detail_after = idle_overflow_slots(conn, cfg, t0)
        snap_after = budget_snapshot(conn, cfg, t0)
    assert ready_after == 0
    assert "USD budget" in detail_after
    assert snap_after.can_accept_new is False
    assert snap_after.block_reason == "all_profiles_blocked"
    assert snap_after.profiles[0].block_reason == "profile_machines_full"
    assert snap_after.profiles[1].block_reason == "global_usd_insufficient"


async def test_drained_profile_excluded_from_readiness_and_snapshot_while_cleanup_continues(
    tmp_path: Path,
):
    """A sole profile with repos=[] reports 0 ready and cannot accept new runs, yet still sweeps."""
    from act_ci.overflow import Pool

    db = Database(tmp_path / "drained.db")
    t0 = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    repo = _make_repo(db, "demo", timeout_seconds=1)
    _enqueue_run(db, repo, created_at=t0)

    drained = OverflowProfile(
        id="draining",
        api_key="k1",
        max_machines=2,
        max_hours=None,
        max_usd_micros=None,
        repos=(),
    )
    cfg = Overflow.from_profiles(
        (drained,),
        after_seconds=0,
        max_machines=2,
        max_hours=None,
        max_usd_micros=None,
    )

    with db.connection() as conn:
        ready, detail = idle_overflow_slots(conn, cfg, t0)
        snap = budget_snapshot(conn, cfg, t0)
    assert ready == 0
    assert "allowed repositories" in detail.lower()
    assert snap.can_accept_new is False
    assert snap.block_reason == "profile_no_repos"
    assert snap.profiles[0].can_accept_new is False
    assert snap.profiles[0].block_reason == "profile_no_repos"
    assert _claim(db, cfg, t0, slots=["overflow-0", "overflow-1"]) is None

    # Cleanup sweep still deletes orphaned machines on the drained profile.
    deleted: list[str] = []

    class _FakeDrainedClient:
        def __init__(self) -> None:
            self.live: dict[str, dict[str, str]] = {}

        async def machines(self, owner: str):
            for mid, labels in list(self.live.items()):
                if labels["konro"] == owner:
                    yield mid, labels["run"]

        async def delete(self, machine_id: str) -> None:
            deleted.append(machine_id)
            self.live.pop(machine_id, None)

        async def close(self) -> None:
            pass

    client = _FakeDrainedClient()
    pool = Pool(db, {"draining": client})
    client.live["orphan-drained-1"] = {"konro": pool.owner_for("draining"), "run": "old-run"}
    await pool.sweep()
    assert deleted == ["orphan-drained-1"]
    assert not client.live


def test_profile_pause_remains_unready_after_server_resume(tmp_path: Path):
    """A profile with its own pause stays blocked in snapshot and idle slots after server resumes."""
    db = Database(tmp_path / "profile_pause.db")
    t0 = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    cfg = Overflow.from_profiles(
        (
            OverflowProfile(id="p1", api_key="k1", max_machines=1, repos=("*",)),
            OverflowProfile(id="p2", api_key="k2", max_machines=1, repos=("*",)),
        ),
        after_seconds=0,
        max_machines=2,
        max_hours=10.0,
    )
    with db.connection(write=True) as conn:
        set_overflow_paused(conn, paused=True, profile_id="p1", now=t0)
        set_overflow_paused(conn, paused=True, profile_id=None, now=t0)
        set_overflow_paused(conn, paused=False, profile_id=None, now=t0)

    with db.connection() as conn:
        ready, detail = idle_overflow_slots(conn, cfg, t0)
        snap = budget_snapshot(conn, cfg, t0)
    assert ready == 1
    assert "paused" in detail.lower()
    assert snap.can_accept_new is True
    assert snap.profiles[0].paused is True
    assert snap.profiles[0].effectively_paused is True
    assert snap.profiles[0].can_accept_new is False
    assert snap.profiles[0].block_reason == "profile_paused"
    assert snap.profiles[1].can_accept_new is True

    # When p1 is the sole profile, resuming the server keeps both snapshot and idle slots at 0.
    sole_cfg = Overflow.from_profiles((cfg.profiles[0],), after_seconds=0, max_machines=1)
    with db.connection() as conn:
        sole_ready, sole_detail = idle_overflow_slots(conn, sole_cfg, t0)
        sole_snap = budget_snapshot(conn, sole_cfg, t0)
    assert sole_ready == 0 and "paused" in sole_detail.lower()
    assert sole_snap.can_accept_new is False and sole_snap.block_reason == "profile_paused"


def test_minimum_job_insufficiency_and_utc_month_boundary_match_admission(tmp_path: Path):
    """Snapshot and idle_overflow_slots agree with 1s admission for tight caps and UTC boundaries."""
    db = Database(tmp_path / "min_boundary.db")

    # 1. Opus #6 case: $10.00 cap with $9.99 used at $0.24/h (181s costs 12_067 micros > 10_000 left).
    t_mid = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    cfg_opus = Overflow(
        "k",
        after_seconds=0,
        max_machines=2,
        max_hours=100.0,
        max_usd_micros=10_000_000,
        usd_per_hour_micros=240_000,
        usd_per_start_micros=0,
    )
    with db.connection(write=True) as conn:
        # 149_850 s at $0.24/h equals $9.99 exactly.
        t_seed = datetime(2026, 6, 1, 0, 0, 0, tzinfo=UTC).timestamp()
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, usd_per_hour_micros, usd_per_start_micros
            ) VALUES ('seed-999', 'm0', ?, ?, ?, ?, 'daytona', 240000, 0)
            """,
            (t_seed, t_seed, t_seed + 149_850, t_seed + 149_850),
        )

    with db.connection() as conn:
        snap = budget_snapshot(conn, cfg_opus, t_mid)
        ready, detail = idle_overflow_slots(conn, cfg_opus, t_mid)
        chosen, _ = AdmissionContext(conn, cfg_opus, t_mid).select_profile(
            repo_name="demo", timeout_seconds=1, req_ram_mb=None, req_cpus=None
        )
    assert chosen is None
    assert ready == 0 and "USD budget" in detail
    assert snap.can_accept_new is False
    assert snap.block_reason == "global_usd_insufficient"
    assert snap.profiles[0].can_accept_new is False
    assert snap.profiles[0].block_reason == "global_usd_insufficient"
    # Meter keeps exact remaining microdollars, actual percentage and warning_80 (not exhausted).
    assert snap.usd.remaining == 10_000
    assert snap.usd.percent_used == pytest.approx(99.9)
    assert snap.usd.threshold_state == "warning_80"

    # Raising cap to leave exactly 12_067 micros ($10.002067) allows 1 minimum run, 12_066 blocks.
    cfg_exact = replace(cfg_opus, max_usd_micros=9_990_000 + 12_067)
    cfg_short = replace(cfg_opus, max_usd_micros=9_990_000 + 12_066)
    with db.connection() as conn:
        assert budget_snapshot(conn, cfg_short, t_mid).can_accept_new is False
        assert idle_overflow_slots(conn, cfg_short, t_mid)[0] == 0
        assert budget_snapshot(conn, cfg_exact, t_mid).can_accept_new is True
        assert idle_overflow_slots(conn, cfg_exact, t_mid)[0] == 1

    # 2. Tiny shared cap $0.001 with $0.40/h + $0.02/start: remaining > 0, ok meter, 0 ready, blocked.
    with db.connection(write=True) as conn:
        conn.execute("DELETE FROM overflow_leases")
    cfg_tiny = Overflow(
        "k",
        after_seconds=0,
        max_machines=2,
        max_hours=100.0,
        max_usd_micros=1_000,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
    )
    with db.connection() as conn:
        tiny_snap = budget_snapshot(conn, cfg_tiny, t_mid)
        tiny_ready, tiny_detail = idle_overflow_slots(conn, cfg_tiny, t_mid)
    assert tiny_ready == 0 and "USD budget" in tiny_detail
    assert tiny_snap.can_accept_new is False
    assert tiny_snap.block_reason == "global_usd_insufficient"
    assert tiny_snap.usd.remaining == 1_000
    assert tiny_snap.usd.percent_used == 0.0
    assert tiny_snap.usd.threshold_state == "ok"

    # 3. 23:58:30 UTC Dec 31 with max_hours=0.041667 (~150s/month) fits 1 x 181s (90s Dec + 91s Jan).
    t_ny = datetime(2026, 12, 31, 23, 58, 30, tzinfo=UTC)
    cfg_ny = Overflow(
        "k",
        after_seconds=0,
        max_machines=2,
        max_hours=0.041667,
        max_usd_micros=None,
    )
    with db.connection() as conn:
        ny_ready, ny_detail = idle_overflow_slots(conn, cfg_ny, t_ny)
        ny_snap = budget_snapshot(conn, cfg_ny, t_ny)
    assert ny_ready == 1
    assert "monthly" in ny_detail
    assert ny_snap.can_accept_new is True
    assert ny_snap.block_reason is None

    # Adding an existing 60s hold in Jan leaves ~90s in Jan (< 91s needed), blocking both snapshot and slots.
    t_jan = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC).timestamp()
    with db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished, profile_id
            ) VALUES ('jan-hold', 'm-jan', ?, ?, ?, NULL, 'daytona')
            """,
            (t_jan, t_jan, t_jan + 60.0),
        )
    with db.connection() as conn:
        assert idle_overflow_slots(conn, cfg_ny, t_ny)[0] == 0
        ny_blocked = budget_snapshot(conn, cfg_ny, t_ny)
    assert ny_blocked.can_accept_new is False
    assert ny_blocked.block_reason == "global_hours_insufficient"
    # Dec meter still reports 0 usage in December.
    assert ny_blocked.hours.total == 0

    # 4. Exact USD boundary across Dec/Jan at 23:58:30 with $0.40/h + $0.02/start:
    #    Dec needs 90s ($0.01) + $0.02 start = 30_000 micros; Jan needs 91s ($0.010112) = 10_112 micros.
    with db.connection(write=True) as conn:
        conn.execute("DELETE FROM overflow_leases")
    cfg_ny_usd_fit = Overflow(
        "k",
        after_seconds=0,
        max_machines=2,
        max_hours=10.0,
        max_usd_micros=30_000,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
    )
    cfg_ny_usd_short = replace(cfg_ny_usd_fit, max_usd_micros=29_999)
    with db.connection() as conn:
        assert budget_snapshot(conn, cfg_ny_usd_fit, t_ny).can_accept_new is True
        assert idle_overflow_slots(conn, cfg_ny_usd_fit, t_ny)[0] == 1
        assert budget_snapshot(conn, cfg_ny_usd_short, t_ny).can_accept_new is False
        assert idle_overflow_slots(conn, cfg_ny_usd_short, t_ny)[0] == 0


def test_differential_idle_slots_and_snapshot_match_sequential_claims(tmp_path: Path):
    """Deterministic randomized differential check across caps, rates, pauses, drains and rollovers."""
    import random

    rng = random.Random(75_103)
    db = Database(tmp_path / "diff_avail.db")

    for trial in range(250):
        with db.connection(write=True) as conn:
            conn.execute("DELETE FROM overflow_leases")
            conn.execute("DELETE FROM overflow_pauses")

        if trial % 2 == 0:
            offset_us = rng.choice(
                [0, 1, 500_000, 999_999, 90_000_000, 180_999_999, rng.randint(0, 190_000_000)]
            )
            now = datetime(2027, 1, 1, 0, 0, 0, tzinfo=UTC) - timedelta(microseconds=offset_us)
        else:
            now = datetime(2026, 6, 15, 12, 0, 0, rng.randint(0, 999_999), tzinfo=UTC)

        n_profiles = rng.choice([1, 2, 3])
        global_max_usd = rng.choice([None, 0, 1, 1_000, 20_111, 20_112, 50_000, 100_000, 250_000])
        global_max_hours = rng.choice([None, 0.0, 0.041667, 0.050278, 0.1, 0.5])
        global_max_machines = rng.choice([None, 0, 1, 2, 3, 4])

        profiles: list[OverflowProfile] = []
        for idx in range(n_profiles):
            rate = rng.choice([None, 1, 240_000, 400_000, 1_800_000])
            if global_max_usd is not None and rate is None:
                rate = rng.choice([1, 240_000, 400_000, 1_800_000])
            start_fee = None if rate is None else rng.choice([0, 1, 20_000])
            p_max_usd = None if rate is None else rng.choice([None, 0, 1_000, 20_112, 80_000])
            p_max_hours = rng.choice([None, 0.0, 0.041667, 0.1, 1.0])
            p_max_mach = rng.choice([None, 0, 1, 2, 3])
            if global_max_machines is None and p_max_mach is None:
                p_max_mach = rng.choice([0, 1, 2])
            repos = rng.choice([("*",), ("*",), ()])
            profiles.append(
                OverflowProfile(
                    id=f"p{idx}",
                    api_key=f"k{idx}",
                    max_machines=p_max_mach,
                    max_hours=p_max_hours,
                    max_usd_micros=p_max_usd,
                    usd_per_hour_micros=rate,
                    usd_per_start_micros=start_fee,
                    repos=repos,
                )
            )

        cfg = Overflow.from_profiles(
            tuple(profiles),
            after_seconds=0,
            max_machines=global_max_machines,
            max_hours=global_max_hours,
            max_usd_micros=global_max_usd,
        )

        with db.connection(write=True) as conn:
            if rng.random() < 0.15:
                set_overflow_paused(conn, paused=True, profile_id=None, now=now)
            for p in profiles:
                if rng.random() < 0.25:
                    set_overflow_paused(conn, paused=True, profile_id=p.id, now=now)
            for h in range(rng.randint(0, 3)):
                hp = rng.choice(profiles)
                h_start = now - timedelta(seconds=rng.choice([0, 30, 120, 600]))
                h_dur = rng.choice([60, 181, 300])
                settled = rng.random() < 0.5
                unpriced = rng.random() < 0.1
                h_rate = None if unpriced else hp.usd_per_hour_micros
                h_sf = None if h_rate is None else (hp.usd_per_start_micros or 0)
                pid = "retired" if rng.random() < 0.1 else hp.id
                conn.execute(
                    """
                    INSERT INTO overflow_leases(
                        run_id, machine, requested, started, reserved_until, finished,
                        profile_id, usd_per_hour_micros, usd_per_start_micros
                    ) VALUES (?, 'm', ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        f"seed-{h}",
                        h_start.timestamp(),
                        h_start.timestamp(),
                        h_start.timestamp() + h_dur,
                        (h_start.timestamp() + h_dur) if settled else None,
                        pid,
                        h_rate,
                        h_sf,
                    ),
                )

        with db.connection() as conn:
            ready, _ = idle_overflow_slots(conn, cfg, now)
            snap = budget_snapshot(conn, cfg, now)
            ctx0 = AdmissionContext(conn, cfg, now)
            for p, ps in zip(profiles, snap.profiles, strict=True):
                chosen_p, _ = ctx0.select_profile(
                    repo_name="demo",
                    timeout_seconds=1,
                    req_ram_mb=None,
                    req_cpus=None,
                    candidates=(p,),
                )
                assert ps.can_accept_new == (chosen_p is not None), (trial, p.id, ps.block_reason)

        claimed_count = 0
        with db.connection(write=True) as conn:
            while claimed_count < cfg.slot_limit + 5:
                ctx = AdmissionContext(conn, cfg, now)
                chosen, _ = ctx.select_profile(
                    repo_name="demo", timeout_seconds=1, req_ram_mb=None, req_cpus=None
                )
                if chosen is None:
                    break
                reserve(conn, f"sim-{claimed_count}", now, 1, profile=chosen)
                claimed_count += 1

        assert ready == claimed_count, (trial, ready, claimed_count, now, cfg)
        assert snap.can_accept_new == (claimed_count > 0), (trial, snap.block_reason, claimed_count)


def test_snapshot_and_idle_slots_bound_ledger_queries(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Availability checks never run per-slot or per-profile month ledger recomputations."""
    import act_ci.overflow_budget as ob

    db = Database(tmp_path / "bounded_queries.db")
    profiles = tuple(
        OverflowProfile(
            id=f"p{i}",
            api_key=f"k{i}",
            max_machines=10,
            max_hours=50.0,
            max_usd_micros=50_000_000,
            usd_per_hour_micros=400_000,
            usd_per_start_micros=20_000,
            repos=("*",),
        )
        for i in range(6)
    )
    cfg = Overflow.from_profiles(
        profiles, after_seconds=0, max_machines=40, max_hours=200.0, max_usd_micros=200_000_000
    )

    calls = 0
    orig = ob.query_month_ledger

    def spy(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig(*args, **kwargs)

    monkeypatch.setattr(ob, "query_month_ledger", spy)

    t_mid = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    t_ny = datetime(2026, 12, 31, 23, 59, 0, tzinfo=UTC)
    with db.connection() as conn:
        calls = 0
        budget_snapshot(conn, cfg, t_mid)
        assert calls == 1

        calls = 0
        idle_overflow_slots(conn, cfg, t_mid)
        assert calls == 1

        calls = 0
        budget_snapshot(conn, cfg, t_ny)
        assert calls == 2

        calls = 0
        idle_overflow_slots(conn, cfg, t_ny)
        assert calls == 2


def test_fork_lookup_uses_run_id_index_follows_deep_and_cyclic_chains_and_skips_local_paths(
    tmp_path: Path,
):
    """RUN_IS_FORK_SQL pins idx_github_pr_commits_run, handles >32 hops and cycles, and skips off/local."""
    db = Database(tmp_path / "fork_plan.db")
    t0 = datetime(2026, 6, 15, 12, 0, 0, tzinfo=UTC)
    r_ov = _make_repo(db, "ov-repo", timeout_seconds=120, allow_overflow=True)
    r_local = _make_repo(db, "local-repo", timeout_seconds=120, allow_overflow=False)

    # Seed 2,000 unrelated historical fork rows WITHOUT running ANALYZE.
    ts_iso = (t0 - timedelta(days=30)).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    with db.connection(write=True) as conn:
        conn.executemany(
            """
            INSERT INTO github_pr_commits(
                repo_id, pr_number, head_sha, head_ref, head_repo, is_fork,
                state, source, run_id, created_at, updated_at
            ) VALUES (?, ?, ?, 'patch', 'stranger/repo', 1, 'started', 'webhook', ?, ?, ?)
            """,
            [(r_ov["id"], i + 100, f"{i:040x}", f"hist-run-{i}", ts_iso, ts_iso) for i in range(2000)],
        )

    # Verify SQLite uses idx_github_pr_commits_run without AUTOMATIC or table SCAN.
    with db.connection() as conn:
        plan_sql = f"""
            EXPLAIN QUERY PLAN
            SELECT r.id,
                   CASE WHEN rp.allow_overflow = 1 THEN {RUN_IS_FORK_SQL} ELSE 0 END AS is_fork
            FROM runs r
            LEFT JOIN repos rp ON rp.id = r.repo_id
            WHERE r.status = 'queued'
            ORDER BY r.created_at ASC, r.rowid ASC
        """
        plan = [str(row["detail"]) for row in conn.execute(plan_sql).fetchall()]
    assert any("idx_github_pr_commits_run" in line for line in plan), plan
    assert not any("AUTOMATIC" in line for line in plan), plan
    assert not any("SCAN github_pr_commits" in line or "SCAN g" in line for line in plan), plan

    # Build a 40-hop rerun chain (> 32 hops) rooted at a fork PR run, plus a cyclic rerun pair.
    root_fork = _enqueue_run(db, r_ov, created_at=t0 - timedelta(seconds=200), is_fork=True)
    db.finish_run(root_fork, status="failed", exit_code=1)
    prev = root_fork
    for step in range(40):
        nxt = _enqueue_run(db, r_ov, created_at=t0 - timedelta(seconds=190 - step))
        with db.connection(write=True) as conn:
            conn.execute("UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (prev, nxt))
        if step < 39:
            db.finish_run(nxt, status="failed", exit_code=1)
        prev = nxt
    deep_fork_rerun = prev

    cyc_fork_a = _enqueue_run(db, r_ov, created_at=t0 - timedelta(seconds=100))
    db.finish_run(cyc_fork_a, status="failed", exit_code=1)
    cyc_fork_b = _enqueue_run(db, r_ov, created_at=t0 - timedelta(seconds=99))
    cyc_clean_a = _enqueue_run(db, r_ov, created_at=t0 - timedelta(seconds=98))
    db.finish_run(cyc_clean_a, status="failed", exit_code=1)
    cyc_clean_b = _enqueue_run(db, r_ov, created_at=t0 - timedelta(seconds=97))
    with db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO github_pr_commits(
                run_id, repo_id, pr_number, head_sha, is_fork, state, source, created_at, updated_at
            ) VALUES (?, ?, 2, ?, 1, 'started', 'webhook', ?, ?)
            """,
            (cyc_fork_a, r_ov["id"], "b" * 40, ts_iso, ts_iso),
        )
        conn.execute("UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (cyc_fork_b, cyc_fork_a))
        conn.execute("UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (cyc_fork_a, cyc_fork_b))
        conn.execute("UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (cyc_clean_b, cyc_clean_a))
        conn.execute("UPDATE runs SET rerun_of_run_id = ? WHERE id = ?", (cyc_clean_a, cyc_clean_b))

    cfg = Overflow.from_profiles(
        (OverflowProfile(id="p1", api_key="k1", max_machines=2, repos=("*",)),),
        after_seconds=0,
        max_machines=2,
    )
    reasons = db.explain_queued_runs(
        healthy_slots=[],
        ram_budget_mb=None,
        cpu_budget=None,
        default_run_ram_mb=4096,
        default_run_cpus=2.0,
        max_skip_wait_seconds=900,
        now_dt=t0,
        remote=cfg,
    )
    assert reasons[deep_fork_rerun] == "No free slot"
    assert reasons[cyc_fork_b] == "No free slot"
    assert reasons[cyc_clean_b] == "Ready to start on overflow"

    claimed = _claim(db, cfg, t0, slots=["overflow-0"])
    assert claimed is not None and claimed["id"] == cyc_clean_b

    # When overflow is off (remote=None), claim_next_run and explain_queued_runs never touch github_pr_commits.
    _enqueue_run(db, r_local, created_at=t0 - timedelta(seconds=50))
    traced_sql: list[str] = []
    orig_connect = db._connect

    def traced_connect() -> sqlite3.Connection:
        c = orig_connect()
        c.set_trace_callback(traced_sql.append)
        return c

    db._connect = traced_connect  # type: ignore[method-assign]
    try:
        db.explain_queued_runs(
            healthy_slots=[],
            ram_budget_mb=None,
            cpu_budget=None,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
            now_dt=t0,
            remote=None,
        )
        db.claim_next_run(
            healthy_slots=["slot-0"],
            ram_budget_mb=None,
            cpu_budget=None,
            default_run_ram_mb=4096,
            default_run_cpus=2.0,
            max_skip_wait_seconds=900,
            now_dt=t0,
            remote=None,
        )
    finally:
        db._connect = orig_connect  # type: ignore[method-assign]
    assert not any("github_pr_commits" in stmt for stmt in traced_sql), traced_sql


def test_summarize_lease_finished_inferred_and_legacy_rows() -> None:
    t0 = datetime(2026, 6, 15, 12, 0, tzinfo=UTC)
    ts = t0.timestamp()
    base = {
        "run_id": "run-1",
        "profile_id": "backup",
        "machine": None,
        "started": ts,
        "requested": ts,
        "reserved_until": ts + 900.0,
        "finished": ts + 125.0,
        "usd_per_hour_micros": 800_000,
        "usd_per_start_micros": 50_000,
    }

    inferred = summarize_lease({**base, "finished_inferred": 1}, now=t0 + timedelta(seconds=125))
    assert inferred.state == "settled"
    assert inferred.usage_pending is False
    assert inferred.finished_inferred is True
    assert inferred.estimated_usd_micros == 77_778

    confirmed = summarize_lease(
        {**base, "machine": "box-1", "finished": ts + 725.0, "finished_inferred": 0},
        now=t0 + timedelta(seconds=725),
    )
    assert confirmed.state == "settled"
    assert confirmed.finished_inferred is False
    assert confirmed.estimated_usd_micros == 211_112

    # Legacy row/dict without the finished_inferred column defaults safely to False.
    legacy = summarize_lease(base, now=t0 + timedelta(seconds=125))
    assert legacy.state == "settled"
    assert legacy.finished_inferred is False

    # Unpriced inferred settlement preserves both cost_unknown and finished_inferred.
    unpriced_inferred = summarize_lease(
        {
            **base,
            "usd_per_hour_micros": None,
            "usd_per_start_micros": None,
            "finished_inferred": 1,
        },
        now=t0 + timedelta(seconds=125),
    )
    assert unpriced_inferred.state == "settled"
    assert unpriced_inferred.cost_unknown is True
    assert unpriced_inferred.estimated_usd_micros is None
    assert unpriced_inferred.finished_inferred is True

    # Open pending, held, and unrequested released rows never report finished_inferred.
    pending = summarize_lease(
        {**base, "finished": None, "finished_inferred": 1}, now=t0 + timedelta(seconds=60)
    )
    assert pending.state == "pending" and pending.finished_inferred is False

    held = summarize_lease(
        {**base, "requested": None, "finished": None, "finished_inferred": 1}, now=t0
    )
    assert held.state == "held" and held.finished_inferred is False

    released = summarize_lease(
        {**base, "requested": None, "finished": ts, "finished_inferred": 1}, now=t0
    )
    assert released.state == "released" and released.finished_inferred is False


def test_saved_delay_never_bypasses_repo_opt_in_pause_or_budget(tmp_path, test_settings):
    from dataclasses import replace
    from act_ci import installation

    db = Database(tmp_path / "policy.db")
    cfg = replace(test_settings, overflow=Overflow("dummy", after_seconds=120),
                  overridden=test_settings.overridden - {installation.DELAY})
    cfg = installation.initialize(db, cfg)
    assert cfg.overflow.after_seconds == 0
    now = datetime(2026, 1, 15, 12, tzinfo=UTC)
    _enqueue_run(db, _make_repo(db, "private", allow_overflow=False), created_at=now)
    assert _claim(db, cfg.overflow, now) is None
    run = _enqueue_run(db, _make_repo(db, "demo"), created_at=now)
    db.set_overflow_paused(paused=True)
    assert _claim(db, cfg.overflow, now) is None
    db.set_overflow_paused(paused=False)
    assert _claim(db, replace(cfg.overflow, max_hours=0), now) is None
    assert _claim(db, cfg.overflow, now)["id"] == run
