"""InstaBox v1 adapter tests. Only the HTTP transport is replaced."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest

from act_ci import cli
from act_ci import instabox_provider as ib
from act_ci.overflow import BootFailed, NotProvisioned, build_providers
from act_ci.overflow_budget import (
    SETUP_SECONDS,
    AdmissionContext,
    budget_snapshot,
    get_run_lease_summary,
    idle_overflow_slots,
    quote_timeout,
)
from act_ci.overflow_config import Overflow, OverflowProfile
from act_ci.remote_act import act_argv
from tests.overflow_contract import ProviderContract
from tests.test_overflow_worker_multi import (
    FIXED_MID_MONTH,
    _enqueue,
    _FakeClock,
    _make_multi_setup,
    _two_profile_config,
)

KEY = "ibk_synthetic_test_credential"
BOX = "m_" + "a" * 26
OTHER = "m_" + "b" * 26
START = "op_" + "c" * 26
DELETE = "op_" + "d" * 26
LABELS = {"konro": "owner", "run": "run"}


def profile(**changes):
    return OverflowProfile(
        **dict(
            {"id": "free", "adapter": "instabox", "api_key": KEY, "repos": ("demo",)},
            **changes,
        )
    )


def failure(status, code, **fields):
    return httpx.Response(status, json={"error": {"code": code, "message": KEY, **fields}})


def command_result(stdout="", **flags):
    body = {"stdout": stdout, "stderr": "", "exitCode": 0, "timedOut": False, "truncated": False}
    return httpx.Response(200, json={**body, **flags})


class Cloud:
    def __init__(self):
        self.keys = {KEY}
        self.org = {"id": "org_free", "tier": "free"}
        self.orgs = None
        self.usage = {"org": self.org.copy(), "machines": 0}
        self.box = None
        self.requests = []
        self.creation = None
        self.deletion = None
        self.uploaded = None
        self.commands = []
        self.socket_info = "991:660\n"
        self.outputs = [b"test", 1]
        self.on_create = None
        self.on_delete = None
        self.exec_handler = None
        self.refusal = None
        self.delete_error = None
        self.boot_error = False
        self.lose_create = False
        self.lose_job = False
        self.bad_receipt = False
        self.operation_error = False
        self.pages = None

    def operation(self, action, state):
        return {
            "id": START if action == "create" else DELETE,
            "machineId": BOX,
            "type": action,
            "state": state,
        }

    def __call__(self, req: httpx.Request) -> httpx.Response:
        self.requests.append(req)
        assert req.url.host == "api.instabox.sh" and req.url.scheme == "https"
        assert req.headers["Authorization"] in {f"Bearer {key}" for key in self.keys}
        assert all(key not in str(req.url) and key.encode() not in req.content for key in self.keys)
        path = req.url.path.removeprefix("/v1/")
        if req.method == "GET":
            if path == "orgs":
                orgs = [self.org] if self.orgs is None else self.orgs
                return httpx.Response(200, json={"orgs": orgs})
            if path == "usage":
                if isinstance(self.usage, httpx.TransportError):
                    raise self.usage
                if isinstance(self.usage, httpx.Response):
                    return self.usage
                return httpx.Response(200, json=self.usage)
            if path == "machines":
                if self.pages is not None:
                    return self.pages.pop(0)
                foreign = {"id": OTHER, "name": "dev", "metadata": {"konro": "elsewhere"}}
                items = [foreign] + ([self.box] if self.box else [])
                return httpx.Response(200, json={"machines": items, "nextCursor": None})
            if path == f"machines/{BOX}":
                if self.box is None:
                    return failure(404, "not_found")
                return httpx.Response(200, json=self.box)
            if path in (f"operations/{START}", f"operations/{DELETE}"):
                assert req.url.params["wait"] == "10s"
                action = "create" if path.endswith(START) else "delete"
                if action == "delete" and not self.operation_error:
                    self.box = None
                op = self.operation(action, "failed" if self.operation_error else "succeeded")
                return httpx.Response(200, json=op)
        if path == "machines" and req.method == "POST":
            assert req.headers["Idempotency-Key"]
            if self.on_create:
                self.on_create()
            self.creation = json.loads(req.content)
            if self.refusal is not None:
                return self.refusal
            body = self.creation
            self.box = {
                "id": BOX,
                "metadata": body["metadata"],
                "name": body["name"],
                "orgId": body["orgId"],
                "free": True,
                "vault": body["vault"],
                "template": {"id": body["templateId"]},
                "spec": {"vcpus": body["vcpus"], "memMiB": body["memMiB"]},
                "state": "running",
                "runtime": {"ready": True},
                "deleteAt": "2027-01-01T10:00:00Z",
            }
            if self.lose_create:
                raise httpx.ReadTimeout("Lost response")
            return httpx.Response(
                202, json=self.operation("create", "failed" if self.boot_error else "queued")
            )
        if path == f"machines/{BOX}/files" and req.method == "PUT":
            self.uploaded = req.content
            assert req.url.params["mode"] == "0600"
            assert int(req.headers["Content-Length"]) == len(req.content)
            return httpx.Response(
                201,
                json={
                    "path": req.url.params["path"],
                    "size": len(req.content),
                    "sha256": "bad"
                    if self.bad_receipt
                    else hashlib.sha256(req.content).hexdigest(),
                },
            )
        if path == f"machines/{BOX}/exec" and req.method == "POST":
            body = json.loads(req.content)
            assert body["noHistory"] is True and "cmd" not in body
            args = body["argv"]
            assert args[:2] == ["sudo", "-n"]
            self.commands.append(args)
            if self.exec_handler is not None:
                override = self.exec_handler(req, body, args)
                if override is not None:
                    return override
            output = ""
            if args[:4] == ["sudo", "-n", "sh", "-ec"] and "docker info" in args[4]:
                assert "stat -Lc '%g:%a' /var/run/docker.sock" in args[4]
                output = self.socket_info
            elif ib._START_JOB in args:
                if self.lose_job:
                    raise httpx.ReadTimeout("Lost execution")
                output = "823\n"
            elif ib._READ_JOB in args:
                piece = self.outputs.pop(0)
                if isinstance(piece, httpx.TransportError):
                    raise piece
                if isinstance(piece, httpx.Response):
                    return piece
                if isinstance(piece, int):
                    output = json.dumps([piece, ""])
                else:
                    output = json.dumps([None, base64.b64encode(piece).decode("ascii")])
            return command_result(output)
        if path == f"machines/{BOX}" and req.method == "DELETE":
            assert req.headers["Idempotency-Key"] and req.headers["X-Confirm-Delete"] == BOX
            self.deletion = req
            if self.on_delete:
                self.on_delete()
            if self.delete_error is not None:
                return self.delete_error
            return httpx.Response(202, json=self.operation("delete", "running"))
        raise AssertionError("Unexpected InstaBox API request")


@pytest.fixture
def cloud(monkeypatch):
    monkeypatch.setattr(ib.platform, "machine", lambda: "x86_64")
    return Cloud()


@pytest.fixture
async def ready_provider(cloud):
    provider = ib.InstaBoxProvider(profile(), transport=httpx.MockTransport(cloud))
    try:
        yield provider
    finally:
        await provider.close()


class TestInstaBox(ProviderContract):
    @pytest.fixture
    def rejected_provider(self, request, ready_provider, cloud):
        status, code = {
            "refused_key": (401, "invalid_key"),
            "no_capacity": (503, "no_capacity"),
            "rate_limit": (429, "rate_limited"),
        }[request.param]
        cloud.refusal = failure(status, code)
        return ready_provider


async def test_free_only_lifetime_vault_and_stream(ready_provider, cloud, tmp_path):
    begin = Mock(return_value=1870)
    cloud.on_create = lambda: begin.assert_called_once_with()
    machine = await ready_provider.create(LABELS, begin)
    assert [r.url.path for r in cloud.requests] == ["/v1/usage", "/v1/orgs", "/v1/machines"]
    body = cloud.creation
    assert body == {
        "orgId": "org_free",
        "templateId": "agent-browser",
        "vcpus": 4,
        "memMiB": 8192,
        "deleteAfterSeconds": 1870,
        "vault": False,
        "secrets": [],
        "failFast": True,
        "metadata": LABELS,
        "name": ib._name("owner", "run"),
    }
    await machine.wait_ready()
    bundle = tmp_path / "bundle"
    payload = bytes(range(256)) * 3000
    bundle.write_bytes(payload)
    await machine.prepare(bundle)
    assert cloud.uploaded == payload
    cloud.outputs = [b"", b"\xf0\x9f", b"\x8d\xa2\n", 9]
    argv = ["act", "--job", "with spaces", "$(false)"]
    assert [v async for v in machine.execute(argv)] == [b"\xf0\x9f", b"\x8d\xa2\n", 9]
    starts = [c for c in cloud.commands if ib._START_JOB in c]
    assert len(starts) == 1 and starts[0][-len(argv) :] == argv
    assert [c[-1] for c in cloud.commands if ib._READ_JOB in c] == ["0", "0", "2", "5"]
    assert "env" in starts[0] and "-i" in starts[0] and KEY not in str(cloud.commands)
    await ready_provider.delete(BOX)
    assert cloud.box is None and cloud.deletion


@pytest.mark.parametrize(
    "info, socket, extra",
    [
        ("991:660\n", "unix:///var/run/docker.sock", " --group-add=991"),
        ("1777:660", "unix:///var/run/docker.sock", " --group-add=1777"),
        ("2147483647:660", "unix:///var/run/docker.sock", " --group-add=2147483647"),
        ("991:660\n", "-", ""),
        ("0:660\n", "unix:///var/run/docker.sock", ""),
        ("991:666\n", "unix:///var/run/docker.sock", ""),
        ("991:600\n", "unix:///var/run/docker.sock", ""),
    ],
)
async def test_guest_socket_group_only_for_docker_enabled_jobs(
    ready_provider, cloud, info, socket, extra
):
    cloud.socket_info = info
    machine = await ready_provider.create(LABELS, lambda: 1800)
    await machine.wait_ready()
    options = "-v /tmp:/tmp --network=host"
    argv = ["act", "--container-daemon-socket", socket]
    if socket == "-":
        argv.extend(["--container-options-policy", "restrict"])
    else:
        argv.extend(["--container-options", options])
    argv.extend(["-W", "workflow with spaces.yml"])
    original = argv.copy()
    cloud.outputs = [0]
    assert [v async for v in machine.execute(argv)] == [0]
    (start,) = [cmd for cmd in cloud.commands if ib._START_JOB in cmd]
    assert argv == original
    assert start[-len(argv) :] == [arg + extra if arg == options else arg for arg in original]


@pytest.mark.parametrize(
    "info", ["", "999:660 --privileged", "0:888", "2147483648:660", "4294967295:660"]
)
async def test_invalid_socket_info_stops_before_checkout(ready_provider, cloud, info):
    cloud.socket_info = info
    machine = await ready_provider.create(LABELS, lambda: 1800)
    with pytest.raises(BootFailed):
        await machine.wait_ready()
    assert cloud.uploaded is None


async def test_bad_socket_info_requeues_locally_and_deletes_machine(
    test_settings, tmp_path, cloud, ready_provider
):
    state, providers = _make_multi_setup(test_settings, tmp_path, mixed())
    state.worker.pool.providers["free"] = ready_provider
    cloud.socket_info = "999:660 --privileged"
    run = _enqueue(state)
    claim = state.worker._claim_next([])
    assert claim is not None and claim["overflow_profile_id"] == "free"
    await state.worker.execute_claimed_run(claim)
    assert state.db.get_run(run)["status"] == "queued"
    assert cloud.box is None and cloud.deletion is not None
    assert cloud.uploaded is None and providers["backup"].create_calls == 0


@pytest.mark.parametrize("arch", ["aarch64", "arm64"])
async def test_arm_server_uploads_pinned_amd64_act_before_checkout(
    arch, ready_provider, cloud, monkeypatch, tmp_path
):
    archive = tmp_path / "act-linux-amd64.tar.gz"
    archive.write_bytes(b"pinned x86 executable")
    bundle = tmp_path / "bundle"
    bundle.write_bytes(b"arm checkout")
    monkeypatch.setattr(ib.platform, "machine", lambda: arch)
    monkeypatch.setattr(ib, "_AMD64_ARCHIVE", archive)
    machine = await ready_provider.create(LABELS, lambda: 300)
    await machine.wait_ready()
    await machine.prepare(bundle)
    uploads = [r for r in cloud.requests if r.method == "PUT"]
    assert [(r.url.params["path"], r.content) for r in uploads] == [
        (ib._GUEST_ARCHIVE, archive.read_bytes()),
        (ib._BUNDLE, bundle.read_bytes()),
    ]
    command = cloud.commands[-1][-1]
    assert command.index(ib._BUNDLE) < command.index(ib._GUEST_ARCHIVE) < command.index("./act")
    assert f"tar xzf {ib._GUEST_ARCHIVE} act && rm {ib._GUEST_ARCHIVE}" in command


@pytest.mark.parametrize("arch", ["arm64", "riscv64"])
async def test_missing_compatible_act_skips_before_request(
    arch, ready_provider, cloud, monkeypatch, tmp_path
):
    monkeypatch.setattr(ib.platform, "machine", lambda: arch)
    monkeypatch.setattr(ib, "_AMD64_ARCHIVE", tmp_path / "missing")
    begin = Mock()
    with pytest.raises(NotProvisioned):
        await ready_provider.create(LABELS, begin)
    assert not cloud.requests
    begin.assert_not_called()


async def test_opt_out_during_arm_setup_prevents_checkout_upload(
    test_settings, tmp_path, cloud, ready_provider, monkeypatch
):
    state, providers = _make_multi_setup(test_settings, tmp_path, mixed())
    state.worker.pool.providers["free"] = ready_provider
    archive = tmp_path / "act.tar.gz"
    archive.write_bytes(b"public binary")
    monkeypatch.setattr(ib.platform, "machine", lambda: "arm64")
    monkeypatch.setattr(ib, "_AMD64_ARCHIVE", archive)
    upload = ib.InstaBoxMachine._upload

    async def revoke(machine, source, destination):
        await upload(machine, source, destination)
        with state.db.connection(write=True) as conn:
            conn.execute("UPDATE repos SET allow_overflow = 0")

    monkeypatch.setattr(ib.InstaBoxMachine, "_upload", revoke)
    run = _enqueue(state)
    await state.worker.execute_claimed_run(state.worker._claim_next([]))
    assert state.db.get_run(run)["status"] == "queued"
    assert cloud.uploaded == b"public binary" and cloud.box is None
    assert providers["backup"].create_calls == 0


@pytest.mark.parametrize(
    "reason",
    [
        "paid",
        "changed",
        "unknown",
        "occupied",
        "missing_card",
        "disabled",
        "mismatch",
        "no_usage",
        "no_count",
    ],
)
async def test_no_create_unless_free_and_vacant(ready_provider, cloud, reason):
    if reason == "paid":
        cloud.org["tier"] = "pro"
    if reason == "changed":
        cloud.usage["org"]["tier"] = "team"
    if reason == "unknown":
        del cloud.org["tier"]
    if reason == "occupied":
        cloud.usage["machines"] = 1
    if reason == "missing_card":
        cloud.org["cardRequired"] = True
    if reason == "disabled":
        cloud.org["disabledAt"] = "now"
    if reason == "mismatch":
        cloud.usage["org"]["id"] = "other"
    if reason == "no_usage":
        del cloud.usage["org"]
    if reason == "no_count":
        cloud.usage["machines"] = False
    begin = Mock()
    with pytest.raises(NotProvisioned):
        await ready_provider.create(LABELS, begin)
    begin.assert_not_called()
    assert cloud.requests and all(r.method == "GET" for r in cloud.requests)


@pytest.mark.parametrize("paid_first", [False, True])
async def test_multi_org_uses_only_key_workspace(ready_provider, cloud, paid_first):
    orgs = [cloud.org, {"id": "org_paid", "tier": "pro"}]
    cloud.orgs = orgs[::-1] if paid_first else orgs
    await ready_provider.create(LABELS, lambda: 400)
    assert cloud.creation["orgId"] == cloud.usage["org"]["id"] == "org_free"


@pytest.mark.parametrize("case", ["paid", "changed", "card", "occupied", "duplicate", "malformed"])
async def test_multi_org_never_switches_workspace(ready_provider, cloud, case):
    cloud.orgs = [cloud.org, {"id": "org_unused", "tier": "free"}]
    if case == "paid":
        cloud.usage["org"]["tier"] = "pro"
    elif case == "changed":
        cloud.org["tier"] = "pro"
    elif case == "card":
        cloud.org["cardRequired"] = True
    elif case == "occupied":
        cloud.usage["machines"] = 1
    elif case == "duplicate":
        cloud.orgs.append(cloud.org.copy())
    else:
        cloud.orgs.append("malformed")
    begin = Mock()
    with pytest.raises(NotProvisioned):
        await ready_provider.create(LABELS, begin)
    begin.assert_not_called()
    assert cloud.requests and all(r.method == "GET" for r in cloud.requests)


@pytest.mark.parametrize(
    ("status", "code"),
    [
        (400, "bad_request"),
        (401, "unauthenticated"),
        (402, "credit_exhausted"),
        (402, "spend_limit_reached"),
        (402, "payment_failed"),
        (403, "template_job_only"),
        (403, "template_limit"),
        (503, "kernel_unavailable"),
        (503, "template_unavailable"),
    ],
)
async def test_documented_refusals_raise_not_provisioned(ready_provider, cloud, status, code):
    cloud.refusal = failure(status, code)
    with pytest.raises(NotProvisioned) as err:
        await ready_provider.create(LABELS, lambda: 400)
    assert KEY not in str(err.value)
    assert [r.method for r in cloud.requests] == ["GET", "GET", "POST"]


@pytest.mark.parametrize(
    "response",
    [
        failure(503, "host_unavailable"),
        failure(503, "service_unavailable"),
        failure(503, "kernel_unavailable", operationId=START),
        failure(503, "template_unavailable", operationId=START),
        httpx.Response(
            503,
            json={
                "operationId": START,
                "error": {"code": "kernel_unavailable", "message": KEY},
            },
        ),
        failure(500, "no_capacity"),
        failure(409, "operation_conflict"),
        failure(409, "idempotency_conflict"),
        failure(429, "quota_exceeded", operationId=START),
        failure(402, "credit_exhausted", operationId=START),
        failure(400, "bad_request", machineId=BOX),
        httpx.Response(
            402, json={"machineId": BOX, "error": {"code": "credit_exhausted", "message": KEY}}
        ),
        failure(400, "invalid_request"),
        failure(400, "invalid_metadata"),
        failure(402, "spend_cap_reached"),
        httpx.Response(202, json={"state": "queued", "id": START}),
        httpx.Response(502, text="gateway"),
        httpx.Response(307, headers={"Location": "https://other.invalid"}),
    ],
)
async def test_ambiguous_request_never_allows_reassignment(ready_provider, cloud, response):
    cloud.refusal = response
    begin = Mock(return_value=400)
    with pytest.raises(RuntimeError) as err:
        await ready_provider.create(LABELS, begin)
    assert KEY not in str(err.value)
    begin.assert_called_once_with()
    assert len(cloud.requests) == 3 and cloud.requests[-1].method == "POST"


@pytest.mark.parametrize(
    "change",
    [
        {"free": False},
        {"vault": True},
        {"deleteAt": None},
        {"orgId": "elsewhere"},
        {"name": "someones-fork"},
        {"metadata": {"konro": "different", "run": "run"}},
        {"spec": {"vcpus": 2, "memMiB": 4096}},
        {"template": {"id": "foreign"}},
        {"runtime": {"ready": False}},
    ],
)
async def test_check_guest_before_upload(ready_provider, cloud, change):
    machine = await ready_provider.create(LABELS, lambda: 400)
    cloud.box.update(change)
    with pytest.raises(BootFailed):
        await machine.wait_ready()
    assert cloud.uploaded is None and not cloud.commands


async def test_launch_error_returns_id_for_deletion(ready_provider, cloud):
    cloud.boot_error = True
    with pytest.raises(BootFailed) as err:
        await ready_provider.create(LABELS, lambda: 400)
    assert err.value.machine_id == BOX
    await ready_provider.delete(BOX)
    assert not cloud.box


async def test_no_execute_on_bad_upload(ready_provider, cloud, tmp_path):
    machine = await ready_provider.create(LABELS, lambda: 400)
    await machine.wait_ready()
    path = tmp_path / "archive"
    path.write_bytes(b"fixture")
    cloud.bad_receipt = True
    with pytest.raises(RuntimeError):
        await machine.prepare(path)
    assert len(cloud.commands) == 1


async def test_restart_pagination_and_foreign_fork(ready_provider, cloud):
    await ready_provider.create(LABELS, lambda: 400)
    restarted = ib.InstaBoxProvider(profile(), transport=httpx.MockTransport(cloud))
    try:
        clone = dict(cloud.box, id=OTHER, name="accidental-fork")
        cloud.pages = [
            httpx.Response(200, json={"machines": [clone], "nextCursor": "page2"}),
            httpx.Response(200, json={"machines": [cloud.box], "nextCursor": None}),
        ]
        assert [x async for x in restarted.machines("owner")] == [(BOX, "run")]
        assert cloud.requests[-1].url.params["cursor"] == "page2"
        cloud.box["name"] = "user-machine"
        with pytest.raises(RuntimeError):
            await restarted.delete(BOX)
        assert not cloud.deletion
    finally:
        await restarted.close()


@pytest.mark.parametrize(
    "page",
    [
        httpx.Response(503),
        httpx.Response(200, json={"machines": []}),
        httpx.Response(
            200,
            json={
                "machines": [{"id": BOX, "metadata": {"konro": "owner"}, "name": "konro"}],
                "nextCursor": None,
            },
        ),
        httpx.Response(200, json={"machines": [], "nextCursor": "same"}),
    ],
)
async def test_incomplete_listing_is_an_error(ready_provider, cloud, page):
    cloud.pages = [httpx.Response(200, json={"machines": [], "nextCursor": "same"}), page]
    with pytest.raises(RuntimeError):
        _ = [x async for x in ready_provider.machines("owner")]


async def test_delete_waits_for_confirmed_success(ready_provider, cloud):
    await ready_provider.create(LABELS, lambda: 400)
    cloud.operation_error = True
    with pytest.raises(RuntimeError):
        await ready_provider.delete(BOX)
    assert cloud.box is not None
    cloud.operation_error = False
    cloud.delete_error = failure(409, "operation_conflict")
    with pytest.raises(RuntimeError):
        await ready_provider.delete(BOX)
    cloud.delete_error = None
    await ready_provider.delete(BOX)
    await ready_provider.delete(BOX)
    assert cloud.box is None


@pytest.mark.parametrize("prefix", ["KONRO_", "ACT_CI_"])
async def test_single_free_config_and_factory(monkeypatch, prefix):
    monkeypatch.setenv(prefix + "OVERFLOW_PROVIDER", "instabox")
    monkeypatch.setenv(prefix + "OVERFLOW_API_KEY", KEY)
    monkeypatch.setenv(prefix + "OVERFLOW_MAX_USD", "1")
    cfg = Overflow.from_env()
    assert cfg is not None and not cfg.is_multi_profile and cfg.slot_limit == 1
    (item,) = cfg.effective_profiles
    assert (item.adapter, item.id, item.cpus, item.ram_mb) == ("instabox", "instabox", 4, 8192)
    assert item.max_machines == 1 and item.max_hours == 100 and cfg.after_seconds == 120
    assert item.has_quote and item.usd_per_hour_micros == item.usd_per_start_micros == 0
    assert KEY not in repr(cfg) and KEY not in repr(item)
    clients = await build_providers(cfg)
    assert isinstance(clients["instabox"], ib.InstaBoxProvider)
    await clients["instabox"].close()


@pytest.mark.parametrize("second_key", [KEY, "ibk_synthetic_second_key"])
async def test_two_profiles_sharing_free_workspace_cannot_race_for_vacancy(cloud, second_key):
    submitting = asyncio.Event()
    accepted = asyncio.Event()
    creates = []
    cloud.keys.add(second_key)

    async def transport(req):
        if req.method == "POST":
            creates.append(req.url.path)
            submitting.set()
            await accepted.wait()
            cloud.usage["machines"] = 1
        return cloud(req)

    profiles = (profile(), profile(id="alias", api_key=second_key))
    clients = await build_providers(
        Overflow.from_profiles(profiles),
        factory=lambda config: ib.InstaBoxProvider(
            config, transport=httpx.MockTransport(transport)
        ),
    )
    try:
        async with asyncio.timeout(5):
            first = asyncio.create_task(clients["free"].create(LABELS, lambda: 300))
            await submitting.wait()
            begin = Mock(return_value=300)
            other = {"konro": "alias-owner", "run": "second"}
            second = asyncio.create_task(clients["alias"].create(other, begin))
            await asyncio.sleep(0)
            accepted.set()
            assert (await first).id == BOX
            with pytest.raises(NotProvisioned):
                await second
            begin.assert_not_called()
            assert creates == ["/v1/machines"]
    finally:
        accepted.set()
        for client in clients.values():
            await client.close()


async def test_distinct_workspaces_boot_concurrently_with_shared_gate(cloud):
    second_key, second_cloud = "ibk_synthetic_second_key", Cloud()
    second_cloud.keys = {second_key}
    second_cloud.org["id"] = second_cloud.usage["org"]["id"] = "org_second"
    clouds = {f"Bearer {KEY}": cloud, f"Bearer {second_key}": second_cloud}
    booting, release_boot = asyncio.Event(), asyncio.Event()

    async def transport(req: httpx.Request) -> httpx.Response:
        auth = req.headers["Authorization"]
        if req.url.path == f"/v1/operations/{START}" and auth == f"Bearer {KEY}":
            booting.set()
            await release_boot.wait()
        return clouds[auth](req)

    clients = await build_providers(
        Overflow.from_profiles((profile(), profile(id="second", api_key=second_key))),
        factory=lambda config: ib.InstaBoxProvider(
            config, transport=httpx.MockTransport(transport)
        ),
    )
    assert clients["free"].admission_gate is clients["second"].admission_gate
    try:
        async with asyncio.timeout(5):
            first = await clients["free"].create(LABELS, lambda: 300)
            boot = asyncio.create_task(first.wait_ready())
            await booting.wait()
            second = await clients["second"].create({"konro": "other", "run": "two"}, lambda: 300)
            await second.wait_ready()
            assert not boot.done() and second_cloud.creation["orgId"] == "org_second"
            release_boot.set()
            await boot
    finally:
        release_boot.set()
        for client in clients.values():
            await client.close()


def test_ordered_profile_config_and_quote(monkeypatch):
    entries = [
        {
            "id": "free",
            "adapter": "instabox",
            "repos": ["demo"],
            "cpus": 4,
            "ram_mb": 8192,
            "usd_per_hour": "0.00",
        },
        {
            "id": "backup",
            "adapter": "daytona",
            "repos": ["demo"],
            "cpus": 4,
            "ram_mb": 8192,
            "usd_per_hour": "0.40",
        },
    ]
    monkeypatch.setenv("KONRO_OVERFLOW_PROVIDERS", json.dumps(entries))
    monkeypatch.setenv("KONRO_OVERFLOW_API_KEYS", json.dumps({"free": KEY, "backup": "test-key"}))
    monkeypatch.setenv("KONRO_OVERFLOW_MAX_USD", "1")
    cfg = Overflow.from_env()
    assert cfg is not None and cfg.slot_limit == 2
    free, paid = cfg.effective_profiles
    assert free.max_machines == 1 and not free.allows_repo("untrusted")
    assert quote_timeout(free, FIXED_MID_MONTH, 720).total_usd_micros == 0
    assert quote_timeout(paid, FIXED_MID_MONTH, 720).total_usd_micros == 100_000
    assert KEY not in repr(cfg)


@pytest.mark.parametrize(
    "change",
    [
        {"max_machines": 2},
        {"usd_per_hour_micros": 1},
        {"usd_per_start_micros": 1},
        {"cpus": 2},
        {"ram_mb": 4096},
        {"id": "daytona"},
        {"image": "snapshot"},
        {"adapter": "daytona"},
        {"api_key": "wrong-provider-key"},
        {"api_key": "ibk_"},
        {"api_key": KEY + "\nmarker"},
    ],
)
def test_bad_free_config_never_echoes_credentials(change):
    with pytest.raises(ValueError) as err:
        profile(**change)
    assert KEY not in str(err.value)
    assert "wrong-provider-key" not in str(err.value)


def test_zero_caps_preserve_pause_semantics(monkeypatch):
    monkeypatch.setenv("KONRO_OVERFLOW_PROVIDER", "instabox")
    monkeypatch.setenv("KONRO_OVERFLOW_API_KEY", KEY)
    monkeypatch.setenv("KONRO_OVERFLOW_MAX_MACHINES", "0")
    assert Overflow.from_env().slot_limit == 0


def mixed(cfg=None, *, cap=500_000):
    if cfg is None:
        cfg = profile()
    return Overflow.from_profiles(
        (cfg, _two_profile_config().profiles[1]), after_seconds=0, max_usd_micros=cap
    )


async def test_worker_free_lease_uses_time_but_no_dollars(
    test_settings, tmp_path, monkeypatch, cloud, ready_provider, caplog
):
    clock = _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = mixed(cap=100_000)
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    worker = state.worker
    worker.pool.providers["free"] = ready_provider
    cloud.outputs = [b"Log sam", b"ple-secret\n", 0]
    run = _enqueue(state)
    claim = worker._claim_next([])
    assert claim["overflow_profile_id"] == "free"
    with state.db.connection() as conn:
        snap = budget_snapshot(conn, cfg, clock.dt)
        assert snap.usd.held == 0 and snap.has_active_hold and snap.unknown_cost_leases == 0
        assert snap.hours.held == 900_000_000 and snap.profiles[0].available_machines == 0
    cloud.on_delete = lambda: clock.advance(180)
    await worker.execute_claimed_run(claim)
    assert state.db.get_run(run)["status"] == "passed"
    assert cloud.box is None and providers["backup"].create_calls == 0
    with state.db.connection() as conn:
        summary = get_run_lease_summary(conn, run)
        assert summary.state == "settled" and summary.estimated_usd_micros == 0
        assert not summary.cost_unknown and summary.minutes == 3
        snap = budget_snapshot(conn, cfg, clock.dt)
        assert snap.usd.total == 0 and snap.usd.remaining == 100_000
        assert snap.hours.settled == 180_000_000 and not snap.has_active_hold
    logs = "".join(step["log_text"] for step in state.db.list_run_steps(run))
    assert "sample-secret" not in logs and "Log " in logs
    assert KEY not in logs + caplog.text + str(cloud.commands)


async def test_single_mode_worker_claims_runs_and_settles_as_instabox(
    test_settings, tmp_path, monkeypatch, cloud, ready_provider
):
    clock = _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = Overflow(adapter="instabox", api_key=KEY, after_seconds=0, max_usd_micros=100_000)
    assert not cfg.is_multi_profile
    state, _ = _make_multi_setup(test_settings, tmp_path, cfg)
    state.worker.pool.providers["instabox"] = ready_provider
    cloud.outputs, cloud.on_delete = [b"single ok\n", 0], lambda: clock.advance(120)
    run = _enqueue(state)
    claim = state.worker._claim_next([])
    assert claim is not None and claim["overflow_profile_id"] == "instabox"
    await state.worker.execute_claimed_run(claim)
    assert state.db.get_run(run)["status"] == "passed" and cloud.box is None
    (start,) = [cmd for cmd in cloud.commands if ib._START_JOB in cmd]
    assert start[start.index("--container-options") + 1].endswith(" --group-add=991")
    with state.db.connection() as conn:
        summary = get_run_lease_summary(conn, run)
        assert (
            summary.profile_id == "instabox"
            and summary.state == "settled"
            and summary.machine == BOX
        )
        assert (
            summary.estimated_usd_micros == 0 and not summary.cost_unknown and summary.minutes == 2
        )
        assert budget_snapshot(conn, cfg, clock.dt).usd.total == 0


async def test_worker_without_job_docker_never_grants_guest_group(
    test_settings, tmp_path, cloud, ready_provider
):
    state, _ = _make_multi_setup(test_settings, tmp_path, mixed())
    state.worker.pool.providers["free"] = ready_provider
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET allow_dind = 0 WHERE name = 'demo'")
    cloud.outputs = [0]
    run = _enqueue(state)
    await state.worker.execute_claimed_run(state.worker._claim_next([]))
    assert state.db.get_run(run)["status"] == "passed"
    (start,) = [cmd for cmd in cloud.commands if ib._START_JOB in cmd]
    assert start[start.index("--container-daemon-socket") + 1] == "-"
    assert start[start.index("--container-options-policy") + 1] == "restrict"
    assert "--container-options" not in start and "--group-add" not in str(start)


@pytest.mark.parametrize("deadline", [0, 59, 86401])
async def test_invalid_delete_deadline_never_posts(ready_provider, cloud, deadline):
    with pytest.raises(NotProvisioned):
        await ready_provider.create(LABELS, lambda: deadline)
    assert [r.url.path for r in cloud.requests] == ["/v1/usage", "/v1/orgs"] and not cloud.creation


@pytest.mark.parametrize("reassign", [False, True])
async def test_timeout_over_day_never_posts_and_releases_or_reassigns(
    test_settings, tmp_path, monkeypatch, cloud, ready_provider, reassign
):
    clock = _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    if reassign:
        cfg = Overflow.from_profiles(
            (profile(), _two_profile_config(backup_max_usd_micros=None).profiles[1]),
            after_seconds=0,
        )
    else:
        cfg = Overflow(adapter="instabox", api_key=KEY, after_seconds=0)
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    state.worker.pool.providers["free" if reassign else "instabox"] = ready_provider
    with state.db.connection(write=True) as conn:
        conn.execute("UPDATE repos SET timeout_seconds = 86400 WHERE name = 'demo'")
    run = _enqueue(state)
    await state.worker.execute_claimed_run(state.worker._claim_next([]))
    assert [r.url.path for r in cloud.requests] == ["/v1/usage", "/v1/orgs"] and not cloud.creation
    assert state.db.get_run(run)["status"] == ("passed" if reassign else "queued")
    with state.db.connection() as conn:
        lease, snap = get_run_lease_summary(conn, run), budget_snapshot(conn, cfg, clock.dt)
        if reassign:
            assert lease.profile_id == "backup" and providers["backup"].create_calls == 1
            assert snap.profiles[0].hours.total == 0 and snap.profiles[0].available_machines == 1
        else:
            assert lease.state == "released" and not snap.has_active_hold
            assert snap.profiles[0].available_machines == 1


async def test_cli_filters_only_instabox_httpx_info_logs(
    test_settings, monkeypatch, ready_provider, caplog
):
    httpx_logger = logging.getLogger("httpx")
    monkeypatch.setattr(httpx_logger, "filters", [])
    monkeypatch.setattr(cli, "load_settings", lambda: test_settings)
    monkeypatch.setattr(cli.sys, "setswitchinterval", lambda _: None)
    monkeypatch.setattr(cli.uvicorn, "run", lambda _app, **_: None)
    monkeypatch.setattr(cli.sys, "argv", ["konro"])
    cli.main()
    cli.main()
    assert httpx_logger.filters == [cli._allow_httpx_record]
    warn = 'HTTP Request: GET https://api.instabox.sh/v1/usage "HTTP/1.1 503"'
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200))
    ) as other:
        with caplog.at_level(logging.INFO, logger="httpx"):
            machine = await ready_provider.create(LABELS, lambda: 300)
            _ = [v async for v in machine.execute(["act"])]
            _ = [v async for v in ready_provider.machines("owner")]
            await other.get("https://other.example/status")
            httpx_logger.warning(warn)
    records = [(r.levelno, r.getMessage()) for r in caplog.records if r.name == "httpx"]
    assert not any(lvl == logging.INFO and "api.instabox.sh" in msg for lvl, msg in records)
    assert any(lvl == logging.INFO and "other.example/status" in msg for lvl, msg in records)
    assert (logging.WARNING, warn) in records


@pytest.mark.parametrize(
    "reason",
    [
        "full",
        "paid",
        "card",
        "paused",
        "untrusted",
        "usage_timeout",
        "usage_503",
        "usage_malformed",
        (429, "quota_exceeded"),
        (503, "no_capacity"),
        (503, "kernel_unavailable"),
        (503, "template_unavailable"),
        (402, "credit_exhausted"),
        (402, "spend_limit_reached"),
        (402, "payment_failed"),
        (400, "bad_request"),
    ],
)
async def test_worker_skips_unavailable_free_box(
    test_settings, tmp_path, cloud, ready_provider, reason
):
    cfg = mixed(profile(repos=("other",) if reason == "untrusted" else ("demo",)))
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    worker = state.worker
    worker.pool.providers["free"] = ready_provider
    if isinstance(reason, tuple):
        cloud.refusal = failure(*reason)
    elif reason == "full":
        cloud.usage["machines"] = 1
    elif reason == "paid":
        cloud.org["tier"] = "pro"
    elif reason == "card":
        cloud.org["cardRequired"] = True
    elif reason == "paused":
        state.db.set_overflow_paused(paused=True, profile_id="free")
    elif reason == "usage_timeout":
        cloud.usage = httpx.ReadTimeout("Usage timeout")
    elif reason == "usage_503":
        cloud.usage = httpx.Response(503)
    elif reason == "usage_malformed":
        cloud.usage = httpx.Response(200, text="{malformed")
    run = _enqueue(state)
    await worker.execute_claimed_run(worker._claim_next([]))
    assert state.db.get_run(run)["status"] == "passed"
    assert providers["backup"].create_calls == 1
    assert not cloud.deletion and not cloud.uploaded
    assert bool(cloud.creation) == isinstance(reason, tuple)
    if reason in ("paused", "untrusted"):
        assert not cloud.requests
    elif isinstance(reason, tuple):
        assert [r.method for r in cloud.requests] == ["GET", "GET", "POST"]
    elif reason.startswith("usage_"):
        assert [(r.method, r.url.path) for r in cloud.requests] == [("GET", "/v1/usage")]
    else:
        assert cloud.requests and all(r.method == "GET" for r in cloud.requests)
    with state.db.connection() as conn:
        lease = get_run_lease_summary(conn, run)
        assert lease.profile_id == "backup" and lease.estimated_usd_micros >= 50_000
        free = budget_snapshot(conn, cfg, datetime.now(UTC)).profiles[0]
        assert free.hours.total == 0 and not free.has_active_hold and free.available_machines == 1


async def test_busy_box_cannot_bypass_shared_cap(test_settings, tmp_path, cloud, ready_provider):
    # The backup needs $0.25, so a busy free slot must leave this run local.
    state, providers = _make_multi_setup(test_settings, tmp_path, mixed(cap=100_000))
    state.worker.pool.providers["free"] = ready_provider
    cloud.usage["machines"] = 1
    run = _enqueue(state)
    claim = state.worker._claim_next([])
    assert claim["overflow_profile_id"] == "free"
    await state.worker.execute_claimed_run(claim)
    assert state.db.get_run(run)["status"] == "queued"
    assert providers["backup"].create_calls == 0
    assert not cloud.creation and not cloud.deletion
    with state.db.connection() as conn:
        assert get_run_lease_summary(conn, run).state == "released"


@pytest.mark.parametrize("cap", [0, 250_000, 250_001])
def test_shared_cap_matches_queue_and_final_recheck_for_zero_cost_jobs(
    cap, test_settings, tmp_path, monkeypatch
):
    clock = _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = mixed(cap=cap)
    state, _ = _make_multi_setup(test_settings, tmp_path, cfg)
    if cap:
        # The paid backup reserves $0.25, leaving zero or one microdollar.
        state.db.set_overflow_paused(paused=True, profile_id="free")
        _enqueue(state)
        assert state.worker._claim_next([])["overflow_profile_id"] == "backup"
        state.db.set_overflow_paused(paused=False, profile_id="free")
    with state.db.connection() as conn:
        ctx = AdmissionContext(conn, cfg, clock.dt)
        free = cfg.profiles[0]
        reason = "global_usd_exhausted" if cap <= 250_000 else None
        assert ctx.profile_preflight_block(free) == reason
        assert ctx.check_reservation(free, 900).reason == reason
        assert idle_overflow_slots(conn, cfg, clock.dt)[0] == int(reason is None)


async def test_unknown_allocation_holds_one_slot_and_recovers_after_restart(
    test_settings, tmp_path, cloud, ready_provider
):
    cfg = mixed()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    worker = state.worker
    worker.pool.providers["free"] = ready_provider
    cloud.lose_create = True
    run = _enqueue(state)
    await worker.execute_claimed_run(worker._claim_next([]))
    assert state.db.get_run(run)["status"] == "queued" and cloud.box
    assert providers["backup"].create_calls == 0
    from act_ci.overflow import Pool

    restart = ib.InstaBoxProvider(profile(), transport=httpx.MockTransport(cloud))
    try:
        pool = Pool(state.db, {"free": restart, "backup": providers["backup"]})
        cloud.pages = [
            httpx.Response(200, json={"machines": [], "nextCursor": "incomplete"}),
            httpx.Response(503),
        ]
        await pool.sweep()
        with state.db.connection() as conn:
            assert get_run_lease_summary(conn, run).state == "pending"
        assert not cloud.deletion
        cloud.pages = None
        await pool.sweep()
        with state.db.connection() as conn:
            end = get_run_lease_summary(conn, run)
            assert end.state == "settled" and end.machine == BOX and end.estimated_usd_micros == 0
        assert cloud.box is None and cloud.deletion
    finally:
        await restart.close()


async def test_lost_launch_response_never_replays(test_settings, tmp_path, cloud, ready_provider):
    state, providers = _make_multi_setup(test_settings, tmp_path, mixed())
    state.worker.pool.providers["free"] = ready_provider
    cloud.lose_job = True
    run = _enqueue(state)
    await state.worker.execute_claimed_run(state.worker._claim_next([]))
    assert state.db.get_run(run)["status"] == "failed" and cloud.box is None
    assert providers["backup"].create_calls == 0
    assert sum(ib._START_JOB in cmd for cmd in cloud.commands) == 1


@pytest.mark.parametrize("launch", [True, False])
@pytest.mark.parametrize(
    "failure_response",
    [
        failure(503, "host_unavailable"),
        failure(429, "quota_exceeded"),
        command_result(timedOut=True),
    ],
)
async def test_mutating_commands_do_not_retry(
    ready_provider, cloud, tmp_path, failure_response, launch
):
    machine = await ready_provider.create(LABELS, lambda: 400)
    await machine.wait_ready()
    cloud.exec_handler = Mock(return_value=failure_response)
    with pytest.raises(RuntimeError):
        if launch:
            _ = [item async for item in machine.execute(["act"])]
        else:
            bundle = tmp_path / "bundle"
            bundle.write_bytes(b"fixture")
            await machine.prepare(bundle)
    cloud.exec_handler.assert_called_once()
    request, command, _ = cloud.exec_handler.call_args.args
    timeout = command["timeoutSeconds"]
    assert request.extensions["timeout"]["read"] > timeout
    if launch:
        assert timeout == 25
    else:
        assert 25 < timeout < SETUP_SECONDS


async def test_worker_retries_read_at_same_offset_without_replaying_job(
    test_settings, tmp_path, monkeypatch, cloud, ready_provider
):
    monkeypatch.setattr(ib, "_READ_RETRY_DELAYS", (0.001,) * 5)
    state, providers = _make_multi_setup(test_settings, tmp_path, mixed())
    state.worker.pool.providers["free"] = ready_provider
    cloud.outputs = [
        b"begin sam",
        httpx.ReadTimeout("Lost read"),
        failure(429, "quota_exceeded"),
        failure(503, "host_unavailable"),
        command_result(timedOut=True, exitCode=124),
        httpx.Response(502, text="gateway"),
        b"ple-secret end\n",
        0,
    ]
    run = _enqueue(state)
    await state.worker.execute_claimed_run(state.worker._claim_next([]))
    assert state.db.get_run(run)["status"] == "passed" and cloud.box is None
    assert providers["backup"].create_calls == 0
    assert sum(ib._START_JOB in cmd for cmd in cloud.commands) == 1
    assert [int(cmd[-1]) for cmd in cloud.commands if ib._READ_JOB in cmd] == [0] + [9] * 6 + [24]
    logs = "".join(step["log_text"] for step in state.db.list_run_steps(run))
    assert logs.count("begin ") == logs.count(" end") == 1
    assert "sample-secret" not in logs and KEY not in logs


async def test_log_retries_are_bounded_by_count_and_time(ready_provider, cloud, monkeypatch):
    machine = await ready_provider.create(LABELS, lambda: 400)
    monkeypatch.setattr(ib, "_READ_RETRY_DELAYS", (0.001, 0.002))
    cloud.outputs = [failure(503, "host_unavailable")] * 5
    with pytest.raises(RuntimeError):
        _ = [item async for item in machine.execute(["act"])]
    assert len(cloud.outputs) == 2

    monkeypatch.setattr(ib, "_READ_RETRY_DELAYS", (60.0,))
    monkeypatch.setattr(ib, "_READ_RETRY_BUDGET_SECONDS", 0.05)
    with pytest.raises(TimeoutError):
        await machine._read_job(823, 0)
    assert len(cloud.outputs) == 1


async def test_log_backoff_can_be_cancelled(ready_provider, cloud, monkeypatch):
    machine = await ready_provider.create(LABELS, lambda: 400)
    monkeypatch.setattr(ib, "_READ_RETRY_DELAYS", (60.0,))
    cloud.outputs = [httpx.ReadTimeout("Lost read"), 0]
    task = asyncio.create_task(machine._read_job(823, 0))
    await asyncio.sleep(0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert cloud.outputs == [0]


@pytest.mark.parametrize(
    "bad",
    [
        command_result(exitCode=1),
        command_result(truncated=True),
        command_result(invalidUtf8=True),
        command_result("not-json"),
        command_result('{"code":0}'),
        command_result('[null, "invalid!"]'),
        command_result("[null, 1]"),
        command_result('[true, ""]'),
        command_result('[256, ""]'),
        failure(409, "machine_not_running"),
        failure(400, "bad_request"),
        httpx.Response(200, text="{malformed"),
    ],
)
async def test_read_fails_closed_on_corrupt_output_or_guest_error(ready_provider, cloud, bad):
    machine = await ready_provider.create(LABELS, lambda: 400)
    cloud.outputs = [bad, 0]
    with pytest.raises(RuntimeError) as err:
        _ = [item async for item in machine.execute(["act"])]
    assert KEY not in str(err.value)
    assert cloud.outputs == [0]


async def test_cancel_during_boot_409_conflict_recovers_on_sweep(
    test_settings, tmp_path, monkeypatch, cloud, caplog
):
    clock = _FakeClock(FIXED_MID_MONTH).install(monkeypatch)
    cfg = mixed()
    state, providers = _make_multi_setup(test_settings, tmp_path, cfg)
    worker = state.worker

    booting = asyncio.Event()
    cloud.delete_error = httpx.Response(
        409,
        headers={"Retry-After": "5"},
        json={
            "error": {
                "code": "operation_conflict",
                "message": KEY,
                "retryable": True,
                "operationId": START,
            }
        },
    )

    async def transport(req: httpx.Request) -> httpx.Response:
        if req.method == "GET" and req.url.path == f"/v1/operations/{START}":
            booting.set()
            await asyncio.Event().wait()
        return cloud(req)

    provider = ib.InstaBoxProvider(profile(), transport=httpx.MockTransport(transport))
    worker.pool.providers["free"] = provider
    try:
        run = _enqueue(state)
        claim = worker._claim_next([])
        assert claim["overflow_profile_id"] == "free"
        task = asyncio.create_task(worker.execute_claimed_run(claim))
        await asyncio.wait_for(booting.wait(), 5)
        state.db.request_cancel_run(run)
        await asyncio.wait_for(task, 5)

        assert state.db.get_run(run)["status"] == "cancelled"
        assert cloud.box is not None and cloud.deletion is not None
        assert cloud.uploaded is None and not cloud.commands
        assert providers["backup"].create_calls == 0
        assert worker.pool._urgent_cleanup.is_set()
        with state.db.connection() as conn:
            pending = get_run_lease_summary(conn, run)
            assert pending.state == "pending" and pending.machine == BOX
            assert budget_snapshot(conn, cfg, clock.dt).profiles[0].available_machines == 0

        cloud.delete_error = None
        await worker.pool.sweep()
        assert cloud.box is None
        with state.db.connection() as conn:
            settled = get_run_lease_summary(conn, run)
            assert settled.state == "settled" and settled.machine == BOX
            assert settled.estimated_usd_micros == 0
            snap = budget_snapshot(conn, cfg, clock.dt)
            assert not snap.has_active_hold and snap.profiles[0].available_machines == 1
        assert KEY not in caplog.text
    finally:
        await provider.close()


async def test_actual_detached_process_handles_binary_output_and_quoted_args(tmp_path: Path):
    # Exercise both sides of the polling protocol, without a remote VM or sudo.
    async def command(script, *args):
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-I",
            "-S",
            "-c",
            script,
            str(tmp_path),
            *args,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), 15)
        assert process.returncode == 0, stderr
        return stdout

    (tmp_path / "work").mkdir()
    (tmp_path / "act.secrets").write_text("TEST=local-fixture")
    script = """
import os,sys,time
assert sys.argv[1:] == ["hello world", "$(false)"]
assert "INSTABOX_API_KEY" not in os.environ
assert not os.path.exists("../act.secrets")
with open("../input") as f:
    assert f.read() == "TEST=local-fixture"
sys.stdout.buffer.write(bytes(range(256))*5000)
sys.stdout.flush()
time.sleep(0.1)
sys.stderr.write("final")
sys.exit(23)
"""
    args = act_argv([sys.executable, "-I", "-S", "-c", script, "hello world", "$(false)"])
    pid = (await command(ib._START_JOB, *args)).decode().strip()
    out = bytearray()
    for _ in range(12):
        data = await command(ib._READ_JOB, pid, str(len(out)))
        assert len(data) < 1024**2
        code, chunk = json.loads(data)
        out.extend(base64.b64decode(chunk, validate=True))
        if code is not None:
            break
    assert code == 23 and out == bytes(range(256)) * 5000 + b"final"
    assert not (tmp_path / "input").exists()
