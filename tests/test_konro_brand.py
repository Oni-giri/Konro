"""The server's side of the web interface says Konro, never Act-CI (ACT-54).

The admin API schema the app is typed from, and what the server answers for the web
interface: the app's page (index.html, as the server fills it in), its 503 pages, the login
page, and its errors. ``frontend/scripts/check-brand.mjs`` checks the built app itself.
"""

from __future__ import annotations

import dataclasses
import json
import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from act_ci.admin_api_schema import render_admin_openapi
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.security import ADMIN_SESSION_COOKIE_NAME, CSRF_COOKIE_NAME
from act_ci.spa import SPA_PAGE_PATTERNS
from tests.spa_build import ENTRY, write_build

ROOT = Path(__file__).resolve().parents[1]

# The old name in any spelling (Act-CI, Act CI, act_ci, actci, ActCi, ACT_CI), not inside a
# longer word: no letter before it, no lowercase letter after it. Case is spelled out because
# re.I would make the lookahead refuse uppercase letters too. Same rule as check-brand.mjs.
OLD_NAME = re.compile(r"(?<![A-Za-z])[Aa][Cc][Tt][-_ ]?[Cc][Ii](?![a-z])")

# Text that may keep the old name, because existing installations still use it as main's
# rebrand decided. Exact strings only.
ALLOWED = (
    # The Python package's folder: the 503 pages say where a build from source goes.
    "src/act_ci/",
    # The login and CSRF cookies keep their names, so an upgrade doesn't sign anyone out.
    f"{ADMIN_SESSION_COOKIE_NAME}=",
    f"{CSRF_COOKIE_NAME}=",
)
assert ADMIN_SESSION_COOKIE_NAME == "act_ci_admin_session" and CSRF_COOKIE_NAME == "act_ci_csrf_sid"

PASSWORD = "brand-test-password"


def old_names(text: str) -> list[str]:
    """Each place the old name appears outside the allowed strings, with text around it."""
    allowed = [(m.start(), m.end()) for literal in ALLOWED for m in re.finditer(re.escape(literal), text)]
    return [
        text[max(0, m.start() - 30):m.end() + 30]
        for m in OLD_NAME.finditer(text)
        if not any(start <= m.start() and m.end() <= end for start, end in allowed)
    ]


def response_text(resp) -> str:
    """Everything a browser gets: status line, every header (names and values), and the body."""
    headers = "\n".join(f"{name}: {value}" for name, value in resp.headers.multi_items())
    return f"{resp.status_code} {resp.request.url}\n{headers}\n\n{resp.text}"


def page_urls() -> list[str]:
    return [re.sub(r"\{[^}]+\}", "1", pattern) for pattern in SPA_PAGE_PATTERNS]


@pytest.mark.parametrize(
    "text",
    ["Act-CI", "Act CI", "act-ci:new-build", "actci", "__actCiEarlyReads", "ActCI", "ACT_CI_PORT", "X-Act-CI-Build"],
)
def test_the_check_finds_every_spelling(text: str) -> None:
    assert len(old_names(text)) == 1


def test_the_check_ignores_longer_words_and_allows_only_the_kept_names() -> None:
    assert old_names("react circle, exact city, enactCity, compact-cinema, Konro") == []
    assert old_names("copy it to src/act_ci/static/app; set-cookie: act_ci_csrf_sid=x") == []
    assert len(old_names("copy it to act_ci/static/app")) == 1
    assert len(old_names("act_ci_csrf_sid is a cookie")) == 1


def test_the_admin_api_schema_says_konro() -> None:
    schema = render_admin_openapi()
    assert json.loads(schema)["info"]["title"] == "Konro admin API"
    assert old_names(schema) == []
    committed = (ROOT / "frontend" / "src" / "api" / "openapi.json").read_text(encoding="utf-8")
    assert old_names(committed) == []
    types = (ROOT / "frontend" / "src" / "api" / "types.ts").read_text(encoding="utf-8")
    assert old_names(types) == []


def test_the_app_page_login_and_errors_say_konro(test_settings: Settings, tmp_path: Path) -> None:
    app = create_app(dataclasses.replace(test_settings, admin_password_env=PASSWORD))
    app.state.spa.dist_dir = write_build(tmp_path / "dist")
    found: dict[str, list[str]] = {}
    with TestClient(app) as c:
        answers = [c.get("/login"), c.get("/runs", follow_redirects=False), c.get("/admin/api/runs")]
        c.post("/login", data={"password": PASSWORD, "csrf_token": csrf(c)}, follow_redirects=False)
        answers += [c.get(url) for url in page_urls()]
        assert all(r.status_code == 200 and '<div id="root">' in r.text for r in answers[3:])
        answers += [
            c.get("/admin/api/session"),
            c.get("/admin/api/shell"),
            c.get("/admin/api/runs/run_missing"),
            c.get("/admin/api/no-such-route"),
            c.get("/no-such-page", headers={"Accept": "text/html"}),
            c.get("/ui-assets/app/assets/gone-AbCd1234.js"),
            c.get("/ui-assets/app/" + ENTRY),
            c.head("/"),
        ]
    with TestClient(create_app(test_settings), base_url="http://konro.example", client=("10.9.1.7", 1)) as outsider:
        answers += [outsider.get("/runs"), outsider.get("/admin/api/session")]
        assert answers[-1].status_code == 403
    for resp in answers:
        hits = old_names(response_text(resp))
        if hits:
            found[f"{resp.request.method} {resp.request.url.path} ({resp.status_code})"] = hits
    assert found == {}


@pytest.mark.parametrize("build", ["missing", "damaged"])
def test_the_503_pages_say_konro(test_settings: Settings, tmp_path: Path, build: str) -> None:
    app = create_app(test_settings)
    dist = tmp_path / "dist"
    if build == "damaged":
        write_build(dist)
        (dist / ENTRY).unlink()
    app.state.spa.dist_dir = dist
    with TestClient(app) as c:
        for url in page_urls():
            resp = c.get(url)
            assert resp.status_code == 503, url
            assert old_names(response_text(resp)) == [], url
    assert "Konro" in resp.text


def csrf(c: TestClient) -> str:
    match = re.search(r'name="csrf_token" value="([^"]+)"', c.get("/login").text)
    assert match, "the login page has no CSRF field"
    return match.group(1)
