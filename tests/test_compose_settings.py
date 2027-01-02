"""Every setting in docs/configuration.md reaches Konro through each Compose file (ACT-55).

Compose only gives `web` the variables listed under its `environment`, so a `KONRO_*` line in
`.env` that the file doesn't pass on is silently ignored. Each setting in the configuration table
must be passed by each Compose file, as `ACT_CI_X: "${KONRO_X:-${ACT_CI_X:-default}}"` (the new
name first, then the old one, then the code's own default), or be in that file's exclusion list
below with the reason. Each setting the code reads is in the table or in `NOT_DOCUMENTED`.
Each value a file sets itself (paths, sidecar sockets, budgets) is pinned exactly, no slot may be
the host's Docker, no service may mount the host's sockets, `web` is published only at the address
it's told it's on, and the table's Default column must match both the files and the code. Each
file may use only the Compose keys it's known to use, so nothing (env_file, include, extends…)
brings in settings or mounts from outside the file, where these checks can't see them.
"""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest
import yaml

from act_ci.artifacts import artifact_server_requested
from act_ci.config import load_settings
from act_ci.env import PROTECTED

ROOT = Path(__file__).resolve().parents[1]
COMPOSE_FILES = ("docker-compose.yml", "docker-compose.vps.yml", "docker-compose.multi.yml")
PROFILES = dict(zip(COMPOSE_FILES, ("single", "vps", "multi"), strict=True))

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
# web's one published port: at PUBLISHED_HOST, the address web is told it's on (ACT_CI_PUBLISHED_HOST),
# so Konro asks for the admin password whenever it's published outside loopback.
WEB_PORTS = [PUBLISHED_HOST + ":${KONRO_LISTEN_PORT:-${ACT_CI_LISTEN_PORT:-8755}}:8080"]

# What a top-level volume or network may set: anything else (driver_opts, another driver, external)
# could make it the host's own folder, socket or network.
PLAIN_VOLUME_KEYS = {"name", "labels"}

# The only keys the three files may use, at the top and in a service: the ones they use today.
# Everything this file checks reads the file alone, so a key that brings in settings, mounts or
# services from elsewhere would get past every check. A new key goes here on purpose, after
# checking it can't, and never one of NEVER_ALLOWED.
TOP_LEVEL_KEYS = {"services", "volumes", "networks", "x-dind-sidecar"}
SERVICE_KEYS = {
    "build", "command", "depends_on", "entrypoint", "environment", "image", "init", "networks",
    "ports", "privileged", "profiles", "restart", "stop_grace_period", "volumes",
}
NEVER_ALLOWED = {
    "include": "adds the services, volumes and settings of other Compose files",
    "extends": "copies a service, from another file or this one, with its mounts and settings",
    "env_file": "hands web every line of another file, KONRO_DOCKER_HOST included",
    "label_file": "reads a file from the host",
    "secrets": "bind-mounts host files",
    "configs": "bind-mounts host files",
    "volumes_from": "takes another container's mounts",
    "devices": "hands the container host devices",
    "use_api_socket": "mounts the host's Docker socket",
    "develop": "syncs host folders into the container",
    "network_mode": "can put the container on the host's network",
    "models": "brings in a model runner from the host's Docker",
    "provider": "lets a host plugin create the service",
}
# A service's build may only be this checkout, with nothing else from the host (contexts, secrets, ssh).
BUILD = "."

# Act-CI 0.4.1 (the published image the VPS file pins, and the multi-slot file can run) reads
# these with no fall-back for an empty value: int("") crashes, and an empty ENABLE_WORKER or
# PRUNE_UNTIL means "off" or "now". So a Compose file must never hand them an empty default.
EMPTY_BREAKS_ACT_CI_0_4_1 = {
    "CONCURRENT_JOBS", "DEFAULT_RUN_RAM_MB", "DEFAULT_RUN_CPUS", "MAX_SKIP_WAIT_SECONDS",
    "GITHUB_POLL_SECONDS", "METRICS_SAMPLE_INTERVAL_SECONDS", "ENABLE_WORKER", "PRUNE_UNTIL",
}

# What load_settings() reads from each file with no .env, for every field the file fixes or gives
# its own default: the stack's layout, its sidecars and the documented Compose defaults. Each is
# pinned to its exact value; every other field must equal the code's own default.
DIND_SOCKET = "unix:///var/run/dind/docker.sock"
STACK_LAYOUT = {
    "host": "0.0.0.0",
    "port": 8080,
    "data_dir": Path("/data"),
    "cache_dir": Path("/var/run/actci-cache"),
    "published_host": "127.0.0.1",
}
EXPECTED_COMPOSE_VALUES = {
    "docker-compose.yml": STACK_LAYOUT | {
        "docker_host": DIND_SOCKET,
        "docker_hosts": (DIND_SOCKET,),
        "cgroup_ctl_dirs": (),
        "ram_budget_mb": None,
        "cpu_budget": None,
        "allow_dind_jobs": True,
    },
    "docker-compose.vps.yml": STACK_LAYOUT | {
        "docker_host": DIND_SOCKET,
        "docker_hosts": (DIND_SOCKET,),
        "cgroup_ctl_dirs": (),
        "ram_budget_mb": None,
        "cpu_budget": None,
        "allow_dind_jobs": False,
    },
    "docker-compose.multi.yml": STACK_LAYOUT | {
        "docker_host": "unix:///var/run/dind-0/docker.sock",
        "docker_hosts": ("unix:///var/run/dind-0/docker.sock", "unix:///var/run/dind-1/docker.sock"),
        "cgroup_ctl_dirs": (Path("/var/run/actci-ctl-0"), Path("/var/run/actci-ctl-1")),
        "ram_budget_mb": 6144,
        "cpu_budget": 4.0,
        "allow_dind_jobs": False,
    },
}
# Where each of the stack's own sockets and folders comes from: a named volume that web shares
# with the service that serves it.
CACHE_PROXIES = re.compile(r"^(cache|artifacts)(-\d+)?$")


# Rows of the table whose Default cell describes a value rather than giving one, and where it's checked.
DEFAULT_NOT_A_VALUE = {
    "KONRO_PUBLISHED_HOST": "KONRO_LISTEN_HOST in Compose: pinned to 127.0.0.1 in EXPECTED_COMPOSE_VALUES",
    "KONRO_DOCKER_HOST": "the sidecar's socket: test_web_never_gets_the_hosts_docker checks it",
}
CODE = "Konro with nothing set"


def documented_rows() -> dict[str, str]:
    """The configuration table as {first variable name: its Default cell}."""
    text = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    rows = {}
    for line in text.splitlines():
        if line.startswith("| `KONRO_"):
            cells = line.split("|")
            rows[re.findall(r"`(KONRO_[A-Z0-9_]+)`", cells[1])[0]] = cells[2].strip()
    return rows


def documented_defaults(cell: str) -> dict[str, str | None]:
    """A Default cell as {target: value}, None meaning unset. The targets are the Compose files
    and CODE. A cell is parts separated by " / ", each `value` or "unset", then which targets it
    is for: "in Compose", "in `<file>`, `<file>` and when unset" (CODE), or nothing for the rest."""
    found: dict[str, str | None] = {}
    rest_value: list[str | None] = []
    for part in cell.split(" / "):
        match = re.match(r"`([^`]*)`|unset\b", part)
        assert match, f"can't read the Default cell {cell!r}: give a `value` or 'unset'"
        value = match[1]
        where = part[match.end():]
        targets = set(re.findall(r"`(docker-compose[a-z.]*\.yml)`", where))
        if "in Compose" in where:
            targets |= set(COMPOSE_FILES)
        if "when unset" in where:
            targets.add(CODE)
        if not targets:
            assert " in " not in where, f"can't tell what {part!r} in {cell!r} is for"
            rest_value.append(value)
            continue
        assert not targets & set(found), f"{cell!r} gives two values for {targets & set(found)}"
        found |= dict.fromkeys(targets, value)
    assert len(rest_value) <= 1, f"{cell!r} has two parts with no target"
    for target in {CODE, *COMPOSE_FILES} - set(found):
        assert rest_value, f"{cell!r} gives no value for {target}"
        found[target] = rest_value[0]
    return found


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


def compose_data(compose_file: str) -> dict:
    return yaml.safe_load((ROOT / compose_file).read_text(encoding="utf-8"))


def volume_entries(service: dict) -> list[tuple[str, str, str]]:
    """A service's volumes as (type, source, target), from the short or the long syntax, with
    each ${VAR:-default} read as its default. A short entry whose source is a path is a bind,
    as Compose reads it; one with no source is an anonymous volume. A source taken from a
    variable counts as a bind, since .env can point it anywhere on the host."""
    found = []
    for entry in service.get("volumes", []):
        if isinstance(entry, dict):
            kind = str(entry.get("type", "volume"))
            raw = str(entry.get("source", ""))
            source, target = compose_default(raw), str(entry["target"])
        else:
            raw = str(entry).split(":")[0] if ":" in str(entry) else ""
            parts = compose_default(str(entry)).split(":")
            source, target = ("", parts[0]) if len(parts) == 1 else parts[:2]
            kind = "bind" if source.startswith(("/", ".", "~")) else "volume"
        if "$" in raw:
            # A source from a variable can be set to any host path, whatever its default.
            kind = "bind"
        found.append((kind, source, target))
    return found


def mounts(service: dict) -> dict[str, str]:
    """A service's volumes as {path in the container: source}."""
    return {target: source for _, source, target in volume_entries(service)}


def composed_settings(compose_file: str, monkeypatch):
    """load_settings() as web runs it from this file with no .env, and with nothing set."""
    import os

    for key in list(os.environ):
        if key.startswith(("KONRO_", "ACT_CI_")):
            monkeypatch.delenv(key)
    plain = load_settings()
    plain_artifact_server = artifact_server_requested()
    for key, value in web_environment(compose_file).items():
        monkeypatch.setenv(key, compose_default(value))
    return plain, plain_artifact_server, load_settings()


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
    inputs = {"KONRO_DEPLOYMENT_PROFILE": PROFILES[compose_file]}
    for name in PROTECTED:
        inputs["KONRO_" + name] = "${KONRO_" + name + ":-}"
        inputs["ACT_CI_INPUT_" + name] = "${ACT_CI_" + name + ":-}"
        inputs["ACT_CI_TEMPLATE_" + name] = env["ACT_CI_" + name]
    assert inputs.items() <= env.items()
    wrong = {}
    for key, value in env.items():
        if key in inputs:
            ok = value == inputs[key]
        elif key in secrets:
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
    # Without a .env, each pass-through must give what Konro would use with nothing set, and
    # each value the file sets itself must be exactly the one expected.
    plain, plain_artifact_server, composed = composed_settings(compose_file, monkeypatch)
    expected = EXPECTED_COMPOSE_VALUES[compose_file] | {"deployment_profile": PROFILES[compose_file]}
    assert dict(composed.loaded_limits) == {
        **dict(plain.loaded_limits), "ALLOW_DIND_JOBS": composed.allow_dind_jobs,
    }
    fields = {f.name for f in dataclasses.fields(plain)} - {"loaded_limits"}
    assert set(expected) <= fields
    assert {f: getattr(composed, f) for f in expected} == expected
    differ = {f for f in fields - set(expected) if getattr(plain, f) != getattr(composed, f)}
    assert differ == set(), "set by the Compose file: pin it in EXPECTED_COMPOSE_VALUES, or use the code's default"
    assert artifact_server_requested() == plain_artifact_server  # read outside Settings


def test_no_allowed_key_brings_in_anything_from_outside():
    assert TOP_LEVEL_KEYS & set(NEVER_ALLOWED) == set()
    assert SERVICE_KEYS & set(NEVER_ALLOWED) == set()


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_each_file_uses_only_the_keys_it_is_known_to_use(compose_file):
    # env_file, include, extends (from any file) and the rest of NEVER_ALLOWED would bring
    # settings or mounts in from outside the file, where no check here can see them.
    data = compose_data(compose_file)
    assert set(data) <= TOP_LEVEL_KEYS, (
        f"{compose_file}: top-level {sorted(set(data) - TOP_LEVEL_KEYS)} isn't in TOP_LEVEL_KEYS"
    )
    for name, spec in (data.get("networks") or {}).items():
        assert set(spec or {}) <= PLAIN_VOLUME_KEYS, f"{compose_file}: network {name} sets {sorted(spec)}"
    for name, service in data["services"].items():
        assert set(service) <= SERVICE_KEYS, (
            f"{compose_file}: {name} uses {sorted(set(service) - SERVICE_KEYS)}, not in SERVICE_KEYS"
        )
        assert service.get("build", BUILD) == BUILD, f"{compose_file}: {name} builds from {service['build']!r}"
        assert isinstance(service.get("environment", {}), dict), f"{compose_file}: {name}'s environment isn't a mapping"
        if service.get("privileged"):
            # A privileged container owns the host; only the Docker-in-Docker sidecars need it.
            image = str(service.get("image", ""))
            assert image.startswith("docker:") and "-dind@sha256:" in image, (
                f"{compose_file}: {name} is privileged but isn't a pinned Docker-in-Docker sidecar"
            )


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_web_never_gets_the_hosts_docker(compose_file, monkeypatch):
    # Konro deletes every container on the daemons it's given, so each slot must be the file's
    # own Docker-in-Docker sidecar, and no service may mount the host's Docker socket.
    data = compose_data(compose_file)
    services = data["services"]
    volumes = data.get("volumes") or {}
    for name, spec in volumes.items():
        assert set(spec or {}) <= PLAIN_VOLUME_KEYS, (
            f"{compose_file}: volume {name} sets {sorted(set(spec) - PLAIN_VOLUME_KEYS)}, which can "
            "make it a folder of the host, such as the one that holds its Docker socket"
        )
    # No file needs a host path, so none may have one: a bind, or a file secret or config (which
    # Compose also bind-mounts), could hand Konro or a job the host's own Docker or Podman socket.
    assert not data.get("secrets") and not data.get("configs"), (
        f"{compose_file}: top-level secrets or configs bind host files into containers"
    )
    for name, service in services.items():
        assert "volumes_from" not in service, f"{compose_file}: {name} takes another container's mounts"
        assert not service.get("secrets") and not service.get("configs"), (
            f"{compose_file}: {name} takes secrets or configs, which are host files"
        )
        for kind, source, target in volume_entries(service):
            assert kind == "volume", (
                f"{compose_file}: {name} binds the host path {source} at {target}, which can hand "
                "Konro or a job the host's own Docker or Podman"
            )
            assert source == "" or source in volumes, f"{compose_file}: {name} mounts {source!r}, not a volume of the file"
    _, _, composed = composed_settings(compose_file, monkeypatch)
    web = mounts(services["web"])
    sidecars = {
        mounts(s).get("/var/run/dind"): name
        for name, s in services.items()
        if str(s.get("image", "")).startswith("docker:") and "-dind" in str(s.get("image", ""))
    }
    slots = []
    for host in composed.effective_docker_hosts():
        assert host.startswith("unix:///var/run/dind") and host.endswith("/docker.sock"), (
            f"{compose_file}: slot {host!r} isn't a private sidecar's socket; never the host's Docker"
        )
        volume = web.get(host.removeprefix("unix://").removesuffix("/docker.sock"))
        assert volume in data["volumes"], f"{compose_file}: {host} isn't on a named volume in web"
        assert volume in sidecars, f"{compose_file}: no Docker-in-Docker sidecar serves {host}"
        slots.append(sidecars[volume])
    assert sorted(slots) == sorted(sidecars.values()), f"{compose_file}: each sidecar serves one slot"
    # Each slot's cgroup helper folder, if the file sets them, is shared with that slot's sidecar.
    if composed.cgroup_ctl_dirs:
        assert len(composed.cgroup_ctl_dirs) == len(slots)
    for sidecar, ctl in zip(slots, composed.cgroup_ctl_dirs):
        volume = web.get(str(ctl))
        assert volume in data["volumes"], f"{compose_file}: {ctl} isn't a named volume in web"
        assert mounts(services[sidecar]).get("/var/run/actci-ctl") == volume, (
            f"{compose_file}: {ctl} isn't shared with {sidecar}, the sidecar of its slot"
        )


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_web_is_published_only_at_the_address_it_is_told(compose_file):
    # Konro refuses to start without an admin password when ACT_CI_PUBLISHED_HOST is outside
    # loopback. That only protects it if Compose publishes it at that same address and nowhere
    # else: one mapping in web, from the same KONRO_LISTEN_HOST expression, and no other way in.
    services = compose_data(compose_file)["services"]
    assert services["web"].get("ports") == WEB_PORTS, (
        f"{compose_file}: web must publish exactly {WEB_PORTS}, the address it's told it's on"
    )
    assert web_environment(compose_file)["ACT_CI_PUBLISHED_HOST"] == PUBLISHED_HOST
    assert compose_default(PUBLISHED_HOST) == "127.0.0.1"
    assert {name for name, s in services.items() if name != "web" and "ports" in s} == set()
    assert {name for name, s in services.items() if s.get("network_mode") == "host"} == set()


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_the_stack_folders_are_its_own_volumes(compose_file, monkeypatch):
    # The reasons FIXED_BY_EVERY_FILE gives: the database and master key live on the app-data
    # volume, and the cache folder is the one web shares with every cache and artifact proxy.
    data = compose_data(compose_file)
    services = data["services"]
    _, _, composed = composed_settings(compose_file, monkeypatch)
    web = mounts(services["web"])
    assert web.get(str(composed.data_dir)) == "app-data" and "app-data" in data["volumes"]
    shared = web.get(str(composed.cache_dir))
    assert shared in data["volumes"]
    proxies = [name for name in services if CACHE_PROXIES.match(name)]
    assert proxies, f"{compose_file} has no cache or artifact proxy"
    assert {name: mounts(services[name]).get(str(composed.cache_dir)) for name in proxies} == dict.fromkeys(proxies, shared)


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_no_empty_default_that_act_ci_0_4_1_would_misread(compose_file):
    env = web_environment(compose_file)
    empty = sorted(k for k, v in env.items() if k.removeprefix("ACT_CI_") in EMPTY_BREAKS_ACT_CI_0_4_1
                   and not compose_default(v).strip())
    assert empty == []
    assert {"ACT_CI_" + n for n in EMPTY_BREAKS_ACT_CI_0_4_1} <= set(env)


def test_every_default_cell_is_read():
    rows = documented_rows()
    assert set(DEFAULT_NOT_A_VALUE) <= set(rows)
    read = {name: documented_defaults(cell) for name, cell in rows.items() if name not in DEFAULT_NOT_A_VALUE}
    assert len(read) == len(rows) - len(DEFAULT_NOT_A_VALUE) >= 30
    assert read["KONRO_ALLOW_DIND_JOBS"] == {
        CODE: "0", "docker-compose.vps.yml": "0", "docker-compose.multi.yml": "0", "docker-compose.yml": "1"}
    assert read["KONRO_RAM_BUDGET_MB"] == {
        CODE: None, "docker-compose.yml": None, "docker-compose.vps.yml": None, "docker-compose.multi.yml": "6144"}
    assert read["KONRO_DATA_DIR"] == {CODE: "./data"} | dict.fromkeys(COMPOSE_FILES, "/data")


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_the_documented_defaults_are_the_compose_files(compose_file):
    # What the table's Default column says Konro uses in each file when .env doesn't set it.
    env = web_environment(compose_file)
    wrong = {}
    for name, cell in documented_rows().items():
        if name in DEFAULT_NOT_A_VALUE:
            continue
        defaults = documented_defaults(cell)
        documented = defaults[compose_file]
        bare = name.removeprefix("KONRO_")
        keys = [f"ACT_CI_{bare}"] + ([name] if bare in SECRETS else [])
        given = {k: compose_default(env[k]) if k in env else "" for k in keys}
        # An empty or missing value leaves Konro's own default, so the cell must say the same.
        if any((value or defaults[CODE]) != documented for value in given.values()):
            wrong[name] = (documented, given)
    assert wrong == {}, "the table's Default column and the Compose file disagree"


def test_the_documented_defaults_are_the_codes(monkeypatch):
    # The table's Default column for Konro with nothing set: setting the documented value
    # changes nothing, and "unset" is a setting that's off or empty.
    import os

    for key in list(os.environ):
        if key.startswith(("KONRO_", "ACT_CI_")):
            monkeypatch.delenv(key)
    plain = load_settings()
    plain_artifact_server = artifact_server_requested()
    wrong = {}
    for name, cell in documented_rows().items():
        if name in DEFAULT_NOT_A_VALUE:
            continue
        documented = documented_defaults(cell)[CODE]
        bare = name.removeprefix("KONRO_")
        if bare.startswith("OVERFLOW_"):
            assert plain.overflow is None
            if documented is not None:
                with monkeypatch.context() as env:
                    env.setenv("KONRO_OVERFLOW_PROVIDER", "daytona")
                    env.setenv("KONRO_OVERFLOW_API_KEY", "example")
                    defaults = load_settings().overflow
                    env.setenv(name, documented)
                    assert load_settings().overflow == defaults
            continue
        if documented is None:
            field = "infisical" if bare == "INFISICAL_CONFIG_FILE" else bare.lower() + ("_env" if bare in SECRETS else "")
            value = artifact_server_requested() if bare == "ARTIFACT_SERVER" else getattr(plain, field)
            if value not in (None, "", (), False):
                wrong[name] = (documented, value)
            continue
        monkeypatch.setenv(name, documented)
        candidate = load_settings()
        if bare in PROTECTED:
            assert candidate.overridden == {bare}
        if dataclasses.replace(candidate, overridden=plain.overridden) != plain or artifact_server_requested() != plain_artifact_server:
            wrong[name] = (documented, "differs from the code's default")
        monkeypatch.delenv(name)
    assert wrong == {}, "the table's Default column and the code disagree"


def compose_interpolate(value: str, host_env: dict[str, str]) -> str:
    """Resolve Compose `${VAR:-fallback}` expressions against a simulated host environment."""
    out: list[str] = []
    i = 0
    while i < len(value):
        if value[i : i + 2] == "${":
            depth, j = 1, i + 2
            while j < len(value) and depth > 0:
                if value[j : j + 2] == "${":
                    depth += 1
                    j += 2
                elif value[j] == "}":
                    depth -= 1
                    j += 1
                else:
                    j += 1
            name, sep, fallback = value[i + 2 : j - 1].partition(":-")
            assert sep == ":-" and re.fullmatch(r"[A-Z0-9_]+", name), f"unexpected {value!r}"
            resolved = host_env.get(name, "")
            out.append(resolved if resolved else compose_interpolate(fallback, host_env))
            i = j
        else:
            out.append(value[i])
            i += 1
    return "".join(out)


def _apply_compose_env(
    compose_file: str, host_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    import os

    for key in list(os.environ):
        if key.startswith(("KONRO_", "ACT_CI_")):
            monkeypatch.delenv(key)
    for key, expr in web_environment(compose_file).items():
        monkeypatch.setenv(key, compose_interpolate(expr, host_env))


def _doc_overflow_profiles_sample() -> str:
    text = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    section = text.split("## Overflow provider profiles", 1)[1]
    match = re.search(r"```json\n(.*?)\n```", section, re.DOTALL)
    assert match is not None, "docs/configuration.md must include a JSON example under Overflow provider profiles"
    return match.group(1)


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_compose_overflow_multi_profile_and_alias_precedence(compose_file, monkeypatch):
    import json

    secret_a = "SYNTHETIC_COMPOSE_KEY_ALPHA_01"
    secret_b = "SYNTHETIC_COMPOSE_KEY_BETA_02"
    providers = [
        {
            "id": "primary",
            "adapter": "daytona",
            "cpus": 4,
            "ram_mb": 8192,
            "max_machines": 8,
            "max_usd": "20.00",
            "usd_per_hour": "0.40",
            "usd_per_start": "0.02",
            "repos": ["alpha", "beta"],
        },
        {
            "id": "backup",
            "adapter": "daytona",
            "cpus": 8,
            "ram_mb": 16384,
            "max_usd": "50.00",
            "usd_per_hour": "0.80",
            "repos": ["alpha"],
        },
    ]
    keys = {"primary": secret_a, "backup": secret_b}

    # ACT_CI_* aliases work through Compose and retain the safe 2-slot / 100h server defaults.
    host_env = {
        "ACT_CI_OVERFLOW_PROVIDERS": json.dumps(providers),
        "ACT_CI_OVERFLOW_API_KEYS": json.dumps(keys),
        "ACT_CI_OVERFLOW_MAX_USD": "60",
        "ACT_CI_OVERFLOW_MAX_HOURS": "50",
        "KONRO_OVERFLOW_MAX_HOURS": "",  # empty falls through to ACT_CI_ in Compose
    }
    _apply_compose_env(compose_file, host_env, monkeypatch)
    cfg = load_settings().overflow
    assert cfg is not None and cfg.is_multi_profile
    assert [p.id for p in cfg.effective_profiles] == ["primary", "backup"]
    assert cfg.max_machines == 2 and cfg.slot_limit == 2
    assert cfg.max_hours == 50.0
    assert cfg.max_usd_micros == 60_000_000
    assert cfg.after_seconds == 0
    assert cfg.effective_profiles[1].max_machines is None
    assert cfg.effective_profiles[1].max_hours is None
    assert secret_a not in repr(cfg) and secret_b not in repr(cfg)

    host_env["ACT_CI_OVERFLOW_AFTER_SECONDS"] = "30"
    _apply_compose_env(compose_file, host_env, monkeypatch)
    legacy = load_settings().overflow
    assert legacy is not None and legacy.after_seconds == 30

    # Explicit KONRO_* overrides ACT_CI_* (including 0 pausing a scope).
    override_env = host_env | {
        "KONRO_OVERFLOW_AFTER_SECONDS": "120",
        "KONRO_OVERFLOW_MAX_MACHINES": "4",
        "KONRO_OVERFLOW_MAX_HOURS": "0",
        "KONRO_OVERFLOW_MAX_USD": "0",
    }
    _apply_compose_env(compose_file, override_env, monkeypatch)
    overridden = load_settings().overflow
    assert overridden is not None
    assert overridden.after_seconds == 120
    assert overridden.max_machines == 4 and overridden.slot_limit == 4
    assert overridden.max_hours == 0.0
    assert overridden.max_usd_micros == 0


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_instabox_free_and_documented_fallback_through_compose(compose_file, monkeypatch):
    import json

    key = "ibk_synthetic_compose_key"
    _apply_compose_env(
        compose_file,
        {"KONRO_OVERFLOW_PROVIDER": "instabox", "KONRO_OVERFLOW_API_KEY": key},
        monkeypatch,
    )
    single = load_settings().overflow
    assert single and single.slot_limit == 1 and single.adapter == "instabox"
    assert single.after_seconds == 0
    assert single.usd_per_hour_micros == 0 and key not in repr(single)

    text = (ROOT / "docs" / "configuration.md").read_text(encoding="utf-8")
    section = text.split("### InstaBox Free", 1)[1]
    sample = section.split("```json\n", 1)[1].split("\n```", 1)[0]
    _apply_compose_env(
        compose_file,
        {
            "KONRO_OVERFLOW_PROVIDERS": sample,
            "KONRO_OVERFLOW_API_KEYS": json.dumps({"instabox": key, "daytona": "synthetic"}),
        },
        monkeypatch,
    )
    multi = load_settings().overflow
    assert multi and multi.slot_limit == 2 and key not in repr(multi)
    assert multi.after_seconds == 0
    free, paid = multi.effective_profiles
    assert (free.adapter, paid.adapter) == ("instabox", "daytona")
    assert free.usd_per_hour_micros == 0 and paid.max_usd_micros == 5_000_000
    assert all(p.allows_repo("demo") and not p.allows_repo("other") for p in (free, paid))


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_docs_overflow_profile_example_loads_through_compose(compose_file, monkeypatch):
    import json

    sample_json = _doc_overflow_profiles_sample()
    parsed = json.loads(sample_json)
    assert isinstance(parsed, list) and len(parsed) == 2
    assert all("api_key" not in item for item in parsed)
    ids = [item["id"] for item in parsed]
    keys = {pid: f"SYNTHETIC_DOC_KEY_{idx}" for idx, pid in enumerate(ids)}

    _apply_compose_env(
        compose_file,
        {
            "KONRO_OVERFLOW_PROVIDERS": sample_json,
            "KONRO_OVERFLOW_API_KEYS": json.dumps(keys),
            "KONRO_OVERFLOW_MAX_USD": "60.00",
        },
        monkeypatch,
    )
    cfg = load_settings().overflow
    assert cfg is not None and cfg.is_multi_profile
    assert [p.id for p in cfg.effective_profiles] == ids
    assert cfg.max_machines == 2 and cfg.slot_limit == 2
    assert cfg.max_hours == 100.0
    assert cfg.after_seconds == 0
    assert cfg.max_usd_micros == 60_000_000
    assert cfg.effective_profiles[0].allows_repo("alpha")
    assert not cfg.effective_profiles[1].allows_repo("beta")
    for secret in keys.values():
        assert secret not in repr(cfg)


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_deployment_default_and_actual_inputs_are_distinct(compose_file, monkeypatch):
    from act_ci.installation import DOCKER, DELAY

    _apply_compose_env(compose_file, {}, monkeypatch)
    cfg = load_settings()
    assert cfg.deployment_profile == PROFILES[compose_file]
    assert not cfg.overridden
    assert cfg.allow_dind_jobs == (cfg.deployment_profile == "single")
    inputs = {
        "ACT_CI_OVERFLOW_PROVIDER": "daytona", "ACT_CI_OVERFLOW_API_KEY": "test-provider",
        "KONRO_OVERFLOW_AFTER_SECONDS": "0", "ACT_CI_OVERFLOW_AFTER_SECONDS": "120",
        "ACT_CI_ALLOW_DIND_JOBS": "0", "KONRO_CONCURRENT_JOBS": "1",
        "KONRO_DEFAULT_RUN_CPUS": "  ", "ACT_CI_DEFAULT_RUN_CPUS": "1",
    }
    _apply_compose_env(compose_file, inputs, monkeypatch)
    cfg = load_settings()
    assert cfg.overridden == {DELAY, DOCKER, "CONCURRENT_JOBS", "DEFAULT_RUN_CPUS"}
    assert cfg.overflow.after_seconds == 0
    assert not cfg.allow_dind_jobs and cfg.default_run_cpus == 1


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_direct_service_overrides_replace_legacy_rendered_values(compose_file, monkeypatch):
    from act_ci.env import env_setting

    _apply_compose_env(compose_file, {"ACT_CI_OVERFLOW_PROVIDER": "daytona", "ACT_CI_OVERFLOW_API_KEY": "test-provider"}, monkeypatch)
    direct = {
        "OVERFLOW_AFTER_SECONDS": "120", "OVERFLOW_MAX_MACHINES": "0", "OVERFLOW_MAX_HOURS": "4",
        "DEFAULT_RUN_RAM_MB": "2048", "DEFAULT_RUN_CPUS": "1", "CONCURRENT_JOBS": "3",
        "ALLOW_DIND_JOBS": "0" if PROFILES[compose_file] == "single" else "1",
    }
    # The environment block of an override file is merged *after* interpolation.
    for name in PROTECTED:
        monkeypatch.setenv("ACT_CI_" + name, direct[name])
    settings = load_settings()
    assert settings.overridden == set(PROTECTED)
    assert {k: env_setting(k) for k in PROTECTED} == direct
    assert settings.overflow.max_machines == 0
    assert settings.overflow.after_seconds == 120
    assert settings.overflow.max_hours == 4
    monkeypatch.setenv("ACT_CI_OVERFLOW_AFTER_SECONDS", "0")
    explicit = load_settings()
    assert explicit.overflow.after_seconds == 0 and "OVERFLOW_AFTER_SECONDS" in explicit.overridden
    monkeypatch.setenv("KONRO_OVERFLOW_AFTER_SECONDS", "45")
    assert load_settings().overflow.after_seconds == 45


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
def test_direct_legacy_override_over_host_input_and_invalid_value(compose_file, monkeypatch):
    _apply_compose_env(compose_file, {
        "ACT_CI_OVERFLOW_PROVIDER": "daytona", "ACT_CI_OVERFLOW_API_KEY": "test-provider",
        "ACT_CI_OVERFLOW_AFTER_SECONDS": "15",
        "ACT_CI_DEFAULT_RUN_CPUS": "1", "KONRO_ALLOW_DIND_JOBS": "0",
    }, monkeypatch)
    monkeypatch.setenv("ACT_CI_OVERFLOW_AFTER_SECONDS", "30")
    monkeypatch.setenv("ACT_CI_DEFAULT_RUN_CPUS", "2")
    monkeypatch.setenv("ACT_CI_ALLOW_DIND_JOBS", "1")
    cfg = load_settings()
    assert cfg.overflow.after_seconds == 30
    assert cfg.default_run_cpus == 2 and "DEFAULT_RUN_CPUS" in cfg.overridden
    assert not cfg.allow_dind_jobs
    monkeypatch.setenv("ACT_CI_OVERFLOW_AFTER_SECONDS", "-1")
    with pytest.raises(ValueError):
        load_settings()


@pytest.mark.parametrize("compose_file", COMPOSE_FILES)
@pytest.mark.parametrize("blank", ["", "  "])
def test_service_clearing_does_not_restore_shadowed_host_values(compose_file, monkeypatch, blank):
    _apply_compose_env(compose_file, {
        "ACT_CI_OVERFLOW_PROVIDER": "daytona", "ACT_CI_OVERFLOW_API_KEY": "test-provider",
        "KONRO_OVERFLOW_AFTER_SECONDS": "0", "ACT_CI_OVERFLOW_AFTER_SECONDS": "30",
        "KONRO_ALLOW_DIND_JOBS": "1", "ACT_CI_DEFAULT_RUN_RAM_MB": "128",
    }, monkeypatch)
    for name in ("KONRO_ALLOW_DIND_JOBS", "KONRO_OVERFLOW_AFTER_SECONDS",
                 "KONRO_CONCURRENT_JOBS", "ACT_CI_DEFAULT_RUN_RAM_MB"):
        monkeypatch.setenv(name, blank)
    cfg = load_settings()
    assert cfg.overridden == {"OVERFLOW_AFTER_SECONDS"}
    assert cfg.overflow.after_seconds == 30
    assert cfg.allow_dind_jobs == (PROFILES[compose_file] == "single")
    monkeypatch.setenv("ACT_CI_OVERFLOW_AFTER_SECONDS", blank)
    assert not load_settings().overridden


def test_upgrading_image_before_template_keeps_050_defaults(monkeypatch):
    _apply_compose_env("docker-compose.yml", {"ACT_CI_DEFAULT_RUN_CPUS": "1"}, monkeypatch)
    for name in PROTECTED:
        monkeypatch.delenv("ACT_CI_TEMPLATE_" + name)
    assert load_settings().overridden == {"DEFAULT_RUN_CPUS"}
