"""Tests for the domain registration, redirect, and certificate checks (no network)."""

from __future__ import annotations

import copy
import datetime as dt
import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from tests.conftest import load_fixture
from webwatch import tls
from webwatch.domains import REGISTRATION, domain_checks
from webwatch.facts import Facts, load_facts, parse_facts
from webwatch.fetch import FetchError
from webwatch.result import CheckResult, CheckStatus
from webwatch.run import run_checks

FACTS = load_facts("facts.yaml")
RECORD: dict[str, Any] = json.loads(load_fixture("rdap_theflip_museum_2027-01-01.json"))
NOW = dt.datetime(2027, 1, 1, 12, 0, tzinfo=dt.UTC)
EXPIRES = dt.datetime(2027, 4, 27, 21, 40, 7, 565210, tzinfo=dt.UTC)  # as in the fixture
WWW = "https://www.theflip.museum/"


@pytest.fixture(autouse=True)
def _no_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("webwatch.config.HTTP_MAX_RETRIES", 0)


def _unused_probe(host: str) -> tls.Certificate:
    pytest.fail(f"unexpected certificate probe of {host}")


def _run(
    name: str,
    *,
    handler: Callable[[httpx.Request], httpx.Response] | None = None,
    probe: Callable[[str], tls.Certificate] = _unused_probe,
    now: dt.datetime = NOW,
    facts: Facts = FACTS,
) -> CheckResult:
    transport = httpx.MockTransport(handler or (lambda _r: pytest.fail("unexpected request")))
    results = run_checks(
        facts, site="domains", fact=name, transport=transport, now=now, fetch_certificate=probe
    )
    assert [r.name for r in results] == [name]
    return results[0]


def test_repo_facts_configure_every_expected_check() -> None:
    """Guards against a facts.yaml edit silently dropping a check."""
    assert set(domain_checks(FACTS)) == {
        "domain_registration",
        "redirect.http://theflip.museum/",
        "redirect.https://theflip.museum/",
        "redirect.http://www.theflip.museum/",
        "redirect.https://www.theflip.museum/",
        "certificate.theflip.museum",
        "certificate.www.theflip.museum",
        "certificate.juice.theflip.museum",
        "certificate.flipfix.theflip.museum",
    }


def test_no_domains_section_means_no_checks() -> None:
    assert domain_checks(parse_facts({})) == {}


# --- registration -------------------------------------------------------------------


def _registration(
    record: object, *, status_code: int = 200, now: dt.datetime = NOW, text: str | None = None
) -> CheckResult:
    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == "https://rdap.nic.museum/domain/theflip.museum"
        return httpx.Response(
            status_code,
            text=json.dumps(record) if text is None else text,
            headers={"content-type": "application/rdap+json"},
        )

    return _run(REGISTRATION, handler=handler, now=now)


def _expiration(record: dict[str, Any]) -> dict[str, Any]:
    return next(e for e in record["events"] if e["eventAction"] == "expiration")


def test_registration_ok() -> None:
    result = _registration(RECORD)
    assert result.status is CheckStatus.OK
    assert "2027-04-27" in result.summary


def test_registration_boundary_is_31_days() -> None:
    at_limit = EXPIRES - dt.timedelta(days=31)
    assert _registration(RECORD, now=at_limit).status is CheckStatus.OK
    late = _registration(RECORD, now=at_limit + dt.timedelta(seconds=1))
    assert late.status is CheckStatus.MISMATCH
    assert "theflip.museum registration expires on 2027-04-27, in 30 day(s)" in late.summary


def test_registration_expired() -> None:
    result = _registration(RECORD, now=EXPIRES + dt.timedelta(days=1))
    assert result.status is CheckStatus.MISMATCH
    assert "expired on 2027-04-27" in result.summary


@pytest.mark.parametrize(
    "status", ["redemption period", "pending delete", "client hold", "server hold"]
)
def test_lapsed_status_is_mismatch_despite_a_future_date(status: str) -> None:
    record = copy.deepcopy(RECORD)
    record["status"].append(status)
    result = _registration(record)
    assert result.status is CheckStatus.MISMATCH
    assert status in result.summary


def test_auto_renewed_date_is_not_trusted() -> None:
    """The registry extends the date before payment, so a fresh date isn't an OK."""
    record = copy.deepcopy(RECORD)
    record["status"].append("auto renew period")
    result = _registration(record)
    assert result.status is CheckStatus.PARSE_ERROR
    assert "renewal was paid" in (result.detail or "")


def test_unregistered_domain_is_mismatch() -> None:
    result = _registration(
        {"errors": [{"errorCode": "NOT_FOUND_DOMAIN_NAME_WITH_NAME"}]}, status_code=404
    )
    assert result.status is CheckStatus.MISMATCH
    assert "not registered" in result.summary


@pytest.mark.parametrize("body", [{}, {"errors": [{"errorCode": "NO_SUCH_ROUTE"}]}])
def test_other_404_is_structure_changed(body: object) -> None:
    assert _registration(body, status_code=404).status is CheckStatus.STRUCTURE_CHANGED


def _without_expiration(record: dict[str, Any]) -> None:
    record["events"].remove(_expiration(record))


def _without_status(record: dict[str, Any]) -> None:
    del record["status"]


def _without_events(record: dict[str, Any]) -> None:
    del record["events"]


def _other_domain(record: dict[str, Any]) -> None:
    record["ldhName"] = "other.museum"


@pytest.mark.parametrize(
    "mutate", [_without_expiration, _without_status, _without_events, _other_domain]
)
def test_unrecognized_record_is_structure_changed(
    mutate: Callable[[dict[str, Any]], None],
) -> None:
    record = copy.deepcopy(RECORD)
    mutate(record)
    assert _registration(record).status is CheckStatus.STRUCTURE_CHANGED


@pytest.mark.parametrize("text", ["<html>hello</html>", "[]"])
def test_non_object_response_is_structure_changed(text: str) -> None:
    assert _registration(None, text=text).status is CheckStatus.STRUCTURE_CHANGED


@pytest.mark.parametrize("date", ["soon", None, "2027-04-27T21:40:07"])
def test_unreadable_date_is_parse_error(date: object) -> None:
    record = copy.deepcopy(RECORD)
    _expiration(record)["eventDate"] = date
    assert _registration(record).status is CheckStatus.PARSE_ERROR


def test_registry_outage_is_fetch_error() -> None:
    assert _registration({}, status_code=503).status is CheckStatus.FETCH_ERROR


# --- redirects ----------------------------------------------------------------------


def _site(
    redirects: dict[str, str], *, html: str = "<h1>The Flip</h1>"
) -> Callable[[httpx.Request], httpx.Response]:
    """A site that redirects the given URLs and serves ``html`` everywhere else."""

    def handler(request: httpx.Request) -> httpx.Response:
        location = redirects.get(str(request.url))
        if location is not None:
            return httpx.Response(301, headers={"location": location})
        return httpx.Response(200, html=html)

    return handler


BARE_HTTP = "redirect.http://theflip.museum/"


def test_redirect_chain_ending_at_www_is_ok() -> None:
    handler = _site(
        {"http://theflip.museum/": "https://theflip.museum/", "https://theflip.museum/": WWW}
    )
    assert _run(BARE_HTTP, handler=handler).status is CheckStatus.OK


@pytest.mark.parametrize(
    ("redirects", "final"),
    [
        ({}, "http://theflip.museum/"),
        ({"http://theflip.museum/": "https://theflip.museum/"}, "https://theflip.museum/"),
        ({"http://theflip.museum/": "http://www.theflip.museum/"}, "http://www.theflip.museum/"),
        ({"http://theflip.museum/": "https://parked.test/"}, "https://parked.test/"),
    ],
)
def test_ending_anywhere_else_is_mismatch(redirects: dict[str, str], final: str) -> None:
    result = _run(BARE_HTTP, handler=_site(redirects))
    assert result.status is CheckStatus.MISMATCH
    assert f"ends up at {final}," in result.summary


def test_canonical_url_redirecting_away_is_mismatch() -> None:
    handler = _site({WWW: "https://theflip.museum/"})
    assert _run(f"redirect.{WWW}", handler=handler).status is CheckStatus.MISMATCH


CHALLENGE = "<title>Just a moment...</title>"


def test_challenge_before_arriving_is_blocked() -> None:
    assert _run(BARE_HTTP, handler=_site({}, html=CHALLENGE)).status is CheckStatus.BLOCKED


def test_arriving_is_ok_whatever_the_page_contains() -> None:
    handler = _site({"http://theflip.museum/": WWW}, html="<form>captcha</form>")
    assert _run(BARE_HTTP, handler=handler).status is CheckStatus.OK


def test_redirect_through_a_bad_certificate_is_fetch_error() -> None:
    def handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("certificate has expired")

    result = _run(BARE_HTTP, handler=handler)
    assert result.status is CheckStatus.FETCH_ERROR
    assert "certificate has expired" in (result.detail or "")


def test_redirects_are_skipped_without_an_organization_url() -> None:
    facts = parse_facts({"domains": {"redirects": ["http://theflip.museum/"]}})
    assert _run(BARE_HTTP, facts=facts).status is CheckStatus.SKIPPED


# --- certificates -------------------------------------------------------------------

CERTIFICATE = "certificate.juice.theflip.museum"


def _certificate(time_left: dt.timedelta) -> CheckResult:
    return _run(CERTIFICATE, probe=lambda _host: tls.ValidCertificate(NOW + time_left))


def test_certificate_boundary_is_14_days() -> None:
    assert _certificate(dt.timedelta(days=14)).status is CheckStatus.OK
    late = _certificate(dt.timedelta(days=14, seconds=-1))
    assert late.status is CheckStatus.MISMATCH
    assert "juice.theflip.museum certificate expires on 2027-01-15, in 13 day(s)" in late.summary


def test_invalid_certificate_is_mismatch() -> None:
    result = _run(
        CERTIFICATE, probe=lambda _host: tls.InvalidCertificate("certificate has expired")
    )
    assert result.status is CheckStatus.MISMATCH
    assert "juice.theflip.museum" in result.summary
    assert "certificate has expired" in result.summary


def test_one_unreachable_host_leaves_the_other_checks_intact() -> None:
    def probe(host: str) -> tls.Certificate:
        if host == "juice.theflip.museum":
            raise FetchError("down")
        return tls.ValidCertificate(NOW + dt.timedelta(days=60))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "rdap.nic.museum":
            return httpx.Response(200, json=RECORD)
        return httpx.Response(200, html="hi") if str(request.url) == WWW else _to_www()

    results = run_checks(
        FACTS,
        site="domains",
        transport=httpx.MockTransport(handler),
        now=NOW,
        fetch_certificate=probe,
    )
    statuses = {r.name: r.status for r in results}
    assert statuses.pop(CERTIFICATE) is CheckStatus.FETCH_ERROR
    assert len(statuses) == 8
    assert set(statuses.values()) == {CheckStatus.OK}


def _to_www() -> httpx.Response:
    return httpx.Response(301, headers={"location": WWW})
