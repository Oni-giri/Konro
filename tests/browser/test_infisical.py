"""Use the real admin UI with a disposable HTTPS Infisical service."""

from __future__ import annotations

import pytest

from tests.browser.conftest import start_live_app
from tests.browser.test_repos import _no_secret_anywhere
from tests.browser.test_shell import (
    PHONE,
    _axe,
    _no_sideways_scroll,
    _shot,
    browser_name_of,
)
from tests.browser.test_shell import open_page as open_page  # noqa: PLC0414
from tests.test_infisical import ALIAS, ORIGIN, SENSITIVE, VALUE
from tests.test_infisical import tls as tls  # noqa: PLC0414
from tests.test_infisical import vault as vault  # noqa: PLC0414

pytestmark = pytest.mark.browser


def test_bind_check_and_restore_one_secret(vault, open_page):
    mock, resolver = vault
    with start_live_app(infisical=resolver.config) as live:
        svc = live.app.state.service
        repo = svc.create_repo_admin(name="docs", git_url=ORIGIN, credential_type="none")
        page, _ = open_page(f"{live.url}/repos", viewport=PHONE, wait="Infisical bindings")
        panel = page.get_by_role("region", name="Infisical bindings")
        dest = panel.get_by_label("Credential destination")
        dest.select_option(label="docs · Workflow · TEST_TOKEN")
        source = panel.get_by_label("Credential source")
        source.select_option(label="Infisical · docs-tests")
        assert panel.get_by_label("Default branch only").is_checked()
        panel.get_by_role("button", name="Save binding").click()
        panel.get_by_text("Unverified").wait_for()
        assert not mock.calls
        panel.get_by_role("button", name="Check saved alias").click()
        panel.get_by_text("Saved alias readable at last check.").wait_for()
        assert len(mock.calls) == 2
        _no_sideways_scroll(page)
        assert _axe(page) == []
        # Playwright screenshot styles trigger a CSP violation under WebKit.
        if browser_name_of(page) == "chromium":
            _shot(page, "infisical-phone")
        assert all(value not in page.content() for value in SENSITIVE)
        page.reload()
        dest.select_option(label="docs · Workflow · TEST_TOKEN · Bound")
        panel.get_by_text("Unverified").wait_for()
        assert len(mock.calls) == 2
        mock.read = 403, {"error": VALUE}
        panel.get_by_role("button", name="Check saved alias").click()
        panel.get_by_text("Could not read the saved alias", exact=False).wait_for()
        source.select_option(value="local")
        replacement = "replacement-synthetic-82cfe0"
        panel.get_by_label("New local value").fill(replacement)
        save = panel.get_by_role("button", name="Save local value")
        assert save.get_attribute("aria-disabled") == "true"
        panel.get_by_label("Replace the saved binding", exact=False).check()
        save.click()
        panel.get_by_text("Encrypted locally").wait_for()
        row = svc.db.get_repo_by_id(repo["id"])
        assert ALIAS not in row["external_secrets_json"]
        assert svc.secret_box.decrypt_dict(row["encrypted_secrets"]) == {"TEST_TOKEN": replacement}
        assert row["default_branch_secret_keys_json"] == '["TEST_TOKEN"]'
        _no_secret_anywhere(page, replacement, VALUE)
        assert len(mock.calls) == 3
