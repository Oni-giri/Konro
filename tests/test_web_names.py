"""The names the server and the web interface's code must spell the same way (ACT-54).

The server writes them into index.html and its answers, and the app reads them, so a typo on
either side breaks a feature without any error: the build's meta tag and header (an open tab
wouldn't notice an upgrade) and the early-reads attribute (Firefox and WebKit would lose their
early reads). The app is TypeScript and can't import the server's constants, so this test reads
each side's source and compares them. It also checks the browser tests use the app's names for
its session-storage keys, which the server never sees.
"""

from __future__ import annotations

import re
from pathlib import Path

from act_ci import spa

ROOT = Path(__file__).resolve().parents[1]
FRONTEND = ROOT / "frontend"

# A browser-storage key, early-reads global, header, meta or attribute the app names.
CLIENT_NAME = re.compile(r"""["'`]((?:konro:|__konro|data-konro-|X-Konro-|konro-build\b)[A-Za-z0-9:_-]*)["'`]""")


def constant(path: str, name: str) -> str:
    """The string a frontend file gives ``const <name>``; fails when it has no such line."""
    text = (FRONTEND / path).read_text(encoding="utf-8")
    found = re.findall(rf"""^(?:export\s+)?const\s+{name}\s*=\s*["']([^"'\\]*)["'];""", text, re.MULTILINE)
    assert len(found) == 1, f"{path} should set {name} once to a plain string, found {found}"
    return found[0]


def code(path: Path) -> str:
    """A source file without its comment lines (``//``, ``/*``, `` *``), which may quote a name."""
    return "\n".join(
        line for line in path.read_text(encoding="utf-8").splitlines()
        if not line.lstrip().startswith(("//", "/*", "*"))
    )


def app_sources() -> list[Path]:
    return [
        p for p in sorted((FRONTEND / "src").rglob("*.ts*"))
        if not re.search(r"\.test\.tsx?$", p.name) and p.suffix in (".ts", ".tsx")
    ]


def test_the_build_header_is_the_one_the_server_sends() -> None:
    assert constant("src/lib/build.ts", "BUILD_HEADER") == spa.BUILD_HEADER


def test_the_build_meta_tag_is_the_one_the_server_checks() -> None:
    written = constant("scripts/buildinfo.mjs", "BUILD_META")
    read = constant("src/lib/build.ts", "BUILD_META")
    assert written == read == spa.BUILD_META_NAME
    # As addBuildMeta writes it.
    assert spa.BUILD_META.findall(f'<meta name="{written}" content="0123abcd">') == ["0123abcd"]


def test_the_early_reads_names_match() -> None:
    assert constant("src/earlyStart.ts", "EARLY_READS_ATTRIBUTE") == spa.EARLY_READS_ATTRIBUTE
    # earlyReads.ts repeats the global's name, because early.ts must not share a chunk with it.
    assert constant("src/lib/earlyReads.ts", "EARLY_READS_KEY") == constant("src/earlyStart.ts", "EARLY_READS_KEY")


def test_the_app_names_each_shared_name_only_in_its_constant() -> None:
    # A second spelling (a literal selector, a key typed again) could drift from the constant.
    places: dict[str, list[str]] = {}
    for path in app_sources():
        for name in CLIENT_NAME.findall(code(path)):
            places.setdefault(name, []).append(str(path.relative_to(FRONTEND)))
    repeated = {name: where for name, where in places.items() if len(where) > 1}
    # The one allowed repeat, checked above: early.ts can't import from the app's code.
    assert repeated == {"__konroEarlyReads": ["src/earlyStart.ts", "src/lib/earlyReads.ts"]}
    assert {spa.BUILD_HEADER, spa.BUILD_META_NAME, spa.EARLY_READS_ATTRIBUTE} <= places.keys()


def test_the_browser_tests_use_the_apps_names() -> None:
    app_names = set()
    for path in app_sources():
        app_names.update(CLIENT_NAME.findall(code(path)))
    used: dict[str, str] = {}
    for path in sorted((ROOT / "tests" / "browser").rglob("*.py")):
        for name in CLIENT_NAME.findall(path.read_text(encoding="utf-8")):
            used.setdefault(name, path.name)
    assert used, "the browser tests should name some of the app's keys"
    assert {name: where for name, where in used.items() if name not in app_names} == {}
