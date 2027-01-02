"""Configuration and runtime paths for Konro."""

from __future__ import annotations

import ipaddress
import math
import os
from dataclasses import dataclass, field
from pathlib import Path

from act_ci.admin_access import parse_login_proxies
from act_ci.env import PROTECTED, deployment_profile, env_setting
from act_ci.infisical import Config as InfisicalConfig
from act_ci.infisical import Target as SecretTarget
from act_ci.infisical import load_config as load_infisical
from act_ci.job_network import parse_networks
from act_ci.overflow import Overflow

DEFAULT_RUNNER_IMAGE = "catthehacker/ubuntu:act-22.04"
DEFAULT_TIMEOUT_SECONDS = 1800
DEFAULT_RUN_RAM_MB = 4096
DEFAULT_RUN_CPUS = 2.0
DEFAULT_MAX_SKIP_WAIT_SECONDS = 900
DEFAULT_LIVE_RAM_HEADROOM_MB = 256


def is_loopback_publish_host(host: str | None) -> bool:
    """Return True if a Compose-published host address is unset or strictly loopback."""
    if host is None:
        return True
    cleaned = host.strip().lower()
    if not cleaned:
        return True
    if cleaned == "localhost":
        return True
    unwrapped = cleaned[1:-1] if cleaned.startswith("[") and cleaned.endswith("]") else cleaned
    try:
        ip_obj = ipaddress.ip_address(unwrapped)
    except ValueError:
        return False
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        ip_obj = ip_obj.ipv4_mapped
    return ip_obj.is_loopback


def validate_published_host_auth(settings: "Settings") -> None:
    """Refuse to start without admin password when Compose publishes on a non-loopback host."""
    if not is_loopback_publish_host(settings.published_host) and not settings.admin_password_env:
        raise RuntimeError(
            f"Refusing to start: KONRO_PUBLISHED_HOST={settings.published_host!r} exposes the "
            "Admin Web UI beyond loopback without KONRO_ADMIN_PASSWORD set. "
            "Set KONRO_ADMIN_PASSWORD to protect browser UI routes, or bind "
            "KONRO_LISTEN_HOST=127.0.0.1 behind a reverse proxy / Tailscale Serve."
        )


def validate_scheduler_settings(settings: "Settings") -> None:
    """Validate multi-slot and resource-budget configuration at startup."""
    hosts = settings.effective_docker_hosts()
    if not hosts:
        raise RuntimeError("At least one Docker sidecar host must be configured.")

    has_ram = settings.ram_budget_mb is not None
    has_cpu = settings.cpu_budget is not None
    if has_ram != has_cpu:
        raise RuntimeError(
            "Both KONRO_RAM_BUDGET_MB and KONRO_CPU_BUDGET must be set together "
            "(or both left unset on a single-slot server)."
        )
    if len(hosts) > 1 and not (has_ram and has_cpu):
        raise RuntimeError(
            f"Refusing to start with {len(hosts)} slots (KONRO_DOCKER_HOSTS) without both "
            "KONRO_RAM_BUDGET_MB and KONRO_CPU_BUDGET configured. "
            "Concurrent runs require explicit RAM and CPU budgets."
        )
    if has_ram and settings.ram_budget_mb is not None and settings.ram_budget_mb < 64:
        raise RuntimeError("KONRO_RAM_BUDGET_MB must be at least 64 MB.")
    if has_cpu and settings.cpu_budget is not None and (
        not math.isfinite(settings.cpu_budget) or settings.cpu_budget <= 0
    ):
        raise RuntimeError("KONRO_CPU_BUDGET must be a finite number greater than 0.")
    if settings.default_run_ram_mb < 64:
        raise RuntimeError("KONRO_DEFAULT_RUN_RAM_MB must be at least 64 MB.")
    if not math.isfinite(settings.default_run_cpus) or settings.default_run_cpus <= 0:
        raise RuntimeError("KONRO_DEFAULT_RUN_CPUS must be a finite number greater than 0.")
    if (
        has_ram
        and settings.ram_budget_mb is not None
        and settings.default_run_ram_mb > settings.ram_budget_mb
    ):
        raise RuntimeError(
            f"KONRO_DEFAULT_RUN_RAM_MB ({settings.default_run_ram_mb} MB) cannot exceed "
            f"KONRO_RAM_BUDGET_MB ({settings.ram_budget_mb} MB)."
        )
    if (
        has_cpu
        and settings.cpu_budget is not None
        and settings.default_run_cpus > settings.cpu_budget + 1e-9
    ):
        raise RuntimeError(
            f"KONRO_DEFAULT_RUN_CPUS ({settings.default_run_cpus:g}) cannot exceed "
            f"KONRO_CPU_BUDGET ({settings.cpu_budget:g})."
        )
    if settings.cache_max_mb < 0:
        raise RuntimeError("KONRO_CACHE_MAX_MB cannot be negative (0 turns the cache off).")
    if settings.cache_address is not None:
        try:
            address = ipaddress.ip_address(settings.cache_address)
        except ValueError as exc:
            raise RuntimeError("KONRO_CACHE_ADDRESS must be an IPv4 address.") from exc
        if address.version != 4 or address.is_unspecified or address.is_loopback:
            raise RuntimeError(
                "KONRO_CACHE_ADDRESS must be an IPv4 address that jobs can reach, "
                "not 0.0.0.0 or a loopback address."
            )
    validate_artifact_settings(settings)
    if settings.max_skip_wait_seconds < 0:
        raise RuntimeError("KONRO_MAX_SKIP_WAIT_SECONDS cannot be negative.")
    if settings.live_ram_headroom_mb < 0:
        raise RuntimeError("KONRO_LIVE_RAM_HEADROOM_MB cannot be negative.")
    if settings.cgroup_ctl_dirs and len(settings.cgroup_ctl_dirs) != len(hosts):
        raise RuntimeError(
            f"KONRO_CGROUP_CTL_DIRS has {len(settings.cgroup_ctl_dirs)} entries, "
            f"expected {len(hosts)} to match KONRO_DOCKER_HOSTS."
        )


def validate_artifact_settings(settings: "Settings") -> None:
    if settings.artifacts_max_mb < 0:
        raise RuntimeError(
            "KONRO_ARTIFACTS_MAX_MB cannot be negative (0 turns keeping artifacts off)."
        )
    if settings.artifacts_run_max_mb < 1:
        raise RuntimeError("KONRO_ARTIFACTS_RUN_MAX_MB must be at least 1.")
    if settings.artifacts_days < 0:
        raise RuntimeError(
            "KONRO_ARTIFACTS_DAYS cannot be negative (0 keeps them until newer runs need room)."
        )
    if settings.runner_build_max_mb < 0:
        raise RuntimeError("KONRO_RUNNER_BUILD_MAX_MB cannot be negative (0 means no limit).")


def _load_job_allowed_networks() -> tuple[str, ...]:
    try:
        return tuple(parse_networks(env_setting("JOB_ALLOWED_NETWORKS", "")))
    except ValueError as exc:
        raise RuntimeError(f"KONRO_JOB_ALLOWED_NETWORKS: {exc}") from exc


def _load_configured_key(name: str) -> str | None:
    value = env_setting(name)
    if value is not None and len(value.strip()) < 16 and os.getenv(f"KONRO_{name}", "").strip():
        raise RuntimeError(f"KONRO_{name} must be at least 16 characters.")
    # Older installs treated a short key as unset and used the on-disk or derived key.
    return value


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    host: str
    port: int
    docker_host: str
    act_binary: str
    git_binary: str
    docker_binary: str
    master_key_env: str | None
    csrf_secret_env: str | None
    allow_local_repos: bool
    prune_interval_seconds: int
    prune_until: str
    enable_worker: bool
    allow_loopback_callbacks: bool = False
    concurrent_jobs: int = 1
    allow_dind_jobs: bool = False
    admin_password_env: str | None = None
    default_runner_image: str = DEFAULT_RUNNER_IMAGE
    metrics_sample_interval_seconds: float = 2.0
    published_host: str | None = None
    docker_hosts: tuple[str, ...] = ()
    cgroup_ctl_dirs: tuple[Path | None, ...] = ()
    ram_budget_mb: int | None = None
    cpu_budget: float | None = None
    default_run_ram_mb: int = DEFAULT_RUN_RAM_MB
    default_run_cpus: float = DEFAULT_RUN_CPUS
    max_skip_wait_seconds: int = DEFAULT_MAX_SKIP_WAIT_SECONDS
    live_ram_headroom_mb: int = DEFAULT_LIVE_RAM_HEADROOM_MB
    check_live_host_ram: bool = True
    login_proxies: tuple[str, ...] = ()
    job_allowed_networks: tuple[str, ...] = ()
    github_poll_seconds: int = 60
    cache_max_mb: int = 0
    cache_address: str | None = None
    cache_dir: Path | None = None
    run_wait_max_seconds: int = 300
    run_wait_max_waiters: int = 100
    # Kept run artifacts (ACT-36). 0 MB in total turns keeping them off.
    artifacts_max_mb: int = 0
    artifacts_run_max_mb: int = 100
    artifacts_days: int = 7
    # Kept run artifacts: viewer tokens may download them, not only list them (review 4 A5).
    artifacts_viewer_download: bool = False
    # Runner images built from a repository (ACT-41): larger built images aren't used. 0: no limit.
    runner_build_max_mb: int = 8192
    overflow: Overflow | None = None
    deployment_profile: str = "standalone"
    # Directly constructed Settings are fully explicit (tests and embedders).
    overridden: frozenset[str] = frozenset(PROTECTED)
    overflow_pending: bool = False
    # In-process callers sometimes use replace(load_settings(), ...) to
    # customize individual limits. Remember just the parsed numeric inputs.
    loaded_limits: tuple[tuple[str, int | float], ...] = ()
    infisical: InfisicalConfig | None = field(default=None, repr=False)

    def effective_docker_hosts(self) -> tuple[str, ...]:
        if self.docker_hosts:
            return self.docker_hosts
        return (self.docker_host,)

    def effective_cgroup_ctl_dirs(self) -> tuple[Path | None, ...]:
        hosts = self.effective_docker_hosts()
        if self.cgroup_ctl_dirs:
            return self.cgroup_ctl_dirs
        return tuple(None for _ in hosts)

    @property
    def budgets_enabled(self) -> bool:
        return self.ram_budget_mb is not None and self.cpu_budget is not None

    def slot_dirs(self, slot_index: int) -> tuple[Path, Path, Path]:
        base = self.data_dir / "slots" / f"slot-{slot_index}"
        return (base / "act-cache", base / "workspaces", base / "tmp")

    @property
    def dependency_cache_dir(self) -> Path:
        return self.data_dir / "dependency-cache"

    @property
    def artifacts_dir(self) -> Path:
        return self.data_dir / "artifacts"

    @property
    def db_path(self) -> Path:
        return self.data_dir / "act_ci.db"

    @property
    def slot_cache_dir(self) -> Path:
        return self.slot_dirs(0)[0]

    @property
    def slot_workspace_root(self) -> Path:
        return self.slot_dirs(0)[1]

    @property
    def slot_temp_root(self) -> Path:
        return self.slot_dirs(0)[2]


def load_settings() -> Settings:
    data_dir = Path(env_setting("DATA_DIR", "./data")).resolve()
    host = env_setting("HOST", "0.0.0.0")
    port = int(env_setting("PORT", "8080"))
    # Never use DOCKER_HOST: it's often the user's own Docker or Podman, and Konro deletes
    # every container on the Docker it uses, plus unused networks and volumes.
    docker_host = env_setting("DOCKER_HOST", "unix:///var/run/dind/docker.sock")
    raw_docker_hosts = env_setting("DOCKER_HOSTS", "").strip()
    if raw_docker_hosts:
        docker_hosts = tuple(h.strip() for h in raw_docker_hosts.split(",") if h.strip())
        if docker_hosts:
            docker_host = docker_hosts[0]
    else:
        docker_hosts = (docker_host,)

    raw_ctl_dirs = env_setting("CGROUP_CTL_DIRS", "").strip()
    if raw_ctl_dirs:
        ctl_parts = [
            Path(p.strip()) if p.strip() else None for p in raw_ctl_dirs.split(",")
        ]
        # Tolerate a single accidental trailing comma after matching all docker_hosts,
        # while preserving intentional empty slots like "/var/run/actci-ctl-0," for 2 hosts.
        if len(ctl_parts) == len(docker_hosts) + 1 and ctl_parts[-1] is None:
            ctl_parts.pop()
        cgroup_ctl_dirs: tuple[Path | None, ...] = tuple(ctl_parts)
    else:
        cgroup_ctl_dirs = ()

    raw_ram_budget = env_setting("RAM_BUDGET_MB", "").strip()
    ram_budget_mb = int(raw_ram_budget) if raw_ram_budget else None
    raw_cpu_budget = env_setting("CPU_BUDGET", "").strip()
    cpu_budget = float(raw_cpu_budget) if raw_cpu_budget else None
    try:
        default_run_ram_mb = int(env_setting("DEFAULT_RUN_RAM_MB", str(DEFAULT_RUN_RAM_MB)))
        default_run_cpus = float(env_setting("DEFAULT_RUN_CPUS", str(DEFAULT_RUN_CPUS)))
    except ValueError:
        raise ValueError("Check KONRO_DEFAULT_RUN_RAM_MB and KONRO_DEFAULT_RUN_CPUS") from None
    max_skip_wait_seconds = int(
        env_setting("MAX_SKIP_WAIT_SECONDS", str(DEFAULT_MAX_SKIP_WAIT_SECONDS))
    )
    live_ram_headroom_mb = int(
        env_setting("LIVE_RAM_HEADROOM_MB", str(DEFAULT_LIVE_RAM_HEADROOM_MB))
    )
    check_live_host_ram = env_setting("CHECK_LIVE_HOST_RAM", "1").lower() in ("1", "true", "yes")
    act_binary = env_setting("ACT_BINARY", "act")
    git_binary = env_setting("GIT_BINARY", "git")
    docker_binary = env_setting("DOCKER_BINARY", "docker")
    master_key_env = _load_configured_key("MASTER_KEY")
    csrf_secret_env = _load_configured_key("CSRF_SECRET")
    allow_local_repos = env_setting("ALLOW_LOCAL_REPOS", "0").lower() in ("1", "true", "yes")
    allow_loopback_callbacks = env_setting("ALLOW_LOOPBACK_CALLBACKS", "0").lower() in (
        "1", "true", "yes",
    )
    prune_interval_seconds = int(env_setting("PRUNE_INTERVAL_SECONDS", str(6 * 3600)))
    prune_until = env_setting("PRUNE_UNTIL", "168h")
    enable_worker = env_setting("ENABLE_WORKER", "1").lower() in ("1", "true", "yes")
    try:
        concurrent_jobs = int(env_setting("CONCURRENT_JOBS", "1"))
    except ValueError:
        raise ValueError("KONRO_CONCURRENT_JOBS must be an integer") from None
    if concurrent_jobs < 1:
        raise ValueError("KONRO_CONCURRENT_JOBS must be positive")
    profile = deployment_profile()
    raw_dind = env_setting("ALLOW_DIND_JOBS", "1" if profile == "single" else "0").strip().lower()
    if raw_dind not in ("0", "false", "no", "1", "true", "yes"):
        raise ValueError("KONRO_ALLOW_DIND_JOBS must be a boolean")
    allow_dind_jobs = raw_dind in ("1", "true", "yes")
    raw_admin_pw = env_setting("ADMIN_PASSWORD", "").strip()
    admin_password_env = raw_admin_pw or None
    default_runner_image = (
        env_setting("DEFAULT_RUNNER_IMAGE", "").strip()
        or DEFAULT_RUNNER_IMAGE
    )
    metrics_sample_interval_seconds = max(
        0.0, float(env_setting("METRICS_SAMPLE_INTERVAL_SECONDS", "2.0"))
    )
    raw_published_host = env_setting("PUBLISHED_HOST", "").strip()
    published_host = raw_published_host if raw_published_host else None
    # Dependency cache (off by default). Jobs reach it through a cache proxy that shares
    # KONRO_CACHE_DIR, or directly at KONRO_CACHE_ADDRESS.
    cache_max_mb = int(env_setting("CACHE_MAX_MB", "").strip() or 0)
    cache_address = env_setting("CACHE_ADDRESS", "").strip() or None
    raw_cache_dir = env_setting("CACHE_DIR", "").strip()
    cache_dir = Path(raw_cache_dir) if raw_cache_dir else None
    # wait_for_run (ACT-38): the longest one call may wait, and how many callers may wait at once.
    run_wait_max_seconds = max(
        0, int(env_setting("RUN_WAIT_MAX_SECONDS", "").strip() or 300)
    )
    run_wait_max_waiters = max(
        0, int(env_setting("RUN_WAIT_MAX_WAITERS", "").strip() or 100)
    )
    # Kept run artifacts (off by default).
    artifacts_max_mb = int(env_setting("ARTIFACTS_MAX_MB", "").strip() or 0)
    artifacts_run_max_mb = int(env_setting("ARTIFACTS_RUN_MAX_MB", "").strip() or 100)
    artifacts_days = int(env_setting("ARTIFACTS_DAYS", "").strip() or 7)
    artifacts_viewer_download = env_setting("ARTIFACTS_VIEWER_DOWNLOAD", "").lower() in (
        "1", "true", "yes",
    )
    runner_build_max_mb = int(env_setting("RUNNER_BUILD_MAX_MB", "").strip() or 8192)

    infisical = load_infisical(env_setting("INFISICAL_CONFIG_FILE"))
    overflow = Overflow.from_env()
    for item in overflow.effective_profiles if overflow else ():
        if item.api_key_alias and (not infisical or not infisical.permits(
            item.api_key_alias, SecretTarget("overflow", profile=item.id, adapter=item.adapter)
        )):
            raise RuntimeError("No matching Infisical binding for an overflow profile.")
    return Settings(
        data_dir=data_dir,
        host=host,
        port=port,
        docker_host=docker_host,
        overflow=overflow,
        infisical=infisical,
        deployment_profile=profile,
        overridden=frozenset(name for name in PROTECTED if env_setting(name) is not None),
        loaded_limits=(
            ("ALLOW_DIND_JOBS", allow_dind_jobs),
            ("CONCURRENT_JOBS", concurrent_jobs),
            ("DEFAULT_RUN_RAM_MB", default_run_ram_mb),
            ("DEFAULT_RUN_CPUS", default_run_cpus),
        ),
        act_binary=act_binary,
        git_binary=git_binary,
        docker_binary=docker_binary,
        master_key_env=master_key_env,
        csrf_secret_env=csrf_secret_env,
        allow_local_repos=allow_local_repos,
        prune_interval_seconds=prune_interval_seconds,
        prune_until=prune_until,
        enable_worker=enable_worker,
        allow_loopback_callbacks=allow_loopback_callbacks,
        concurrent_jobs=concurrent_jobs,
        allow_dind_jobs=allow_dind_jobs,
        admin_password_env=admin_password_env,
        default_runner_image=default_runner_image,
        metrics_sample_interval_seconds=metrics_sample_interval_seconds,
        published_host=published_host,
        docker_hosts=docker_hosts,
        cgroup_ctl_dirs=cgroup_ctl_dirs,
        ram_budget_mb=ram_budget_mb,
        cpu_budget=cpu_budget,
        default_run_ram_mb=default_run_ram_mb,
        default_run_cpus=default_run_cpus,
        max_skip_wait_seconds=max_skip_wait_seconds,
        live_ram_headroom_mb=live_ram_headroom_mb,
        check_live_host_ram=check_live_host_ram,
        login_proxies=parse_login_proxies(env_setting("LOGIN_PROXIES", "")),
        job_allowed_networks=_load_job_allowed_networks(),
        github_poll_seconds=max(15, int(env_setting("GITHUB_POLL_SECONDS", "60"))),
        cache_max_mb=cache_max_mb,
        cache_address=cache_address,
        cache_dir=cache_dir,
        run_wait_max_seconds=run_wait_max_seconds,
        run_wait_max_waiters=run_wait_max_waiters,
        artifacts_max_mb=artifacts_max_mb,
        artifacts_run_max_mb=artifacts_run_max_mb,
        artifacts_days=artifacts_days,
        artifacts_viewer_download=artifacts_viewer_download,
        runner_build_max_mb=runner_build_max_mb,
    )
