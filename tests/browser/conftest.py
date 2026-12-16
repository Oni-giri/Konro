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
# world still sees the browser's own properties. Only ``browser.new_context`` is patched:
# ``browser.new_page`` makes its context through it (``_watch_for_the_old_name``).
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
# states and anything else that only shows after an action, not just a page's first render.
# Every frame of every page of every context reads, as the page changes, the text that changed
# (its nearest enclosing block's text, so a name split across inline elements is whole again;
# hidden text too), the title, the user-visible attributes the app sets (names, hints, button and
# input values, and every attribute the built CSS shows with attr()), and alert, confirm and
# prompt messages. A MutationObserver runs the old-name pattern over those strings and keeps only
# the hits: no layout, no timers, no work per frame. Each new hit goes to the test process at
# once, through a binding, so a page that navigates away, to any origin, has already reported it
# (WebKit still drops the report of a popup that closes itself; the app opens none). The test
# checks the hits when it ends, after each page reads its text a last time and its reports have
# arrived, or before a test closes the page. check-brand.mjs reads the build's
# code and CSS; this reads what it renders. Its globals are named __test*, outside the app's
# __konro* names (test_web_names.py).
_OLD_NAME_WATCH = """((pattern, kept, attributes) => {
  if (Object.hasOwn(window, "__testFlushOldNames")) return;  // WebKit runs it again in a reused window
  const oldName = new RegExp(pattern, "g");
  // Their text runs on with the text around them, so the text recorded is their parent's.
  const INLINE = new Set(["A", "ABBR", "B", "BDI", "BDO", "CITE", "CODE", "DATA", "DEL", "DFN", "EM",
    "I", "INS", "KBD", "LABEL", "MARK", "Q", "S", "SAMP", "SMALL", "SPAN", "STRONG", "SUB", "SUP",
    "TIME", "U", "VAR"]);
  const NOT_SHOWN = new Set(["SCRIPT", "STYLE", "NOSCRIPT", "TEMPLATE"]);
  const blockOf = (node) => {
    let el = node.nodeType === Node.ELEMENT_NODE ? node : node.parentElement;
    while (el && INLINE.has(el.tagName) && el.parentElement) el = el.parentElement;
    return el;
  };
  // An element's text as it reads: inline text runs on, a line break between blocks.
  const textOf = (root) => {
    const parts = [];
    let last = null;
    const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    for (let node = walker.nextNode(); node; node = walker.nextNode()) {
      const block = blockOf(node);
      if (!block || NOT_SHOWN.has(block.tagName)) continue;
      if (block !== last) parts.push("\\n");
      last = block;
      parts.push(node.data);
    }
    return parts.join("");
  };
  const selector = attributes.map((a) => `[${a}]`).join(",");
  const hits = new Set();
  const reports = new Set();
  // Looked up each time: a window reused for a new document gets that document's binding.
  const report = (hit) => {
    const sent = (async () => window.__testSawTheOldName(location.href, hit))().catch(() => {});
    reports.add(sent);
    sent.then(() => reports.delete(sent));
  };
  // Text is checked as it's recorded and only hits are kept: the page's memory holds no copy of
  // what it showed (test_repos looks for secrets there).
  const record = (text) => {
    if (!text) return;
    let spans;
    for (const m of text.matchAll(oldName)) {
      const end = m.index + m[0].length;
      spans ??= kept.flatMap((k) => {
        const found = [];
        for (let at = text.indexOf(k); at !== -1; at = text.indexOf(k, at + 1)) found.push([at, at + k.length]);
        return found;
      });
      const hit = text.slice(Math.max(0, m.index - 40), end + 40);
      if (!hits.has(hit) && !spans.some(([from, to]) => from <= m.index && end <= to)) {
        hits.add(hit);
        report(hit);
      }
    }
  };
  // The last string a regular expression matched stays readable (RegExp.input): make it this.
  const forget = () => /-/.exec("-");
  const recordAttribute = (el, a) => {
    if (a !== "value" || el.tagName === "INPUT" || el.tagName === "BUTTON") record(el.getAttribute(a));
  };
  const recordAttributes = (el) => {
    for (const a of attributes) recordAttribute(el, a);
  };
  const recordPage = () => {
    record(document.title);
    if (document.body) {
      record(textOf(document.body));
      for (const el of document.body.querySelectorAll(selector)) recordAttributes(el);
    }
  };
  const observer = new MutationObserver((records) => {
    const blocks = new Set();
    for (const r of records) {
      if (r.type === "attributes") {
        recordAttribute(r.target, r.attributeName);
        continue;
      }
      const block = blockOf(r.target);
      if (block) blocks.add(block);
      for (const node of r.addedNodes) {
        if (node.nodeType !== Node.ELEMENT_NODE) continue;
        recordAttributes(node);
        for (const el of node.querySelectorAll(selector)) recordAttributes(el);
      }
    }
    for (const block of blocks) {
      if (block.tagName === "HEAD" || block.tagName === "HTML") record(document.title);
      else if (!NOT_SHOWN.has(block.tagName)) record(textOf(block));
    }
    forget();
  });
  const observe = () => observer.observe(document, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: attributes });
  let observed = document;
  observe();
  // A popup or frame that leaves its first about:blank for a same-origin page keeps this window,
  // and these listeners, for the new document, but the browser doesn't run this script again.
  addEventListener("DOMContentLoaded", () => {
    if (document === observed) return;
    observed = document;
    observe();
    recordPage();
    forget();
  });
  for (const name of ["alert", "confirm", "prompt"]) {
    const native = window[name];
    window[name] = function (...args) {
      try {
        record(args.slice(0, name === "prompt" ? 2 : 1).map((v) => (v === undefined ? "" : String(v))).join("\\n"));
        forget();
      } catch {}
      return native.apply(this, args);
    };
  }
  Object.defineProperty(window, "__testFlushOldNames", {
    value: async () => {
      recordPage();
      forget();
      await Promise.all(reports);
    },
  });
})"""
# Attributes whose value a person sees or hears; the built CSS's attr() names are added.
WATCHED_ATTRIBUTES = ("aria-label", "aria-description", "aria-placeholder", "aria-roledescription",
                      "aria-valuetext", "alt", "title", "placeholder", "value")
# Rendered names main's rebrand kept, beyond test_konro_brand.ALLOWED: API tokens keep their
# actci_ prefix, which the new-token dialog and the token list show; and the Compose project name
# every installation uses, in the Backup page's commands (check-brand.mjs allows it too).
COMPOSE_PROJECT_PHRASE = "docker compose -p act-ci exec"
RENDERED_KEPT = ("actci_", COMPOSE_PROJECT_PHRASE)
OLD_NAMES_SHOWN: list[str] = []
_watched_contexts: list[Any] = []
_watched_browsers: list[Any] = []
_in_a_test = False


def _note_old_names(url: str, text: str) -> None:
    from tests.test_konro_brand import old_names

    OLD_NAMES_SHOWN.extend(f"{url}: {hit!r}" for hit in old_names(text, also_allowed=RENDERED_KEPT))


def _check_page(page: Any) -> None:
    """Has each frame of the page read its text a last time and wait for its reports."""
    from playwright.sync_api import Error

    for frame in page.frames:
        try:
            frame.evaluate("() => window.__testFlushOldNames?.()")
        except Error:
            continue  # gone or navigating: it reported each hit as it saw it


def css_attributes(build: Path) -> set[str]:
    """The attributes the build's CSS shows as text, with ``attr()``."""
    import re

    return {m for css in build.rglob("*.css") for m in re.findall(r"attr\(\s*([\w-]+)", css.read_text(encoding="utf-8"))}


def _check_before_close(close: Any, pages: Any) -> Any:
    def checked_close(self: Any, *args: Any, **kwargs: Any) -> Any:
        if _in_a_test:
            for page in pages(self):
                _check_page(page)
        return close(self, *args, **kwargs)

    checked_close.__wrapped__ = close  # type: ignore[attr-defined]
    return checked_close


def _watch_for_the_old_name(browser: Any) -> None:
    import json

    from playwright.sync_api import BrowserContext, Page

    from tests.test_konro_brand import ALLOWED, OLD_NAME

    build = find_build()
    assert build is not None
    attributes = sorted({*WATCHED_ATTRIBUTES, *css_attributes(build)})
    script = f"{_OLD_NAME_WATCH}({json.dumps(OLD_NAME.pattern)}, {json.dumps([*ALLOWED, *RENDERED_KEPT])}, {json.dumps(attributes)})"
    if not hasattr(Page.close, "__wrapped__"):
        # A page or context a test closes is checked first.
        Page.close = _check_before_close(Page.close, lambda page: [page])
        BrowserContext.close = _check_before_close(BrowserContext.close, lambda context: context.pages)
    new_context = browser.new_context

    def watched_new_context(*args: Any, **kwargs: Any) -> Any:
        context = new_context(*args, **kwargs)
        context.expose_binding("__testSawTheOldName", lambda source, url, hit: _note_old_names(url, hit))
        context.add_init_script(script)
        _watched_contexts.append(context)
        context.on("close", lambda _: _watched_contexts.remove(context))
        return context

    def watched_new_page(**kwargs: Any) -> Any:
        # As Playwright's own new_page, but through new_context; closing the page closes its context.
        context = browser.new_context(**kwargs)
        page = context.new_page()
        page._impl_obj._owned_context = context._impl_obj
        context._impl_obj._owner_page = page._impl_obj
        return page

    browser.new_context = watched_new_context
    browser.new_page = watched_new_page
    _watched_browsers.append(browser)
    browser.on("disconnected", lambda _: _watched_browsers.remove(browser))


def pytest_runtest_setup(item: pytest.Item) -> None:
    OLD_NAMES_SHOWN.clear()


@pytest.hookimpl(wrapper=True)
def pytest_runtest_call(item: pytest.Item) -> Iterator[None]:
    global _in_a_test
    browser_test = item.get_closest_marker("browser") is not None
    _in_a_test = browser_test
    try:
        result = yield
    finally:
        _in_a_test = False
    if browser_test:
        unwatched = [c for b in _watched_browsers for c in b.contexts if c not in _watched_contexts]
        assert unwatched == [], "a context not made by browser.new_context or browser.new_page isn't name-checked"
        for context in list(_watched_contexts):
            for page in context.pages:
                _check_page(page)
        assert OLD_NAMES_SHOWN == [], "a page showed the old name"
    return result
