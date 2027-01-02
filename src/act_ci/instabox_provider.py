"""Disposable InstaBox Free machines over the v1 HTTP API.

Only send a checkout to a new, verified Free machine. In particular, never
resume an operator's box to make room or assume a paid workspace is free.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import platform
import re
import uuid
from collections.abc import AsyncGenerator, Callable
from pathlib import Path
from typing import Any

import httpx

from act_ci.overflow import BootFailed, NotProvisioned
from act_ci.overflow_config import OverflowProfile
from act_ci.remote_act import ROOT, act_argv, artifact_argv, prepare_command

_TEMPLATE = "agent-browser"
_BUNDLE = "/data/home/.konro.tar.gz"
_AMD64_ARCHIVE = Path("/usr/local/share/konro/act-linux-amd64.tar.gz")
_GUEST_ARCHIVE = "/data/home/.konro-act.tar.gz"
_MACHINE_ID = re.compile(r"m_[a-z0-9]{26}")
_OPERATION_ID = re.compile(r"op_[a-z0-9]{26}")
_EXEC_TIMEOUT_SECONDS = 25
_PREPARE_TIMEOUT_SECONDS = 110
_READ_RETRY_DELAYS = (1.0, 2.0, 4.0, 8.0, 16.0, 30.0)
_READ_RETRY_BUDGET_SECONDS = 75.0

# These are refusals of POST /machines, not failures of an accepted operation.
# In particular, 409, 500, and 503 host_unavailable are ambiguous.
_REFUSALS = {
    400: {"bad_request", "unknown_field", "spec_not_allowed"},
    401: {
        "unauthenticated",
        "missing_key",
        "invalid_key",
        "expired_key",
        "revoked_key",
        "malformed_key",
    },
    402: {
        "credit_exhausted",
        "spend_limit_reached",
        "subscription_required",
        "payment_method_required",
        "payment_failed",
    },
    403: {
        "permission_denied",
        "missing_scope",
        "card_required",
        "template_not_allowed",
        "template_job_only",
        "template_limit",
        "spec_not_allowed",
    },
    429: {"quota_exceeded", "rate_limited"},
    503: {"no_capacity", "kernel_unavailable", "template_unavailable"},
}


class _TemporaryExecError(RuntimeError):
    """Only offset-based reads can safely repeat an unconfirmed command."""


def _object(response: httpx.Response) -> dict[str, Any]:
    try:
        value = response.json()
    except ValueError:
        raise RuntimeError("Invalid InstaBox response") from None
    if not isinstance(value, dict):
        raise RuntimeError("Invalid InstaBox response")
    return value


def _error_code(response: httpx.Response) -> str | None:
    body = _object(response)
    if body.get("operationId") or body.get("machineId"):
        return None
    error = body.get("error")
    if isinstance(error, dict) and not error.get("operationId") and not error.get("machineId"):
        code = error.get("code")
        if isinstance(code, str):
            return code
    return None


def _name(owner: str, run_id: str) -> str:
    # A user-created fork can inherit metadata, but gets a different name.
    identity = hashlib.sha256(f"{owner}\0{run_id}".encode()).hexdigest()
    return f"konro-{identity[:40]}"


def _owned_run(record: dict[str, Any], owner: str) -> str | None:
    labels = record.get("metadata")
    if not isinstance(labels, dict) or labels.get("konro") != owner:
        return None
    run = labels.get("run")
    if not isinstance(run, str) or not run or record.get("name") != _name(owner, run):
        return None
    return run


class InstaBoxProvider:
    def __init__(
        self, config: OverflowProfile, *, transport: httpx.AsyncBaseTransport | None = None
    ):
        if config.adapter != "instabox":
            raise ValueError("Expected an InstaBox profile")
        self.api = httpx.AsyncClient(
            base_url="https://api.instabox.sh/v1/",
            headers={"Authorization": f"Bearer {config.api_key}"},
            follow_redirects=False,
            trust_env=False,
            transport=transport,
            timeout=httpx.Timeout(30, connect=10, write=60),
        )
        self._owner: str | None = None
        self.admission_gate = asyncio.Lock()

    def _bind(self, owner: str) -> None:
        # Konro constructs a separate client for every installation/profile.
        if not owner or self._owner not in (None, owner):
            raise ValueError("Inconsistent InstaBox owner")
        self._owner = owner

    async def close(self) -> None:
        await self.api.aclose()

    async def _get(self, path: str, **params: str) -> dict[str, Any]:
        response = await self.api.get(path, params=params)
        if response.status_code != 200:
            raise RuntimeError("InstaBox lookup failed")
        return _object(response)

    async def _free_workspace(self) -> str:
        # An API key is scoped to one workspace, identified by /usage. Match
        # exactly one /orgs entry by usage.org.id and never switch orgs.
        usage = await self._get("usage")
        usage_org = usage.get("org")
        if (
            not isinstance(usage_org, dict)
            or not isinstance(usage_org.get("id"), str)
            or not usage_org["id"]
            or usage_org.get("tier") != "free"
            or type(usage.get("machines")) is not int
            or usage["machines"] != 0
        ):
            raise NotProvisioned
        org_id = usage_org["id"]
        orgs = (await self._get("orgs")).get("orgs")
        if not isinstance(orgs, list) or not all(isinstance(entry, dict) for entry in orgs):
            raise NotProvisioned
        matches = [entry for entry in orgs if entry.get("id") == org_id]
        if len(matches) != 1:
            raise NotProvisioned
        org = matches[0]
        if (
            org.get("tier") != "free"
            or org.get("cardRequired")
            or org.get("cardMissingAt")
            or org.get("disabledAt")
        ):
            raise NotProvisioned
        return org_id

    async def create(self, labels: dict[str, str], begin: Callable[[], int]) -> InstaBoxMachine:
        self._bind(labels["konro"])
        arch = platform.machine().lower()
        act_archive = _AMD64_ARCHIVE if arch in ("arm64", "aarch64") else None
        if arch not in ("x86_64", "amd64") and not (act_archive and act_archive.is_file()):
            raise NotProvisioned("InstaBox requires a Linux amd64 act binary")
        async with self.admission_gate:
            return await self._allocate(labels, begin, act_archive)

    async def _allocate(
        self, labels: dict[str, str], begin: Callable[[], int], act_archive: Path | None
    ) -> InstaBoxMachine:
        try:
            org_id = await self._free_workspace()
        except Exception:
            # Nothing has been requested yet. Never echo a provider response.
            raise NotProvisioned("InstaBox Free unavailable") from None

        name = _name(labels["konro"], labels["run"])
        lifetime = begin()
        if not 60 <= lifetime <= 86400:
            raise NotProvisioned("Unsupported InstaBox delete deadline")
        response = await self.api.post(
            "machines",
            headers={"Idempotency-Key": f"create-{name}"},
            json={
                "name": name,
                "metadata": labels,
                "orgId": org_id,
                "templateId": _TEMPLATE,
                "vcpus": 4,
                "memMiB": 8192,
                "deleteAfterSeconds": lifetime,
                "failFast": True,
                "vault": False,
                "secrets": [],
            },
        )
        if response.status_code != 202:
            if _error_code(response) in _REFUSALS.get(response.status_code, set()):
                raise NotProvisioned("InstaBox refused allocation")
            raise RuntimeError("InstaBox allocation unconfirmed")

        op = _object(response)
        machine_id = op.get("machineId")
        if not isinstance(machine_id, str) or not _MACHINE_ID.fullmatch(machine_id):
            raise RuntimeError("InstaBox did not identify the allocation")
        if op.get("type") != "create" or op.get("state") == "failed":
            raise BootFailed(machine_id)
        # Return the ID before any more awaits, including the boot operation.
        return InstaBoxMachine(self, machine_id, op, org_id, labels, act_archive)

    async def _wait(self, op: dict[str, Any], action: str, machine_id: str) -> None:
        op_id = op["id"]
        if not isinstance(op_id, str) or not _OPERATION_ID.fullmatch(op_id):
            raise RuntimeError("Invalid InstaBox operation")
        while True:
            if op["id"] != op_id or op["type"] != action or op["machineId"] != machine_id:
                raise RuntimeError("Mismatched InstaBox operation")
            if op["state"] == "succeeded":
                return
            if op["state"] not in ("queued", "running"):
                raise RuntimeError("InstaBox operation failed")
            op = await self._get(f"operations/{op_id}", wait="10s")

    async def machines(self, owner: str) -> AsyncGenerator[tuple[str, str], None]:
        self._bind(owner)
        params = {"metadata": f"konro:{owner}"}
        seen: set[str] = set()
        while True:
            page = await self._get("machines", **params)
            items = page.get("machines")
            if not isinstance(items, list) or "nextCursor" not in page:
                raise RuntimeError("Invalid InstaBox listing")
            for item in items:
                if (
                    not isinstance(item, dict)
                    or not isinstance(item.get("metadata"), dict)
                    or not isinstance(item.get("name"), str)
                ):
                    raise RuntimeError("Incomplete InstaBox machine")
                machine_id = item.get("id")
                if not isinstance(machine_id, str) or not _MACHINE_ID.fullmatch(machine_id):
                    raise RuntimeError("Invalid InstaBox machine ID")
                labels = item["metadata"]
                if labels.get("konro") == owner and (
                    not isinstance(labels.get("run"), str) or not labels["run"]
                ):
                    raise RuntimeError("Missing InstaBox run label")
                if run := _owned_run(item, owner):
                    yield machine_id, run
            cursor = page["nextCursor"]
            if cursor is None:
                return
            if not isinstance(cursor, str) or not cursor or cursor in seen:
                raise RuntimeError("Incomplete InstaBox listing")
            seen.add(cursor)
            params["cursor"] = cursor

    async def delete(self, machine_id: str) -> None:
        if not self._owner or not _MACHINE_ID.fullmatch(machine_id):
            raise RuntimeError("Unverified InstaBox machine")
        path = f"machines/{machine_id}"
        # The API also accepts names. Check the exact ID and ownership again
        # so a stale list or an inherited label cannot delete a user machine.
        lookup = await self.api.get(path)
        if lookup.status_code == 404 and _error_code(lookup) == "not_found":
            return
        box = _object(lookup)
        if lookup.status_code != 200 or box["id"] != machine_id or not _owned_run(box, self._owner):
            raise RuntimeError("Unverified InstaBox machine")
        response = await self.api.delete(
            path,
            headers={"Idempotency-Key": uuid.uuid4().hex, "X-Confirm-Delete": machine_id},
        )
        if response.status_code == 404 and _error_code(response) == "not_found":
            return
        if response.status_code != 202:
            raise RuntimeError("InstaBox deletion unconfirmed")
        await self._wait(_object(response), "delete", machine_id)


# A foreground exec is killed after at most ten minutes. Start act once in
# its own session, with both streams going to the same private file. Only
# follow-up reads use exec. The VM's delete deadline bounds the whole job.
_START_JOB = """\
import os, subprocess, sys
os.chdir(sys.argv[1])
os.mkdir("job", 0o700)
with open("job/output", "xb") as out:
    process = subprocess.Popen(
        ["sh", "-c", '"$@"; echo $? > ../job/tmp && mv ../job/tmp ../job/status', "konro", *sys.argv[2:]],
        cwd="work", start_new_session=True, stdin=subprocess.DEVNULL,
        stdout=out, stderr=subprocess.STDOUT,
    )
print(process.pid)
"""

# The exec API returns UTF-8 and truncates each stream at 1 MiB. Keep bytes
# intact across chunk boundaries and long-poll when the workflow is quiet.
_READ_JOB = """\
import base64, json, os, sys, time
os.chdir(sys.argv[1])
pid, offset = int(sys.argv[2]), int(sys.argv[3])
deadline = time.monotonic() + 8
with open("job/output", "rb") as stream:
    stream.seek(offset)
    while True:
        # Check for completion before reading so a final write cannot be lost.
        done = os.path.isfile("job/status")
        chunk = stream.read(512 * 1024)
        if chunk or done or time.monotonic() >= deadline:
            break
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            if not os.path.isfile("job/status"):
                raise
        time.sleep(0.15)
    code = None
    if done and not chunk:
        with open("job/status") as status:
            code = int(status.read())
    print(json.dumps([code, base64.b64encode(chunk).decode("ascii")]))
"""


class InstaBoxMachine:
    def __init__(
        self,
        provider: InstaBoxProvider,
        machine_id: str,
        operation: dict[str, Any],
        org_id: str,
        labels: dict[str, str],
        act_archive: Path | None,
    ):
        self.id = machine_id
        self._provider = provider
        self._operation = operation
        self._org_id = org_id
        self._labels = labels
        self._act_archive = act_archive
        self._docker_gid: int | None = None

    async def _exec(self, argv: list[str], *, timeout: int = _EXEC_TIMEOUT_SECONDS) -> str:
        # The default template logs in as an unprivileged user with sudo.
        # Pass argv verbatim, including workflow inputs. Never log the body.
        response = await self._provider.api.post(
            f"machines/{self.id}/exec",
            json={
                "argv": ["sudo", "-n", *argv],
                "timeoutSeconds": timeout,
                "noHistory": True,
            },
            timeout=httpx.Timeout(timeout + 5, connect=10, write=60, pool=30),
        )
        if response.status_code == 429 or response.is_server_error:
            raise _TemporaryExecError("InstaBox command unavailable")
        if response.status_code != 200:
            raise RuntimeError("InstaBox command failed")
        result = _object(response)
        if result.get("timedOut") is True:
            raise _TemporaryExecError("InstaBox command timed out")
        if (
            type(result.get("exitCode")) is not int
            or result["exitCode"] != 0
            or result.get("timedOut") is not False
            or result.get("truncated") is not False
            or result.get("invalidUtf8")
            or not isinstance(result.get("stdout"), str)
        ):
            raise RuntimeError("InstaBox command failed")
        return result["stdout"]

    @staticmethod
    def _parse_read(stdout: str) -> tuple[int | None, bytes]:
        try:
            payload = json.loads(stdout)
        except ValueError:
            raise RuntimeError("Invalid InstaBox output") from None
        if not isinstance(payload, list) or len(payload) != 2:
            raise RuntimeError("Invalid InstaBox output")
        code, data = payload
        if not isinstance(data, str):
            raise RuntimeError("Invalid InstaBox output")
        if code is not None and (type(code) is not int or not 0 <= code <= 255):
            raise RuntimeError("Invalid InstaBox exit code")
        try:
            chunk = base64.b64decode(data, validate=True)
        except ValueError:
            raise RuntimeError("Invalid InstaBox output") from None
        return code, chunk

    async def _read_job(self, pid: int, offset: int) -> tuple[int | None, bytes]:
        argv = ["/usr/bin/python3", "-I", "-S", "-c", _READ_JOB, str(ROOT), str(pid), str(offset)]
        # A lost response doesn't advance the offset. Bound both the number
        # of requests and their total time, including in-flight requests.
        async with asyncio.timeout(_READ_RETRY_BUDGET_SECONDS):
            for delay in (0, *_READ_RETRY_DELAYS):
                if delay:
                    await asyncio.sleep(delay)
                try:
                    return self._parse_read(await self._exec(argv))
                except (httpx.TransportError, _TemporaryExecError):
                    continue
        raise RuntimeError("InstaBox log unavailable")

    async def wait_ready(self) -> None:
        await self._provider._wait(self._operation, "create", self.id)
        box = await self._provider._get(f"machines/{self.id}")
        if (
            box["id"] != self.id
            or _owned_run(box, self._labels["konro"]) != self._labels["run"]
            or box["orgId"] != self._org_id
            or box.get("free") is not True
            or box.get("vault") is not False
            or not box.get("deleteAt")
            or box["template"]["id"] != _TEMPLATE
            or box["spec"]["vcpus"] != 4
            or box["spec"]["memMiB"] != 8192
            or box["state"] != "running"
            or box["runtime"]["ready"] is not True
        ):
            raise BootFailed(self.id)
        # The guest agent can become ready a few seconds before dockerd.
        socket_info = await self._exec(
            [
                "sh",
                "-ec",
                'test "$(uname -m)" = x86_64 && test -x /usr/bin/python3 || exit 1; '
                "n=0; until docker info >/dev/null 2>&1; do "
                'n=$((n+1)); test "$n" -lt 16 || exit 1; sleep 1; done; '
                "test -S /var/run/docker.sock; stat -Lc '%g:%a' /var/run/docker.sock",
            ]
        )
        match = re.fullmatch(r"([0-9]{1,10}):([0-7]{3,4})\n?", socket_info)
        if not match or int(match[1]) > 2**31 - 1:
            raise BootFailed(self.id)
        gid, mode = int(match[1]), int(match[2], 8)
        # A non-root runner may have a different docker group from the VM.
        # Never grant group 0 or change the socket permissions.
        self._docker_gid = gid if gid and mode & 0o020 and not mode & 0o002 else None
        # Stage this public binary before the worker's final permission
        # check so an opt-out during its upload stops the checkout transfer.
        if self._act_archive:
            await self._upload(self._act_archive, _GUEST_ARCHIVE)

    async def _upload(self, source_path: Path, destination: str) -> None:
        size = source_path.stat().st_size
        if size > 5 * 1024**3:
            raise RuntimeError("InstaBox upload limit exceeded")
        digest = hashlib.sha256()

        async def chunks() -> AsyncGenerator[bytes, None]:
            with source_path.open("rb") as source:
                while data := await asyncio.to_thread(source.read, 256 * 1024):
                    digest.update(data)
                    yield data

        response = await self._provider.api.put(
            f"machines/{self.id}/files",
            params={"path": destination, "mode": "0600"},
            headers={"Content-Type": "application/octet-stream", "Content-Length": str(size)},
            content=chunks(),
        )
        receipt = _object(response)
        if (
            response.status_code != 201
            or receipt["path"] != destination
            or receipt["size"] != size
            or receipt["sha256"] != digest.hexdigest()
        ):
            raise RuntimeError("Unconfirmed InstaBox upload")

    async def prepare(self, bundle: Path) -> None:
        archive = _GUEST_ARCHIVE if self._act_archive else None
        await self._upload(bundle, _BUNDLE)
        await self._exec(
            ["sh", "-ec", prepare_command(_BUNDLE, act_archive=archive)],
            timeout=_PREPARE_TIMEOUT_SECONDS,
        )

    async def artifact(self, name: str, limit: int, index: int) -> str:
        return await self._exec(artifact_argv(name, limit, index))

    async def execute(self, argv: list[str]) -> AsyncGenerator[bytes | int, None]:
        if self._docker_gid is not None and "--container-daemon-socket" in argv:
            socket_arg = argv.index("--container-daemon-socket") + 1
            if argv[socket_arg] == "unix:///var/run/docker.sock":
                options = argv.index("--container-options", socket_arg + 1) + 1
                argv = argv.copy()
                argv[options] += f" --group-add={self._docker_gid}"
        python = ["/usr/bin/python3", "-I", "-S", "-c"]
        pid_output = await self._exec([*python, _START_JOB, str(ROOT), *act_argv(argv)])
        try:
            pid = int(pid_output)
        except ValueError:
            raise RuntimeError("InstaBox did not start the workflow") from None
        if pid <= 1:
            raise RuntimeError("InstaBox did not start the workflow")
        offset = 0
        while True:
            code, chunk = await self._read_job(pid, offset)
            if chunk:
                offset += len(chunk)
                yield chunk
            if code is not None:
                yield code
                return
