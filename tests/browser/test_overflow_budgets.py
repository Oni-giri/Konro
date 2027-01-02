"""Browser tests for #75 overflow rental budgets on Impact and Run details pages.

Uses a real ephemeral Konro server via ``start_live_app(overflow=...)`` with fake credentials and
no worker. Covers desktop and 390 px phone viewports, long profile IDs and large numeric values,
axe-core accessibility in light and dark themes, pause persistence across reloads, missing prices
and absent caps, queued budget wait reasons, and pending-to-final run rental transitions.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from act_ci import overflow_budget
from act_ci.models import TriggerRunRequest
from act_ci.overflow_config import Overflow, OverflowProfile
from act_ci.ui_routes import ADMIN_PRINCIPAL
from tests.browser.conftest import LiveApp, start_live_app
from tests.browser.test_shell import DESKTOP, PHONE, _axe, _no_sideways_scroll, wait_js
from tests.browser.test_shell import open_page as _open_page_fixture

open_page = _open_page_fixture

pytestmark = pytest.mark.browser

LONG_PROFILE_ID = "primary_daytona_overflow_profile_with_a_very_long_name_012345678"
BACKUP_PROFILE_ID = "backup-zero-cap"
REMOVED_PROFILE_ID = "retired_legacy_profile_with_long_name_for_table_wrapping_0123456"
PRIMARY_FAKE_SECRET = "FAKE_BROWSER_OVERFLOW_SECRET_PRIMARY_991122"
BACKUP_FAKE_SECRET = "FAKE_BROWSER_OVERFLOW_SECRET_BACKUP_334455"


def _configured_overflow() -> Overflow:
    assert len(LONG_PROFILE_ID) == 64
    p1 = OverflowProfile(
        id=LONG_PROFILE_ID,
        adapter="daytona",
        api_key=PRIMARY_FAKE_SECRET,
        cpus=4,
        ram_mb=8192,
        max_machines=500,
        max_hours=1_000_000.0,
        max_usd_micros=1_000_000_000_000,
        usd_per_hour_micros=400_000,
        usd_per_start_micros=20_000,
        repos=("*",),
    )
    p2 = OverflowProfile(
        id=BACKUP_PROFILE_ID,
        adapter="daytona",
        api_key=BACKUP_FAKE_SECRET,
        cpus=8,
        ram_mb=16384,
        max_machines=2,
        max_hours=0.0,
        max_usd_micros=0,
        usd_per_hour_micros=800_000,
        usd_per_start_micros=50_000,
        repos=("*",),
    )
    return Overflow.from_profiles(
        (p1, p2),
        after_seconds=0,
        max_machines=500,
        max_hours=1_000_000.0,
        max_usd_micros=1_000_000_000_000,
    )


def _seed_overflow_app(app: Any) -> dict[str, Any]:
    svc, db = app.state.service, app.state.db
    repo = svc.create_repo_admin(
        name="overflow-app",
        git_url="https://github.com/example/overflow-app.git",
        credential_type="none",
        allow_overflow=True,
    )
    local_run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo["name"], ref="main"))
    db.finish_run(local_run.id, status="passed", exit_code=0)
    db.upsert_run_resources(local_run.id, slot_id="slot-0")

    fallback_run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo["name"], ref="feat/fallback"))
    db.finish_run(fallback_run.id, status="passed", exit_code=0)
    db.upsert_run_resources(fallback_run.id, slot_id="slot-0")

    busy_repo = svc.create_repo_admin(
        name="local-busy-app",
        git_url="https://github.com/example/local-busy-app.git",
        credential_type="none",
    )
    busy_run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=busy_repo["name"], ref="main"))
    db.upsert_run_resources(busy_run.id, slot_id="slot-0")
    queued_run = svc.trigger_run(ADMIN_PRINCIPAL, TriggerRunRequest(repo=repo["name"], ref="feat/queued"))

    now = datetime.now(UTC)
    month_start, _ = overflow_budget.utc_month_bounds(now)
    m_ts = month_start.timestamp()
    now_ts = now.timestamp()

    with db.connection(write=True) as conn:
        # Occupy the single local slot so queued_run evaluates overflow admission for its wait_reason.
        conn.execute("UPDATE runs SET status = 'running', started_at = created_at WHERE id = ?", (busy_run.id,))
        conn.execute("UPDATE run_resources SET reservation_active = 1 WHERE run_id = ?", (busy_run.id,))
        # Settled lease inside current UTC month pushing LONG_PROFILE_ID above 80% with a 6-decimal remainder.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, timeout_seconds, usd_per_hour_micros, usd_per_start_micros
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "hist_settled_1",
                "sbx-hist-1",
                m_ts + 60.0,
                m_ts + 60.0,
                m_ts + 3660.0,
                m_ts + 3660.0,
                LONG_PROFILE_ID,
                3420,
                800_000_000_000,
                1,
            ),
        )
        # Historical lease from a removed profile in this UTC month.
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, timeout_seconds, usd_per_hour_micros, usd_per_start_micros
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "hist_removed_1",
                "sbx-removed-1",
                m_ts + 120.0,
                m_ts + 120.0,
                m_ts + 1920.0,
                m_ts + 1920.0,
                REMOVED_PROFILE_ID,
                1620,
                400_000,
                0,
            ),
        )
        # Active unconfirmed pending lease on fallback_run (900 s @ $0.40/h + $0.02/start = $0.12).
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, timeout_seconds, usd_per_hour_micros, usd_per_start_micros
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                fallback_run.id,
                None,
                now_ts,
                now_ts,
                now_ts + 900.0,
                None,
                LONG_PROFILE_ID,
                720,
                400_000,
                20_000,
            ),
        )

    return {
        "repo": repo,
        "local_run_id": local_run.id,
        "fallback_run_id": fallback_run.id,
        "fallback_requested_ts": now_ts,
        "queued_run_id": queued_run.id,
    }


@pytest.fixture(scope="module")
def overflow_app(browser_name: str) -> Iterator[LiveApp]:
    with start_live_app(overflow=_configured_overflow()) as app:
        app.seeded = _seed_overflow_app(app.app)  # type: ignore[attr-defined]
        yield app


def test_impact_hides_overflow_when_unconfigured(live_app: LiveApp, open_page: Any) -> None:
    page, _ = open_page(f"{live_app.url}/impact", wait=None)
    page.get_by_role("heading", name="Impact", exact=True, level=1).wait_for()
    page.get_by_role("heading", name="Queue and capacity").wait_for()
    assert page.get_by_role("heading", name="Overflow rental budgets").count() == 0


@pytest.mark.parametrize("theme", ["light", "dark"])
def test_period_change_keeps_impact_readable(overflow_app: LiveApp, open_page: Any, theme: str) -> None:
    page, _ = open_page(f"{overflow_app.url}/impact", wait=None, viewport=PHONE, scheme=theme, theme=theme)
    page.get_by_text("Showing the last 30 days.").wait_for()
    section = page.locator('section[aria-labelledby="impact-overflow-title"]')
    section.wait_for()
    # Hold the response so axe always sees the old numbers while the next period loads.
    held: list[Any] = []
    page.route(re.compile(r"/admin/api/impact\?days=7$"), held.append, times=1)
    page.get_by_label("Last").select_option("7")
    page.locator('main [aria-busy="true"]').filter(has_text="Queue and capacity").wait_for()
    try:
        page.get_by_text("Loading the last 7 days. Still showing the last 30 days.").wait_for()
        assert _axe(page) == []
        assert section.is_visible()
        _no_sideways_scroll(page)
    finally:
        assert len(held) == 1
        held[0].continue_()
    page.get_by_text("Showing the last 7 days.").wait_for()


def test_impact_overflow_budgets_controls_persistence_and_a11y(
    overflow_app: LiveApp, open_page: Any
) -> None:
    page, _ = open_page(f"{overflow_app.url}/impact", wait=None, viewport=DESKTOP)
    page.get_by_role("heading", name="Impact", exact=True, level=1).wait_for()
    section = page.locator('section[aria-labelledby="impact-overflow-title"]')
    section.wait_for()

    # UTC calendar month note, next reset, separate USD & hours, large exact remaining, zero cap, removed profile.
    text = section.inner_text()
    assert "independently of the historical period above" in text
    assert "Within limits" in text
    assert "Accepting rentals" not in text
    assert "Unused machine slots" in text
    assert "Available slots" not in text
    assert "unused in provider cap" in text
    assert "$1,000,000.00" in text
    assert "~$" in text
    assert "80% warning" in text
    assert "Zero cap" in text
    assert "Active hold" in text
    assert LONG_PROFILE_ID in text
    assert BACKUP_PROFILE_ID in text
    assert REMOVED_PROFILE_ID in text

    # Credentials never appear anywhere in the rendered page.
    html = page.content()
    assert PRIMARY_FAKE_SECRET not in html
    assert BACKUP_FAKE_SECRET not in html

    # Changing the historical Impact period keeps the UTC month overflow section visible.
    page.get_by_label("Last").select_option("7")
    page.wait_for_url(re.compile(r"/impact\?days=7$"))
    assert section.is_visible()

    # Accessibility in light and dark on desktop.
    assert _axe(page) == []
    dark_page, _ = open_page(f"{overflow_app.url}/impact", wait=None, viewport=DESKTOP, scheme="dark", theme="dark")
    dark_page.locator('section[aria-labelledby="impact-overflow-title"]').wait_for()
    assert _axe(dark_page) == []

    # Pause primary profile and verify persistence across reload.
    pause_primary = section.get_by_role("button", name=f"Pause provider {LONG_PROFILE_ID}")
    pause_primary.click()
    section.get_by_role("button", name=f"Resume provider {LONG_PROFILE_ID}").wait_for()
    page.reload()
    section.get_by_role("button", name=f"Resume provider {LONG_PROFILE_ID}").wait_for()

    # Pause all overflow and verify persistence across reload.
    section.get_by_role("button", name="Pause all overflow").click()
    section.get_by_role("button", name="Resume all overflow").wait_for()
    page.reload()
    section.get_by_role("button", name="Resume all overflow").wait_for()
    assert "Paused (all overflow)" in section.inner_text()

    # Resume both scopes back to active.
    section.get_by_role("button", name="Resume all overflow").click()
    section.get_by_role("button", name="Pause all overflow").wait_for()
    section.get_by_role("button", name=f"Resume provider {LONG_PROFILE_ID}").click()
    section.get_by_role("button", name=f"Pause provider {LONG_PROFILE_ID}").wait_for()

    # Narrow 390px phone viewport with 64-char unbroken profile ID and large numbers: no horizontal overflow.
    for scheme in ("light", "dark"):
        phone, _ = open_page(f"{overflow_app.url}/impact", wait=None, viewport=PHONE, scheme=scheme, theme=scheme)
        phone.locator('section[aria-labelledby="impact-overflow-title"]').wait_for()
        _no_sideways_scroll(phone)
        assert _axe(phone) == []


def test_impact_instabox_free_has_a_known_price(open_page: Any) -> None:
    config = Overflow(api_key="ibk_synthetic_browser_key", adapter="instabox")
    with start_live_app(overflow=config) as app:
        page, _ = open_page(f"{app.url}/impact", wait=None, viewport=PHONE)
        profile = page.locator('[data-profile-id="instabox"]')
        profile.wait_for()
        text = profile.inner_text()
        assert "InstaBox Free" in text and "$0.00/h" in text
        assert "No price" not in text and "1 unused in provider cap" in text
        assert config.api_key not in page.content()
        _no_sideways_scroll(page)
        assert _axe(page) == []


def test_impact_overflow_missing_price_and_no_cap(open_page: Any) -> None:
    unpriced = Overflow.from_profiles(
        (
            OverflowProfile(
                id="unpriced-daytona",
                adapter="daytona",
                api_key="FAKE_UNPRICED_SECRET_778899",
                cpus=4,
                ram_mb=8192,
                max_machines=2,
                max_hours=None,
                max_usd_micros=None,
                usd_per_hour_micros=None,
                usd_per_start_micros=None,
                repos=("*",),
            ),
        ),
        after_seconds=60,
        max_machines=None,
        max_hours=None,
        max_usd_micros=None,
    )
    with start_live_app(overflow=unpriced) as app:
        page, _ = open_page(f"{app.url}/impact", wait=None, viewport=DESKTOP)
        section = page.locator('section[aria-labelledby="impact-overflow-title"]')
        section.wait_for()
        text = section.inner_text()
        assert "No price configured" in text
        assert "No cap" in text
        assert "$0.00" not in text
        assert "FAKE_UNPRICED_SECRET_778899" not in page.content()
        assert _axe(page) == []


def test_impact_overflow_unpriced_historical_and_mixed_usage(open_page: Any) -> None:
    migrated = Overflow.from_profiles(
        (
            OverflowProfile(
                id="daytona",
                adapter="daytona",
                api_key="FAKE_MIGRATED_SECRET_556677",
                cpus=4,
                ram_mb=8192,
                max_machines=2,
                max_hours=100.0,
                max_usd_micros=None,
                usd_per_hour_micros=400_000,
                usd_per_start_micros=20_000,
                repos=("*",),
            ),
        ),
        after_seconds=60,
        max_machines=2,
        max_hours=100.0,
        max_usd_micros=None,
    )
    with start_live_app(overflow=migrated) as app:
        db = app.app.state.db
        now = datetime.now(UTC)
        month_start, _ = overflow_budget.utc_month_bounds(now)
        m_ts = month_start.timestamp()
        with db.connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO overflow_leases(
                    run_id, machine, requested, started, reserved_until, finished,
                    profile_id, timeout_seconds, usd_per_hour_micros, usd_per_start_micros
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "legacy_unpriced_1",
                    "sbx-legacy-1",
                    m_ts + 60.0,
                    m_ts + 60.0,
                    m_ts + 3660.0,
                    m_ts + 3660.0,
                    "daytona",
                    3420,
                    None,
                    None,
                ),
            )

        page, _ = open_page(f"{app.url}/impact#overflow-budgets", wait=None, viewport=DESKTOP)
        section = page.locator('section#overflow-budgets[aria-labelledby="impact-overflow-title"]')
        section.wait_for()
        wait_js(
            page,
            """() => {
              const el = document.getElementById('impact-overflow-title');
              if (!el) return false;
              const r = el.getBoundingClientRect();
              return r.top >= 0 && r.bottom <= window.innerHeight;
            }""",
        )
        for label in ("Server estimated USD budget", "daytona estimated USD budget"):
            meter = section.locator(f'[aria-label="{label}"]')
            assert meter.locator(".act-ov-val").inner_text().strip() == "Unknown"
            meter_text = meter.inner_text()
            assert "$0.00 used" not in meter_text
            assert [d.strip() for d in meter.locator("dd").all_inner_texts()] == [
                "No cap",
                "Unknown",
                "$0.00",
                "Unavailable (unpriced usage)",
            ]
            assert "Dollar totals exclude 1 unpriced lease (1 h) with unknown cost." in meter_text
        assert _axe(page) == []

        # Add one known $0.04 settled lease (180 s at $0.40/h + $0.02/start) and verify priced subtotals.
        with db.connection(write=True) as conn:
            conn.execute(
                """
                INSERT INTO overflow_leases(
                    run_id, machine, requested, started, reserved_until, finished,
                    profile_id, timeout_seconds, usd_per_hour_micros, usd_per_start_micros
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    "priced_settled_1",
                    "sbx-priced-1",
                    m_ts + 3700.0,
                    m_ts + 3700.0,
                    m_ts + 4600.0,
                    m_ts + 3880.0,
                    "daytona",
                    720,
                    400_000,
                    20_000,
                ),
            )

        page.reload()
        section.wait_for()
        for label in ("Server estimated USD budget", "daytona estimated USD budget"):
            meter = section.locator(f'[aria-label="{label}"]')
            assert meter.locator(".act-ov-val").inner_text().strip() == "At least $0.04 priced"
            meter_text = meter.inner_text()
            assert "$0.04 used" not in meter_text
            assert [d.strip() for d in meter.locator("dd").all_inner_texts()] == [
                "No cap",
                "$0.04 priced",
                "$0.00",
                "Unavailable (unpriced usage)",
            ]
            assert "Dollar totals exclude 1 unpriced lease (1 h) with unknown cost." in meter_text
        assert "FAKE_MIGRATED_SECRET_556677" not in page.content()
        assert _axe(page) == []


def test_run_details_overflow_queue_reason_and_pending_to_final(
    overflow_app: LiveApp, open_page: Any
) -> None:
    seeded = overflow_app.seeded  # type: ignore[attr-defined]
    db = overflow_app.app.state.db

    # 1. Local-only run stays uncluttered (no Overflow rental card).
    local_page, _ = open_page(f"{overflow_app.url}/runs/{seeded['local_run_id']}", wait=None, viewport=DESKTOP)
    local_page.get_by_role("heading", level=1).wait_for()
    assert local_page.locator('[aria-label="Overflow rental"]').count() == 0

    # 2. Queued run that is ready to start on overflow never shows overflow budget links.
    ready_page, _ = open_page(f"{overflow_app.url}/runs/{seeded['queued_run_id']}", wait=None, viewport=DESKTOP)
    ready_page.get_by_text("Ready to start on overflow").first.wait_for()
    assert ready_page.locator('a[href="/impact#overflow-budgets"]').count() == 0
    assert ready_page.get_by_role("link", name="Review overflow budgets").count() == 0
    assert ready_page.get_by_role("link", name="Budgets", exact=True).count() == 0

    # 3. Queued run shows both section links when overflow is paused, brings the heading into view,
    # focuses it for keyboard users, and advances Tab straight into the overflow controls.
    with db.connection(write=True) as conn:
        overflow_budget.set_overflow_paused(conn, paused=True, profile_id=None, now=datetime.now(UTC))
    try:
        queued_page, _ = open_page(f"{overflow_app.url}/runs/{seeded['queued_run_id']}", wait=None, viewport=DESKTOP)
        queued_page.get_by_text("Overflow rentals are paused by an administrator").first.wait_for()
        review_link = queued_page.get_by_role("link", name="Review overflow budgets")
        budgets_link = queued_page.get_by_role("link", name="Budgets", exact=True)
        assert review_link.is_visible()
        assert budgets_link.is_visible()
        assert review_link.get_attribute("href") == "/impact#overflow-budgets"
        assert budgets_link.get_attribute("href") == "/impact#overflow-budgets"

        review_link.focus()
        queued_page.keyboard.press("Enter")
        queued_page.wait_for_url(re.compile(r"/impact#overflow-budgets$"))
        queued_page.locator("#impact-overflow-title").wait_for()
        wait_js(
            queued_page,
            """() => {
              const el = document.getElementById('impact-overflow-title');
              if (!el) return false;
              const r = el.getBoundingClientRect();
              return r.top >= 0 && r.bottom <= window.innerHeight
                && document.activeElement === el;
            }""",
        )
        queued_page.keyboard.press("Tab")
        assert queued_page.evaluate(
            """() => {
              const active = document.activeElement;
              return Boolean(active && active.closest('#overflow-budgets') && active.tagName === 'BUTTON');
            }"""
        )

        # Navigate back and activate "Budgets" with cached Impact and overflow data.
        queued_page.go_back()
        queued_page.wait_for_url(re.compile(rf"/runs/{re.escape(seeded['queued_run_id'])}$"))
        wait_js(queued_page, "document.activeElement && document.activeElement.tagName === 'H1'")
        budgets_back = queued_page.get_by_role("link", name="Budgets", exact=True)
        budgets_back.wait_for()
        budgets_back.focus()
        queued_page.keyboard.press("Enter")
        queued_page.wait_for_url(re.compile(r"/impact#overflow-budgets$"))
        queued_page.locator("#impact-overflow-title").wait_for()
        wait_js(
            queued_page,
            """() => {
              const el = document.getElementById('impact-overflow-title');
              if (!el) return false;
              const r = el.getBoundingClientRect();
              return r.top >= 0 && r.bottom <= window.innerHeight
                && document.activeElement === el;
            }""",
        )
        queued_page.keyboard.press("Tab")
        assert queued_page.evaluate(
            """() => {
              const active = document.activeElement;
              return Boolean(active && active.closest('#overflow-budgets') && active.tagName === 'BUTTON');
            }"""
        )

        # On a 390px phone viewport, activating the link scrolls past Impact cards, focuses the heading,
        # and Tab lands inside the budgets section without jumping back to #impact-days.
        phone_queued, _ = open_page(f"{overflow_app.url}/runs/{seeded['queued_run_id']}", wait=None, viewport=PHONE)
        phone_review = phone_queued.get_by_role("link", name="Review overflow budgets")
        phone_review.wait_for()
        phone_review.focus()
        phone_queued.keyboard.press("Enter")
        phone_queued.wait_for_url(re.compile(r"/impact#overflow-budgets$"))
        phone_queued.locator("#impact-overflow-title").wait_for()
        wait_js(
            phone_queued,
            """() => {
              const el = document.getElementById('impact-overflow-title');
              if (!el) return false;
              const r = el.getBoundingClientRect();
              return window.scrollY > 0 && r.top >= 0 && r.bottom <= window.innerHeight
                && document.activeElement === el;
            }""",
        )
        phone_queued.keyboard.press("Tab")
        assert phone_queued.evaluate(
            """() => {
              const active = document.activeElement;
              return Boolean(
                active && active.closest('#overflow-budgets') && active.tagName === 'BUTTON' && window.scrollY > 0
              );
            }"""
        )
    finally:
        with db.connection(write=True) as conn:
            overflow_budget.set_overflow_paused(conn, paused=False, profile_id=None, now=datetime.now(UTC))

    # 4. A genuine block whose wait_reason omits the word "overflow" still shows both section links.
    month_start, _ = overflow_budget.utc_month_bounds(datetime.now(UTC))
    m_ts = month_start.timestamp()
    with db.connection(write=True) as conn:
        conn.execute(
            """
            INSERT INTO overflow_leases(
                run_id, machine, requested, started, reserved_until, finished,
                profile_id, timeout_seconds, usd_per_hour_micros, usd_per_start_micros
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "tmp_browser_unpriced_block",
                "sbx-unpriced-block",
                m_ts + 30.0,
                m_ts + 30.0,
                m_ts + 120.0,
                m_ts + 120.0,
                LONG_PROFILE_ID,
                60,
                None,
                None,
            ),
        )
    try:
        unknown_page, _ = open_page(f"{overflow_app.url}/runs/{seeded['queued_run_id']}", wait=None, viewport=DESKTOP)
        unknown_page.get_by_text("Server monthly USD budget blocked by unpriced usage in this month").first.wait_for()
        assert unknown_page.get_by_role("link", name="Review overflow budgets").get_attribute("href") == "/impact#overflow-budgets"
        assert unknown_page.get_by_role("link", name="Budgets", exact=True).get_attribute("href") == "/impact#overflow-budgets"
    finally:
        with db.connection(write=True) as conn:
            conn.execute("DELETE FROM overflow_leases WHERE run_id = ?", ("tmp_browser_unpriced_block",))

    # 5. Local-fallback run transitions from unconfirmed pending hold to an inferred estimate
    #    via live poll, then to a confirmed deletion charge on revisit.
    run_page, _ = open_page(f"{overflow_app.url}/runs/{seeded['fallback_run_id']}", wait=None, viewport=PHONE)
    card = run_page.locator('[aria-label="Overflow rental"]')
    card.wait_for()
    initial = card.inner_text()
    assert "Overflow rental (local fallback)" in initial
    assert "Request unconfirmed" in initial
    assert LONG_PROFILE_ID in initial
    assert "15.00 machine minutes" in initial
    assert "$0.12" in initial
    _no_sideways_scroll(run_page)
    assert _axe(run_page) == []

    # First settle by absence at 125 s (2.08 machine minutes @ $0.40/h + $0.02/start).
    req_ts = float(seeded["fallback_requested_ts"])
    with db.connection(write=True) as conn:
        conn.execute(
            "UPDATE overflow_leases SET finished = ?, finished_inferred = 1 WHERE run_id = ?",
            (req_ts + 125.0, seeded["fallback_run_id"]),
        )
        inferred_summary = overflow_budget.get_run_lease_summary(conn, seeded["fallback_run_id"])
    assert inferred_summary is not None and inferred_summary.finished_inferred is True
    assert inferred_summary.estimated_usd_micros in (33_889, 33_890)
    expected_inferred_usd = (
        "$0.033889" if inferred_summary.estimated_usd_micros == 33_889 else "$0.03389"
    )

    # Wait for the 15 s pending poll to observe the absence estimate without reloading.
    card.get_by_text("Estimated, machine not found", exact=True).wait_for(timeout=20_000)
    inferred_text = card.inner_text()
    inferred_lifecycle = run_page.locator('ol[aria-label="Slot lifecycle"]').inner_text()
    assert "2.08 machine minutes" in inferred_text
    assert expected_inferred_usd in inferred_text
    assert "Final" not in inferred_text
    assert "confirmed deletion" not in inferred_text
    assert "Rented machine released" not in inferred_lifecycle
    assert "Rented machine not found in listing" in inferred_lifecycle
    _no_sideways_scroll(run_page)
    assert _axe(run_page) == []

    # Later listing finds and confirms deletion at 180 s (3.00 machine minutes = $0.04).
    with db.connection(write=True) as conn:
        conn.execute(
            """
            UPDATE overflow_leases
            SET machine = ?, finished = ?, finished_inferred = 0
            WHERE run_id = ?
            """,
            ("sbx-settled-1", req_ts + 180.0, seeded["fallback_run_id"]),
        )

    # Revisiting loads the confirmed charge and release state.
    run_page.reload(wait_until="domcontentloaded")
    card = run_page.locator('[aria-label="Overflow rental"]')
    card.get_by_text("Final", exact=True).wait_for(timeout=15_000)
    final_text = card.inner_text()
    assert "sbx-settled-1" in final_text
    assert "3.00 machine minutes" in final_text
    assert "$0.04" in final_text
    assert "confirmed deletion" in final_text
    assert "Rented machine released" in run_page.locator('ol[aria-label="Slot lifecycle"]').inner_text()
    _no_sideways_scroll(run_page)
    assert _axe(run_page) == []
