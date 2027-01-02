"""Resolve Konro settings with their Act-CI aliases."""

import os
from typing import overload


@overload
def env_setting(name: str, default: str) -> str: ...


@overload
def env_setting(name: str, default: None = None) -> str | None: ...


def env_setting(name: str, default: str | None = None) -> str | None:
    canonical = os.environ.get("KONRO_" + name, "")
    if canonical.strip():
        return canonical
    alias = os.environ.get("ACT_CI_" + name, "")
    original = os.environ.get("ACT_CI_INPUT_" + name)
    if name in PROTECTED and original is not None and deployment_profile() != "standalone":
        # Later Compose files can replace a service variable after interpolation.
        # Compare with the original render, even when the canonical key was
        # subsequently cleared. On 0.5.0 templates keep the original input rule.
        rendered = os.environ.get("ACT_CI_TEMPLATE_" + name)
        if rendered is None or alias == rendered:
            alias = original
    return alias if alias.strip() else default


# These values have release defaults which are recorded independently of
# overrides. Never add keys, paths, URLs or free-form strings to this list.
PROTECTED = (
    "OVERFLOW_AFTER_SECONDS", "OVERFLOW_MAX_MACHINES", "OVERFLOW_MAX_HOURS",
    "ALLOW_DIND_JOBS", "CONCURRENT_JOBS", "DEFAULT_RUN_RAM_MB", "DEFAULT_RUN_CPUS",
)
PROFILES = ("standalone", "single", "multi", "vps")


def deployment_profile() -> str:
    name = os.environ.get("KONRO_DEPLOYMENT_PROFILE", "standalone")
    if name not in PROFILES:
        raise ValueError("Invalid deployment profile. Use the Compose file for this build.")
    return name
