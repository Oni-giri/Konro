"""Every setting in docs/configuration.md reaches Konro through each Compose file (ACT-55).

Compose only gives `web` the variables listed under its `environment`, so a `KONRO_*` line in
`.env` that the file doesn't pass on is silently ignored. Each setting in the configuration table
must be passed by each Compose file, as `ACT_CI_X: "${KONRO_X:-${ACT_CI_X:-default}}"` (the new
name first, then the old one, then the code's own default), or be in that file's exclusion list
below with the reason. Each setting the code reads is in the table or in `NOT_DOCUMENTED`.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest
import yaml

from act_ci.artifacts import artifact_server_requested
from act_ci.config import load_settings

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.vps.yml", "docker-compose.multi.yml")

# The one shape a pass-through may have: the key is the old name, and its value takes the new
# name first, then the old one, then a plain default.
PASS_THROUGH = re.compile(r"^\$\{KONRO_(?P<name>[A-Z0-9_]+):-\$\{ACT_CI_(?P=name):-(?P<default>[^${}]*)\}\}$")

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

# Settings the code reads that the configuration table leaves out on purpose.
NOT_DOCUMENTED = {
    "ACT_BINARY": "the path to act; the image has it, and only development and the Docker tests change it",
    "GIT_BINARY": "as ACT_BINARY, for git",
    "DOCKER_BINARY": "as ACT_BINARY, for the docker client",
    "ALLOW_LOCAL_REPOS": "lets repositories clone local folders, for the test fixtures; the Compose files "
    "pass it with 0, as Act-CI's did",
    "ALLOW_LOOPBACK_CALLBACKS": "lets tests send callbacks to a server on 127.0.0.1",
    "CGROUP_CTL_DIRS": "the multi-slot file sets it, one helper folder per slot, like KONRO_DOCKER_HOSTS",
    "CHECK_LIVE_HOST_RAM": "the budget check of the host's free RAM; only tests turn it off",
    "LIVE_RAM_HEADROOM_MB": "the RAM that check keeps free; tuned for tests, not for servers",
    "PRUNE_INTERVAL_SECONDS": "how often image cleanup runs; tests set 0 to turn it off",
}
# Settings a Compose file sets to a fixed value (no ${...}), beyond the documented ones above.
FIXED_UNDOCUMENTED = {"docker-compose.multi.yml": {"CGROUP_CTL_DIRS"}}
# Undocumented settings a Compose file still passes through, in the PASS_THROUGH shape.
PASSED_UNDOCUMENTED = {"ALLOW_LOCAL_REPOS"}

# The admin password, master key and CSRF secret: the container gets both names, each read on
# its own. The files for the published image (Act-CI 0.4.1 reads only the old name) also hand a
# KONRO_* value on under the old name; their entrypoint refuses two different values.
SECRETS = ("ADMIN_PASSWORD", "MASTER_KEY", "CSRF_SECRET")
SECRET_SHAPE = {
    "docker-compose.yml": lambda n: {f"KONRO_{n}": f"${{KONRO_{n}:-}}", f"ACT_CI_{n}": f"${{ACT_CI_{n}:-}}"},
    "docker-compose.vps.yml": lambda n: {
        f"KONRO_{n}": f"${{KONRO_{n}:-}}", f"ACT_CI_{n}": f"${{ACT_CI_{n}:-${{KONRO_{n}:-}}}}"},
    "docker-compose.multi.yml": lambda n: {
        f"KONRO_{n}": f"${{KONRO_{n}:-}}", f"ACT_CI_{n}": f"${{ACT_CI_{n}:-${{KONRO_{n}:-}}}}"},
}
PUBLISHED_HOST = "${KONRO_LISTEN_HOST:-${ACT_CI_LISTEN_HOST:-127.0.0.1}}"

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


def code_settings() -> set[str]:
    """Every setting name the server reads through env_setting (KONRO_ first, then ACT_CI_)."""
    names: set[str] = set()
    for path in (ROOT / "src" / "act_ci").rglob("*.py"):
        if path.name == "cache_proxy.py":  # the proxies' own settings, not web's
            continue
        text = path.read_text(encoding="utf-8")
        names |= set(re.findall(r"""\b(?:env_setting|_load_configured_key)\(\s*"([A-Z0-9_]+)\"""", text))
    return names


def web_environment(compose_file: str) -> dict[str, str]:
    data = yaml.safe_load((ROOT / compose_file).read_text(encoding="utf-8"))
    return {k: str(v) for k, v in data["services"]["web"]["environment"].items()}


def pass_through_default(env: dict[str, str], bare: str) -> str | None:
    """The default of `ACT_CI_<bare>`'s pass-through, or None if it isn't one."""
    match = PASS_THROUGH.match(env.get(f"ACT_CI_{bare}", ""))
    return match["default"] if match and match["name"] == bare else None


def passes(env: dict[str, str], compose_file: str, name: str) -> bool:
    bare = name.removeprefix("KONRO_")
    if bare in SECRETS:
        return all(env.get(k) == v for k, v in SECRET_SHAPE[compose_file](bare).items())
    return pass_through_default(env, bare) is not None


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


def test_the_code_names_are_read():
    names = code_settings()
    assert {"HOST", "MASTER_KEY", "ARTIFACT_SERVER", "PRUNE_UNTIL", "LIVE_RAM_HEADROOM_MB"} <= names


def test_every_setting_the_code_reads_is_documented_or_listed():
    documented = {n.removeprefix("KONRO_") for n in documented_settings()}
    code = code_settings()
    assert sorted(code - documented - set(NOT_DOCUMENTED)) == [], "document it, or say in NOT_DOCUMENTED why not"
    assert sorted(set(NOT_DOCUMENTED) & documented) == [], "documented now: remove it from NOT_DOCUMENTED"
    assert sorted(set(NOT_DOCUMENTED) - code) == [], "the code no longer reads it"
    assert sorted(documented - code) == [], "the table names a setting the code doesn't read"


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_every_documented_setting_reaches_web(compose_file):
    env = web_environment(compose_file)
    documented = set(documented_settings())
    excluded = NOT_PASSED[compose_file]
    assert set(excluded) <= documented, "an exclusion names a setting the docs no longer have"
    assert [n for n in excluded if passes(env, compose_file, n)] == [], "an excluded setting is passed after all"
    assert sorted(n for n in documented - set(excluded) if not passes(env, compose_file, n)) == []


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_every_web_variable_has_its_own_name_and_shape(compose_file):
    # A key with a typo, a value wired to another setting's names, or the old name ahead of the
    # new one: each would quietly drop or misread a setting.
    env = web_environment(compose_file)
    documented = {n.removeprefix("KONRO_") for n in documented_settings()}
    fixed = {n.removeprefix("KONRO_") for n in NOT_PASSED[compose_file]} | FIXED_UNDOCUMENTED.get(compose_file, set())
    secrets = {k: v for n in SECRETS for k, v in SECRET_SHAPE[compose_file](n).items()}
    wrong = {}
    for key, value in env.items():
        if key in secrets:
            ok = value == secrets[key]
        elif not key.startswith("ACT_CI_") or (bare := key.removeprefix("ACT_CI_")) not in documented | set(NOT_DOCUMENTED):
            ok = False
        elif bare == "PUBLISHED_HOST":
            ok = value == PUBLISHED_HOST
        elif bare in fixed:
            ok = "$" not in value and value.strip() != ""
        else:
            ok = (bare in documented or bare in PASSED_UNDOCUMENTED) and pass_through_default(env, bare) is not None
        if not ok:
            wrong[key] = value
    assert wrong == {}


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_compose_defaults_match_the_code(compose_file, monkeypatch):
    # Without a .env, each pass-through must give what Konro would use with nothing set.
    import os

    for key in list(os.environ):
        if key.startswith(("KONRO_", "ACT_CI_")):
            monkeypatch.delenv(key)
    plain = load_settings()
    plain_artifact_server = artifact_server_requested()
    for key, value in web_environment(compose_file).items():
        monkeypatch.setenv(key, compose_default(value))
    composed = load_settings()
    differ = {f.name for f in dataclasses.fields(plain) if getattr(plain, f.name) != getattr(composed, f.name)}
    if artifact_server_requested() != plain_artifact_server:  # read outside Settings
        differ.add("artifact_server_requested")
    assert differ == EXPECTED_COMPOSE_DEFAULTS[compose_file]


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_no_empty_default_that_act_ci_0_4_1_would_misread(compose_file):
    env = web_environment(compose_file)
    empty = sorted(k for k, v in env.items() if k.removeprefix("ACT_CI_") in EMPTY_BREAKS_ACT_CI_0_4_1
                   and not compose_default(v).strip())
    assert empty == []
    assert {"ACT_CI_" + n for n in EMPTY_BREAKS_ACT_CI_0_4_1} <= set(env)
