"""Server-scoped, read-only Infisical bindings. No values are cached except an access token."""

from __future__ import annotations

import asyncio
import http.client
import json
import os
import re
import socket
import ssl
import stat
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Any
from urllib.parse import urlencode, urlsplit

MAX_BODY = 512 * 1024
MAX_VALUE = 64 * 1024
LOGIN = "/api/v1/auth/universal-auth/login"
ALIAS = r"[a-z0-9][a-z0-9_-]{0,63}"
NAME = r"[A-Za-z0-9][A-Za-z0-9._-]{0,127}"
KEY = r"[A-Za-z_][A-Za-z0-9_]{0,127}"
_HOST = r"(?:[a-zA-Z0-9][a-zA-Z0-9.-]*|\[[0-9a-fA-F:]+\])"
_PORT = r"(?::[0-9]{1,5})?"
_PATH = r"(?:[A-Za-z0-9_.-]+/)*[A-Za-z0-9_.-]+"
_SOCKET_TIMEOUT = 4
_RESPONSE_TIMEOUT = 8
_LOOKUP_TIMEOUT = 15


class Unavailable(Exception):
    """The only diagnostic permitted to cross the resolution boundary."""

    def __init__(self) -> None:
        super().__init__(
            "The external credential is unavailable. Check its binding and connection."
        )


@dataclass(frozen=True)
class Target:
    """Derived from trusted server, repository or profile state at the point of use."""

    kind: str
    repo: str = ""
    url: str = ""
    credential_type: str = ""
    name: str = ""
    profile: str = ""
    adapter: str = ""


@dataclass(frozen=True, repr=False)
class Reference:
    project_id: str
    environment: str
    path: str
    key: str
    targets: tuple[Target, ...]


@dataclass(frozen=True, repr=False)
class Config:
    origin: str
    client_id: str
    client_secret_file: Path
    ca_file: Path | None
    aliases: Mapping[str, Reference]

    def permits(self, alias: str, target: Target) -> bool:
        ref = self.aliases.get(alias)
        return bool(ref and target in ref.targets)


def _unique(items: list[tuple[str, Any]]) -> dict[str, Any]:
    result = dict(items)
    if len(result) != len(items):
        raise ValueError
    return result


def _json(raw: bytes) -> dict[str, Any]:
    obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique)
    if not isinstance(obj, dict):
        raise TypeError
    return obj


def _read(path: Path, limit: int) -> bytes:
    # Follow server-managed mount symlinks, never wait on a FIFO or read a device.
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise ValueError
        data = stream.read(limit + 1)
    if not data or len(data) > limit:
        raise ValueError
    return data


def _file(value: str) -> Path:
    path = Path(value)
    if not path.is_absolute() or ".." in path.parts or "\x00" in value:
        raise ValueError
    return path


def _check(value: str, pattern: str) -> str:
    if (
        not isinstance(value, str)
        or len(value) > 2048
        or not re.fullmatch(pattern, value)
    ):
        raise ValueError
    return value


def _git_url(value: str, credential_type: str) -> str:
    if credential_type == "token":
        _check(value, rf"https://{_HOST}{_PORT}/{_PATH}")
    elif credential_type == "deploy_key":
        _check(
            value,
            rf"(?:ssh://(?:[a-zA-Z0-9_.-]+@)?{_HOST}{_PORT}/|git@{_HOST}:){_PATH}",
        )
    else:
        raise ValueError
    if value.startswith("git@"):
        path = value.rsplit(":", 1)[1]
    else:
        parsed = urlsplit(value)
        if parsed.port == 0:
            raise ValueError
        path = parsed.path
    if any(segment in (".", "..") for segment in path.split("/")):
        raise ValueError
    return value


def _targets(obj: dict[str, Any]) -> tuple[Target, ...]:
    kind = obj["kind"]
    if kind == "overflow" and set(obj) == {"kind", "profile", "adapter"}:
        return (
            Target(
                kind,
                profile=_check(obj["profile"], ALIAS),
                adapter=_check(obj["adapter"], "daytona|instabox"),
            ),
        )
    if kind == "workflow" and set(obj) == {"kind", "repo", "url", "name"}:
        url = obj["url"]
        return (
            Target(
                kind,
                _check(obj["repo"], NAME),
                _git_url(url, "token" if url.startswith("https://") else "deploy_key"),
                name=_check(obj["name"], KEY),
            ),
        )
    if kind == "git" and set(obj) == {"kind", "repo", "url", "credential_type"}:
        repos = {obj["repo"]: obj["url"]}
    elif kind == "shared_git" and set(obj) == {
        "kind",
        "repositories",
        "credential_type",
    }:
        repos = obj["repositories"]
        if not isinstance(repos, dict) or not repos:
            raise ValueError
    else:
        raise ValueError
    method = obj["credential_type"]
    return tuple(
        Target(kind, _check(repo, NAME), _git_url(url, method), method)
        for repo, url in repos.items()
    )


def _parse(obj: dict[str, Any]) -> Config:
    if set(obj) - {"origin", "client_id", "client_secret_file", "ca_file", "aliases"}:
        raise ValueError
    origin = _check(obj["origin"], rf"https://{_HOST}{_PORT}/?").rstrip("/")
    if urlsplit(origin).port == 0:
        raise ValueError
    aliases: dict[str, Reference] = {}
    locations = set()
    for alias, item in obj["aliases"].items():
        _check(alias, ALIAS)
        if set(item) != {"project_id", "environment", "path", "key", "target"}:
            raise ValueError
        path = _check(item["path"], rf"/(?:{_PATH})?")
        if any(segment in (".", "..") for segment in path.split("/")):
            raise ValueError
        source = (
            _check(item["project_id"], NAME),
            _check(item["environment"], NAME),
            path,
            _check(item["key"], r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,254}"),
        )
        if source in locations:
            raise ValueError
        locations.add(source)
        aliases[alias] = Reference(*source, _targets(item["target"]))
    if not 1 <= len(aliases) <= 1000:
        raise ValueError
    return Config(
        origin,
        _check(obj["client_id"], NAME),
        _file(obj["client_secret_file"]),
        _file(obj["ca_file"]) if "ca_file" in obj else None,
        MappingProxyType(aliases),
    )


def load_config(filename: str | None) -> Config | None:
    """Validate metadata offline. The bootstrap mount is opened only for login."""
    if not filename:
        return None
    try:
        return _parse(_json(_read(_file(filename), MAX_BODY)))
    except (OSError, ValueError, TypeError, KeyError, AttributeError, RecursionError):
        pass
    raise RuntimeError(
        "Invalid KONRO_INFISICAL_CONFIG_FILE. Check the mount and alias definitions."
    )


@dataclass(frozen=True, repr=False)
class _Token:
    value: str = field(repr=False)
    expires: float


def _interrupt(sock: socket.socket) -> None:
    try:
        # Interrupt an in-progress HTTP header or body read, including a peer
        # trickling bytes often enough to avoid the socket's inactivity limit.
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        return


def _request(
    config: Config,
    route: str,
    *,
    token: _Token | None = None,
) -> tuple[int, bytes]:
    """One bounded HTTPS exchange on a worker thread. No proxies, redirects, cookies or HTTP logging."""
    origin = urlsplit(config.origin)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    if config.ca_file:
        context.load_verify_locations(cafile=config.ca_file)
    else:
        context.load_default_certs()
    conn = http.client.HTTPSConnection(
        origin.hostname,
        origin.port or http.client.HTTPS_PORT,
        timeout=_SOCKET_TIMEOUT,
        context=context,
    )
    conn.set_debuglevel(0)
    if token is None:
        secret = (
            _read(config.client_secret_file, MAX_VALUE).decode("utf-8").rstrip("\r\n")
        )
        _check(secret, r"[!-~]+")
        body = json.dumps(
            {"clientId": config.client_id, "clientSecret": secret}
        ).encode()
    try:
        conn.connect()
        # The HTTP parser can close its own socket on an error or Connection:
        # close. Interrupt via a separate descriptor, kept alive until the timer
        # exits, so it cannot race with descriptor reuse elsewhere in the server.
        sock = conn.sock
        with socket.fromfd(sock.fileno(), sock.family, sock.type, sock.proto) as guard:
            deadline = time.monotonic() + _RESPONSE_TIMEOUT
            timer = threading.Timer(_RESPONSE_TIMEOUT, _interrupt, (guard,))
            timer.daemon = True
            timer.start()
            try:
                if token is None:
                    conn.request(
                        "POST",
                        LOGIN,
                        body=body,
                        headers={"Content-Type": "application/json"},
                    )
                else:
                    conn.request(
                        "GET", route, headers={"Authorization": "Bearer " + token.value}
                    )
                with conn.getresponse() as response:
                    if response.status != 200:
                        return response.status, b""
                    if response.headers.get_content_type() != "application/json":
                        raise ValueError
                    length = response.length
                    raw = response.read(MAX_BODY + 1)
                    if time.monotonic() >= deadline:
                        raise TimeoutError
                    if len(raw) > MAX_BODY or (
                        length is not None and len(raw) != length
                    ):
                        raise ValueError
                    return response.status, raw
            finally:
                timer.cancel()
                timer.join()
    finally:
        conn.close()


class Resolver:
    """One per worker process. Resolve authorized values just in time, never from a previous run."""

    def __init__(self, config: Config | None) -> None:
        self.config = config
        self._slots = asyncio.Semaphore(8)
        self._login_task: asyncio.Task[_Token] | None = None
        self._token: _Token | None = None

    def permits(self, alias: str, target: Target) -> bool:
        return bool(self.config and self.config.permits(alias, target))

    async def _exchange(
        self,
        config: Config,
        route: str,
        token: _Token | None = None,
    ) -> tuple[int, bytes]:
        await self._slots.acquire()
        # Socket I/O continues briefly on cancellation. Hold its permit until it ends.
        task = asyncio.create_task(
            asyncio.to_thread(_request, config, route, token=token)
        )

        def release(done: asyncio.Task[tuple[int, bytes]]) -> None:
            self._slots.release()
            if not done.cancelled():
                done.exception()

        task.add_done_callback(release)
        return await asyncio.shield(task)

    async def _login(self, config: Config, rejected: _Token | None = None) -> _Token:
        if (
            self._token is not None
            and self._token is not rejected
            and self._token.expires > time.monotonic()
        ):
            return self._token
        self._token = None
        # The task is published before yielding, so failed logins are shared too.
        if self._login_task is None:
            self._login_task = asyncio.create_task(self._refresh(config))
            self._login_task.add_done_callback(self._forget_login)
        return await asyncio.shield(self._login_task)

    def _forget_login(self, done: asyncio.Task[_Token]) -> None:
        if not done.cancelled():
            done.exception()
        if self._login_task is done:
            self._login_task = None

    async def _refresh(self, config: Config) -> _Token:
        now = time.monotonic()
        status, body = await self._exchange(config, LOGIN)
        if status != 200:
            raise Unavailable
        row = _json(body)
        ttl = row["expiresIn"]
        if row["tokenType"] != "Bearer" or type(ttl) is not int or ttl < 1:
            raise Unavailable
        ttl = min(300, ttl)
        token = row["accessToken"]
        if not isinstance(token, str) or not re.fullmatch("[!-~]{1,16384}", token):
            raise Unavailable
        expires = now + ttl - min(10, ttl / 10)
        if expires <= time.monotonic():
            raise Unavailable
        self._token = _Token(token, expires)
        return self._token

    async def resolve(self, alias: str, target: Target) -> str:
        config = self.config
        if not config or not config.permits(alias, target):
            raise Unavailable
        ref = config.aliases[alias]
        try:
            async with asyncio.timeout(_LOOKUP_TIMEOUT):
                return await self._fetch(config, ref)
        except Exception:  # noqa: BLE001, S110 - suppress sensitive URLs, headers, bodies and paths
            pass
        raise Unavailable

    async def _fetch(self, config: Config, ref: Reference) -> str:
        query = urlencode(
            {
                "projectId": ref.project_id,
                "environment": ref.environment,
                "secretPath": ref.path,
                "type": "shared",
                "viewSecretValue": "true",
                "includeImports": "false",
                "expandSecretReferences": "false",
            }
        )
        route = f"/api/v4/secrets/{ref.key}?{query}"
        token = await self._login(config)
        status, body = await self._exchange(config, route, token)
        if status == 401:
            token = await self._login(config, token)
            status, body = await self._exchange(config, route, token)
            if status == 401 and self._token is token:
                self._token = None
        if status != 200:
            raise Unavailable
        row = _json(body)["secret"]
        if (
            row["workspace"] != ref.project_id
            or row["environment"] != ref.environment
            or row["secretPath"] != ref.path
            or row["secretKey"] != ref.key
            or row["type"] != "shared"
            or row.get("secretValueHidden", False) is not False
        ):
            raise Unavailable
        value = row["secretValue"]
        if (
            not isinstance(value, str)
            or not value.strip()
            or "\0" in value
            or len(value.encode("utf-8")) > MAX_VALUE
        ):
            raise Unavailable
        return value
