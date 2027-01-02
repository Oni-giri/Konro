"""Prepare the same isolated act invocation on every rented Linux machine."""

from itertools import pairwise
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
        f"&& chmod 600 act.secrets && rm {path} && mkdir home cache && mkdir -p artifacts "
        "&& mkdir -p /home/runner/work/_temp && chmod 1777 /home/runner/work/_temp "
        f"&& HOME={ROOT}/home ./act --version"
    )


def act_argv(argv: list[str]) -> list[str]:
    """Run inside ROOT/work with one output stream and no inherited credentials."""
    # Preserve the secret parser chosen on the server. The file in the
    # archive is always named act.secrets, regardless of the FIFO extension.
    yaml_input = any(
        flag == "--secret-file" and value == str(ROOT / "input.yaml")
        for flag, value in pairwise(argv)
    )
    return [
        "sh",
        "-c",
        START_ACT.replace("../input", "../input.yaml") if yaml_input else START_ACT,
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


# The provider's authenticated exec channel carries the result. The path is fixed to
# the current machine's artifact service, separate from the checkout and workflow logs.
_READ_ARTIFACT = r"""
set -eu
cd "$1"
for folder in artifacts 1 "$2"; do
    test ! -L "$folder" && test -d "$folder" || exit 1
    cd "$folder"
done
file="$2.zip"
test ! -L "$file" && test -f "$file" && test "$(stat -c %h "$file")" = 1 || exit 1
size=$(stat -c %s "$file")
test "$size" -gt 0 && test "$size" -le "$3" || exit 1
if [ "$4" = "-1" ]; then
    sum=$(sha256sum "$file")
    printf '%s %s\n' "$size" "${sum%% *}"
else
    dd if="$file" bs=65536 skip=$((8 * $4)) count=8 2>/dev/null | base64
fi
"""


def artifact_argv(name: str, limit: int, index: int) -> list[str]:
    """Read metadata (-1) or at most 512 KiB per authenticated exec request."""
    import re

    if (
        not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}", name) or ".." in name
        or type(index) is not int or not -1 <= index < 64 or type(limit) is not int or not 1 <= limit <= 32 * 2**20
    ):
        raise ValueError("Invalid artifact request")
    return ["env", "-i", "PATH=/usr/bin:/bin", "sh", "-ec", _READ_ARTIFACT,
            "konro", str(ROOT), name, str(limit), str(index)]
