"""Every relative link in the Markdown docs leads somewhere (ACT-55).

Each link or image in a tracked ``.md`` file that points inside the repository must name a file
or folder that exists, and its ``#anchor`` must match a heading of the target (or of the same
file), worked out the way GitHub does it. Links to other sites aren't fetched.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]

# Copies of another project, written by scripts/update_omakase.py and never edited here: their
# links point into that project's own layout.
NOT_OURS = ("src/act_ci/static/omakase/",)

FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})")
INLINE_LINK = re.compile(r"!?\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
REFERENCE_DEF = re.compile(r"^ {0,3}\[[^\]]+\]:\s*<?(\S+?)>?(?:\s|$)", re.M)
HTML_LINK = re.compile(r"""<(?:a|img)\b[^>]*?\b(?:href|src)\s*=\s*["']([^"']+)["']""", re.I)
HTML_ANCHOR = re.compile(r"""<a\b[^>]*?\b(?:id|name)\s*=\s*["']([^"']+)["']""", re.I)
ATX_HEADING = re.compile(r"^ {0,3}(#{1,6})[ \t]+(.*?)(?:[ \t]+#+)?[ \t]*$")
SETEXT_UNDERLINE = re.compile(r"^ {0,3}(=+|-+)[ \t]*$")


def tracked_docs() -> list[str]:
    listed = subprocess.run(["git", "ls-files", "*.md"], cwd=ROOT, capture_output=True, text=True, check=True)
    return sorted(p for p in listed.stdout.split() if not p.startswith(NOT_OURS))


def prose_lines(text: str) -> list[str]:
    """The file's lines with fenced code blocks blanked out, so examples aren't read as links."""
    lines = text.splitlines()
    fence: str | None = None
    for i, line in enumerate(lines):
        m = FENCE.match(line)
        if fence is None and m:
            fence = m[1][0] * len(m[1])
            lines[i] = ""
        elif fence is not None:
            if line.strip().startswith(fence) and set(line.strip()) <= {fence[0]}:
                fence = None
            lines[i] = ""
    return lines


def without_code_spans(line: str) -> str:
    return re.sub(r"(`+).+?\1", lambda m: " " * len(m[0]), line)


def heading_text(raw: str) -> str:
    """The heading as GitHub renders it to plain text: links become their text, markup goes."""
    text = re.sub(r"!?\[((?:[^\[\]]|\[[^\]]*\])*)\]\([^)]*\)", r"\1", raw)
    text = re.sub(r"<[^>]+>", "", text)
    text = re.sub(r"(`+)(.+?)\1", r"\2", text)
    text = re.sub(r"(\*\*|__)(.+?)\1", r"\2", text)
    text = re.sub(r"(?<!\w)[*_](.+?)[*_](?!\w)", r"\1", text)
    return text


def slug(text: str) -> str:
    """GitHub's heading anchor: lowercase, punctuation dropped (but - and _), spaces to hyphens."""
    text = heading_text(text).strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    found: set[str] = set()
    counts: dict[str, int] = {}
    lines = prose_lines(path.read_text(encoding="utf-8"))
    for i, line in enumerate(lines):
        title = None
        if m := ATX_HEADING.match(line):
            title = m[2]
        elif i + 1 < len(lines) and line.strip() and SETEXT_UNDERLINE.match(lines[i + 1]) and not line.startswith((" " * 4, "-", "*", ">")):
            title = line
        if title is not None:
            base = slug(title)
            n = counts.get(base, 0)
            counts[base] = n + 1
            found.add(base if n == 0 else f"{base}-{n}")
        found.update(a.lower() for a in HTML_ANCHOR.findall(line))
    return found


def links(path: Path) -> list[tuple[int, str]]:
    out = []
    lines = prose_lines(path.read_text(encoding="utf-8"))
    for number, line in enumerate(lines, 1):
        plain = without_code_spans(line)
        for pattern in (INLINE_LINK, HTML_LINK):
            out += [(number, m) for m in pattern.findall(plain)]
    text = "\n".join(lines)
    out += [(text.count("\n", 0, m.start()) + 1, m[1]) for m in REFERENCE_DEF.finditer(text)]
    return out


def broken_links(doc: str) -> list[str]:
    source = ROOT / doc
    problems = []
    for line, target in links(source):
        if re.match(r"^[a-z][a-z0-9+.-]*:", target, re.I) or target.startswith("//"):
            continue  # another site, or mailto:
        path_part, _, anchor = target.partition("#")
        dest = (source.parent / unquote(path_part)).resolve() if path_part else source
        where = f"{doc}:{line}: {target}"
        if path_part.startswith("/"):
            problems.append(f"{where} (absolute paths break on GitHub; use a relative one)")
        elif not dest.is_relative_to(ROOT):
            problems.append(f"{where} (outside the repository)")
        elif not dest.exists():
            problems.append(f"{where} (no such file)")
        elif anchor and dest.suffix == ".md" and unquote(anchor).lower() not in anchors(dest):
            problems.append(f"{where} (no such heading in {dest.relative_to(ROOT)})")
    return problems


def test_the_slugs_follow_githubs_rules(tmp_path: Path) -> None:
    assert slug("Triggering & Reading Runs over the REST API") == "triggering--reading-runs-over-the-rest-api"
    assert slug("Level 2 (Real isolated Docker-in-Docker daemon + `act` v0.2.98)") == (
        "level-2-real-isolated-docker-in-docker-daemon--act-v0298"
    )
    assert slug("3. Backups (Database **and** Master Key)") == "3-backups-database-and-master-key"
    assert slug("Running a run's jobs in parallel") == "running-a-runs-jobs-in-parallel"
    assert slug("On [umbrelOS](https://umbrel.com/)") == "on-umbrelos"
    doc = tmp_path / "a.md"
    doc.write_text("# Same\n\n## Same\n\nTitle\n=====\n\n```\n# not a heading\n```\n<a id=\"Here\"></a>\n", encoding="utf-8")
    assert anchors(doc) == {"same", "same-1", "title", "here"}


def test_the_checker_finds_broken_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "b.md").write_text("# Real heading\n", encoding="utf-8")
    (tmp_path / "a.md").write_text(
        "[ok](docs/b.md#real-heading) [self](#top) [gone](docs/c.md) [bad](docs/b.md#nope)\n"
        "<img src=\"docs/missing.png\"> [web](https://example.com/x#y) `[code](nowhere.md)`\n"
        "```\n[fenced](nowhere.md)\n```\n[ref]: docs/b.md#also-nope\n# Top\n",
        encoding="utf-8",
    )
    assert [p.split(": ", 1)[1] for p in broken_links("a.md")] == [
        "docs/c.md (no such file)",
        "docs/b.md#nope (no such heading in docs/b.md)",
        "docs/missing.png (no such file)",
        "docs/b.md#also-nope (no such heading in docs/b.md)",
    ]


def test_every_relative_link_and_anchor_resolves() -> None:
    docs = tracked_docs()
    assert {"README.md", "docs/README.md", "docs/vps.md", "frontend/DEVELOPMENT.md"} <= set(docs)
    problems = [p for doc in docs for p in broken_links(doc)]
    assert problems == []


# The app points people at the guides with full addresses on GitHub, because a relative path
# means nothing in a run log, an error message or the admin pages (ACT-55).
DOCS_URL = re.compile(r"https://github\.com/Oni-giri/Konro/blob/main/([\w./-]+?\.md)(?:#([\w-]*))?(?![\w./#-])")
APP_SOURCES = ("src/", "frontend/src/")


def app_files() -> list[str]:
    listed = subprocess.run(["git", "ls-files", *APP_SOURCES], cwd=ROOT, capture_output=True, text=True, check=True)
    return sorted(p for p in listed.stdout.split() if not p.startswith(NOT_OURS) and (ROOT / p).is_file())


def broken_docs_urls(path: str) -> list[str]:
    problems = []
    text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
    for m in DOCS_URL.finditer(text):
        line = text.count("\n", 0, m.start()) + 1
        target = ROOT / m[1]
        if not target.is_file():
            problems.append(f"{path}:{line}: {m[0]} (no such file)")
        elif not m[2]:
            problems.append(f"{path}:{line}: {m[0]} (name the section: add its #anchor)")
        elif m[2] not in anchors(target):
            problems.append(f"{path}:{line}: {m[0]} (no such heading in {m[1]})")
    return problems


def bare_doc_pointers(path: str) -> list[str]:
    """Mentions of the README or a docs/*.md path that aren't part of a full docs address."""
    text = (ROOT / path).read_text(encoding="utf-8", errors="replace")
    inside = [(m.start(), m.end()) for m in DOCS_URL.finditer(text)]
    return [
        f"{path}:{text.count(chr(10), 0, m.start()) + 1}: {m[0]}"
        for m in re.finditer(r"\bREADME\b|\bdocs/[\w-]+\.md", text)
        if not any(start <= m.start() < end for start, end in inside)
    ]


def test_the_docs_url_check_finds_broken_ones(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys.modules[__name__], "ROOT", tmp_path)
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "a.md").write_text("# Real heading\n", encoding="utf-8")
    base = "https://github.com/Oni-giri/Konro/blob/main/"
    (tmp_path / "x.py").write_text(
        f'"{base}docs/a.md#real-heading" "{base}docs/a.md#nope" "{base}docs/b.md#x" "{base}docs/a.md"\n'
        '"see the README" "in docs/vps.md."\n',
        encoding="utf-8",
    )
    assert [p.split(": ", 1)[1] for p in broken_docs_urls("x.py")] == [
        f"{base}docs/a.md#nope (no such heading in docs/a.md)",
        f"{base}docs/b.md#x (no such file)",
        f"{base}docs/a.md (name the section: add its #anchor)",
    ]
    assert [p.split(": ", 1)[1] for p in bare_doc_pointers("x.py")] == ["README", "docs/vps.md"]


def test_the_apps_links_to_the_guides_resolve() -> None:
    files = app_files()
    found = [f for f in files if DOCS_URL.search((ROOT / f).read_text(encoding="utf-8", errors="replace"))]
    assert {"src/act_ci/runner.py", "src/act_ci/api_routes.py", "frontend/src/pages/admin/GitHub.tsx"} <= set(found)
    assert [p for f in files for p in broken_docs_urls(f)] == []
    assert [p for f in files for p in bare_doc_pointers(f)] == []
