"""Konro configuration, entry points, and data compatibility."""

from __future__ import annotations

import os
import subprocess
import sys
import sysconfig
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci import __version__
from act_ci.app import create_app
from act_ci.config import load_settings
from act_ci.models import TriggerRunRequest
from act_ci.security import ADMIN_SESSION_COOKIE_NAME, CsrfSigner, SecretBox
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.spa_build import INDEX_MARKER, serve_fake_build

MASTER_KEY = "test-master-key-with-at-least-16-characters"
CSRF_SECRET = "test-csrf-secret-with-at-least-16-characters"
PASSWORD = "test-admin-password"


@pytest.fixture(autouse=True)
def clear_environment_settings(monkeypatch):
    for name in os.environ.copy():
        if name.startswith(("KONRO_", "ACT_CI_")):
            monkeypatch.delenv(name)


@pytest.mark.parametrize("prefix", ["ACT_CI_", "KONRO_"])
def test_settings_work_with_either_prefix(monkeypatch, tmp_path, prefix):
    for name, value in {
        "DATA_DIR": str(tmp_path),
        "PORT": "9876",
        "DOCKER_HOSTS": "unix:///slot-0.sock,unix:///slot-1.sock",
        "ALLOW_LOCAL_REPOS": "1",
        "ENABLE_WORKER": "0",
        "ADMIN_PASSWORD": PASSWORD,
        "MASTER_KEY": MASTER_KEY,
        "CSRF_SECRET": CSRF_SECRET,
    }.items():
        monkeypatch.setenv(prefix + name, value)

    settings = load_settings()
    assert settings.data_dir == tmp_path
    assert settings.port == 9876
    assert settings.effective_docker_hosts() == ("unix:///slot-0.sock", "unix:///slot-1.sock")
    assert settings.allow_local_repos is True
    assert settings.enable_worker is False
    assert settings.admin_password_env == PASSWORD
    assert settings.master_key_env == MASTER_KEY
    assert settings.csrf_secret_env == CSRF_SECRET


def test_mixed_configuration_prefers_nonblank_konro_values(monkeypatch, tmp_path):
    for suffix, primary, legacy in (
        ("DATA_DIR", " ", str(tmp_path)),
        ("PORT", "9876", "8765"),
        ("ENABLE_WORKER", "0", "1"),
        ("PUBLISHED_HOST", "", "0.0.0.0"),
        ("ADMIN_PASSWORD", " \t", PASSWORD),
        ("MASTER_KEY", " ", MASTER_KEY),
        ("CSRF_SECRET", "", CSRF_SECRET),
    ):
        monkeypatch.setenv("KONRO_" + suffix, primary)
        monkeypatch.setenv("ACT_CI_" + suffix, legacy)

    settings = load_settings()
    assert settings.data_dir == tmp_path
    assert settings.port == 9876
    assert settings.enable_worker is False
    assert settings.published_host == "0.0.0.0"
    assert settings.master_key_env == MASTER_KEY
    assert settings.csrf_secret_env == CSRF_SECRET
    app = create_app(settings)
    try:
        assert app.state.admin_session.check_password(PASSWORD)
        assert not (tmp_path / "master.key").exists()
    finally:
        app.state.data_dir_lock.close()

    monkeypatch.setenv("ACT_CI_ADMIN_PASSWORD", "")
    with pytest.raises(RuntimeError, match="KONRO_ADMIN_PASSWORD"):
        create_app()


@pytest.mark.parametrize("suffix", ["MASTER_KEY", "CSRF_SECRET"])
def test_malformed_nonblank_new_key_fails_before_using_a_different_key(monkeypatch, suffix):
    monkeypatch.setenv("ACT_CI_" + suffix, MASTER_KEY)
    monkeypatch.setenv("KONRO_" + suffix, "too-short")
    with pytest.raises(RuntimeError, match=f"KONRO_{suffix} must be at least 16 characters"):
        load_settings()


def test_existing_keyfile_and_derived_csrf_are_used_with_short_legacy_settings(monkeypatch, tmp_path):
    (tmp_path / "master.key").write_text(MASTER_KEY + "\n")
    monkeypatch.setenv("ACT_CI_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ACT_CI_MASTER_KEY", "short")
    monkeypatch.setenv("ACT_CI_CSRF_SECRET", "short")

    app = create_app()
    try:
        box = SecretBox(MASTER_KEY)
        assert app.state.secret_box.key_fingerprint() == box.key_fingerprint()
        token = app.state.csrf.issue("fixture-session")
        assert CsrfSigner(box.derive_csrf_secret()).verify(token, "fixture-session")
    finally:
        app.state.data_dir_lock.close()


def cli(name: str, *arguments: str) -> subprocess.CompletedProcess[str]:
    path = Path(sysconfig.get_path("scripts")) / name
    cmd = [sys.executable, "-m", "act_ci"] if name == "module" else [str(path)]
    return subprocess.run([*cmd, *arguments], capture_output=True, text=True, check=True, timeout=10)


@pytest.mark.parametrize("name", ["konro", "act-ci", "module"])
def test_cli_help_and_version(name):
    help_text = cli(name, "--help").stdout
    assert "usage: konro" in help_text
    assert "backup" in help_text
    assert "restore" in help_text
    assert "nektos/act" in help_text
    assert "Write a backup of the Konro database" in cli(name, "backup", "--help").stdout
    assert cli(name, "--version").stdout.strip() == f"Konro {__version__}"


def test_upgrade_reuses_existing_data_keys_and_tokens_and_restores_backup(monkeypatch, tmp_path):
    data = tmp_path / "data"
    old_settings = {
        "DATA_DIR": str(data),
        "ENABLE_WORKER": "0",
        "MASTER_KEY": MASTER_KEY,
        "CSRF_SECRET": CSRF_SECRET,
        "ADMIN_PASSWORD": PASSWORD,
    }
    for key, value in old_settings.items():
        monkeypatch.setenv("ACT_CI_" + key, value)
    app = create_app()
    try:
        service = app.state.service
        service.create_repo_admin(
            name="sample",
            git_url="https://example.invalid/sample.git",
            credential_type="token",
            credential_value="sample-git-token",
            secrets_dict={"SAMPLE_SECRET": "sample-secret"},
        )
        run = service.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="sample", ref="HEAD"))
        _, token = service.create_token(name="existing", role="viewer")
        admin_cookie = app.state.admin_session.issue()
        csrf = app.state.csrf.issue("existing-session")
        key_id = app.state.secret_box.key_fingerprint()
    finally:
        app.state.data_dir_lock.close()

    archive = tmp_path / "existing-backup.tar.gz"
    cli("act-ci", "backup", "--out", str(archive))
    for key, value in old_settings.items():
        monkeypatch.delenv("ACT_CI_" + key)
        monkeypatch.setenv("KONRO_" + key, value)

    def verify_installation():
        app = create_app()
        try:
            assert app.state.settings.db_path == Path(load_settings().data_dir, "act_ci.db")
            assert app.state.secret_box.key_fingerprint() == key_id
            assert app.state.csrf.verify(csrf, "existing-session")
            repo = app.state.db.get_repo_by_name("sample")
            assert app.state.secret_box.decrypt_str(repo["encrypted_credential"]) == "sample-git-token"
            assert app.state.secret_box.decrypt_dict(repo["encrypted_secrets"]) == {
                "SAMPLE_SECRET": "sample-secret",
            }
            serve_fake_build(app, tmp_path / "spa")
            with TestClient(app) as client:
                assert "<title>Sign in · Konro</title>" in client.get("/login").text
                client.cookies.set(ADMIN_SESSION_COOKIE_NAME, admin_cookie)
                page = client.get("/runs")
                assert page.status_code == 200 and INDEX_MARKER in page.text
                assert client.get("/admin/api/session").status_code == 200
                headers = {"Authorization": f"Bearer {token}"}
                assert client.get(f"/api/v1/runs/{run.id}", headers=headers).status_code == 200
                response = client.post(
                    "/mcp",
                    headers=headers,
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize"},
                )
                assert response.json()["result"]["serverInfo"]["name"] == "konro"
        finally:
            app.state.data_dir_lock.close()

    verify_installation()

    restored = tmp_path / "restored"
    monkeypatch.setenv("KONRO_DATA_DIR", str(restored))
    cli("konro", "restore", str(archive))
    verify_installation()


def test_settings_new_since_0_4_1_take_only_the_konro_name(monkeypatch, tmp_path):
    # The browser-test settings came with the React UI after v0.4.1, so ACT_CI_ names never existed.
    import importlib.util

    from tests.browser import conftest as browser_conftest

    build = tmp_path / "build"
    build.mkdir()
    (build / "build-manifest.json").write_text("{}", encoding="utf-8")

    def shell_screenshots():
        path = Path(__file__).parent / "browser" / "test_shell.py"
        spec = importlib.util.spec_from_file_location("_test_shell_settings_probe", path)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module.SCREENSHOTS

    for name, value in (("UI_DIST", str(build)), ("REQUIRE_BROWSER_TESTS", "1"),
                        ("SCREENSHOTS_DIR", str(tmp_path / "shots"))):
        monkeypatch.setenv("ACT_CI_" + name, value)
    assert browser_conftest.find_build() != build
    assert browser_conftest._required() is False
    assert shell_screenshots() is None

    for name, value in (("UI_DIST", str(build)), ("REQUIRE_BROWSER_TESTS", "1"),
                        ("SCREENSHOTS_DIR", str(tmp_path / "shots"))):
        monkeypatch.setenv("KONRO_" + name, value)
    assert browser_conftest.find_build() == build
    assert browser_conftest._required() is True
    assert shell_screenshots() == str(tmp_path / "shots")


# Docs that name the old product on purpose, as main's rebrand wrote them: how existing
# installations keep working (its Compose project, image, settings, database and commands keep
# their names). Every other doc, a new one included, must say Konro.
DOCS_THAT_NAME_THE_OLD_PRODUCT = {
    "docs/github.md",
    "docs/releasing.md",
    "docs/runner-images.md",
    "docs/vps.md",
}
# The project's history from the Act-CI days (plans, review notes, evidence), kept as written.
# Only these files: the folder's README, the ACT-50 test map (written after the rename) and any file
# added there later must say Konro.
HISTORY = "docs/history/"
HISTORY_THAT_NAMES_THE_OLD_PRODUCT = {
    HISTORY + name for name in ("PLAN.md", "EVIDENCE.md", "REVIEWER_NOTES.md", "REVIEW_ISSUES.md", "ideas.md")
}
# Kept names the other docs may mention: Python code by its import path (the package stays
# act_ci, as in src/act_ci/, which test_konro_brand allows everywhere).
DOC_ALLOWED = ("`act_ci.spa.build_id(app)`", "`act_ci.app:create_app`")
# The README and the guides it was split into (ACT-55) keep main's mentions of the old names, and
# only those. Each entry is the exact text around a name existing installations still use, as
# main's rebrand wrote it in the README, under the doc that has it now, and must appear exactly
# once there: a kept name can't be reused in new text, nor a kept phrase copied elsewhere. Four
# README phrases (three facts) left with the facts they belonged to for docs that may name the old
# product: the two commit status contexts (docs/github.md), the 0.2.1 log upgrade's `act_ci.db`
# size and the restore's `act_ci.db.before-restore-<time>` (docs/vps.md). The only new ones are
# the sentences that say what the old name was, and where it still shows until a Konro release
# (ACT-55): in the README and in docs/history/.
KEPT = {
    "README.md": (
        "containing `yakitori-act-ci` (or open it directly once synced)",  # the Umbrel app id
        "the store lists the app as **Act-CI** and it runs Act-CI 0.4.1, with the older admin pages under the "
        "old name.",  # the store's app until a Konro release reaches it
        "The published image still runs **Act-CI 0.4.1**, the previous release:",  # the VPS Compose pin
        "Konro was called Act-CI until 0.4.1, and existing installations keep their names (the `act-ci` "
        "Compose project, `ACT_CI_*` settings, `actci_` tokens): see [Upgrade from Act-CI]"
        "(docs/vps.md#upgrade-from-act-ci).",  # the rename (ACT-55)
        "docker compose -p act-ci up -d --build\n",  # the Compose project
    ),
    "docs/configuration.md": (
        "and the corresponding `ACT_CI_*` aliases.",  # setting aliases
        "overrides `ACT_CI_CACHE_MAX_MB=5120`, while",
        "leaves a configured `ACT_CI_ADMIN_PASSWORD` in use.",
        "The `act-ci` command and `python -m act_ci` still work.",  # the old commands
        "| `/var/run/actci-cache` in Compose / unset |",  # the cache folder in Compose
    ),
    "docs/security.md": (
        "the part between `# >>> act-ci job firewall` and `# <<< act-ci job firewall`.",  # the sidecar script's markers
    ),
    "docs/repositories.md": (
        "copy the `actci_...` token immediately.",  # the API tokens' prefix
    ),
    "docs/api.md": (
        'export KONRO_TOKEN="actci_..."\n',
        "the same pull request context (`act-ci/pr/...`) as the run it reruns",  # commit status contexts
    ),
    "docs/mcp.md": (
        '"Authorization": "Bearer actci_..."\n',
    ),
    "docs/history/README.md": (
        "the project's history from the Act-CI days, before it was renamed Konro.",  # what the folder is
    ),
    "docs/runners.md": (
        "the image is tagged `act-ci-runner/<repository id>:<hash>`, where",  # the repository runner image's tag
    ),
}


def test_docs_call_the_product_konro():
    # The React UI's docs came after the rename's base, so main's rebrand never saw them. Found
    # by listing the repository's Markdown files, so a new doc is checked too.
    from tests.test_konro_brand import old_names

    root = Path(__file__).resolve().parents[1]
    listed = subprocess.run(["git", "ls-files", "*.md"], cwd=root, capture_output=True, text=True, check=True)
    assert HISTORY_THAT_NAMES_THE_OLD_PRODUCT <= set(listed.stdout.split()), "remove history files that are gone"
    docs = sorted(set(listed.stdout.split()) - DOCS_THAT_NAME_THE_OLD_PRODUCT - HISTORY_THAT_NAMES_THE_OLD_PRODUCT)
    assert {"README.md", "frontend/README.md", "frontend/DEVELOPMENT.md", "scripts/ui_bench/README.md", HISTORY + "README.md",
            HISTORY + "act50-test-map.md",
            "docs/README.md", "docs/api.md", "docs/configuration.md", "docs/development.md", "docs/mcp.md", "docs/queue.md",
            "docs/repositories.md", "docs/runners.md", "docs/runs.md", "docs/security.md", "docs/storage.md"} <= set(docs)
    assert DOCS_THAT_NAME_THE_OLD_PRODUCT <= set(listed.stdout.split()), "remove docs that are gone"
    assert set(KEPT) <= set(docs), "a doc with kept phrases is missing or excluded"
    found = {}
    counts = {}
    for doc in docs:
        text = (root / doc).read_text(encoding="utf-8")
        kept = DOC_ALLOWED + KEPT.get(doc, ())
        if hits := old_names(text, also_allowed=kept):
            found[doc] = hits
        counts.update({(doc, phrase): text.count(phrase) for phrase in KEPT.get(doc, ())})
    assert found == {}
    assert counts == {(doc, phrase): 1 for doc, phrases in KEPT.items() for phrase in phrases}
