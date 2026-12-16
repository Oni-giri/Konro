"""Every setting in docs/configuration.md reaches Konro through each Compose file (ACT-55).

Compose only gives `web` the variables listed under its `environment`, so a `KONRO_*` line in
`.env` that the file doesn't pass on is silently ignored. Each setting in the configuration table
must be passed by each Compose file, in the `"${KONRO_X:-${ACT_CI_X:-default}}"` style, or be in
that file's exclusion list below with the reason.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest
import yaml

from act_ci.config import load_settings

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.vps.yml", "docker-compose.multi.yml")

# Settings the Compose files fix themselves, because they describe the stack's own layout.
FIXED_BY_EVERY_FILE = {
    "KONRO_HOST": "the app always listens on 0.0.0.0:8080 in its container; Compose publishes it "
    "at KONRO_LISTEN_HOST:KONRO_LISTEN_PORT",
    "KONRO_PORT": "as KONRO_HOST",
    "KONRO_DATA_DIR": "the app-data volume is mounted at /data",
    "KONRO_CACHE_DIR": "the folder shared with the cache and artifact proxies is mounted at /var/run/actci-cache",
    "KONRO_PUBLISHED_HOST": "Compose sets it from KONRO_LISTEN_HOST, the address it publishes",
    "KONRO_CACHE_ADDRESS": "jobs reach the cache through the cache proxy; they can't reach web's own address",
}
NOT_PASSED = {
    "docker-compose.yml": FIXED_BY_EVERY_FILE | {
        "KONRO_DOCKER_HOST": "always the stack's own private sidecar (never your Docker)",
        "KONRO_DOCKER_HOSTS": "one slot: the stack's own private sidecar",
    },
    "docker-compose.vps.yml": FIXED_BY_EVERY_FILE | {
        "KONRO_DOCKER_HOST": "always the stack's own private sidecar (never your Docker)",
        "KONRO_DOCKER_HOSTS": "one slot: the stack's own private sidecar",
    },
    "docker-compose.multi.yml": FIXED_BY_EVERY_FILE | {
        "KONRO_DOCKER_HOST": "each slot's sidecar is set in KONRO_DOCKER_HOSTS",
        "KONRO_DOCKER_HOSTS": "the file's own private sidecars, one per slot",
    },
}

# Act-CI 0.4.1 (the published image the VPS file pins, and the multi-slot file can run) reads
# these with no fall-back for an empty value: int("") crashes, and an empty ENABLE_WORKER or
# PRUNE_UNTIL means "off" or "now". So a Compose file must never hand them an empty default.
EMPTY_BREAKS_ACT_CI_0_4_1 = {
    "CONCURRENT_JOBS", "DEFAULT_RUN_RAM_MB", "DEFAULT_RUN_CPUS", "MAX_SKIP_WAIT_SECONDS",
    "GITHUB_POLL_SECONDS", "METRICS_SAMPLE_INTERVAL_SECONDS", "ENABLE_WORKER", "PRUNE_UNTIL",
}

# Fields load_settings() reads differently from the code's own defaults when every pass-through
# takes its Compose default (no .env): only the stack's layout and the documented Compose defaults.
EXPECTED_COMPOSE_DEFAULTS = {
    "docker-compose.yml": {"data_dir", "cache_dir", "published_host", "allow_dind_jobs"},
    "docker-compose.vps.yml": {"data_dir", "cache_dir", "published_host"},
    "docker-compose.multi.yml": {
        "data_dir", "cache_dir", "published_host", "docker_host", "docker_hosts",
        "cgroup_ctl_dirs", "ram_budget_mb", "cpu_budget",
    },
}


def documented_settings() -> list[str]:
    text = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    names = []
    for line in text.splitlines():
        if line.startswith("| `KONRO_"):
            names += re.findall(r"`(KONRO_[A-Z0-9_]+)`", line.split("|")[1])
    return names


def web_environment(compose_file: str) -> dict[str, str]:
    data = yaml.safe_load((ROOT / compose_file).read_text(encoding="utf-8"))
    return {k: str(v) for k, v in data["services"]["web"]["environment"].items()}


def passes(env: dict[str, str], name: str) -> bool:
    bare = name.removeprefix("KONRO_")
    values = "\n".join(env.values())
    return f"${{KONRO_{bare}:-" in values and f"${{ACT_CI_{bare}:-" in values


def compose_default(value: str) -> str:
    """The value Compose gives when neither KONRO_X nor ACT_CI_X is set."""
    previous = None
    while previous != value:
        previous = value
        value = re.sub(r"\$\{[A-Z0-9_]+:-([^${}]*)\}", r"\1", value)
    return value


def test_the_table_is_read():
    names = documented_settings()
    assert len(names) == len(set(names)) >= 30
    assert {"KONRO_ADMIN_PASSWORD", "KONRO_GITHUB_POLL_SECONDS", "KONRO_DOCKER_HOSTS", "KONRO_PORT"} <= set(names)


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_every_documented_setting_reaches_web(compose_file):
    env = web_environment(compose_file)
    documented = set(documented_settings())
    excluded = NOT_PASSED[compose_file]
    assert set(excluded) <= documented, "an exclusion names a setting the docs no longer have"
    assert [n for n in excluded if passes(env, n)] == [], "an excluded setting is passed after all"
    assert sorted(n for n in documented - set(excluded) if not passes(env, n)) == []


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_compose_defaults_match_the_code(compose_file, monkeypatch):
    # Without a .env, each pass-through must give what Konro would use with nothing set.
    import os

    for key in list(os.environ):
        if key.startswith(("KONRO_", "ACT_CI_")):
            monkeypatch.delenv(key)
    plain = load_settings()
    for key, value in web_environment(compose_file).items():
        monkeypatch.setenv(key, compose_default(value))
    composed = load_settings()
    differ = {f.name for f in dataclasses.fields(plain) if getattr(plain, f.name) != getattr(composed, f.name)}
    assert differ == EXPECTED_COMPOSE_DEFAULTS[compose_file]


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_no_empty_default_that_act_ci_0_4_1_would_misread(compose_file):
    env = web_environment(compose_file)
    empty = sorted(k for k, v in env.items() if k.removeprefix("ACT_CI_") in EMPTY_BREAKS_ACT_CI_0_4_1
                   and not compose_default(v).strip())
    assert empty == []
    assert {"ACT_CI_" + n for n in EMPTY_BREAKS_ACT_CI_0_4_1} <= set(env)
