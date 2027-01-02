"""Read-only Infisical v4 contract against a disposable HTTPS endpoint."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import ssl
import threading
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec

from act_ci import infisical as inf
from act_ci.config import load_settings

CLIENT = "fake-client-identifier"
BOOTSTRAP = "test-bootstrap-marker"
BEARER = "test-access-marker"
VALUE = "test-value-marker"
ORIGIN = "https://forge.example/dev/docs.git"
SSH = "git@forge.example:dev/docs.git"
WORKFLOW = inf.Target("workflow", "docs", ORIGIN, name="TEST_TOKEN")
PROVIDER = inf.Target("overflow", profile="free", adapter="instabox")
GIT = inf.Target("git", "docs", ORIGIN, "token")
SHARED = inf.Target("shared_git", "docs", SSH, "deploy_key")
SOURCE = {"project_id": "test-project", "environment": "ci", "path": "/ci/docs"}
ALIAS = "docs-tests"
TARGET = {"kind": "workflow", "repo": "docs", "url": ORIGIN, "name": "TEST_TOKEN"}
SECRET = {
    "workspace": "test-project",
    "environment": "ci",
    "secretPath": "/ci/docs",
    "type": "shared",
    "secretKey": "TEST_SECRET",
    "secretValue": VALUE,
    "secretValueHidden": False,
}
AUTH = {"accessToken": BEARER, "expiresIn": 60, "tokenType": "Bearer"}
SENSITIVE = [
    CLIENT,
    BOOTSTRAP,
    BEARER,
    VALUE,
    "test-project",
    "TEST_SECRET",
    "/ci/docs",
    "bootstrap.txt",
]


def metadata(tmp_path):
    return {
        "origin": "https://vault.example",
        "client_id": CLIENT,
        "client_secret_file": str(tmp_path / "bootstrap.txt"),
        "aliases": {
            ALIAS: dict(SOURCE, key="TEST_SECRET", target=dict(TARGET)),
            "runner": dict(
                SOURCE,
                key="PROVIDER",
                target={"kind": "overflow", "profile": "free", "adapter": "instabox"},
            ),
            "token": dict(
                SOURCE,
                key="TOKEN",
                target={
                    "kind": "git",
                    "repo": "docs",
                    "url": ORIGIN,
                    "credential_type": "token",
                },
            ),
            "shared": dict(
                SOURCE,
                key="SSH",
                target={
                    "kind": "shared_git",
                    "credential_type": "deploy_key",
                    "repositories": {
                        "docs": SSH,
                        "second": "ssh://git@forge.example/dev/second.git",
                    },
                },
            ),
        },
    }


def configure(tmp_path, obj):
    path = tmp_path / "config.json"
    path.write_text(json.dumps(obj))
    return inf.load_config(str(path))


def test_metadata_is_offline_and_immutable(tmp_path, monkeypatch):
    assert inf.load_config(None) is None
    obj = metadata(tmp_path)
    config = configure(tmp_path, obj)
    monkeypatch.setenv("KONRO_INFISICAL_CONFIG_FILE", str(tmp_path / "config.json"))
    settings = load_settings()
    assert settings.infisical == config
    assert config.permits("runner", PROVIDER) and config.permits(ALIAS, WORKFLOW)
    assert config.permits("token", GIT) and config.permits("shared", SHARED)
    assert config.permits(
        "shared",
        replace(SHARED, repo="second", url="ssh://git@forge.example/dev/second.git"),
    )
    with pytest.raises(TypeError):
        config.aliases["other"] = config.aliases["runner"]
    assert all(value not in repr(config) + repr(settings) for value in SENSITIVE)
    assert not config.client_secret_file.exists()


@pytest.mark.parametrize(
    "change",
    [
        {"origin": "http://vault.example"},
        {"origin": "https://user@vault.example"},
        {"origin": "https://vault.example/path"},
        {"origin": "https://vault.example?x=1"},
        {"origin": "https://vault.example:70000"},
        {"origin": "https://vault.example:0"},
        {"client_secret_file": "relative"},
        {"client_secret": VALUE},
        {"aliases": {}},
        {"aliases": []},
        {"ca_file": "relative"},
        {"ca_file": "/../file"},
        {"client_id": "\ninvalid"},
    ],
)
def test_bad_configuration_does_not_echo_input(tmp_path, change):
    with pytest.raises(RuntimeError) as error:
        configure(tmp_path, dict(metadata(tmp_path), **change))
    assert error.value.__context__ is None and all(
        marker not in str(error.value) for marker in SENSITIVE
    )


@pytest.mark.parametrize(
    "change",
    [
        {"project_id": ""},
        {"environment": "../other"},
        {"path": "/ci/.."},
        {"path": "/ci/../x"},
        {"path": "x"},
        {"key": "other?viewSecretValue=true"},
        {"key": "TOKEN"},
        {"key": ".."},
        {"secretValue": VALUE},
        {"target": dict(TARGET, repo="*")},
        {"target": dict(TARGET, url="https://example/a/../b")},
        {"target": dict(TARGET, name="OTHER\nX")},
        {"target": dict(TARGET, url="https://user:pass@host/path")},
        {"target": dict(TARGET, kind="git")},
        {
            "target": {
                "kind": "git",
                "repo": "docs",
                "url": SSH,
                "credential_type": "token",
            }
        },
        {
            "target": {
                "kind": "shared_git",
                "credential_type": "token",
                "repositories": {},
            }
        },
        {"target": {"kind": "overflow", "profile": "*", "adapter": "instabox"}},
        {"target": {"kind": "overflow", "profile": "free", "adapter": "other"}},
    ],
)
def test_alias_definition_must_be_unambiguous(tmp_path, change):
    obj = metadata(tmp_path)
    obj["aliases"][ALIAS].update(change)
    with pytest.raises(RuntimeError):
        configure(tmp_path, obj)


def test_duplicate_json_keys_and_oversize_config_are_rejected(tmp_path):
    file = tmp_path / "bad"
    file.write_text('{"aliases": {},' + json.dumps(metadata(tmp_path))[1:])
    with pytest.raises(RuntimeError):
        inf.load_config(str(file))
    file.write_text(" " * inf.MAX_BODY + json.dumps(metadata(tmp_path)))
    with pytest.raises(RuntimeError):
        inf.load_config(str(file))


@pytest.fixture(scope="module")
def tls(tmp_path_factory):
    # A disposable loopback certificate for this module's fake server only.
    root = tmp_path_factory.mktemp("mock-https")
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "test.local")])
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(1001)
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(now + timedelta(days=1))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            False,
        )
        .sign(key, hashes.SHA256())
    )
    ca = root / "ca.pem"
    ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    server = root / "server.pem"
    server.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(ca, server)
    server.unlink()
    return ca, ctx


class MockVault:
    def __init__(self):
        self.calls = []
        self.login = 200, dict(AUTH)
        self.read = 200, {"secret": dict(SECRET)}
        self.gate = threading.Event()
        self.gate.set()
        self.started = threading.Event()
        self.slow_response = threading.Event()
        self.reject = 0

    def reply(self, request):
        target = urlsplit(request.path)
        body = request.rfile.read(int(request.headers.get("content-length", 0)))
        self.calls.append(
            (
                request.command,
                target.path,
                parse_qs(target.query),
                request.headers,
                body,
            )
        )
        self.started.set()
        assert self.gate.wait(5)
        if target.path == inf.LOGIN:
            return self.login
        if self.reject:
            self.reject -= 1
            return 401, {}
        return self.read

    def paths(self):
        return [row[1] for row in self.calls]


@pytest.fixture
def vault(tmp_path, tls):
    mock = MockVault()
    ca, ctx = tls

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            code, data = mock.reply(self)
            body = data if isinstance(data, bytes) else json.dumps(data).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Set-Cookie", "probe=" + VALUE)
            self.send_header("Location", "/redirect/" + VALUE)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            try:
                if mock.slow_response.is_set():
                    for byte in body:
                        self.wfile.write(bytes([byte]))
                        time.sleep(0.02)
                else:
                    self.wfile.write(body)
            except OSError:
                return

        do_POST = do_GET

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        address = f"https://127.0.0.1:{server.server_port}"
        cfg = configure(
            tmp_path, dict(metadata(tmp_path), origin=address, ca_file=str(ca))
        )
        cfg.client_secret_file.write_text(BOOTSTRAP + "\n")
        thread = threading.Thread(
            target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True
        )
        thread.start()
        try:
            yield mock, inf.Resolver(cfg)
        finally:
            server.shutdown()
            thread.join(3)


async def test_exact_lookup_login_deduplication_rotation_and_no_http_logs(
    vault, caplog, capsys
):
    mock, resolver = vault
    caplog.set_level(logging.DEBUG)
    values = await asyncio.gather(
        *(resolver.resolve(ALIAS, WORKFLOW) for _ in range(5))
    )
    assert values == [VALUE] * 5
    assert mock.paths() == [inf.LOGIN] + ["/api/v4/secrets/TEST_SECRET"] * 5
    verb, _, query, headers, body = mock.calls[0]
    assert verb == "POST" and query == {} and "Authorization" not in headers
    assert json.loads(body) == {"clientId": CLIENT, "clientSecret": BOOTSTRAP}
    for verb, _, query, headers, body in mock.calls[1:]:
        assert verb == "GET" and not body
        assert headers["Authorization"] == "Bearer " + BEARER
        assert "Cookie" not in headers
        assert query == {
            "projectId": ["test-project"],
            "environment": ["ci"],
            "secretPath": ["/ci/docs"],
            "type": ["shared"],
            "includeImports": ["false"],
            "expandSecretReferences": ["false"],
            "viewSecretValue": ["true"],
        }
    mock.read = 200, {"secret": dict(SECRET, secretValue=VALUE + "-new")}
    assert await resolver.resolve(ALIAS, WORKFLOW) == VALUE + "-new"
    assert mock.paths().count(inf.LOGIN) == 1
    mock.read = (
        200,
        {"secret": dict(SECRET, secretKey="SSH", secretValue="multi\nline\n")},
    )
    assert await resolver.resolve("shared", SHARED) == "multi\nline\n"
    captured = capsys.readouterr()
    assert all(
        v not in caplog.text + captured.out + captured.err + repr(resolver._token)
        for v in SENSITIVE
    )


async def test_authorize_before_login(vault):
    mock, resolver = vault
    for alias, target in [
        ("other", GIT),
        ("runner", WORKFLOW),
        (ALIAS, PROVIDER),
        ("runner", replace(PROVIDER, profile="paid")),
        ("runner", replace(PROVIDER, adapter="daytona")),
        ("token", replace(GIT, url=ORIGIN.upper())),
        ("token", replace(GIT, repo="other")),
        ("token", replace(GIT, kind="shared_git")),
        ("shared", replace(SHARED, credential_type="token")),
        ("shared", replace(SHARED, url=ORIGIN)),
        (ALIAS, replace(WORKFLOW, name="OTHER")),
        (ALIAS, replace(WORKFLOW, repo="other")),
        (ALIAS, replace(WORKFLOW, url="https://else.example/dev/docs.git")),
    ]:
        with pytest.raises(inf.Unavailable):
            await resolver.resolve(alias, target)
    with pytest.raises(inf.Unavailable):
        await inf.Resolver(None).resolve(ALIAS, WORKFLOW)
    assert not mock.calls


async def test_login_expiry_and_concurrent_refresh(vault):
    mock, resolver = vault
    mock.login = 200, dict(AUTH, expiresIn=86400)
    assert await resolver.resolve(ALIAS, WORKFLOW) == VALUE
    assert resolver._token.expires <= time.monotonic() + 300
    resolver._token = replace(resolver._token, expires=time.monotonic() - 1)
    resolver.config.client_secret_file.write_text(BOOTSTRAP + "-rotated")
    mock.login = 200, dict(AUTH, accessToken=BEARER + "-new", expiresIn=50)
    await asyncio.gather(*(resolver.resolve(ALIAS, WORKFLOW) for _ in range(4)))
    assert mock.paths().count(inf.LOGIN) == 2
    assert json.loads(mock.calls[2][-1])["clientSecret"] == BOOTSTRAP + "-rotated"
    assert all(
        row[3]["Authorization"] == "Bearer " + BEARER + "-new" for row in mock.calls[3:]
    )
    assert resolver._token.expires <= time.monotonic() + 45


async def test_auth_failure_one_reauthentication_and_recovery(vault):
    mock, resolver = vault
    mock.reject = 1
    assert await resolver.resolve(ALIAS, WORKFLOW) == VALUE
    assert mock.paths().count(inf.LOGIN) == 2
    mock.reject = 2
    with pytest.raises(inf.Unavailable):
        await resolver.resolve(ALIAS, WORKFLOW)
    assert mock.paths().count(inf.LOGIN) == 3 and resolver._token is None
    assert await resolver.resolve(ALIAS, WORKFLOW) == VALUE
    assert mock.paths().count(inf.LOGIN) == 4


async def test_concurrent_rejections_share_login(vault):
    mock, resolver = vault
    mock.login = 403, {}
    mock.gate.clear()
    readers = asyncio.gather(
        *(resolver.resolve(ALIAS, WORKFLOW) for _ in range(6)), return_exceptions=True
    )
    assert await asyncio.to_thread(mock.started.wait, 3)
    mock.gate.set()
    results = await readers
    assert all(isinstance(r, inf.Unavailable) for r in results)
    assert mock.paths() == [inf.LOGIN]
    mock.login = 200, AUTH
    assert await resolver.resolve(ALIAS, WORKFLOW) == VALUE


@pytest.mark.parametrize("endpoint", ["login", "read"])
@pytest.mark.parametrize("status", [301, 302, 307, 308, 403, 404, 429, 500])
async def test_no_redirect_retry_or_leak(vault, caplog, endpoint, status):
    mock, resolver = vault
    setattr(mock, endpoint, (status, {"message": VALUE}))
    with pytest.raises(inf.Unavailable) as error:
        await resolver.resolve(ALIAS, WORKFLOW)
    assert error.value.__context__ is None
    assert all(v not in caplog.text + str(error.value) for v in SENSITIVE)
    assert len(mock.calls) == (1 if endpoint == "login" else 2)


@pytest.mark.parametrize(
    "fields",
    [
        {"tokenType": "basic"},
        {"accessToken": ""},
        {"accessToken": "token\nother"},
        {"expiresIn": True},
        {"expiresIn": 0},
        {"expiresIn": "100"},
    ],
)
async def test_bad_login_ends_before_read(vault, fields):
    mock, resolver = vault
    mock.login = 200, dict(AUTH, **fields)
    with pytest.raises(inf.Unavailable):
        await resolver.resolve(ALIAS, WORKFLOW)
    assert mock.paths() == [inf.LOGIN]


@pytest.mark.parametrize(
    "wrong",
    [
        {"workspace": "other"},
        {"environment": "prod"},
        {"secretPath": "/ci"},
        {"secretKey": "OTHER"},
        {"type": "personal"},
        {"secretValueHidden": True},
        {"secretValueHidden": "false"},
        {"secretValue": None},
        {"secretValue": ""},
        {"secretValue": "  "},
        {"secretValue": "a\0b"},
        {"secretValue": 123},
    ],
)
async def test_scope_and_visibility_are_checked_after_each_rotation(vault, wrong):
    mock, resolver = vault
    assert await resolver.resolve(ALIAS, WORKFLOW) == VALUE
    mock.read = 200, {"secret": dict(SECRET, **wrong)}
    with pytest.raises(inf.Unavailable):
        await resolver.resolve(ALIAS, WORKFLOW)
    assert len(mock.calls) == 3


async def test_missing_mount_malformed_json_and_untrusted_tls(vault, caplog):
    mock, resolver = vault
    with pytest.raises(inf.Unavailable):
        await inf.Resolver(replace(resolver.config, ca_file=None)).resolve(
            ALIAS, WORKFLOW
        )
    resolver.config.client_secret_file.unlink()
    with pytest.raises(inf.Unavailable):
        await resolver.resolve(ALIAS, WORKFLOW)
    assert not mock.calls
    resolver.config.client_secret_file.write_text(BOOTSTRAP)
    for data in [
        b"private",
        b'{"a":1,"a":2}',
        b"x" * (inf.MAX_BODY + 1),
        {"secret": {}},
        {"secret": dict(SECRET, secretValue="x" * (inf.MAX_VALUE + 1))},
    ]:
        mock.read = 200, data
        with pytest.raises(inf.Unavailable):
            await resolver.resolve(ALIAS, WORKFLOW)
    assert all(v not in caplog.text for v in SENSITIVE)


async def test_cancellation_and_timeout_are_bounded(vault, monkeypatch):
    mock, resolver = vault
    mock.gate.clear()
    monkeypatch.setattr(inf, "_LOOKUP_TIMEOUT", 0.04)
    with pytest.raises(inf.Unavailable):
        await resolver.resolve(ALIAS, WORKFLOW)
    assert await asyncio.to_thread(mock.started.wait, 3)
    monkeypatch.setattr(inf, "_LOOKUP_TIMEOUT", 3)
    pending = asyncio.create_task(resolver.resolve(ALIAS, WORKFLOW))
    await asyncio.sleep(0)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert mock.paths() == [inf.LOGIN]
    mock.gate.set()
    assert await resolver.resolve(ALIAS, WORKFLOW) == VALUE
    assert mock.paths() == [inf.LOGIN, "/api/v4/secrets/TEST_SECRET"]


def test_ipv6_defaults_to_https_port(tmp_path, monkeypatch):
    cfg = configure(tmp_path, dict(metadata(tmp_path), origin="https://[fd00::abcd]"))
    addresses = []

    def probe(connection):
        addresses.append((connection.host, connection.port))
        raise OSError

    cfg.client_secret_file.write_text(BOOTSTRAP)
    monkeypatch.setattr(inf.http.client.HTTPSConnection, "connect", probe)
    with pytest.raises(OSError):
        inf._request(cfg, inf.LOGIN)
    assert addresses == [("fd00::abcd", 443)]


async def test_trickling_http_response_releases_all_pending_slots(vault, monkeypatch):
    mock, resolver = vault
    assert await resolver.resolve(ALIAS, WORKFLOW) == VALUE
    mock.slow_response.set()
    monkeypatch.setattr(inf, "_RESPONSE_TIMEOUT", 0.2)
    async with asyncio.timeout(4):
        responses = await asyncio.gather(
            *(resolver.resolve(ALIAS, WORKFLOW) for _ in range(4)), return_exceptions=True
        )
        assert all(isinstance(item, inf.Unavailable) for item in responses)
        assert resolver._slots._value == 8
    mock.slow_response.clear()
    monkeypatch.setattr(inf, "_RESPONSE_TIMEOUT", 8)
    assert await resolver.resolve(ALIAS, WORKFLOW) == VALUE
