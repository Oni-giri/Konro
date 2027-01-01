"""Prepare the same isolated act invocation on every rented Linux machine."""

from pathlib import Path
from shlex import quote

# Docker-enabled job containers share /tmp with the sandbox.
ROOT = Path("/opt/konro")

# Feed act through a one-use pipe. Unlink the regular file before starting
# act so even a job that can mount the sandbox disk won't find it there.
START_ACT = """\
set -eu
exec 3<../act.secrets
rm ../act.secrets
mkfifo ../input
# Open the FIFO in the background shell itself so it can be stopped
# if act exits without reading it (for example, on an invalid option).
(exec >../input; cat <&3; rm -f ../input) >/dev/null 2>&1 &
writer=$!
exec 3<&-
trap '
    if [ -p ../input ]; then kill "$writer" 2>/dev/null || :; fi
    wait "$writer" 2>/dev/null || :
    rm -f ../input
' EXIT
"$@" 2>&1
"""


def prepare_command(bundle: str, *, act_archive: str | None = None) -> str:
    path = quote(bundle)
    replace_act = ""
    if act_archive is not None:
        archive = quote(act_archive)
        replace_act = f"&& tar xzf {archive} act && rm {archive} "
    return (
        f"mkdir -m 0700 {ROOT} && cd {ROOT} && tar xzf {path} "
        f"{replace_act}"
        f"&& chmod 600 act.secrets && rm {path} && mkdir home cache artifacts "
        "&& mkdir -p /home/runner/work/_temp && chmod 1777 /home/runner/work/_temp "
        f"&& HOME={ROOT}/home ./act --version"
    )


def act_argv(argv: list[str]) -> list[str]:
    """Run inside ROOT/work with one output stream and no inherited credentials."""
    return [
        "sh",
        "-c",
        START_ACT,
        "konro",
        "env",
        "-i",
        "PATH=/usr/local/bin:/usr/bin:/bin",
        f"HOME={ROOT}/home",
        f"XDG_CONFIG_HOME={ROOT}/home/.config",
        "LC_ALL=C.UTF-8",
        f"XDG_CACHE_HOME={ROOT}/cache",
        "DOCKER_HOST=unix:///var/run/docker.sock",
        *argv,
    ]
