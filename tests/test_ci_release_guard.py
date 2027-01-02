"""Unit tests for CI release guard and Level 4 image verification helpers."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]


def _load_script(name: str):
    path = REPO_ROOT / "scripts" / f"{name}.py"
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


guard = _load_script("ci_release_guard")
level4 = _load_script("level4_umbrelos_verify")


def _write_fake_repo(root: Path, py_ver: str, init_ver: str) -> None:
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "act-ci"\nversion = "{py_ver}"\n',
        encoding="utf-8",
    )
    init_file = root / "src" / "act_ci" / "__init__.py"
    init_file.parent.mkdir(parents=True, exist_ok=True)
    init_file.write_text(f'__version__ = "{init_ver}"\n', encoding="utf-8")


def test_real_repo_version_is_consistent() -> None:
    version = guard.check_version(REPO_ROOT)
    assert guard.SEMVER_RE.match(version)


def test_check_version_matches_tag(tmp_path: Path) -> None:
    _write_fake_repo(tmp_path, "0.1.7", "0.1.7")
    assert guard.check_version(tmp_path, tag="v0.1.7") == "0.1.7"


def test_check_version_rejects_mismatch_between_files(tmp_path: Path) -> None:
    _write_fake_repo(tmp_path, "0.1.7", "0.1.6")
    with pytest.raises(ValueError, match="Version mismatch"):
        guard.check_version(tmp_path)


def test_check_version_rejects_tag_mismatch_or_bad_format(tmp_path: Path) -> None:
    _write_fake_repo(tmp_path, "0.1.7", "0.1.7")
    with pytest.raises(ValueError, match="does not match package version"):
        guard.check_version(tmp_path, tag="v0.1.6")
    with pytest.raises(ValueError, match="must match vX.Y.Z"):
        guard.check_version(tmp_path, tag="0.1.7")


def _completed(rc: int, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=rc, stdout=stdout, stderr=stderr)


def test_check_not_published_passes_when_neither_exists() -> None:
    calls: list[list[str]] = []

    def runner(cmd):
        calls.append(list(cmd))
        if cmd[0] == "docker":
            return _completed(1, stderr=f"ERROR: {cmd[-1]}: not found")
        return _completed(1, stderr="gh: Not Found (HTTP 404)")

    guard.check_not_published(
        images=["ghcr.io/oni-giri/konro", "ghcr.io/oni-giri/act-ci"],
        version="0.1.7",
        repo="Oni-giri/Konro",
        runner=runner,
    )
    assert [cmd[-1] for cmd in calls] == [
        "ghcr.io/oni-giri/konro:0.1.7", "ghcr.io/oni-giri/act-ci:0.1.7",
        "repos/Oni-giri/Konro/releases/tags/v0.1.7",
    ]


def test_check_not_published_blocks_existing_ghcr_tag() -> None:
    def runner(cmd):
        assert cmd[0] == "docker"
        return _completed(0, stdout="Name: ghcr.io/oni-giri/act-ci:0.1.6\n")

    with pytest.raises(RuntimeError, match="Refusing to publish: ghcr.io/oni-giri/act-ci:0.1.6 already exists"):
        guard.check_not_published(
            images=["ghcr.io/oni-giri/act-ci"],
            version="0.1.6",
            repo="Oni-giri/Konro",
            runner=runner,
        )


def test_check_not_published_fails_closed_on_registry_error() -> None:
    def runner(cmd):
        return _completed(1, stderr="ERROR: unauthorized: authentication required")

    with pytest.raises(RuntimeError, match="Failed to verify whether"):
        guard.check_not_published(
            images=["ghcr.io/oni-giri/act-ci"],
            version="0.1.7",
            runner=runner,
        )


def test_check_not_published_blocks_existing_github_release() -> None:
    def runner(cmd):
        if cmd[0] == "docker":
            return _completed(1, stderr="manifest unknown")
        return _completed(0, stdout='{"tag_name": "v0.1.7"}')

    with pytest.raises(RuntimeError, match="GitHub Release 'v0.1.7' already exists"):
        guard.check_not_published(
            images=["ghcr.io/oni-giri/act-ci"],
            version="0.1.7",
            repo="Oni-giri/Konro",
            runner=runner,
        )


def test_check_not_published_fails_closed_on_gh_error() -> None:
    def runner(cmd):
        if cmd[0] == "docker":
            return _completed(1, stderr="not found")
        return _completed(1, stderr="HTTP 502 Bad Gateway")

    with pytest.raises(RuntimeError, match="Failed to verify whether GitHub Release"):
        guard.check_not_published(
            images=["ghcr.io/oni-giri/act-ci"],
            version="0.1.7",
            repo="Oni-giri/Konro",
            runner=runner,
        )


SAMPLE_UMBREL_COMPOSE = """version: "3.7"

services:
  app_proxy:
    environment:
      APP_HOST: yakitori-act-ci_web_1
      # Keep comments intact
      PROXY_AUTH_WHITELIST: "/api/*,/mcp,/mcp/*"

  docker:
    image: docker:27.2.0-dind@sha256:d1d6d5265119696d8fa9b883f813953c560c5d87ea128a57681239b576f62997
    privileged: true

  web:
    image: ghcr.io/oni-giri/act-ci:0.1.5@sha256:729e1288f8f21585489020e080826e32bdc5415c5aa244c6aa18dcc8d59f4335
    user: "1000:1000"
    volumes:
      - ${APP_DATA_DIR}/data/app:/data
"""

SAMPLE_UMBREL_MANIFEST = """manifestVersion: 2
id: yakitori-act-ci
name: Act-CI
version: "0.1.5"
port: 8755
"""


def test_patch_umbrel_package_rewrites_only_web_image_and_version(tmp_path: Path) -> None:
    pkg = tmp_path / "yakitori-act-ci"
    pkg.mkdir()
    (pkg / "docker-compose.yml").write_text(SAMPLE_UMBREL_COMPOSE, encoding="utf-8")
    (pkg / "umbrel-app.yml").write_text(SAMPLE_UMBREL_MANIFEST, encoding="utf-8")

    new_img = "ghcr.io/oni-giri/konro:0.1.7@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
    guard.patch_umbrel_package(pkg, image_ref=new_img, version="0.1.7")

    patched_compose = (pkg / "docker-compose.yml").read_text(encoding="utf-8")
    assert f"    image: {new_img}\n" in patched_compose
    # DinD sidecar image and comments stay untouched
    assert "docker:27.2.0-dind@sha256:d1d6d5265119696d8fa9b883f813953c560c5d87ea128a57681239b576f62997" in patched_compose
    assert "# Keep comments intact" in patched_compose
    assert "${APP_DATA_DIR}/data/app:/data" in patched_compose
    assert "0.1.5" not in patched_compose

    patched_manifest = (pkg / "umbrel-app.yml").read_text(encoding="utf-8")
    assert 'version: "0.1.7"\n' in patched_manifest


def test_level4_assert_web_container_matches_passes_and_catches_stale_image() -> None:
    digest = "sha256:" + "a" * 64
    expected_img = f"127.0.0.1:5000/oni-giri/konro:level4-test@{digest}"
    sha = "deadbeef" * 5

    container_info = {"Config": {"Image": expected_img}}
    image_info = {
        "RepoDigests": [f"127.0.0.1:5000/oni-giri/konro@{digest}"],
        "Config": {"Labels": {"org.opencontainers.image.revision": sha}},
    }

    level4.assert_web_container_matches(
        container_info=container_info,
        image_info=image_info,
        installed_version="0.1.7",
        expected_image=expected_img,
        expected_version="0.1.7",
        expected_revision=sha,
    )

    # Stale 0.1.5 store image must fail loudly
    with pytest.raises(AssertionError, match="Config.Image mismatch"):
        level4.assert_web_container_matches(
            container_info={"Config": {"Image": "ghcr.io/oni-giri/act-ci:0.1.5@sha256:729e1288"}},
            image_info=image_info,
            installed_version="0.1.7",
            expected_image=expected_img,
            expected_version="0.1.7",
            expected_revision=sha,
        )

    # Wrong digest in RepoDigests must fail
    with pytest.raises(AssertionError, match="RepoDigests"):
        level4.assert_web_container_matches(
            container_info=container_info,
            image_info={
                "RepoDigests": ["127.0.0.1:5000/oni-giri/konro@sha256:" + "b" * 64],
                "Config": {"Labels": {"org.opencontainers.image.revision": sha}},
            },
            installed_version="0.1.7",
            expected_image=expected_img,
            expected_version="0.1.7",
            expected_revision=sha,
        )

    # Wrong revision label must fail
    with pytest.raises(AssertionError, match="revision mismatch"):
        level4.assert_web_container_matches(
            container_info=container_info,
            image_info={
                "RepoDigests": [f"127.0.0.1:5000/oni-giri/konro@{digest}"],
                "Config": {"Labels": {"org.opencontainers.image.revision": "0" * 40}},
            },
            installed_version="0.1.7",
            expected_image=expected_img,
            expected_version="0.1.7",
            expected_revision=sha,
        )

    # Wrong installed act_ci.__version__ must fail
    with pytest.raises(AssertionError, match="__version__ mismatch"):
        level4.assert_web_container_matches(
            container_info=container_info,
            image_info=image_info,
            installed_version="0.1.5",
            expected_image=expected_img,
            expected_version="0.1.7",
            expected_revision=sha,
        )


@pytest.mark.parametrize("existing", ["konro", "act-ci"])
def test_guard_checks_for_duplicate_versions_in_both_destinations(existing):
    def runner(cmd):
        if cmd[-1] == f"ghcr.io/oni-giri/{existing}:0.4.2":
            return _completed(0)
        return _completed(1, stderr="manifest unknown")

    with pytest.raises(RuntimeError, match=rf"{existing}:0\.4\.2 already exists"):
        guard.check_not_published(
            images=["ghcr.io/oni-giri/konro", "ghcr.io/oni-giri/act-ci"],
            version="0.4.2",
            runner=runner,
        )


def test_guard_fails_closed_when_canonical_package_access_is_denied():
    def runner(cmd):
        return _completed(1, stderr="could not read credentials: helper not found")

    with pytest.raises(RuntimeError, match="Failed to verify whether ghcr.io/oni-giri/konro"):
        guard.check_not_published(
            images=["ghcr.io/oni-giri/konro", "ghcr.io/oni-giri/act-ci"],
            version="0.4.2",
            runner=runner,
        )


def test_verify_released_index_checks_digest_and_both_architectures():
    ref = "ghcr.io/oni-giri/konro:0.4.2"
    published_digest = "sha256:" + "a" * 64
    manifests = [
        {"platform": {"os": "linux", "architecture": "amd64"}},
        {"platform": {"os": "linux", "architecture": "arm64"}},
        {"platform": {"os": "unknown", "architecture": "unknown"}},
    ]

    def runner(cmd):
        assert cmd == [
            "docker", "buildx", "imagetools", "inspect", ref,
            "--format", "{{json .Manifest}}",
        ]
        return _completed(0, stdout=json.dumps({
            "digest": published_digest,
            "manifests": manifests,
        }))

    guard.verify_image(ref, digest=published_digest, runner=runner)
    with pytest.raises(RuntimeError, match="resolves to"):
        guard.verify_image(ref, digest="sha256:" + "b" * 64, runner=runner)
    manifests.pop(1)
    with pytest.raises(RuntimeError, match="missing the following platforms: linux/arm64"):
        guard.verify_image(ref, digest=published_digest, runner=runner)


def test_release_ci_uploads_the_screenshots_from_where_the_script_writes_them():
    # The upload once read a folder the script no longer wrote to and passed with nothing in it.
    import yaml

    workflow = yaml.safe_load((REPO_ROOT / ".github" / "workflows" / "ci-publish.yml").read_text(encoding="utf-8"))
    job = next(j for j in workflow["jobs"].values()
               if any("capture_ui_screenshots.py" in s.get("run", "") for s in j.get("steps", [])))
    steps = job["steps"]
    capture = next(i for i, s in enumerate(steps) if "capture_ui_screenshots.py" in s.get("run", ""))
    upload = next(s for s in steps[capture + 1:] if str(s.get("uses", "")).startswith("actions/upload-artifact@"))
    folder = job["env"]["UI_SCREENSHOTS_DIR"]
    assert folder.startswith("/")
    assert 'capture_ui_screenshots.py --out "$UI_SCREENSHOTS_DIR"' in steps[capture]["run"]
    assert upload["with"]["path"] == "${{ env.UI_SCREENSHOTS_DIR }}"
    assert upload["with"]["if-no-files-found"] == "error"


def test_release_requires_registry_access_and_anonymous_verification():
    import yaml

    jobs = yaml.safe_load(
        (REPO_ROOT / ".github/workflows/ci-publish.yml").read_text()
    )["jobs"]
    publish = jobs["publish-multiarch"]
    verify_if = jobs["level4-umbrel-package-checks"]["if"]
    assert "(github.event_name == 'workflow_dispatch' && needs.publish-multiarch.result == 'skipped')" in verify_if
    assert "registry-access" in publish["needs"]
    assert jobs["registry-access"]["permissions"]["packages"] == "write"
    assert jobs["registry-access"]["if"] == "github.event_name == 'push' || inputs.check_registry || inputs.only_registry"
    assert publish["if"] == "github.event_name != 'workflow_dispatch'"
    meta = next(step for step in publish["steps"] if step.get("id") == "meta")
    assert meta["with"]["flavor"] == "latest=false"
    verify = next(step for step in publish["steps"] if step.get("id") == "verify")["run"]
    assert verify.index("DOCKER_CONFIG") < verify.index("verify-image")
    assert 'for repo in "$KONRO_IMAGE_REPO" "$KONRO_COMPAT_IMAGE_REPO"' in verify
    assert 'docker pull "$repo:' in verify


def test_registry_preflight_is_anonymous_then_checks_write_without_publishing(monkeypatch):
    access = _load_script("ci_package_access")
    calls = []

    def request(method, path, auth="", *, expect=200):
        calls.append((method, path, auth, expect))
        if path.startswith("/token"):
            return b'{"token":"write"}' if auth else b'{"token":"read"}', ""
        if method == "GET":
            return b'{"tags":["bootstrap"]}', ""
        if method == "POST":
            return b"", "/v2/oni-giri/konro/blobs/upload/abc-1.23"
        return b"", ""

    monkeypatch.setattr(access, "request", request)
    access.check("ghcr.io/oni-giri/konro", "user", "dummy")
    assert [c[0] for c in calls] == ["GET", "GET", "GET", "POST", "DELETE"]
    assert calls[0][2] == "" and calls[1][2] == "Bearer read"
    assert calls[2][2].startswith("Basic ")
    assert calls[3][2:] == ("Bearer write", 202) and calls[4][2:] == ("Bearer write", 204)
    assert all("/manifests/" not in c[1] for c in calls)


@pytest.mark.parametrize("failure", ["private", "uninitialized", "write", "redirect", "wrong_package"])
def test_preflight_stops_before_writing_a_tag(monkeypatch, failure):
    access = _load_script("ci_package_access")
    methods = []

    def request(method, path, auth="", *, expect=200):
        methods.append(method)
        if failure == "private" or (failure == "write" and method == "POST"):
            raise RuntimeError("denied")
        if "token?" in path:
            return b'{"token":"fake"}', ""
        if method == "GET":
            return (b'{"tags":[]}' if failure == "uninitialized" else b'{"tags":["a"]}'), ""
        if failure == "redirect":
            return b"", "https://example.org/v2/oni-giri/konro/blobs/uploads/id"
        return b"", "/v2/oni-giri/act-ci/blobs/uploads/id"

    monkeypatch.setattr(access, "request", request)
    with pytest.raises(RuntimeError):
        access.check("ghcr.io/oni-giri/konro", "user", "dummy")
    assert "DELETE" not in methods
    if failure in ("private", "uninitialized"):
        assert "POST" not in methods


def test_package_access_reports_both_outcomes_without_response_bodies(monkeypatch, capsys):
    access = _load_script("ci_package_access")
    for name in ("KONRO_IMAGE_REPO", "KONRO_COMPAT_IMAGE_REPO", "GH_TOKEN", "GITHUB_ACTOR"):
        monkeypatch.setenv(name, name)
    calls = []

    def check(image, actor, password):
        calls.append(image)
        if image == "KONRO_IMAGE_REPO":
            raise access.AccessFailure("Could not request Actions upload access (HTTP 403)")
        raise ValueError("synthetic-confidential-response")

    monkeypatch.setattr(access, "check", check)
    assert access.main() == 1
    assert calls == ["KONRO_IMAGE_REPO", "KONRO_COMPAT_IMAGE_REPO"]
    output = capsys.readouterr().err
    assert "HTTP 403" in output and "ValueError" in output
    assert "synthetic-confidential-response" not in output


@pytest.mark.parametrize("ready_on,boots,removed", [(1, 1, 0), (2, 2, 1), (3, 2, 2)])
def test_level4_requires_a_ready_disposable_os(tmp_path, ready_on, boots, removed):
    # Execute the same boot script with no real Docker binary or clock waits.
    script = REPO_ROOT / "scripts" / "level4_boot.sh"
    stub = r"""
    boots=0
    sleep() { SECONDS=$((SECONDS + 120)); }
    timeout() { shift 3; "$@"; }
    docker() {
        case "$1" in
          pull|inspect) return 0 ;;
          run) boots=$((boots + 1)); echo "boot"; [[ "$*" == *" -v /data "* ]] ;;
          rm) echo "remove"; [[ "$*" == "rm -f -v umbrelos-test" ]] ;;
          exec)
            if [[ "$3" == "systemctl" ]]; then
                echo PRIVATE_REGISTRY_REPLY >&2
                [[ "$5" == "docker" ]] && echo active
                return 1
            fi
            echo "PRIVATE_REGISTRY_REPLY"
            [[ "$*" == "exec umbrelos-test umbreld client appStore.registry.query" ]] && ((boots == ready_on))
            ;;
          *) return 2 ;;
        esac
    }
    source "$1"
    """
    p = subprocess.run(
        ["/bin/bash", "-c", stub, "probe", str(script)], check=False, capture_output=True, text=True,
        env={"PATH": str(tmp_path), "ready_on": str(ready_on)}, timeout=5,
    )
    assert (p.returncode == 0) == (ready_on <= 2), p
    assert "PRIVATE_REGISTRY_REPLY" not in p.stdout + p.stderr
    assert p.stdout.splitlines().count("boot") == boots
    assert p.stdout.splitlines().count("remove") == removed
    assert p.stdout.splitlines().count("umbreld unit unavailable") == removed


@pytest.mark.parametrize("timeout", [True, False])
def test_level4_stuck_command_has_a_limit_and_hides_args(monkeypatch, timeout):
    def execute(args, **kw):
        assert kw["timeout"] == 180
        if timeout:
            raise subprocess.TimeoutExpired(args, 180, "private output")
        return subprocess.CompletedProcess(args, 1, "private output", "private error")

    monkeypatch.setattr(level4.subprocess, "run", execute)
    with pytest.raises(RuntimeError, match="timed out" if timeout else "exit code") as exc:
        level4.run_cmd(["docker", "private arg"])
    assert "private" not in str(exc.value)
    if timeout:
        assert exc.value.__suppress_context__ and exc.value.__cause__ is None
