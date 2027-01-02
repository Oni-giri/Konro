"""CLI entrypoint for running Konro."""

from __future__ import annotations

import logging
import sys

import uvicorn

from act_ci.config import load_settings
from act_ci.log_reads import THREAD_SWITCH_SECONDS

# How long an idle connection stays open, in seconds: well past the app's longest wait between
# polls (30 s). WebKit doesn't retry a request sent on a connection the server is closing just
# then, and uvicorn's default of 5 s matched the runs list's 5 s poll (tests/test_keep_alive.py).
KEEP_ALIVE_SECONDS = 75


def _allow_httpx_record(record: logging.LogRecord) -> bool:
    """Keep routine InstaBox polls and their ownership labels out of the server log."""
    if record.levelno != logging.INFO:
        return True
    line = record.getMessage()
    return not (line.startswith("HTTP Request: ") and " https://api.instabox.sh/" in line)


def _check_provider(args: list[str]) -> int:
    import argparse
    import asyncio

    from act_ci.infisical import Resolver, Target, Unavailable

    parser = argparse.ArgumentParser(prog="konro check-provider-key", description="Check scoped Infisical access without creating a machine.")
    parser.add_argument("profile", help="Configured profile ID, or adapter name in single-provider mode")
    profile = parser.parse_args(args).profile
    cfg = load_settings()
    item = cfg.overflow.profile(profile) if cfg.overflow else None
    if not item or not item.api_key_alias:
        print("No matching provider binding.", file=sys.stderr)
        return 2
    try:
        target = Target("overflow", profile=item.id, adapter=item.adapter)
        asyncio.run(Resolver(cfg.infisical).resolve(item.api_key_alias, target))
    except Unavailable:
        print("Provider binding unavailable.", file=sys.stderr)
        return 1
    print("Provider binding readable.")
    return 0


def main() -> None:
    if sys.argv[1:2] == ["check-provider-key"]:
        raise SystemExit(_check_provider(sys.argv[2:]))
    if sys.argv[1:2] == ["defaults"]:
        from act_ci.installation import cli

        raise SystemExit(cli(sys.argv[2:]))
    if len(sys.argv) > 1 and sys.argv[1] in ("backup", "restore", "-h", "--help", "--version"):
        from act_ci.backup import cli_main

        raise SystemExit(cli_main(sys.argv[1:]))
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    logging.getLogger("httpx").addFilter(_allow_httpx_record)
    settings = load_settings()
    sys.setswitchinterval(THREAD_SWITCH_SECONDS)
    uvicorn.run(
        "act_ci.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        # Keep each connection's real address. Otherwise, any client, including a job, could
        # choose its own with X-Forwarded-For. See admin_access.py.
        proxy_headers=False,
        timeout_keep_alive=KEEP_ALIVE_SECONDS,
    )


if __name__ == "__main__":
    main()
