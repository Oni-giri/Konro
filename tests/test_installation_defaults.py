"""Upgrade paths on both sides of #81 share a schema number and package version."""

from __future__ import annotations

import json
import os
import sqlite3
from dataclasses import replace

import pytest

from act_ci import installation as policy
from act_ci.config import load_settings
from act_ci.db import Database
from act_ci.env import PROTECTED

OLD = "f03e68334607df44e5e373bd1ae3f1850344eb30"
NEW = "6d29f2d066cf01ec502e7d5a2b9d3051e83b82fc"
MARKER = "synthetic-private-marker-do-not-serialize"
DELAY = policy.DELAY


@pytest.fixture(autouse=True)
def clean(tmp_path, monkeypatch):
    for key in list(os.environ):
        if key.startswith(("ACT_CI_", "KONRO_")):
            monkeypatch.delenv(key)
    monkeypatch.setenv("KONRO_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("KONRO_ENABLE_WORKER", "0")
    monkeypatch.setenv("KONRO_ADMIN_PASSWORD", MARKER)


@pytest.fixture(params=["single", "ordered"])
def provider(request, monkeypatch):
    if request.param == "single":
        monkeypatch.setenv("KONRO_OVERFLOW_PROVIDER", "daytona")
        monkeypatch.setenv("KONRO_OVERFLOW_API_KEY", MARKER)
    else:
        profiles = [
            {"id": name, "adapter": "daytona", "cpus": 4, "ram_mb": 8192, "repos": ["demo"]}
            for name in ("early", "late")
        ]
        monkeypatch.setenv("KONRO_OVERFLOW_PROVIDERS", json.dumps(profiles))
        monkeypatch.setenv(
            "KONRO_OVERFLOW_API_KEYS", json.dumps(dict.fromkeys(("early", "late"), MARKER))
        )


def previous_database():
    path = load_settings().db_path
    db = Database(path)
    with db.connection(write=True) as conn:
        conn.execute("DROP TABLE installation_defaults")
        conn.execute("DELETE FROM schema_migrations WHERE version>25")
        assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 25
    return path


def entries(db):
    with db.connection() as conn:
        return json.loads(conn.execute("SELECT entries FROM installation_defaults").fetchone()[0])


def test_fresh_override_removed_does_not_become_default(provider, monkeypatch):
    monkeypatch.setenv("KONRO_OVERFLOW_AFTER_SECONDS", "120")
    db = Database(load_settings().db_path)
    assert policy.initialize(db, load_settings()).overflow.after_seconds == 120
    assert entries(db)[DELAY][0] == 0
    monkeypatch.delenv("KONRO_OVERFLOW_AFTER_SECONDS")
    assert policy.initialize(Database(db.db_path), load_settings()).overflow.after_seconds == 0


@pytest.mark.parametrize(("revision", "baseline"), [(OLD, 120), (NEW, 0)])
def test_identical_schema_prior_builds_and_overrides(
    provider, monkeypatch, capsys, revision, baseline
):
    path = previous_database()
    args = ["--revision", revision, "--profile", "vps"]
    assert policy.cli(["check", *args]) == 0
    assert json.loads(capsys.readouterr().out)["defaults"][DELAY] == baseline
    assert policy.cli(["import", *args]) == 0
    assert policy.cli(["import", *args]) == 0
    db = Database(path)
    initial = entries(db)
    assert initial[DELAY] == [baseline, revision[:7] + ":vps"]
    for canonical, alias, expected in (
        ("", "", baseline),
        (" ", "30", 30),
        ("0", "30", 0),
        ("30", "120", 30),
        ("120", "", 120),
        ("", "", baseline),
    ):
        monkeypatch.setenv("KONRO_" + DELAY, canonical)
        monkeypatch.setenv("ACT_CI_" + DELAY, alias)
        cfg = policy.initialize(Database(path), load_settings())
        assert cfg.overflow.after_seconds == expected
        assert cfg.overflow.slot_limit == 2
        assert not cfg.overflow_pending
        assert entries(db) == initial
    monkeypatch.setenv("KONRO_" + DELAY, "bad")
    with pytest.raises(ValueError):
        load_settings()
    assert MARKER not in json.dumps(initial) + str(capsys.readouterr()) + str(db.list_audit_logs())
    assert len(db.list_audit_logs()) == 1


def test_unknown_does_not_enable_rentals_or_docker(provider, monkeypatch, capsys, caplog):
    path = previous_database()
    monkeypatch.setenv("KONRO_DEPLOYMENT_PROFILE", "single")
    assert policy.cli(["preview"]) == 0
    with sqlite3.connect(path) as conn:
        assert not conn.execute(
            "SELECT 1 FROM sqlite_master WHERE name='installation_defaults'"
        ).fetchone()
    assert policy.cli(["import", "--revision", "invalid", "--profile", "single"]) == 1
    db = Database(path)
    cfg = policy.initialize(db, load_settings())
    assert not cfg.allow_dind_jobs
    assert cfg.overflow_pending and cfg.overflow.slot_limit == 0
    assert cfg.overflow.effective_profiles[0].api_key == MARKER
    assert DELAY not in entries(db)
    monkeypatch.setenv("ACT_CI_" + DELAY, "0")
    assert policy.initialize(db, load_settings()).overflow.slot_limit == 2
    monkeypatch.delenv("ACT_CI_" + DELAY)
    assert policy.initialize(db, load_settings()).overflow.slot_limit == 0
    assert policy.cli(["set-delay", "-1"]) == 1
    assert policy.cli(["set-delay", "120"]) == 0
    assert policy.initialize(db, load_settings()).overflow.after_seconds == 120
    assert MARKER not in caplog.text + str(capsys.readouterr())


def test_no_provider_adoption_and_idempotence(capsys, monkeypatch):
    path = previous_database()
    assert policy.cli(["set-delay", "120"]) == 0
    monkeypatch.setenv("KONRO_" + DELAY, "30")
    cfg = load_settings()
    db = Database(path)
    assert policy.initialize(db, cfg).overflow is None
    assert policy.cli(["adopt", DELAY]) == 0
    assert policy.cli(["adopt", DELAY]) == 0
    assert policy.cli(["adopt", "OVERFLOW_API_KEY"]) == 1
    assert entries(db)[DELAY] == [0, "adopted-v1:standalone"]
    assert len(db.list_audit_logs()) == 2
    assert policy.initialize(db, cfg).overflow is None
    assert MARKER not in str(capsys.readouterr())


def test_adoption_does_not_change_live_override_or_other_settings(provider, monkeypatch):
    db = Database(previous_database())
    monkeypatch.setenv("KONRO_" + DELAY, "30")
    cfg = load_settings()
    with db.connection(write=True) as conn:
        policy.change(conn, cfg, delay=120)
    before = entries(db)
    with db.connection(write=True) as conn:
        policy.change(conn, cfg, adopt=(DELAY,))
        row = next(r for r in policy.preview(conn, cfg) if r["name"] == DELAY)
        assert row["overridden"] and row["effective"] == 30 and row["saved"] == 0
    assert entries(db) == {**before, DELAY: [0, "adopted-v1:standalone"]}
    monkeypatch.delenv("KONRO_" + DELAY)
    assert policy.initialize(db, load_settings()).overflow.after_seconds == 0


def test_future_defaults_require_an_explicit_choice(monkeypatch, provider):
    cfg = load_settings()
    db = Database(cfg.db_path)
    policy.initialize(db, cfg)
    saved = entries(db)
    assert set(saved) == set(PROTECTED)
    future = {**policy.current("single"), "CONCURRENT_JOBS": 5, "OVERFLOW_MAX_MACHINES": 10}
    monkeypatch.setattr(policy, "current", lambda profile: future)
    new = replace(cfg, deployment_profile="single", concurrent_jobs=5, allow_dind_jobs=True, loaded_limits=())
    still = policy.initialize(Database(cfg.db_path), new)
    assert still.concurrent_jobs == 1 and not still.allow_dind_jobs
    assert still.overflow.max_machines == 2
    with db.connection(write=True) as conn:
        policy.change(conn, new, adopt=("CONCURRENT_JOBS",))
    next_start = policy.initialize(db, new)
    assert next_start.concurrent_jobs == 5 and not next_start.allow_dind_jobs
    assert next_start.overflow.max_machines == 2


def test_interrupted_initialization_and_bad_stored_values(provider, monkeypatch):
    cfg = load_settings()
    db = Database(cfg.db_path)
    with pytest.raises(RuntimeError, match="cannot exceed"):
        policy.initialize(db, replace(cfg, ram_budget_mb=100, cpu_budget=2.0))
    assert not entries(db)
    save = policy._save

    def interrupt(*args):
        save(*args)
        raise RuntimeError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(policy, "_save", interrupt)
        with pytest.raises(RuntimeError, match="interrupted"):
            policy.initialize(db, cfg)
    assert entries(db) == {}
    policy.initialize(Database(cfg.db_path), cfg)
    saved = entries(db)
    for bad in (-1, True, 2.5, 10**30, MARKER):
        with db.connection(write=True) as conn:
            data = {**saved, DELAY: [bad, "operator"]}
            conn.execute("UPDATE installation_defaults SET entries=?", (json.dumps(data),))
        with pytest.raises(ValueError) as raised:
            policy.initialize(db, cfg)
        assert MARKER not in str(raised.value)


def test_invalid_cli_choice_leaves_old_schema_intact(capsys):
    path = previous_database()
    for args in (["set-delay", "-1"], ["adopt", "TYPO"], ["adopt", DELAY, DELAY]):
        assert policy.cli(args) == 1
        with sqlite3.connect(path) as conn:
            assert conn.execute("SELECT max(version) FROM schema_migrations").fetchone()[0] == 25
            assert not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE name='installation_defaults'"
            ).fetchone()
    assert MARKER not in str(capsys.readouterr())


def test_unsupported_numeric_baseline_can_be_repaired_offline(provider, capsys):
    db = Database(load_settings().db_path)
    policy.initialize(db, load_settings())
    data = entries(db)
    data[DELAY] = [3_000_000, "operator"]
    with db.connection(write=True) as conn:
        conn.execute("UPDATE installation_defaults SET entries=?", (json.dumps(data),))
    assert policy.cli(["preview"]) == 1
    assert "adopt OVERFLOW_AFTER_SECONDS" in capsys.readouterr().err
    assert policy.cli(["adopt", DELAY]) == 0
    assert policy.initialize(db, load_settings()).overflow.after_seconds == 0
    assert db.list_audit_logs()[0]["token_name"] == "admin-cli"


def test_delay_shows_inactive_until_restart(provider):
    db = Database(previous_database())
    running = policy.initialize(db, load_settings())
    with db.connection(write=True) as conn:
        policy.change(conn, running, adopt=(DELAY,), web=True)
        delay = policy.preview(conn, running)[0]
        assert delay["saved"] == 0 and delay["effective"] is None
        assert running.overflow_pending
    assert db.list_audit_logs()[0]["token_name"] == "admin-ui"
    assert not policy.initialize(db, load_settings()).overflow_pending


def test_new_setting_added_only_once_on_a_later_release(monkeypatch):
    cfg = load_settings()
    db = Database(previous_database())
    policy.initialize(db, cfg)
    name = "CONCURRENT_JOBS"
    with monkeypatch.context() as patch:
        # Simulate this field first becoming versioned after the original cohort.
        patch.setattr(policy, "V1", {k: v for k, v in policy.V1.items() if k != name})
        data = entries(db)
        del data[name]
        with db.connection(write=True) as conn:
            conn.execute("UPDATE installation_defaults SET entries=?", (json.dumps(data),))
        policy.initialize(db, cfg)
        assert entries(db)[name] == [1, "introduced-v1"]
        assert DELAY not in entries(db)
        future = {**policy.current("standalone"), name: 7}
        patch.setattr(policy, "current", lambda profile: future)
        assert policy.initialize(db, cfg).concurrent_jobs == 1


@pytest.mark.parametrize("seconds", [-1, 9999999])
def test_bad_delay_input_never_recommends_adopting_immediate_overflow(seconds, capsys):
    db = Database(previous_database())
    assert policy.cli(["set-delay", str(seconds)]) == 1
    message = capsys.readouterr().err
    assert "Choose a delay between" in message and "adopt" not in message
    with db.connection(write=True) as conn, pytest.raises(policy.InvalidDelay):
        policy.change(conn, load_settings(), delay=seconds)
    assert not entries(db) and not db.list_audit_logs()


def test_preview_validates_fresh_settings_without_creating_database(monkeypatch, capsys):
    monkeypatch.setenv("KONRO_RAM_BUDGET_MB", "100")
    monkeypatch.setenv("KONRO_CPU_BUDGET", "2")
    path = load_settings().db_path
    assert policy.cli(["preview"]) == 1
    assert not path.exists()
    assert MARKER not in str(capsys.readouterr())
    monkeypatch.setenv("KONRO_RAM_BUDGET_MB", "4096")
    assert policy.cli(["preview"]) == 0
    assert not path.exists()
    assert json.loads(capsys.readouterr().out)[0]["saved"] == 0


@pytest.mark.parametrize("name", ["CONCURRENT_JOBS", "DEFAULT_RUN_RAM_MB", "DEFAULT_RUN_CPUS"])
def test_invalid_local_override_never_echoes_input(name, monkeypatch):
    monkeypatch.setenv("KONRO_" + name, MARKER)
    with pytest.raises(ValueError) as raised:
        load_settings()
    assert name in str(raised.value) and MARKER not in str(raised.value)
