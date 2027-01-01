"""The server says Konro, never Act-CI (ACT-54).

Everything a person or an agent can get from the server: every route the app registers (walked
from the app, so a new route is covered without editing this file) as it answers anonymous
visitors, a bearer token and a signed-in admin, errors included; the MCP tools and their
descriptions; the static files it serves as text (SVG titles, CSS, docs); the admin API schema
the app is typed from; the 503 pages; and the error messages written in the route modules'
source, which a test can't always reach. ``frontend/scripts/check-brand.mjs`` checks the built
app itself, and the browser tests check the text each page renders.
"""

from __future__ import annotations

import ast
import dataclasses
import html
import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from act_ci.admin_api_schema import render_admin_openapi
from act_ci.app import create_app
from act_ci.config import Settings
from act_ci.mcp_server import MCP_TOOLS_SPEC
from act_ci.models import TriggerRunRequest
from act_ci.overflow_config import Overflow, OverflowProfile
from act_ci.security import ADMIN_SESSION_COOKIE_NAME, CSRF_COOKIE_NAME
from act_ci.spa import SPA_PAGE_PATTERNS
from act_ci.ui_routes import ADMIN_PRINCIPAL, STATIC_DIR
from tests.spa_build import ENTRY, write_build

ROOT = Path(__file__).resolve().parents[1]

# What may sit between "Act" and "CI": nothing, spaces of any kind, hyphens and dashes of any
# kind, invisible joiners, dots, middle dots, and the quotes, commas and plus signs left between
# the parts of a split string ("Act"+"-CI").
SEPARATOR = r"""[\s\-_.,+'"`\u00ad\u00b7\u200b-\u200d\u2010-\u2015\u2022\u2060\u2212\ufeff]{0,10}"""
# The old name in any spelling (Act-CI, Act CI, Act‑CI, act_ci, actci, ActCi, ACT_CI, Act-CIs),
# not inside a longer word: no letter before it unless it starts a camel-case part
# (konroActCiReload), and no lowercase letter after it but a plural s. Case is spelled out because
# re.I would make the lookarounds refuse uppercase letters too. Same rule as check-brand.mjs.
OLD_NAME = re.compile(rf"(?:(?<![A-Za-z])[Aa]|(?<=[a-z])A)[Cc][Tt]{SEPARATOR}[Cc][Ii](?!s[a-z]|[a-rt-z])")

# Text that may keep the old name, because existing installations still use it as main's
# rebrand decided, or because it isn't ours to change. Exact strings only.
ALLOWED = (
    # The Python package's folder: the 503 pages say where a build from source goes.
    "src/act_ci/",
    # The folder a repository's own runner image is built from (runner_build.CONTEXT_DIR), which
    # repositories already have: the Repos page names it (check-brand.mjs allows it too).
    ".act-ci",
    # The CSRF cookie the login page sets keeps its name (as the login cookie does), so an
    # upgrade doesn't sign anyone out.
    f"{CSRF_COOKIE_NAME}=",
    # API tokens keep their actci_ prefix, so existing tokens still work and look the same; the
    # admin API lists each token's first characters.
    '"token_prefix":"actci_',
    # The old mark's address, which main kept for existing links (its picture says Konro).
    "/ui-assets/act-ci-mark.svg",
    # Omakase is a separate design system copied in as is (scripts/update_omakase.py); its
    # changelog credits a fix to the project under its old name.
    "the fix Act-CI made in its #10",
)
assert ADMIN_SESSION_COOKIE_NAME == "act_ci_admin_session" and CSRF_COOKIE_NAME == "act_ci_csrf_sid"

PASSWORD = "brand-test-password"
ORIGIN = "http://testserver"
# Served files that aren't text.
BINARY_SUFFIXES = {".woff2", ".png", ".ico", ".jpg", ".webp"}


def decode_escapes(text: str, css: bool = False) -> str:
    """Text with its escapes written out (\\u00a0, \\xA0, \\u{2011}, &nbsp;, &#8209;; in CSS
    also \\2011, and a ``content`` value's strings joined: ``"Ac" "t-CI"``), so a hidden spelling
    reads as the characters a person sees. Same rule as check-brand.mjs."""

    def char(hex_digits: str) -> str:
        code = int(hex_digits, 16)
        return chr(code) if code <= 0x10FFFF else "\ufffd"

    text = re.sub(r"\\u\{([0-9a-fA-F]{1,6})\}", lambda m: char(m[1]), text)
    text = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: char(m[1]), text)
    text = re.sub(r"\\x([0-9a-fA-F]{2})", lambda m: char(m[1]), text)
    text = html.unescape(text)
    if css:
        text = re.sub(r"\\([0-9a-fA-F]{1,6}) ?", lambda m: char(m[1]), text)
        text = re.sub(r"content\s*:[^;}]*", lambda m: re.sub(r"[\"']\s*[\"']", "", m[0]), text, flags=re.I)
    return text


def old_names(raw: str, css: bool = False, also_allowed: tuple[str, ...] = ()) -> list[str]:
    """Each place the old name appears outside the allowed strings, with text around it."""
    text = decode_escapes(raw, css)
    allowed = [
        (m.start(), m.end()) for literal in (*ALLOWED, *also_allowed) for m in re.finditer(re.escape(literal), text)
    ]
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


def registered_routes(routes: Any) -> Iterator[Any]:
    """Every route the app answers, with routers included by ``include_router`` walked into."""
    for route in routes:
        contexts = getattr(route, "effective_route_contexts", None)
        if contexts is not None:
            yield from registered_routes(contexts() if callable(contexts) else contexts)
        elif getattr(route, "methods", None):
            yield route


# The test case spellings rv-rb-a-1 found the first pattern missed are the last ten.
@pytest.mark.parametrize(
    "text",
    [
        "Act-CI", "Act CI", "act-ci:new-build", "actci", "__actCiEarlyReads", "ActCI", "ACT_CI_PORT",
        "X-Act-CI-Build", "Act\u2011CI", "Act\u2013CI", "Act\u00a0CI", "Act\\u00a0CI", "Act&nbsp;CI",
        "Act.CI", "Act - CI", "two Act-CIs", "konroActCiReload", "theAct-CI", "Act\u200b-CI",
        '"Act"+"-CI"', "children:[`Act`,`-`,`CI`]",
    ],
)
def test_the_check_finds_every_spelling(text: str) -> None:
    assert len(old_names(text)) == 1


def test_the_check_ignores_longer_words_and_allows_only_the_kept_names() -> None:
    assert old_names("react circle, exact city, enactCity, compact-cinema, contactCity, act. Circle, Konro") == []
    assert old_names("copy it to src/act_ci/static/app; set-cookie: act_ci_csrf_sid=x") == []
    assert len(old_names("copy it to act_ci/static/app")) == 1
    assert len(old_names("act_ci_csrf_sid is a cookie")) == 1
    assert len(old_names('content: "Act\\2011 CI"', css=True)) == 1
    assert len(old_names('.a:hover:after{content:"Ac" "t-CI"}', css=True)) == 1
    assert old_names('.a{grid-template-areas:"x ac" "t ci"}', css=True) == []


def test_the_admin_api_schema_says_konro() -> None:
    schema = render_admin_openapi()
    assert json.loads(schema)["info"]["title"] == "Konro admin API"
    assert old_names(schema) == []
    committed = (ROOT / "frontend" / "src" / "api" / "openapi.json").read_text(encoding="utf-8")
    assert old_names(committed) == []
    types = (ROOT / "frontend" / "src" / "api" / "types.ts").read_text(encoding="utf-8")
    assert old_names(types) == []


def test_the_mcp_tools_say_konro() -> None:
    assert old_names(json.dumps(MCP_TOOLS_SPEC, ensure_ascii=False)) == []


def test_the_route_modules_error_messages_say_konro(test_settings: Settings) -> None:
    """Every string written in a module that registers a route (errors only some states reach),
    and every message raised anywhere in the server (it may end up in an error answer)."""
    app = create_app(test_settings)
    modules = {route.endpoint.__module__ for route in registered_routes(app.routes)}
    assert {"act_ci.admin_api_repos", "act_ci.admin_api_admin", "act_ci.mcp_server", "act_ci.spa"} <= modules
    found: dict[str, list[str]] = {}

    def strings(node: ast.AST) -> Iterator[ast.Constant]:
        for child in ast.walk(node):
            if isinstance(child, ast.Constant) and isinstance(child.value, (str, bytes)):
                yield child

    for path in sorted((ROOT / "src" / "act_ci").rglob("*.py")):
        module = "act_ci." + ".".join(path.relative_to(ROOT / "src" / "act_ci").with_suffix("").parts)
        tree = ast.parse(path.read_text(encoding="utf-8"))
        nodes = strings(tree) if module in modules else (
            const for node in ast.walk(tree) if isinstance(node, ast.Raise) for const in strings(node)
        )
        for const in nodes:
            value = const.value.decode("utf-8") if isinstance(const.value, bytes) else const.value
            for hit in old_names(value):
                found.setdefault(f"{path.relative_to(ROOT)}:{const.lineno}", []).append(hit)
    assert found == {}


# The old name written as a product name (Act-CI, Act CI, ACT CI, Act-ci, Act\u2011CI's, the
# Act-CIs, and next to a colon, slash, dot or hyphen: "Act-CI: …", "Act-CI-managed", "Konro/Act-CI"),
# not as an identifier: a capital A, no word character or hyphen before it, and no word character
# right after it but a plural s, so act_ci, actci_, ACT_CI_PORT, X-Act-CI-Build, act-ci-runner/ and
# .act-ci stay out (lowercase identifiers fail the capital A).
PROSE_OLD_NAME = re.compile(rf"(?<![\w-])A[Cc][Tt]{SEPARATOR}[Cc][Ii](?![a-rt-z0-9_]|s\w)")
# Server text that may say the old name as prose: exact (file, text) pairs.
PROSE_ALLOWED = {
    # A comment in the SQL schema, outside any statement, so no database stores it; main's
    # rebrand left db.py as it was.
    ("src/act_ci/db.py", "-- One row per PR head commit Act-CI has seen."),
}


def test_every_server_string_says_konro_in_prose() -> None:
    """Every string literal in the server but docstrings: run errors, stop reasons and step-log
    lines (runner.py) reach the run page without passing a route module or a ``raise``, and the
    tests run no worker."""
    found: dict[str, list[str]] = {}
    allowed_used: set[tuple[str, str]] = set()
    for path in sorted((ROOT / "src" / "act_ci").rglob("*.py")):
        name = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"))
        docstrings = {
            id(node.body[0].value) for node in ast.walk(tree)
            if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
            and node.body and isinstance(node.body[0], ast.Expr) and isinstance(node.body[0].value, ast.Constant)
        }
        for const in ast.walk(tree):
            if not isinstance(const, ast.Constant) or not isinstance(const.value, (str, bytes)) or id(const) in docstrings:
                continue
            value = const.value.decode("utf-8", "replace") if isinstance(const.value, bytes) else const.value
            spans = []
            for allowed_file, text in PROSE_ALLOWED:
                if allowed_file == name:
                    for m in re.finditer(re.escape(text), value):
                        spans.append((m.start(), m.end()))
                        allowed_used.add((allowed_file, text))
            for m in PROSE_OLD_NAME.finditer(value):
                if not any(start <= m.start() and m.end() <= end for start, end in spans):
                    found.setdefault(f"{name}:{const.lineno}", []).append(value[max(0, m.start() - 30):m.end() + 30])
    assert found == {}
    assert allowed_used == PROSE_ALLOWED, "remove the allowed text that's gone"


@pytest.mark.parametrize(
    ("text", "prose"),
    [("Act-CI hit an error", True), ("than Act CI looks at", True), ("Act-CI's data folder", True),
     ("ACT CI", True), ("Act\u2011CI", True), ("ActCI", True), ("Act-CI: internal runner error", True),
     ("Act-CI-managed listener stopped", True), ("than Act-ci looks at", True), ("the Act-CI/Konro server", True),
     ("Konro/Act-CI listener stopped", True), ("Konro.Act-CI", True), ("the Act-CIs", True),
     ("ACT_CI_PORT", False), ("act-ci-runner/", False), ("src/act_ci/", False), (".act-ci", False),
     ("X-Act-CI-Build", False), ("act_ci_csrf_sid", False), ("actci_", False), ("Act-CI_x", False),
     ("Act-CIs_x", False), ("Act-CIsx", False)],
)
def test_the_prose_check_tells_a_name_from_an_identifier(text: str, prose: bool) -> None:
    assert bool(PROSE_OLD_NAME.search(text)) is prose


def test_the_served_static_files_say_konro(app_instance) -> None:
    found: dict[str, list[str]] = {}
    files = [p for p in sorted(STATIC_DIR.rglob("*")) if p.is_file() and "app" not in p.relative_to(STATIC_DIR).parts[:1]]
    assert {"konro-mark.svg", "konro-favicon.svg", "omakase.css"} <= {p.name for p in files}
    with TestClient(app_instance) as c:
        for path in files:
            if path.suffix in BINARY_SUFFIXES:
                continue
            resp = c.get(f"/ui-assets/{path.relative_to(STATIC_DIR).as_posix()}")
            assert resp.status_code == 200, path
            hits = old_names(response_text(resp), css=path.suffix == ".css")
            if hits:
                found[str(path.relative_to(STATIC_DIR))] = hits
    assert found == {}


def _seed(app) -> dict[str, str]:
    svc, db = app.state.service, app.state.db
    repo = svc.create_repo_admin(name="alpha", git_url="https://example.invalid/alpha.git", credential_type="none")
    run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo="alpha", ref="main"))
    db.finish_run(run.id, status="failed", exit_code=1, error_message="act exited with code 1")
    token, _ = svc.create_token(name="spare", role="viewer")
    return {"run_id": run.id, "repo_id": str(repo["id"]), "repo": "alpha", "token_id": str(token["id"]),
            "profile_id": "primary", "asset_path": "konro-mark.svg"}


# Path parameters that name nothing, for the "not found" answers.
MISSING = {"run_id": "run_missing", "repo_id": "999999", "repo": "no-such-repo", "token_id": "999999",
           "schedule_id": "999999", "commit_id": "999999", "file_id": "999999",
           "profile_id": "no-such-profile", "asset_path": "no-such.svg"}


def _fill(path: str, values: dict[str, str]) -> str:
    def one(m: re.Match[str]) -> str:
        assert m[1] in MISSING, f"add {m[1]} to MISSING and _seed: {path}"
        return values.get(m[1], MISSING[m[1]])

    return re.sub(r"\{(\w+)(?::\w+)?\}", one, path)


def test_every_route_answers_in_konros_name(test_settings: Settings, tmp_path: Path) -> None:
    app = create_app(dataclasses.replace(test_settings, admin_password_env=PASSWORD))
    app.state.spa.dist_dir = write_build(tmp_path / "dist")
    seeded = _seed(app)
    _, bearer_token = app.state.service.create_token(name="brand", role="operator")
    routes = sorted(
        ((route.path, method) for route in registered_routes(app.routes) for method in route.methods if method != "HEAD"),
        # Signing out last, so the admin stays signed in for every other route.
        key=lambda item: (item[0] == "/logout", item),
    )
    assert len(routes) > 60 and ("/admin/api/dependency-cache/clear", "POST") in routes
    found: dict[str, list[str]] = {}
    answered: set[tuple[str, str]] = set()

    def scan(resp) -> None:
        hits = old_names(response_text(resp))
        if hits:
            found[f"{resp.request.method} {resp.request.url.path} ({resp.status_code})"] = hits

    with (
        TestClient(app, follow_redirects=False) as anon,
        TestClient(app, follow_redirects=False, headers={"Authorization": f"Bearer {bearer_token}"}) as bearer,
        TestClient(app, follow_redirects=False) as admin,
    ):
        admin.post("/login", data={"password": PASSWORD, "csrf_token": csrf(admin)})
        admin_headers = {"Origin": ORIGIN, "X-CSRF-Token": admin.get("/admin/api/session").json()["csrf_token"]}
        # Nothing found first, then the seeded rows (changes last, so they don't hide reads).
        for values, methods in ((MISSING, None), (seeded, {"GET"}), (seeded, {"POST", "PUT", "DELETE", "PATCH"})):
            for path, method in routes:
                if methods is not None and method not in methods:
                    continue
                url = _fill(path, values) + ("?timeout_seconds=0" if path.endswith("/wait") else "")
                for client, headers in ((anon, {}), (bearer, {}), (admin, admin_headers)):
                    body = None if method == "GET" else {}
                    resp = client.request(method, url, json=body, headers=headers)
                    assert resp.status_code < 500 or resp.status_code == 503, (method, url, resp.status_code, resp.text)
                    scan(resp)
                    answered.add((path, method))
        # MCP: what an agent reads, and its errors.
        rpc = {"Accept": "application/json, text/event-stream"}

        def mcp(method: str, params: dict[str, Any] | None = None) -> Any:
            resp = bearer.post("/mcp", headers=rpc, json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
            scan(resp)
            return resp

        mcp("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}, "clientInfo": {"name": "brand", "version": "1"}})
        tools = mcp("tools/list").json()["result"]["tools"]
        assert len(tools) > 10
        for tool in tools:
            mcp("tools/call", {"name": tool["name"], "arguments": {}})
        for method in ("resources/list", "prompts/list", "no/such-method"):
            mcp(method)
        scan(anon.post("/mcp", headers=rpc, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}))
        # Pages and assets that don't exist, and a foreign client.
        scan(anon.get("/no-such-page", headers={"Accept": "text/html"}))
        scan(admin.get("/ui-assets/app/assets/gone-AbCd1234.js"))
        scan(admin.get("/ui-assets/app/" + ENTRY))
        scan(admin.head("/"))
    assert answered == set(routes)
    # Also scan overflow admin routes with a configured profile so 200 and 404 responses are checked.
    overflow_cfg = Overflow.from_profiles(
        (OverflowProfile(id="primary", api_key="brand-test-key", repos=("*",)),)
    )
    overflow_app = create_app(
        dataclasses.replace(test_settings, admin_password_env=PASSWORD, overflow=overflow_cfg)
    )
    with TestClient(overflow_app, follow_redirects=False) as overflow_admin:
        overflow_admin.post("/login", data={"password": PASSWORD, "csrf_token": csrf(overflow_admin)})
        ov_headers = {
            "Origin": ORIGIN,
            "X-CSRF-Token": overflow_admin.get("/admin/api/session").json()["csrf_token"],
        }
        for method, url, payload, expected in (
            ("GET", "/admin/api/overflow", None, 200),
            ("PUT", "/admin/api/overflow/pause", {"paused": True}, 200),
            ("PUT", "/admin/api/overflow/profiles/primary/pause", {"paused": True}, 200),
            ("PUT", "/admin/api/overflow/profiles/no-such-profile/pause", {"paused": True}, 404),
        ):
            resp = overflow_admin.request(method, url, json=payload, headers=ov_headers)
            assert resp.status_code == expected, (method, url, resp.status_code, resp.text)
            scan(resp)
    with TestClient(create_app(test_settings), base_url="http://konro.example", client=("10.9.1.7", 1)) as outsider:
        # Refused, so the scan covers the refusal messages.
        for url, status in (("/runs", 403), ("/admin/api/session", 403), ("/api/v1/runs", 401)):
            resp = outsider.get(url)
            assert resp.status_code == status, url
            scan(resp)
    assert found == {}


def test_the_app_page_login_and_errors_say_konro(test_settings: Settings, tmp_path: Path) -> None:
    app = create_app(dataclasses.replace(test_settings, admin_password_env=PASSWORD))
    app.state.spa.dist_dir = write_build(tmp_path / "dist")
    found: dict[str, list[str]] = {}
    with TestClient(app) as c:
        answers = [c.get("/login"), c.get("/runs", follow_redirects=False), c.get("/admin/api/runs")]
        c.post("/login", data={"password": PASSWORD, "csrf_token": csrf(c)}, follow_redirects=False)
        answers += [c.get(url) for url in page_urls()]
        assert all(r.status_code == 200 and '<div id="root">' in r.text for r in answers[3:])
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
