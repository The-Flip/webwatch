"""Tests for the run orchestration over fixture-backed transports (no network)."""

from __future__ import annotations

import datetime as dt
import secrets
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx
import pytest

from webwatch import tls
from webwatch.facts import load_facts
from webwatch.fetch import FetchError
from webwatch.result import CheckStatus
from webwatch.run import run_checks

FIXTURES = Path(__file__).parent / "fixtures"
HOME = (FIXTURES / "theflip_museum_2026-06-24.html").read_text(encoding="utf-8")
VISIT = (FIXTURES / "theflip_museum_visit_2026-06-24.html").read_text(encoding="utf-8")
APPLE_MAPS = (FIXTURES / "apple_maps_2026-09-26.html").read_text(encoding="utf-8")
GOOGLE_MAPS = (FIXTURES / "google_maps_2026-09-28.json").read_text(encoding="utf-8")
DONATE = (FIXTURES / "theflip_museum_donate_2026-10-15.html").read_text(encoding="utf-8")
SQUARE = (FIXTURES / "square_donation_2026-10-15.html").read_text(encoding="utf-8")
RDAP = (FIXTURES / "rdap_theflip_museum_2027-01-01.json").read_text(encoding="utf-8")
FACTS = load_facts("facts.yaml")
# Pinned to the fixtures' capture date so the expired-events check is deterministic
# (the listed events — Jun 27, Jul 4, Jul 11 — are all upcoming as of this date).
NOW = dt.datetime(2026, 6, 24, 12, 0, tzinfo=ZoneInfo("America/Chicago"))


def _router(*, apple_maps: str = APPLE_MAPS) -> httpx.MockTransport:
    """Serve the right fixture per host and path, so each source sees its own page."""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "places.googleapis.com":
            return httpx.Response(
                200, text=GOOGLE_MAPS, headers={"content-type": "application/json"}
            )
        if request.url.host == "rdap.nic.museum":
            return httpx.Response(200, text=RDAP, headers={"content-type": "application/rdap+json"})
        if request.url.host == "theflip.museum" or str(request.url) == "http://www.theflip.museum/":
            return httpx.Response(301, headers={"location": "https://www.theflip.museum/"})
        if request.url.host == "maps.apple.com":
            html = apple_maps
        elif request.url.host == "checkout.square.site":
            html = SQUARE
        elif request.url.path.rstrip("/") == "/donate":
            html = DONATE
        elif request.url.path.rstrip("/") == "/visit":
            html = VISIT
        else:
            html = HOME
        return httpx.Response(200, html=html)

    return httpx.MockTransport(handler)


def _good_certificate(_host: str) -> tls.Certificate:
    return tls.ValidCertificate(NOW + dt.timedelta(days=60))


@pytest.fixture(autouse=True)
def _google_places_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("webwatch.config.GOOGLE_PLACES_API_KEY", secrets.token_hex(16))


def test_all_checks_ok_against_fixtures() -> None:
    from webwatch.result import EXIT_OK, exit_code

    results = run_checks(FACTS, transport=_router(), now=NOW, fetch_certificate=_good_certificate)
    # Field checks, the recurring-event rule, AND the expired-events check all pass.
    assert all(r.status is CheckStatus.OK for r in results), [
        (r.site, r.name, r.status) for r in results if r.status is not CheckStatus.OK
    ]
    assert {r.site for r in results} == {
        "theflip_museum",
        "theflip_museum_visit",
        "apple_maps",
        "google_maps",
        "theflip_museum_donate",
        "square_donation",
        "domains",
    }
    assert any(r.name == "weekly-repair-day" for r in results)
    assert any(r.name == "expired_events" for r in results)
    assert exit_code(results) == EXIT_OK


def test_fetch_error_yields_one_fetch_error_per_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("webwatch.config.HTTP_MAX_RETRIES", 0)

    def boom(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    def no_certificate(_host: str) -> tls.Certificate:
        raise FetchError("down")

    results = run_checks(
        FACTS, transport=httpx.MockTransport(boom), fetch_certificate=no_certificate
    )
    assert results
    assert all(r.status is CheckStatus.FETCH_ERROR for r in results)


def test_unknown_site_filter_runs_nothing() -> None:
    results = run_checks(FACTS, site="nonexistent", transport=_router())
    assert results == []


def test_fact_filter_runs_one_check() -> None:
    results = run_checks(FACTS, fact="email", transport=_router())
    assert [(r.site, r.name) for r in results] == [("theflip_museum", "email")]


def test_site_filter_visit_only() -> None:
    results = run_checks(FACTS, site="theflip_museum_visit", transport=_router(), now=NOW)
    assert {r.site for r in results} == {"theflip_museum_visit"}
    # 7 hours checks + the recurring-event rule + the expired-events check
    # + 5 holiday-hours checks + holiday_hours.unrecognized, all OK.
    assert len(results) == 15
    assert all(r.status is CheckStatus.OK for r in results)


def test_fact_filter_targets_a_rule_by_id() -> None:
    results = run_checks(FACTS, fact="weekly-repair-day", transport=_router(), now=NOW)
    # The rule runs on every events-providing source (both pages list the repair day).
    assert {(r.site, r.name) for r in results} == {
        ("theflip_museum", "weekly-repair-day"),
        ("theflip_museum_visit", "weekly-repair-day"),
    }
    assert all(r.status is CheckStatus.OK for r in results)


def test_fact_filter_targets_expired_events() -> None:
    results = run_checks(FACTS, fact="expired_events", transport=_router(), now=NOW)
    assert {r.site for r in results} == {"theflip_museum", "theflip_museum_visit"}
    assert all(r.name == "expired_events" and r.status is CheckStatus.OK for r in results)


def test_one_crashing_check_does_not_kill_the_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """An unexpected crash in one check becomes STRUCTURE_CHANGED; the rest still run."""
    import webwatch.run as run_module

    def boom(*_a: object, **_k: object) -> object:
        raise AttributeError("the page changed drastically")

    monkeypatch.setattr(run_module, "check_expired_events", boom)
    results = run_checks(FACTS, transport=_router(), now=NOW, fetch_certificate=_good_certificate)

    expired = [r for r in results if r.name == "expired_events"]
    assert expired and all(r.status is CheckStatus.STRUCTURE_CHANGED for r in expired)
    # Other checks still ran (the crash didn't abort the whole run).
    assert any(r.name == "email" and r.status is CheckStatus.OK for r in results)


# --- check prerequisites (Check.requires) -----------------------------------------


def _other_business() -> str:
    """The Apple Maps page, but for a business with a different name and hours."""
    html = APPLE_MAPS.replace(">The Flip</h1>", ">Flip Side</h1>")
    return html.replace("<span>10:00</span>", "<span>9:00</span>")


def test_failed_identity_gates_dependent_checks() -> None:
    results = run_checks(FACTS, site="apple_maps", transport=_router(apple_maps=_other_business()))
    by_name = {r.name: r for r in results}
    assert by_name["name"].status is CheckStatus.MISMATCH
    # Hours differ too, but must not be asserted against another business's page.
    assert by_name["hours.monday"].status is CheckStatus.STRUCTURE_CHANGED
    assert "prerequisite" in (by_name["hours.monday"].detail or "")
    assert not any(r.status is CheckStatus.MISMATCH for r in results if r.name != "name")


def test_prerequisite_is_evaluated_even_when_filtered_out() -> None:
    results = run_checks(
        FACTS,
        site="apple_maps",
        fact="hours.monday",
        transport=_router(apple_maps=_other_business()),
    )
    assert [(r.name, r.status) for r in results] == [
        ("hours.monday", CheckStatus.STRUCTURE_CHANGED)
    ]


def test_passing_prerequisite_lets_dependent_checks_run() -> None:
    results = run_checks(FACTS, site="apple_maps", fact="hours.monday", transport=_router())
    assert [(r.name, r.status) for r in results] == [("hours.monday", CheckStatus.OK)]


# --- holiday hours --------------------------------------------------------------------

HOME_NOV = (FIXTURES / "theflip_museum_2026-11-24.html").read_text(encoding="utf-8")
VISIT_NOV = (FIXTURES / "theflip_museum_visit_2026-11-24.html").read_text(encoding="utf-8")


def _website_router(home: str, visit: str) -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        html = visit if request.url.path.rstrip("/") == "/visit" else home
        return httpx.Response(200, html=html)

    return httpx.MockTransport(handler)


def _holiday(results: list) -> dict[tuple[str, str], CheckStatus]:
    return {(r.site, r.name): r.status for r in results if r.name.startswith("holiday_hours.")}


def test_holiday_hours_ok_on_both_pages_today() -> None:
    now = dt.datetime(2026, 11, 24, 7, 0, tzinfo=ZoneInfo("America/Chicago"))
    statuses = {}
    for site in ("theflip_museum", "theflip_museum_visit"):
        results = run_checks(
            FACTS, site=site, transport=_website_router(HOME_NOV, VISIT_NOV), now=now
        )
        statuses.update(_holiday(results))
    assert set(statuses.values()) == {CheckStatus.OK}, statuses
    assert ("theflip_museum", "holiday_hours.expired") in statuses
    assert ("theflip_museum_visit", "holiday_hours.expired") not in statuses  # undated


def test_holiday_hours_left_up_after_thanksgiving_is_mismatch() -> None:
    now = dt.datetime(2026, 11, 27, 7, 0, tzinfo=ZoneInfo("America/Chicago"))
    results = run_checks(
        FACTS,
        fact="holiday_hours.thanksgiving",
        transport=_website_router(HOME_NOV, VISIT_NOV),
        now=now,
    )
    assert _holiday(results) == {
        ("theflip_museum", "holiday_hours.thanksgiving"): CheckStatus.MISMATCH,
        ("theflip_museum_visit", "holiday_hours.thanksgiving"): CheckStatus.MISMATCH,
    }


def test_holiday_fetch_error_fans_out_per_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("webwatch.config.HTTP_MAX_RETRIES", 0)

    def boom(_req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    results = run_checks(FACTS, site="theflip_museum", transport=httpx.MockTransport(boom))
    holiday = _holiday(results)
    assert len(holiday) == 7  # 5 holidays + unrecognized + expired
    assert set(holiday.values()) == {CheckStatus.FETCH_ERROR}


def test_sources_without_holiday_hours_report_none() -> None:
    results = run_checks(FACTS, site="apple_maps", transport=_router(), now=NOW)
    assert not _holiday(results)


def test_crashing_domain_check_is_structure_changed() -> None:
    def boom(_host: str) -> tls.Certificate:
        raise RuntimeError("bug")

    results = run_checks(
        FACTS, fact="certificate.theflip.museum", transport=_router(), fetch_certificate=boom
    )
    assert [r.status for r in results] == [CheckStatus.STRUCTURE_CHANGED]
