"""Overflow provider configuration, exact monetary parsing and strict validation."""

from __future__ import annotations

import json
import math
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation, localcontext
from typing import Any, NoReturn
from urllib.parse import urlparse

from act_ci.env import env_setting
from act_ci.infisical import ALIAS

LEGACY_PROFILE_ID = "daytona"
SUPPORTED_ADAPTERS = frozenset({"daytona", "instabox"})
MICRODOLLARS_PER_USD, US_PER_SECOND, US_PER_HOUR = 1_000_000, 1_000_000, 3_600_000_000
DEFAULT_CPUS, DEFAULT_RAM_MB, DEFAULT_MAX_MACHINES = 4, 8192, 2
DEFAULT_AFTER_SECONDS, DEFAULT_MAX_HOURS = 0, 100.0
MAX_CPUS, MAX_RAM_MB, MAX_MACHINES = 1024, 1_048_576, 1000
MAX_AFTER_SECONDS, MAX_PROFILES, MAX_IMAGE_LEN, _MAX_NUM_LEN = 30 * 86400, 64, 512, 64
MAX_HOURS, MAX_USD = Decimal(1_000_000), Decimal(1_000_000)
MAX_USD_MICROS = int(MAX_USD * MICRODOLLARS_PER_USD)

PROFILE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
DECIMAL_STR_RE = re.compile(r"^[0-9]+(?:\.[0-9]+)?$")
_LEGACY_HOURS_STR_RE = re.compile(r"^\+?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][+-]?[0-9]+)?$")
INT_STR_RE = re.compile(r"^[0-9]+$")
_LEGACY_INT_STR_RE = re.compile(r"^\+?[0-9]+$")
_REQUIRED_FIELDS = ("id", "adapter", "cpus", "ram_mb", "repos")
_PROFILE_FIELDS = frozenset(
    (
        *_REQUIRED_FIELDS,
        "api_key_alias",
        "image",
        "max_machines",
        "max_hours",
        "max_usd",
        "usd_per_hour",
        "usd_per_start",
    )
)


class _StrictJsonError(ValueError):
    pass


def _fail(msg: str) -> NoReturn:
    raise ValueError(msg) from None


def origin_has_embedded_credentials(git_url: str | None) -> bool:
    """Return True if a Git origin URL carries credentials, query parameters or a fragment."""
    try:
        origin = urlparse(str(git_url or ""))
    except ValueError:
        return True
    return bool(
        origin.password
        or origin.query
        or origin.fragment
        or (origin.username and origin.scheme != "ssh")
    )


def _loads_strict_json(raw: str, field_name: str) -> Any:
    def parse_num(tok: str, as_int: bool) -> int | Decimal:
        if len(tok) > _MAX_NUM_LEN:
            raise _StrictJsonError("must not contain out-of-range numbers")
        if as_int:
            return int(tok)
        try:
            dec = Decimal(tok)
        except InvalidOperation:
            raise _StrictJsonError("must not contain out-of-range numbers") from None
        if not dec.is_finite():
            raise _StrictJsonError("must not contain non-finite numbers")
        return dec

    def no_dups(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for k, v in pairs:
            if k in out:
                raise _StrictJsonError("must not contain duplicate keys")
            out[k] = v
        return out

    def reject_const(_: str) -> Any:
        raise _StrictJsonError("must not contain non-finite numbers")

    try:
        return json.loads(
            raw,
            parse_float=lambda t: parse_num(t, False),
            parse_int=lambda t: parse_num(t, True),
            parse_constant=reject_const,
            object_pairs_hook=no_dups,
        )
    except _StrictJsonError as exc:
        _fail(f"{field_name} {exc}")
    except ValueError:
        _fail(f"{field_name} must be valid JSON")
    except RecursionError:
        _fail(f"{field_name} is nested too deeply")


def _parse_int(
    raw: Any, name: str, lo: int, hi: int, *, allow_str: bool = False, allow_plus: bool = False
) -> int:
    msg = f"{name} must be an integer between {lo} and {hi}"
    if allow_str and isinstance(raw, str):
        s = raw.strip()
        pattern = _LEGACY_INT_STR_RE if allow_plus else INT_STR_RE
        if len(s) > _MAX_NUM_LEN or not pattern.fullmatch(s):
            _fail(msg)
        value = int(s)
    elif not isinstance(raw, bool) and isinstance(raw, int):
        value = raw
    else:
        _fail(msg)
    if not lo <= value <= hi:
        _fail(msg)
    return value


def parse_decimal_value(
    raw: Any, field_name: str, *, allow_zero: bool, max_decimals: int, maximum: Decimal
) -> Decimal:
    """Parse an exact finite non-negative (or positive) Decimal without echoing raw input."""
    if isinstance(raw, bool):
        _fail(f"{field_name} must be a valid decimal number")
    if isinstance(raw, int):
        if raw.bit_length() > 64:
            _fail(
                f"{field_name} {'must not be negative' if raw < 0 else 'exceeds the maximum allowed value'}"
            )
        dec = Decimal(raw)
    elif isinstance(raw, Decimal):
        dec = raw
    elif isinstance(raw, float):
        if not math.isfinite(raw):
            _fail(f"{field_name} must be a finite number")
        dec = Decimal(str(raw))
    elif isinstance(raw, str):
        s = raw.strip()
        if len(s) > _MAX_NUM_LEN or not DECIMAL_STR_RE.fullmatch(s):
            _fail(f"{field_name} must be a non-negative decimal (at most {max_decimals} decimals)")
        dec = Decimal(s)
    else:
        _fail(f"{field_name} must be a valid decimal number")

    if not dec.is_finite():
        _fail(f"{field_name} must be a finite number")
    if dec.is_signed():
        _fail(f"{field_name} must not be negative")
    if not allow_zero and dec <= 0:
        _fail(f"{field_name} must be greater than 0")
    if dec > maximum:
        _fail(f"{field_name} exceeds the maximum allowed value")
    exp = dec.as_tuple().exponent
    if not isinstance(exp, int) or exp < -max_decimals:
        _fail(f"{field_name} must have at most {max_decimals} decimal places")
    if exp > maximum.adjusted():
        _fail(f"{field_name} exceeds the maximum allowed value")
    return dec


def parse_usd_micros(raw: Any, field_name: str, *, allow_zero: bool = True) -> int:
    """Parse a USD amount into exact integer microdollars (1 USD = 1,000,000)."""
    dec = parse_decimal_value(
        raw, field_name, allow_zero=allow_zero, max_decimals=6, maximum=MAX_USD
    )
    with localcontext() as ctx:
        ctx.prec = 28
        scaled = dec * MICRODOLLARS_PER_USD
        if scaled != scaled.to_integral_value():
            _fail(f"{field_name} must have at most 6 decimal places")
        return int(scaled)


def parse_hours_value(raw: Any, field_name: str) -> float:
    """Validate a non-negative finite hour cap with up to 6 decimal places."""
    return float(
        parse_decimal_value(raw, field_name, allow_zero=True, max_decimals=6, maximum=MAX_HOURS)
    )


def _parse_legacy_hours_value(raw: str, field_name: str) -> float:
    """Parse legacy single-provider monthly hour spellings within strict bounds."""
    s = raw.strip()
    if len(s) > _MAX_NUM_LEN or not _LEGACY_HOURS_STR_RE.fullmatch(s):
        _fail(f"{field_name} must be a non-negative decimal (at most 6 decimals)")
    try:
        dec = Decimal(s)
    except InvalidOperation:
        _fail(f"{field_name} must be a non-negative decimal (at most 6 decimals)")
    return parse_hours_value(dec, field_name)


def hours_to_us(hours: float | Decimal) -> int:
    """Convert a validated hour limit to exact integer microseconds."""
    dec = hours if isinstance(hours, Decimal) else Decimal(str(hours))
    with localcontext() as ctx:
        ctx.prec = 28
        return int((dec * US_PER_HOUR).to_integral_value())


def format_usd_micros(micros: int) -> str:
    """Format integer microdollars as an exact USD string (at least 2 decimal places)."""
    sign = "-" if micros < 0 else ""
    whole, frac = divmod(abs(micros), MICRODOLLARS_PER_USD)
    frac_str = f"{frac:06d}".rstrip("0")
    return f"{sign}${whole}.{frac_str if len(frac_str) >= 2 else f'{frac:06d}'[:2]}"


def _clean_text(
    raw: Any, name: str, *, max_len: int | None = None, strip_outer: bool = False
) -> str:
    if not isinstance(raw, str):
        _fail(f"{name} must be a non-empty string")
    s = raw.strip() if strip_outer else raw
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in s):
        _fail(f"{name} must not contain control characters")
    s = s.strip()
    if not s:
        _fail(f"{name} must not be blank")
    if max_len is not None and len(s) > max_len:
        _fail(f"{name} is too long")
    return s


def _validate_repos(raw: Any, name: str) -> tuple[str, ...]:
    if not isinstance(raw, (list, tuple)):
        _fail(f"{name} must be a list of repository names or ['*']")
    seen: set[str] = set()
    out: list[str] = []
    for idx, item in enumerate(raw):
        if not isinstance(item, str):
            _fail(f"{name}[{idx}] must be a string")
        if item == "*":
            if len(raw) > 1:
                _fail(f"{name} cannot mix '*' with individual repository names")
            return ("*",)
        if item != item.strip() or not REPO_NAME_RE.fullmatch(item):
            _fail(f"{name}[{idx}] must be a valid repository identifier")
        if item in seen:
            _fail(f"{name} must not contain duplicate repository names")
        seen.add(item)
        out.append(item)
    return tuple(out)


def _check_micros(val: int | None, name: str, *, allow_zero: bool = True) -> None:
    if val is None:
        return
    if isinstance(val, bool) or not isinstance(val, int):
        _fail(f"{name} must be an integer microdollar amount")
    if val > MAX_USD_MICROS or (val < 0 if allow_zero else val <= 0):
        _fail(
            f"{name} {'is out of range' if (allow_zero or val > MAX_USD_MICROS) else 'must be greater than 0'}"
        )


def _validate_pricing(
    max_usd: int | None,
    hour_rate: int | None,
    start_rate: int | None,
    label: Callable[[str], str],
    *,
    free: bool,
) -> None:
    _check_micros(max_usd, label("max_usd"), allow_zero=True)
    _check_micros(hour_rate, label("usd_per_hour"), allow_zero=free)
    _check_micros(start_rate, label("usd_per_start"), allow_zero=True)
    if free:
        if hour_rate or start_rate:
            _fail(
                f"{label('usd_per_hour')} and {label('usd_per_start')} must be zero on InstaBox Free"
            )
        return
    if start_rate is not None and hour_rate is None:
        _fail(f"{label('usd_per_start')} requires {label('usd_per_hour')}")
    if max_usd is not None and hour_rate is None:
        _fail(f"{label('max_usd')} requires a positive {label('usd_per_hour')}")


def _apply_profile_rules(obj: OverflowProfile | Overflow, label: Callable[[str], str]) -> None:
    if not isinstance(obj.adapter, str) or obj.adapter not in SUPPORTED_ADAPTERS:
        _fail(f"{label('adapter')} is not supported")
    if obj.api_key_alias is not None:
        if obj.api_key != "" or not isinstance(obj.api_key_alias, str) or not re.fullmatch(ALIAS, obj.api_key_alias):
            _fail(f"{label('api_key_alias')} requires one alias and no inline key")
        key = ""
    else:
        key = _clean_text(obj.api_key, label("api_key"))
    _parse_int(obj.cpus, label("cpus"), 1, MAX_CPUS)
    _parse_int(obj.ram_mb, label("ram_mb"), 1, MAX_RAM_MB)
    if obj.max_machines is not None:
        _parse_int(obj.max_machines, label("max_machines"), 0, MAX_MACHINES)
    if obj.max_hours is not None:
        parse_hours_value(obj.max_hours, label("max_hours"))
    free = obj.adapter == "instabox"
    _validate_pricing(
        obj.max_usd_micros,
        obj.usd_per_hour_micros,
        obj.usd_per_start_micros,
        label,
        free=free,
    )
    if free:
        if obj.api_key_alias is None and not re.fullmatch(r"ibk_[!-~]+", key):
            _fail(f"{label('api_key')} must be an InstaBox API key")
        if obj.cpus != 4 or obj.ram_mb != 8192:
            _fail(f"InstaBox Free requires {label('cpus')}=4 and {label('ram_mb')}=8192")
        if obj.image is not None:
            _fail(f"{label('image')} is not supported on InstaBox Free")
        if isinstance(obj, OverflowProfile):
            if obj.id == LEGACY_PROFILE_ID:
                _fail(f"{label('id')} is reserved for the original Daytona profile")
            if obj.max_machines not in (None, 0, 1):
                _fail(f"{label('max_machines')} must be 0 or 1 on InstaBox Free")
        # A known zero quote is distinct from an unknown price and a zero spending cap.
        object.__setattr__(obj, "api_key", key)
        object.__setattr__(obj, "max_machines", 0 if obj.max_machines == 0 else 1)
        object.__setattr__(obj, "usd_per_hour_micros", 0)
        object.__setattr__(obj, "usd_per_start_micros", 0)
    elif key.startswith("ibk_"):
        _fail(f"{label('api_key')} must match the selected provider")
    if obj.image is not None:
        _clean_text(obj.image, label("image"), max_len=MAX_IMAGE_LEN)


@dataclass(frozen=True)
class OverflowProfile:
    """One named overflow provider destination, machine size, pricing and caps."""

    id: str
    adapter: str = "daytona"
    api_key: str = field(default="", repr=False)
    cpus: int = DEFAULT_CPUS
    ram_mb: int = DEFAULT_RAM_MB
    max_machines: int | None = None
    max_hours: float | None = None
    max_usd_micros: int | None = None
    usd_per_hour_micros: int | None = None
    usd_per_start_micros: int | None = None
    image: str | None = None
    repos: tuple[str, ...] = ("*",)
    api_key_alias: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.id, str) or not PROFILE_ID_RE.fullmatch(self.id):
            _fail("profile.id must match ^[a-z0-9][a-z0-9_-]{0,63}$")
        _apply_profile_rules(self, lambda k: f"profile.{k}")
        if not isinstance(self.repos, tuple):
            _fail("profile.repos must be a tuple")
        _validate_repos(self.repos, "profile.repos")

    @property
    def has_quote(self) -> bool:
        return self.usd_per_hour_micros is not None

    @property
    def allows_all_opted_in_repos(self) -> bool:
        return self.repos == ("*",)

    @property
    def max_hours_us(self) -> int | None:
        return None if self.max_hours is None else hours_to_us(self.max_hours)

    def allows_repo(self, repo_name: str) -> bool:
        return self.repos == ("*",) or repo_name in self.repos

    def fits_resources(self, req_ram_mb: int | None, req_cpus: float | None) -> bool:
        return (req_ram_mb is None or req_ram_mb <= self.ram_mb) and (
            req_cpus is None or req_cpus <= self.cpus
        )

    @classmethod
    def _from_json(cls, item: Any, prefix: str, keys: dict[str, Any]) -> OverflowProfile:
        if not isinstance(item, dict):
            _fail(f"{prefix} must be a JSON object")
        if set(item) - _PROFILE_FIELDS:
            _fail(f"{prefix} contains an unsupported field")
        for req in _REQUIRED_FIELDS:
            if req not in item:
                _fail(f"{prefix}.{req} is required")
        pid, adapter = item["id"], item["adapter"]
        if not isinstance(pid, str) or not PROFILE_ID_RE.fullmatch(pid):
            _fail(f"{prefix}.id must match ^[a-z0-9][a-z0-9_-]{{0,63}}$")
        if not isinstance(adapter, str) or adapter not in SUPPORTED_ADAPTERS:
            _fail(
                f"{prefix}.adapter {'is required' if not isinstance(adapter, str) else 'is not supported'}"
            )

        def opt(key: str, fn: Callable[..., Any], *args: Any, **kw: Any) -> Any:
            val = item.get(key)
            return None if val is None else fn(val, f"{prefix}.{key}", *args, **kw)

        max_usd = opt("max_usd", parse_usd_micros, allow_zero=True)
        free = adapter == "instabox"
        hour_rate = opt("usd_per_hour", parse_usd_micros, allow_zero=free)
        start_rate = opt("usd_per_start", parse_usd_micros, allow_zero=True)
        _validate_pricing(max_usd, hour_rate, start_rate, lambda k: f"{prefix}.{k}", free=free)
        if "api_key_alias" in item and (pid in keys or not item["api_key_alias"]):
            _fail(f"{prefix}.api_key_alias requires one alias and no inline key")
        if pid not in keys and "api_key_alias" not in item:
            _fail(f"KONRO_OVERFLOW_API_KEYS is missing a key for {prefix}")
        return cls(
            id=pid,
            adapter=adapter,
            api_key=_clean_text(keys[pid], f"KONRO_OVERFLOW_API_KEYS for {prefix}") if pid in keys else "",
            api_key_alias=item.get("api_key_alias"),
            cpus=_parse_int(item["cpus"], f"{prefix}.cpus", 1, MAX_CPUS),
            ram_mb=_parse_int(item["ram_mb"], f"{prefix}.ram_mb", 1, MAX_RAM_MB),
            max_machines=opt("max_machines", _parse_int, 0, MAX_MACHINES),
            max_hours=opt("max_hours", parse_hours_value),
            max_usd_micros=max_usd,
            usd_per_hour_micros=hour_rate,
            usd_per_start_micros=start_rate,
            image=opt("image", _clean_text, max_len=MAX_IMAGE_LEN),
            repos=_validate_repos(item["repos"], f"{prefix}.repos"),
        )


@dataclass(frozen=True)
class Overflow:
    """Server-wide overflow settings for single-provider and ordered multi-profile modes.

    Defaults are 2 slots (1 for InstaBox alone), 100 UTC hours/month and no queue delay.
    """

    api_key: str = field(default="", repr=False)
    cpus: int = DEFAULT_CPUS
    ram_mb: int = DEFAULT_RAM_MB
    max_machines: int | None = DEFAULT_MAX_MACHINES
    after_seconds: int = DEFAULT_AFTER_SECONDS
    max_hours: float | None = DEFAULT_MAX_HOURS
    image: str | None = None
    max_usd_micros: int | None = None
    usd_per_hour_micros: int | None = None
    usd_per_start_micros: int | None = None
    profiles: tuple[OverflowProfile, ...] = ()
    adapter: str = "daytona"
    api_key_alias: str | None = field(default=None, repr=False)

    def __post_init__(self) -> None:
        _parse_int(self.after_seconds, "KONRO_OVERFLOW_AFTER_SECONDS", 0, MAX_AFTER_SECONDS)
        if self.max_machines is not None:
            _parse_int(self.max_machines, "KONRO_OVERFLOW_MAX_MACHINES", 0, MAX_MACHINES)
        if self.max_hours is not None:
            parse_hours_value(self.max_hours, "KONRO_OVERFLOW_MAX_HOURS")
        _check_micros(self.max_usd_micros, "KONRO_OVERFLOW_MAX_USD", allow_zero=True)

        if not self.profiles:
            if self.max_machines is None:
                _fail("KONRO_OVERFLOW_MAX_MACHINES is required in single-provider mode")
            _apply_profile_rules(self, lambda k: f"KONRO_OVERFLOW_{k.upper()}")
            return

        if not isinstance(self.profiles, tuple):
            _fail("profiles must be a tuple of OverflowProfile")
        if len(self.profiles) > MAX_PROFILES:
            _fail(f"KONRO_OVERFLOW_PROVIDERS supports at most {MAX_PROFILES} profiles")
        if (
            self.api_key
            or self.api_key_alias is not None
            or self.adapter != "daytona"
            or self.image is not None
            or self.usd_per_hour_micros is not None
            or self.usd_per_start_micros is not None
        ):
            _fail("Cannot combine legacy single-provider fields with KONRO_OVERFLOW_PROVIDERS")
        seen: set[str] = set()
        for idx, p in enumerate(self.profiles):
            prefix = f"KONRO_OVERFLOW_PROVIDERS[{idx}]"
            if not isinstance(p, OverflowProfile):
                _fail(f"{prefix} must be an OverflowProfile")
            if p.id in seen:
                _fail(f"{prefix}.id duplicates an earlier profile ID")
            seen.add(p.id)
            if self.max_usd_micros is not None and p.usd_per_hour_micros is None:
                _fail(f"KONRO_OVERFLOW_MAX_USD requires a positive {prefix}.usd_per_hour")
            if self.max_machines is None and p.max_machines is None:
                _fail(f"{prefix}.max_machines or KONRO_OVERFLOW_MAX_MACHINES is required")

    @property
    def is_multi_profile(self) -> bool:
        return bool(self.profiles)

    @property
    def effective_profiles(self) -> tuple[OverflowProfile, ...]:
        if self.profiles:
            return self.profiles
        return (
            OverflowProfile(
                id=self.adapter,
                adapter=self.adapter,
                api_key=self.api_key,
                api_key_alias=self.api_key_alias,
                cpus=self.cpus,
                ram_mb=self.ram_mb,
                max_machines=self.max_machines,
                max_hours=self.max_hours,
                max_usd_micros=self.max_usd_micros,
                usd_per_hour_micros=self.usd_per_hour_micros,
                usd_per_start_micros=self.usd_per_start_micros,
                image=self.image,
            ),
        )

    @property
    def max_hours_us(self) -> int | None:
        return None if self.max_hours is None else hours_to_us(self.max_hours)

    @property
    def slot_limit(self) -> int:
        """Maximum concurrent overflow slots the server can occupy at once."""
        if not self.profiles:
            return int(self.max_machines or 0)
        if all(p.max_machines is not None for p in self.profiles):
            total = sum(int(p.max_machines or 0) for p in self.profiles)
            return total if self.max_machines is None else min(self.max_machines, total)
        assert self.max_machines is not None
        return self.max_machines

    def profile(self, profile_id: str) -> OverflowProfile | None:
        return next((item for item in self.effective_profiles if item.id == profile_id), None)

    @classmethod
    def from_profiles(
        cls,
        profiles: tuple[OverflowProfile, ...],
        *,
        after_seconds: int = DEFAULT_AFTER_SECONDS,
        max_machines: int | None = DEFAULT_MAX_MACHINES,
        max_hours: float | None = DEFAULT_MAX_HOURS,
        max_usd_micros: int | None = None,
    ) -> Overflow:
        if not profiles:
            _fail("KONRO_OVERFLOW_PROVIDERS must contain at least one profile")
        return cls(
            max_machines=max_machines,
            after_seconds=after_seconds,
            max_hours=max_hours,
            max_usd_micros=max_usd_micros,
            profiles=tuple(profiles),
        )

    @classmethod
    def from_env(cls) -> Overflow | None:
        # Read each setting with a literal name so settings discovery verifies every variable.
        raw_provider = env_setting("OVERFLOW_PROVIDER")
        raw_providers = env_setting("OVERFLOW_PROVIDERS")
        raw_api_keys = env_setting("OVERFLOW_API_KEYS")
        raw_after = env_setting("OVERFLOW_AFTER_SECONDS")
        raw_machines = env_setting("OVERFLOW_MAX_MACHINES")
        raw_hours = env_setting("OVERFLOW_MAX_HOURS")
        raw_max_usd = env_setting("OVERFLOW_MAX_USD")
        legacy = {
            "OVERFLOW_API_KEY": env_setting("OVERFLOW_API_KEY"),
            "OVERFLOW_API_KEY_ALIAS": env_setting("OVERFLOW_API_KEY_ALIAS"),
            "OVERFLOW_IMAGE": env_setting("OVERFLOW_IMAGE"),
            "OVERFLOW_CPUS": env_setting("OVERFLOW_CPUS"),
            "OVERFLOW_RAM_MB": env_setting("OVERFLOW_RAM_MB"),
            "OVERFLOW_USD_PER_HOUR": env_setting("OVERFLOW_USD_PER_HOUR"),
            "OVERFLOW_USD_PER_START": env_setting("OVERFLOW_USD_PER_START"),
        }

        if raw_provider is not None and raw_providers is not None:
            _fail("Cannot set both KONRO_OVERFLOW_PROVIDER and KONRO_OVERFLOW_PROVIDERS")
        if raw_provider is None and raw_providers is None:
            return None
        if raw_providers is not None:
            for name, value in legacy.items():
                if value is not None:
                    _fail(f"KONRO_{name} cannot be combined with KONRO_OVERFLOW_PROVIDERS")
        elif raw_api_keys is not None:
            _fail("KONRO_OVERFLOW_API_KEYS cannot be combined with KONRO_OVERFLOW_PROVIDER")

        is_legacy = raw_providers is None

        def env_int(val: str | None, name: str, lo: int, hi: int, default: int) -> int:
            return (
                default
                if val is None
                else _parse_int(val, name, lo, hi, allow_str=True, allow_plus=is_legacy)
            )

        after = env_int(
            raw_after, "KONRO_OVERFLOW_AFTER_SECONDS", 0, MAX_AFTER_SECONDS, DEFAULT_AFTER_SECONDS
        )
        machines = env_int(
            raw_machines, "KONRO_OVERFLOW_MAX_MACHINES", 0, MAX_MACHINES, DEFAULT_MAX_MACHINES
        )
        hours = (
            DEFAULT_MAX_HOURS
            if raw_hours is None
            else (
                _parse_legacy_hours_value(raw_hours, "KONRO_OVERFLOW_MAX_HOURS")
                if is_legacy
                else parse_hours_value(raw_hours, "KONRO_OVERFLOW_MAX_HOURS")
            )
        )
        max_usd = (
            None
            if raw_max_usd is None
            else parse_usd_micros(raw_max_usd, "KONRO_OVERFLOW_MAX_USD", allow_zero=True)
        )

        if raw_providers is not None:
            parsed = _loads_strict_json(raw_providers, "KONRO_OVERFLOW_PROVIDERS")
            if not isinstance(parsed, list) or not parsed:
                _fail("KONRO_OVERFLOW_PROVIDERS must be a non-empty JSON array")
            if len(parsed) > MAX_PROFILES:
                _fail(f"KONRO_OVERFLOW_PROVIDERS supports at most {MAX_PROFILES} profiles")
            if raw_api_keys is None and not all(isinstance(item, dict) and "api_key_alias" in item for item in parsed):
                _fail("KONRO_OVERFLOW_API_KEYS is required when KONRO_OVERFLOW_PROVIDERS is set")
            keys = _loads_strict_json(raw_api_keys or "{}", "KONRO_OVERFLOW_API_KEYS")
            if not isinstance(keys, dict):
                _fail("KONRO_OVERFLOW_API_KEYS must be a JSON object")
            profiles = tuple(
                OverflowProfile._from_json(item, f"KONRO_OVERFLOW_PROVIDERS[{idx}]", keys)
                for idx, item in enumerate(parsed)
            )
            cfg = cls.from_profiles(
                profiles,
                after_seconds=after,
                max_machines=machines,
                max_hours=hours,
                max_usd_micros=max_usd,
            )
            if set(keys) - {p.id for p in profiles}:
                _fail("KONRO_OVERFLOW_API_KEYS contains an unknown profile ID")
            return cfg

        assert raw_provider is not None
        adapter = raw_provider.strip()
        if adapter not in SUPPORTED_ADAPTERS:
            _fail("KONRO_OVERFLOW_PROVIDER must be daytona, instabox or blank")
        alias = legacy["OVERFLOW_API_KEY_ALIAS"]
        if alias and legacy["OVERFLOW_API_KEY"] is not None:
            _fail("KONRO_OVERFLOW_API_KEY and KONRO_OVERFLOW_API_KEY_ALIAS cannot be combined")
        if not alias and legacy["OVERFLOW_API_KEY"] is None:
            _fail("KONRO_OVERFLOW_API_KEY is required for an overflow provider")
        img, hr, st = (
            legacy["OVERFLOW_IMAGE"],
            legacy["OVERFLOW_USD_PER_HOUR"],
            legacy["OVERFLOW_USD_PER_START"],
        )
        return cls(
            adapter=adapter,
            api_key_alias=alias,
            api_key="" if alias else _clean_text(
                legacy["OVERFLOW_API_KEY"], "KONRO_OVERFLOW_API_KEY", strip_outer=True
            ),
            cpus=env_int(legacy["OVERFLOW_CPUS"], "KONRO_OVERFLOW_CPUS", 1, MAX_CPUS, DEFAULT_CPUS),
            ram_mb=env_int(
                legacy["OVERFLOW_RAM_MB"], "KONRO_OVERFLOW_RAM_MB", 1, MAX_RAM_MB, DEFAULT_RAM_MB
            ),
            max_machines=machines,
            after_seconds=after,
            max_hours=hours,
            image=None
            if img is None
            else _clean_text(img, "KONRO_OVERFLOW_IMAGE", max_len=MAX_IMAGE_LEN, strip_outer=True),
            max_usd_micros=max_usd,
            usd_per_hour_micros=None
            if hr is None
            else parse_usd_micros(
                hr, "KONRO_OVERFLOW_USD_PER_HOUR", allow_zero=adapter == "instabox"
            ),
            usd_per_start_micros=None
            if st is None
            else parse_usd_micros(st, "KONRO_OVERFLOW_USD_PER_START", allow_zero=True),
        )
