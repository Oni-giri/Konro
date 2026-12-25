"""The README's quickstart on an empty Konro, in a real browser (ACT-55).

Its own module, so its own app with no repositories: after the first repository is saved, the
Runs page must offer **Run workflow** at once, without a reload. It used to say "No repositories
are configured yet" until its next poll, 30 s later, because saving a repository refreshed only
the Repositories page's own list.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from tests.browser.conftest import LiveApp
from tests.browser.test_shell import open_page  # noqa: F401 - open_page is a fixture

pytestmark = pytest.mark.browser

EMPTY = "No repositories are configured yet"


def _sidebar(page: Any, name: str) -> None:
    page.get_by_role("navigation", name="Main").get_by_role("link", name=re.compile(f"^{name}")).click()


def test_a_first_repository_shows_on_the_runs_page_at_once(live_app: LiveApp, open_page: Any) -> None:
    page, _watch = open_page(f"{live_app.url}/", wait=None)
    page.get_by_text(EMPTY).wait_for()
    assert page.get_by_role("button", name="Run workflow").count() == 0

    _sidebar(page, "Repositories")
    form = page.locator("section", has=page.get_by_role("heading", name="Add repository"))
    form.get_by_label("Repository name").fill("my-service")
    form.get_by_label("Git clone URL").fill("https://example.invalid/my-service.git")
    form.get_by_label("Public repository").check()
    form.get_by_role("button", name="Save repository").click()
    page.get_by_text("Repository saved").wait_for()

    # Back to Runs the way a person goes, without reloading: the new repository is there within a
    # second, not after the list's next poll.
    _sidebar(page, "Runs")
    page.get_by_role("button", name="Run workflow").wait_for(timeout=1000)
    assert page.get_by_text(EMPTY).count() == 0

    # Removing it empties the Runs page at once too.
    _sidebar(page, "Repositories")
    hold = page.get_by_role("region", name="Configured repositories table").get_by_role("button", name=re.compile("Hold to remove"))
    hold.focus()
    page.keyboard.down("Space")
    page.wait_for_timeout(1500)
    page.keyboard.up("Space")
    page.get_by_text("Repository removed").wait_for()
    _sidebar(page, "Runs")
    page.get_by_text(EMPTY).wait_for(timeout=1000)
