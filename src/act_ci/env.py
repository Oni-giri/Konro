"""Resolve Konro settings with their Act-CI aliases."""

import os
from typing import overload


@overload
def env_setting(name: str, default: str) -> str: ...


@overload
def env_setting(name: str, default: None = None) -> str | None: ...


def env_setting(name: str, default: str | None = None) -> str | None:
    for prefix in ("KONRO_", "ACT_CI_"):
        value = os.environ.get(prefix + name)
        if value is not None and value.strip():
            return value
    return default
