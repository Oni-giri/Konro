"""Credentials change one at a time, via the admin session, without a write to Infisical."""

from __future__ import annotations

import dataclasses
import json
import tarfile
from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient

from act_ci import backup, bindings, infisical
from act_ci.app import create_app
from act_ci.models import ApiError, Principal, RegisterRepoRequest, ValidationApiError
from tests.test_admin_api_repos import Api, _create
from tests.test_infisical import ALIAS, ORIGIN, SECRET, SENSITIVE, SSH, VALUE
from tests.test_infisical import tls as tls  # noqa: PLC0414 - pytest fixture
from tests.test_infisical import vault as vault  # noqa: PLC0414 - pytest fixture

PATH = "/credential-bindings"
CHECK = PATH + "/check"
DEST = "TEST_TOKEN"
LOCAL = "local-repository-marker"
SECOND = "ssh://git@forge.example/dev/second.git"


@pytest.fixture
def admin(test_settings, vault):
    _, resolver = vault
    app = create_app(dataclasses.replace(test_settings, infisical=resolver.config))
    with TestClient(app) as client:
        yield Api(client, app)


def add_repo(api, **kwargs):
    return _create(
        api, **{"name": "docs", "git_url": ORIGIN, "credential_type": "none", **kwargs}
    )


def choice(api, kind="workflow", key="", repo_id=None):
    rows = api.get("/repos").json()["bindings"]
    return next(
        r
        for r in rows
        if r["kind"] == kind
        and (not key or r["name"] == key)
        and (repo_id is None or repo_id == r["repo_id"])
    )


def selection(row):
    return dict(
        {
            k: row[k]
            for k in ("kind", "name", "repo_id", "updated_at", "credential_type")
        },
        current_alias=row["alias"],
    )


def bind(api, alias=ALIAS, kind="workflow", *, key="", repo_id=None, **data):
    body = selection(choice(api, kind, key, repo_id))
    response = api.send("PUT", PATH, {**body, "alias": alias, **data})
    assert response.status_code == 200, response.text
    return response.json()


def assert_clean(*surfaces):
    for surface in surfaces:
        for marker in [*SENSITIVE, LOCAL]:
            assert marker not in str(surface)


def test_one_source_per_workflow_secret_branch_marks_and_reversible_switch(
    admin, vault
):
    mock, _ = vault
    repo = add_repo(
        admin,
        secrets_text="OTHER=untouched",
        default_branch_secrets_text=f"{DEST}={LOCAL}",
    )
    dest = choice(admin)
    assert dest["options"] == [ALIAS] and dest["default_branch_only"] and dest["local"]
    body = {**selection(dest), "alias": ALIAS}
    assert admin.send("PUT", PATH, body).status_code == 422
    assert admin.secrets("docs")[DEST] == LOCAL
    data = bind(admin, replace_local=True)
    assert_clean(data)
    assert data["repos"][0]["secret_keys"] == ["OTHER", DEST]
    assert data["repos"][0]["default_branch_secret_keys"] == [DEST]
    assert admin.secrets("docs") == {"OTHER": "untouched"}
    assert bindings.aliases(admin.row("docs")) == {DEST: ALIAS}
    url = f"/repos/{repo['id']}"
    for payload in [
        {"secrets_text": f"{DEST}={LOCAL}"},
        {"default_branch_secrets_text": f"{DEST.lower()}={LOCAL}"},
        {"git_url": "https://forge.example/dev/other.git"},
        {"name": "somewhere-else"},
    ]:
        result = admin.send("PUT", url, payload)
        assert result.status_code == 422
        assert_clean(result.text)
    result = admin.send(
        "PUT",
        url,
        {
            "replace_secrets": True,
            "secrets_text": "NEW=fresh",
            "default_branch_secrets_text": "",
            "default_branch_secret_keys": [],
        },
    )
    assert result.status_code == 200
    assert result.json()["secret_keys"] == ["NEW", DEST]
    assert result.json()["default_branch_secret_keys"] == [DEST]
    admin.svc.set_default_branch_secret_keys_admin(repo["id"], [])
    assert choice(admin)["default_branch_only"]
    bind(admin, default_branch_only=False)
    assert not choice(admin)["default_branch_only"]
    data = bind(admin, "", local_value=LOCAL, default_branch_only=True)
    assert_clean(data)
    assert admin.secrets("docs") == {"NEW": "fresh", DEST: LOCAL}
    assert choice(admin)["local"] and choice(admin)["default_branch_only"]
    bind(admin, replace_local=True)
    bind(admin, "")
    assert not choice(admin)["local"] and not choice(admin)["default_branch_only"]
    assert admin.secrets("docs") == {"NEW": "fresh"}
    assert DEST not in json.loads(admin.row("docs")["secret_keys_json"])
    assert mock.calls == []
    audit = admin.svc.db.list_audit_logs()
    assert {row["action"] for row in audit} >= {
        "credentials.workflow.bind",
        "credentials.workflow.local",
        "credentials.workflow.remove",
    }
    assert_clean(audit)
    assert ALIAS not in str(audit)


@pytest.mark.parametrize("kind", ["git", "shared_git"])
def test_git_alias_replaces_local_preserves_blank_and_prevents_retargeting(
    admin, vault, kind
):
    mock, _ = vault
    shared = kind == "shared_git"
    method, alias = ("deploy_key", "shared") if shared else ("token", "token")
    if shared:
        assert (
            admin.send(
                "PUT", "/git-credential", {"type": method, "value": LOCAL}
            ).status_code
            == 200
        )
        repo = add_repo(admin, git_url=SSH, credential_type="global")
    else:
        repo = add_repo(admin, credential_type=method, credential_value=LOCAL)
    url = f"/repos/{repo['id']}"
    dest = choice(admin, kind)
    assert dest["options"] == [alias] and dest["local"]
    body = {**selection(dest), "alias": alias}
    assert admin.send("PUT", PATH, body).status_code == 422
    data = bind(admin, alias, kind, replace_local=True)
    assert_clean(data)
    assert choice(admin, kind)["alias"] == alias and not choice(admin, kind)["local"]
    assert admin.send("PUT", url, {"timeout_seconds": 600}).status_code == 200
    assert (
        admin.send(
            "PUT", url, {"git_url": "https://github.com/example/other.git"}
        ).status_code
        == 422
    )
    assert admin.send("PUT", url, {"name": "untrusted"}).status_code == 422
    if shared:
        endpoint = "/git-credential"
        payload = {"type": method}
        field = "value"
        assert data["git_connection"]["configured"]
        assert not admin.svc.db.get_global_git_credential()["encrypted_git_credential"]
    else:
        endpoint = url
        payload = {"credential_type": method}
        field = "credential_value"
        assert data["repos"][0]["has_credential"]
        assert not admin.credential("docs")
    kept = admin.send("PUT", endpoint, {**payload, field: ""})
    assert kept.status_code == 200
    assert kept.json()["configured" if shared else "has_credential"]
    assert admin.send("PUT", endpoint, {**payload, field: LOCAL}).status_code == 422
    assert admin.send("PUT", endpoint, {k: "none" for k in payload}).status_code == 422
    assert choice(admin, kind)["alias"] == alias
    assert mock.calls == []
    key = "SSH" if shared else "TOKEN"
    mock.read = 200, {"secret": dict(SECRET, secretKey=key)}
    result = admin.send("POST", CHECK, selection(choice(admin, kind)))
    assert result.json() == {"verified": True}
    assert mock.paths() == [infisical.LOGIN, f"/api/v4/secrets/{key}"]
    data = bind(admin, "", kind, local_value=LOCAL)
    assert_clean(data)
    if shared:
        assert (
            admin.svc.secret_box.decrypt_str(
                admin.svc.db.get_global_git_credential()["encrypted_git_credential"]
            )
            == LOCAL
        )
    else:
        assert admin.credential("docs") == LOCAL
    bind(admin, alias, kind, replace_local=True)
    data = bind(admin, "", kind)
    assert not choice(admin, kind)["local"] and not choice(admin, kind)["alias"]
    assert_clean(data)


def test_all_shared_destinations_are_scoped_even_on_registration(
    admin, vault, monkeypatch
):
    mock, _ = vault
    monkeypatch.setattr(admin.svc, "GLOBAL_CREDENTIAL_HOSTS", ("forge.example",))
    add_repo(admin, git_url=SSH, credential_type="global")
    outside = add_repo(
        admin,
        name="other",
        git_url="git@forge.example:other/repo",
        credential_type="global",
    )
    assert not any(
        r["kind"] == "shared_git" for r in admin.get("/repos").json()["bindings"]
    )
    url = f"/repos/{outside['id']}"
    assert admin.send("PUT", url, {"credential_type": "none"}).status_code == 200
    bind(admin, "shared", "shared_git")
    assert admin.send("PUT", url, {"credential_type": "global"}).status_code == 422
    assert (
        admin.send(
            "POST",
            "/repos",
            {"name": "third", "git_url": "git@forge.example:dev/third.git"},
        ).status_code
        == 422
    )
    for source in ("api", "mcp"):
        actor = Principal("operator", None, "operator", source)
        with pytest.raises(ValidationApiError, match="shared Git"):
            admin.svc.register_repo(
                actor,
                RegisterRepoRequest(
                    name="second", git_url=SECOND, credential_type="global"
                ),
            )
        public = [r.model_dump() for r in admin.svc.list_repos(actor)]
        assert all("credential_alias" not in r and "bindings" not in r for r in public)
    add_repo(admin, name="second", git_url=SECOND, credential_type="global")
    assert mock.calls == []


@pytest.mark.parametrize(
    "extra",
    [
        {"alias": "runner"},
        {"alias": "token"},
        {"alias": "shared"},
        {"alias": "unknown"},
        {"alias": "../test"},
        {"local_value": LOCAL},
        {"path": LOCAL},
        {"name": "OTHER"},
        {"name": ""},
        {"credential_type": "token"},
        {"repo_id": 2},
        {"kind": "git"},
        {"replace_local": 1},
        {"default_branch_only": "true"},
    ],
)
def test_forged_bindings_never_reach_the_vault(admin, vault, extra):
    mock, _ = vault
    add_repo(admin)
    add_repo(admin, name="other", git_url="https://github.com/other/example.git")
    dest = selection(choice(admin))
    response = admin.send("PUT", PATH, {**dest, "alias": ALIAS, **extra})
    assert response.status_code == 422
    assert_clean(response.text)
    assert not choice(admin)["alias"]
    assert admin.send("POST", CHECK, dest).status_code == 422
    assert (
        admin.send("POST", CHECK, dict(dest, current_alias="runner")).status_code == 409
    )
    assert not mock.calls


def test_binding_checks_are_csrf_protected_and_recheck_after_async_rotation(
    admin, vault
):
    mock, _ = vault
    add_repo(admin)
    original = selection(choice(admin))
    payload = dict(original, alias=ALIAS)
    assert admin.send("PUT", PATH, payload, csrf=False).status_code == 403
    bind(admin)
    assert admin.send("PUT", PATH, payload).status_code == 409
    check = selection(choice(admin))
    assert admin.send("POST", CHECK, check, csrf=False).status_code == 403
    assert mock.calls == []
    mock.gate.clear()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(admin.send, "POST", CHECK, check)
        try:
            assert mock.started.wait(3)
            bind(admin, "")
        finally:
            mock.gate.set()
        result = future.result(timeout=5)
        assert result.status_code == 409
        assert_clean(result.text)


def test_bound_alias_is_not_overwritten_by_stale_admin_edit(admin, monkeypatch):
    repo = add_repo(admin)
    db = admin.svc.db
    update = db.update_repo

    def race(*args, **kwargs):
        bind(admin, default_branch_only=True)
        return update(*args, **kwargs)

    monkeypatch.setattr(db, "update_repo", race)
    with pytest.raises(ApiError) as caught:
        admin.svc.update_repo_admin(
            repo["id"],
            name="docs",
            git_url=ORIGIN,
            credential_type="none",
            credential_value="",
            keep_existing_credential=True,
            default_image="ubuntu:22.04",
            timeout_seconds=500,
            replace_secrets=True,
            secrets_updates={DEST: LOCAL},
        )
    assert caught.value.status_code == 409
    assert admin.secrets("docs") == {}
    assert choice(admin)["default_branch_only"]


def test_legacy_case_collision_requires_resolution_only_when_binding(admin, vault):
    repo = add_repo(admin, secrets_text="a=legacy\nA=second")
    body = {**selection(choice(admin)), "alias": ALIAS}
    assert admin.send("PUT", PATH, body).status_code == 422
    url = f"/repos/{repo['id']}"
    assert admin.send("PUT", url, {"timeout_seconds": 123}).status_code == 200
    assert (
        admin.send(
            "PUT", url, {"replace_secrets": True, "secrets_text": "A=one"}
        ).status_code
        == 200
    )
    bind(admin)
    assert admin.send("PUT", url, {"timeout_seconds": 234}).status_code == 200
    assert not vault[0].calls


def test_saved_check_requires_at_least_one_maskable_line(admin, vault):
    mock, _ = vault
    add_repo(admin)
    bind(admin)
    check = selection(choice(admin))
    for value, expected in [
        ("A8\nB9", False),
        (" \nA8\r\n  B9  \r\n", False),
        ("{\nabc\n}", False),
        ("-----BEGIN KEY-----\nA8\n-----END KEY-----", False),
        ("{\nabcdef\n}", True),
        ("abc\n", True),
    ]:
        mock.read = 200, {"secret": dict(SECRET, secretValue=value)}
        assert admin.send("POST", CHECK, check).json() == {"verified": expected}


def test_unavailable_source_backup_restore_and_offline_rollback(
    tmp_path, admin, vault, test_settings, caplog
):
    mock, _ = vault
    add_repo(admin, secrets_text="OTHER=kept", credential_type="none")
    bind(admin, default_branch_only=True)
    check = selection(choice(admin))
    assert admin.send("POST", CHECK, check).json() == {"verified": True}
    mock.read = 403, {"error": VALUE}
    assert admin.send("POST", CHECK, check).json() == {"verified": False}
    calls = len(mock.calls)
    archive, manifest = backup.write_backup_file(
        test_settings.data_dir,
        tmp_path / "saved.tar.gz",
        env_key=test_settings.master_key_env,
    )
    assert manifest["schema_version"] >= 32
    with tarfile.open(archive) as zipped:
        for member in zipped:
            if member.isfile():
                assert_clean(zipped.extractfile(member).read())
    target = tmp_path / "restored"
    backup.restore_backup(archive, target, env_key=test_settings.master_key_env)
    app = create_app(
        dataclasses.replace(test_settings, data_dir=target, infisical=None)
    )
    with TestClient(app) as client:
        restored = Api(client, app)
        dest = choice(restored)
        assert dest["options"] == [] and dest["alias"] == ALIAS
        assert "verified" not in dest and dest["default_branch_only"]
        assert restored.send("POST", CHECK, selection(dest)).status_code == 422
        assert_clean(restored.get("/repos").text)
        bind(restored, "", local_value=LOCAL)
        assert restored.secrets("docs") == {DEST: LOCAL, "OTHER": "kept"}
        assert not restored.get("/repos").json()["bindings"]
    assert len(mock.calls) == calls
    assert_clean(caplog.text)
