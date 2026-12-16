"""Browser tests: the built React app in a headless browser, against Konro started in-process.

Run them with ``pytest -m browser`` after building the app (``npm run build`` in ``frontend/``).
Chromium by default; ``--browser-name firefox`` (or ``webkit``, or ``chromium,firefox,webkit``)
picks the engines (``playwright install <name>`` first).
They're skipped in the default run, and when the build or Playwright is missing; set
``KONRO_REQUIRE_BROWSER_TESTS=1`` (as CI does) to fail instead of skipping.
"""

from __future__ import annotations

import dataclasses
import os
import shutil
import socket
import tempfile
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

import pytest

REPO = Path(__file__).resolve().parents[2]
BUILD_DIRS = (REPO / "frontend" / "dist", REPO / "src" / "act_ci" / "static" / "app")

def find_build() -> Path | None:
    # Test-only settings, never released under an ACT_CI_ name, so they have no alias.
    dist = os.environ.get("KONRO_UI_DIST")
    candidates = [Path(dist)] if dist else []
    for folder in [*candidates, *BUILD_DIRS]:
        if (folder / "build-manifest.json").is_file():
            return folder
    return None


def _required() -> bool:
    return os.environ.get("KONRO_REQUIRE_BROWSER_TESTS") == "1"


def _unavailable() -> str | None:
    if find_build() is None:
        return "no frontend build: run `npm ci && npm run build` in frontend/"
    try:
        import playwright.sync_api  # noqa: F401
    except ImportError:
        return "Playwright isn't installed: pip install playwright && playwright install chromium"
    return None


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    browser_items = [item for item in items if item.get_closest_marker("browser")]
    if not browser_items:
        return
    if "browser" not in (config.option.markexpr or ""):
        reason: str | None = "browser tests run only with -m browser"
    else:
        reason = _unavailable()
        if reason and _required():
            raise pytest.UsageError(f"Browser tests are required but can't run: {reason}")
    if reason:
        for item in browser_items:
            item.add_marker(pytest.mark.skip(reason=reason))


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@dataclass
class LiveApp:
    url: str
    app: Any
    build_dir: Path


BROWSER_TEST_PASSWORD = "browser-test-password-0123456789"


@contextmanager
def start_live_app(*, password: bool = False, **overrides: Any) -> Iterator[LiveApp]:
    """Konro on 127.0.0.1 in this process, serving the built app. No worker, no Docker.
    ``overrides`` replace Settings fields (for example ``artifacts_max_mb``)."""
    import uvicorn

    from act_ci.app import create_app
    from act_ci.cli import KEEP_ALIVE_SECONDS
    from act_ci.config import Settings

    found = find_build()
    assert found is not None
    port = _free_port()
    with tempfile.TemporaryDirectory(prefix="konro-browser-") as td:
        # An unchanged copy, so a rebuild during the run can't change files under the tests.
        build_dir = Path(shutil.copytree(found, Path(td) / "app"))
        settings = Settings(
            data_dir=Path(td) / "data",
            host="127.0.0.1",
            port=port,
            docker_host="unix:///nonexistent/docker.sock",
            act_binary="act",
            git_binary="git",
            docker_binary="docker",
            master_key_env="browser-test-master-key-0123456789abcdef0123",
            csrf_secret_env="browser-test-csrf-secret-0123456789abcdef01",
            admin_password_env=BROWSER_TEST_PASSWORD if password else None,
            allow_local_repos=True,
            prune_interval_seconds=0,
            prune_until="168h",
            enable_worker=False,
        )
        if overrides:
            settings = dataclasses.replace(settings, **overrides)
        app = create_app(settings)
        app.state.spa.dist_dir = build_dir
        server = uvicorn.Server(
            uvicorn.Config(
                app, host="127.0.0.1", port=port, log_level="warning", proxy_headers=False,
                # As the real server (cli.py): idle connections outlive every poll.
                timeout_keep_alive=KEEP_ALIVE_SECONDS,
            )
        )
        thread = threading.Thread(target=server.run, daemon=True)
        thread.start()
        deadline = time.monotonic() + 15
        while not server.started:
            if time.monotonic() > deadline or not thread.is_alive():
                raise RuntimeError("Konro didn't start for the browser tests")
            time.sleep(0.05)
        try:
            yield LiveApp(url=f"http://127.0.0.1:{port}", app=app, build_dir=build_dir)
        finally:
            server.should_exit = True
            thread.join(timeout=10)


BROWSER_NAMES = ("chromium", "firefox", "webkit")


def browser_names(config: pytest.Config) -> list[str]:
    """The engines ``--browser-name`` asks for (chromium by default), in order, without repeats."""
    names: list[str] = []
    for value in config.getoption("--browser-name") or ["chromium"]:
        for name in (n.strip().lower() for n in value.split(",")):
            if name not in BROWSER_NAMES:
                raise pytest.UsageError(f"--browser-name: {name!r} isn't one of {', '.join(BROWSER_NAMES)}")
            if name not in names:
                names.append(name)
    return names


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    # Several engines: every browser test runs once in each, with its own app (module fixtures
    # that depend on ``browser_name``), so data one engine's tests change can't affect another's.
    names = browser_names(metafunc.config)
    if len(names) > 1 and "browser_name" in metafunc.fixturenames:
        metafunc.parametrize("browser_name", names, scope="module")


@pytest.fixture(scope="module")
def browser_name(request: pytest.FixtureRequest) -> str:
    """The one engine asked for (several are parametrized by ``pytest_generate_tests``)."""
    return browser_names(request.config)[0]


@pytest.fixture(scope="module")
def live_app(browser_name: str) -> Iterator[LiveApp]:
    """Konro on 127.0.0.1 in this process, serving the built app. No worker, no Docker."""
    with start_live_app() as app:
        yield app


@pytest.fixture(scope="module")
def browser(browser_name: str) -> Iterator[Any]:
    from playwright.sync_api import Error, sync_playwright

    with sync_playwright() as pw:
        try:
            launched = getattr(pw, browser_name).launch()
        except Error as exc:
            if _required():
                raise
            pytest.skip(f"{browser_name} isn't available: run `playwright install {browser_name}` ({exc})")
        if browser_name == "firefox":
            _hide_aria_element_reflection(launched)
        _watch_for_the_old_name(launched)
        try:
            yield launched
        finally:
            launched.close()


# Playwright 1.65's Firefox (159) crashes the page (SIGSEGV) when page script reads
# ``ariaLabelledByElements`` after Playwright's role queries (get_by_role with a name) read it from
# their isolated world. The app never reads these properties, but axe and Playwright's main-world
# helpers do; without them both fall back to the ``aria-*`` id attributes. Playwright's isolated
# world still sees the browser's own properties. Only ``browser.new_context`` is patched: the tests
# make every page from a context.
_NO_ARIA_ELEMENTS = """for (const k of Object.getOwnPropertyNames(Element.prototype)) {
  if (/^aria[A-Z]\\w*Elements?$/.test(k)) delete Element.prototype[k];
}"""


def _hide_aria_element_reflection(browser: Any) -> None:
    new_context = browser.new_context

    def patched_new_context(*args: Any, **kwargs: Any) -> Any:
        context = new_context(*args, **kwargs)
        context.add_init_script(_NO_ARIA_ELEMENTS)
        return context

    browser.new_context = patched_new_context


# The old name never shows (ACT-54), in any state a test reaches: dialogs, menus, toasts, error
# states and anything else that only shows after an action, not just a page's first render. Every
# page of every context watches itself: after each change to the page, the next frame reads what a
# person would see or hear (the title, the rendered text, the names and hints in attributes, and
# alert, confirm and prompt messages), where a name the code split across elements or strings is
# whole again, and reports any spelling of the old name. A test fails when one of its pages showed
# it. check-brand.mjs reads the build's code; this reads what it renders. Its globals are named
# __test*, outside the app's __konro* names (test_web_names.py).
_OLD_NAME_WATCH = """((pattern) => {
  if (!/^https?:$/.test(location.protocol)) return;
  const oldName = new RegExp(pattern, "g");
  const ATTRIBUTES = ["aria-label", "aria-description", "alt", "title", "placeholder"];
  const seen = new Set();
  const found = [];
  const scan = (text) => {
    for (const m of text.matchAll(oldName)) {
      const around = text.slice(Math.max(0, m.index - 40), m.index + m[0].length + 40);
      if (seen.has(around)) continue;
      seen.add(around);
      found.push(around);
      Promise.resolve(window.__testSawTheOldName?.(around)).catch(() => {});
    }
  };
  const shown = () => {
    const parts = [document.title];
    if (document.body) {
      parts.push(document.body.innerText);
      for (const el of document.body.querySelectorAll(ATTRIBUTES.map((a) => `[${a}]`).join(","))) {
        for (const a of ATTRIBUTES) parts.push(el.getAttribute(a) ?? "");
      }
    }
    return parts.join("\\n");
  };
  let queued = false;
  const check = () => {
    queued = false;
    scan(shown());
  };
  new MutationObserver(() => {
    if (!queued) {
      queued = true;
      requestAnimationFrame(check);
    }
  }).observe(document, { subtree: true, childList: true, characterData: true, attributes: true });
  for (const name of ["alert", "confirm", "prompt"]) {
    const native = window[name];
    window[name] = function (message, ...rest) {
      scan(String(message ?? ""));
      return native.call(this, message, ...rest);
    };
  }
  Object.defineProperty(window, "__testOldNamesShown", { value: () => (check(), found) });
})"""
# Rendered names main's rebrand kept, beyond test_konro_brand.ALLOWED: API tokens keep their
# actci_ prefix, which the new-token dialog and the token list show.
RENDERED_KEPT = ("actci_",)
OLD_NAMES_SHOWN: list[str] = []
_watched_contexts: list[Any] = []


def _note_old_names(url: str, text: str) -> None:
    from tests.test_konro_brand import old_names

    OLD_NAMES_SHOWN.extend(f"{url}: {hit!r}" for hit in old_names(text, also_allowed=RENDERED_KEPT))


def _watch_for_the_old_name(browser: Any) -> None:
    import json

    from tests.test_konro_brand import OLD_NAME

    script = f"{_OLD_NAME_WATCH}({json.dumps(OLD_NAME.pattern)})"
    new_context = browser.new_context

    def watched_new_context(*args: Any, **kwargs: Any) -> Any:
        context = new_context(*args, **kwargs)
        context.expose_binding("__testSawTheOldName", lambda source, text: _note_old_names(source["frame"].url, text))
        context.add_init_script(script)
        _watched_contexts.append(context)
        context.on("close", lambda _: _watched_contexts.remove(context))
        return context

    browser.new_context = watched_new_context


def pytest_runtest_setup(item: pytest.Item) -> None:
    OLD_NAMES_SHOWN.clear()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    result = yield
    if item.get_closest_marker("browser") is not None:
        from playwright.sync_api import Error

        # What the open pages show now, frames not yet checked included.
        for context in list(_watched_contexts):
            for page in context.pages:
                try:
                    shown = page.evaluate("() => window.__testOldNamesShown?.() ?? []")
                except Error:
                    continue  # closed or navigating: what it showed was reported as it showed it
                for text in shown:
                    _note_old_names(page.url, text)
        assert OLD_NAMES_SHOWN == [], "a page showed the old name"
    return result

