"""Resolve Konro settings with their Act-CI aliases."""

import os
from typing import overload


@overload
def env_setting(name: str, default: str) -> str: ...


@overload
def env_setting(name: str, default: None = None) -> str | None: ...


def env_setting(name: str, default: str | None = None) -> str | None:
    # Compose still supplies ACT_CI_X with a fallback for older images. Its
    # separate input preserves omission, including a deliberate value of zero.
    legacy = "ACT_CI_"
    if name in PROTECTED and "ACT_CI_INPUT_" + name in os.environ and deployment_profile() != "standalone":
        legacy = "ACT_CI_INPUT_"
    for prefix in ("KONRO_", legacy):
        value = os.environ.get(prefix + name)
        if value is not None and value.strip():
            return value
    return default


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
