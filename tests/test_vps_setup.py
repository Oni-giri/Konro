"""Level 1 tests for 0.2 VPS setup: published-host auth guard, VPS compose, and LICENSE."""

from __future__ import annotations

import dataclasses
import re
from pathlib import Path

import pytest

from act_ci.app import create_app
from act_ci.config import (
    is_loopback_publish_host,
    load_settings,
    validate_published_host_auth,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "host,expected",
    [
        (None, True),
        ("", True),
        ("   ", True),
        ("127.0.0.1", True),
        ("127.0.1.1", True),
        ("::1", True),
        ("[::1]", True),
        ("localhost", True),
        ("LOCALHOST", True),
        ("::ffff:127.0.0.1", True),
        ("0.0.0.0", False),
        ("::", False),
        ("[::]", False),
        ("100.113.57.90", False),
        ("192.168.1.25", False),
        ("ci.example.com", False),
    ],
)
def test_is_loopback_publish_host(host: str | None, expected: bool) -> None:
    assert is_loopback_publish_host(host) is expected


def test_create_app_refuses_non_loopback_without_admin_password(tmp_path: Path) -> None:
    base = dataclasses.replace(
        load_settings(),
        data_dir=tmp_path / "data",
        enable_worker=False,
        admin_password_env=None,
    )

    # Non-loopback without password must refuse to start
    with pytest.raises(RuntimeError, match="KONRO_ADMIN_PASSWORD"):
        create_app(dataclasses.replace(base, published_host="0.0.0.0"))

    with pytest.raises(RuntimeError, match="KONRO_ADMIN_PASSWORD"):
        validate_published_host_auth(dataclasses.replace(base, published_host="100.113.57.90"))

    # Non-loopback WITH admin password starts cleanly
    app_pw = create_app(
        dataclasses.replace(base, published_host="0.0.0.0", admin_password_env="s3cr3t-pass")
    )
    assert app_pw.state.admin_session is not None

    # Loopback without password starts cleanly (local / behind Tailscale Serve)
    app_lo = create_app(dataclasses.replace(base, published_host="127.0.0.1"))
    assert app_lo.state.admin_session is None

    # Unset published_host without password starts cleanly (Umbrel app_proxy mode)
    app_umbrel = create_app(dataclasses.replace(base, published_host=None))
    assert app_umbrel.state.admin_session is None


def test_vps_compose_and_license_files_present() -> None:
    license_text = (REPO_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text

    vps_compose = (REPO_ROOT / "docker-compose.vps.yml").read_text(encoding="utf-8")
    match = re.search(r"ghcr\.io/oni-giri/konro:0\.5\.0@sha256:[0-9a-f]{64}", vps_compose)
    assert match and "${KONRO_IMAGE:-${ACT_CI_IMAGE:-" + match[0] + "}}" in vps_compose
    guide = (REPO_ROOT / "docs" / "vps.md").read_text(encoding="utf-8")
    assert f"# KONRO_IMAGE={match[0]}" in guide
    assert "build:" not in vps_compose
    assert "ACT_CI_PUBLISHED_HOST" in vps_compose

    dev_compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    assert "ACT_CI_PUBLISHED_HOST" in dev_compose

    vps_doc = (REPO_ROOT / "docs" / "vps.md").read_text(encoding="utf-8")
    assert "master.key" in vps_doc
    assert "KONRO_MASTER_KEY" in vps_doc
    assert "Tailscale" in vps_doc
    assert "Rollback" in vps_doc


def _vps_block_after(marker: str) -> str:
    """The first ```bash block in docs/vps.md after `marker`, unindented."""
    text = (REPO_ROOT / "docs" / "vps.md").read_text(encoding="utf-8")
    after = text[text.index(marker):]
    start = after.index("```bash\n") + len("```bash\n")
    indent = len(after[:start].splitlines()[-1]) - len("```bash")
    return "\n".join(line[indent:] for line in after[start:after.index("```", start)].splitlines()) + "\n"


def test_going_back_to_act_ci_renames_the_settings_as_konro_used_them(tmp_path: Path) -> None:
    # Act-CI reads only ACT_CI_*: the rollback step of docs/vps.md must give it each value Konro
    # used, so it keeps the admin password, the Docker-in-jobs setting and the master key.
    import subprocess

    step = _vps_block_after("**Back to Act-CI**")
    (tmp_path / ".env").write_text(
        "# Konro\n"
        "KONRO_LISTEN_HOST=100.64.1.2\n"
        "ACT_CI_ADMIN_PASSWORD=old-password\n"
        "KONRO_ADMIN_PASSWORD=new-pass=word\n"
        "KONRO_ALLOW_DIND_JOBS=0\n"
        "KONRO_MASTER_KEY=k3y-0123456789abcdef\n"
        "ACT_CI_CONCURRENT_JOBS=2\n"
        "KONRO_CONCURRENT_JOBS=\n"
        "KONRO_CACHE_MAX_MB=''\n"
        "  KONRO_ARTIFACTS_DAYS=3\n"
        "export KONRO_PRUNE_UNTIL=48h\n"
        "ACT_CI_CSRF_SECRET=kept\n"
        "KONRO_CSRF_SECRET=\" \"\n"
        "# KONRO_IMAGE=ghcr.io/oni-giri/act-ci:0.4.1\n",
        encoding="utf-8",
    )
    done = subprocess.run(["sh", "-c", step], cwd=tmp_path, capture_output=True, text=True)
    assert (done.returncode, done.stdout, done.stderr) == (1, "", "")  # the final grep finds nothing
    assert (tmp_path / ".env").read_text(encoding="utf-8").splitlines() == [
        "# Konro",
        "ACT_CI_LISTEN_HOST=100.64.1.2",
        "ACT_CI_ADMIN_PASSWORD=new-pass=word",
        "ACT_CI_ALLOW_DIND_JOBS=0",
        "ACT_CI_MASTER_KEY=k3y-0123456789abcdef",
        "ACT_CI_CONCURRENT_JOBS=2",
        "  ACT_CI_ARTIFACTS_DAYS=3",
        "export ACT_CI_PRUNE_UNTIL=48h",
        "ACT_CI_CSRF_SECRET=kept",
        "# KONRO_IMAGE=ghcr.io/oni-giri/act-ci:0.4.1",
    ]
    assert (tmp_path / ".env.konro").read_text(encoding="utf-8").startswith("# Konro\nKONRO_LISTEN_HOST=")
