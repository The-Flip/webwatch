"""Check the museum's domain registration, redirects, and HTTPS certificates.

These are independent probes rather than facts read from one page, so they sit
outside ``Source``/``Check``: :func:`domain_checks` names each one and the run loop
runs it, which keeps one unreachable host from hiding the others. The clock is
injected through :class:`Probes`. What to check comes from ``domains`` in
``facts.yaml``. See ``docs/plans/domain-and-certificate-checks.md``.
"""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from typing import Any

import httpx

from webwatch import normalize
from webwatch.facts import ExpiryFact, Facts, is_blank
from webwatch.fetch import fetch
from webwatch.result import CheckResult
from webwatch.tls import Certificate, InvalidCertificate

SITE = "domains"
LABEL = "Domains"
REGISTRATION = "domain_registration"

#: The .museum registry's RDAP (structured whois) service, as listed by IANA.
_RDAP_DOMAIN_URL = "https://rdap.nic.museum/domain/"
_RDAP_NOT_FOUND = "NOT_FOUND_DOMAIN_NAME_WITH_NAME"

#: Registry statuses meaning the domain is lost or switched off, whatever its expiry date.
_LAPSED_STATUSES = frozenset({"redemption period", "pending delete", "client hold", "server hold"})
#: The registry extends a domain by a year when it expires, before anyone has paid, so
#: during this period the new expiry date proves nothing.
_AUTO_RENEWED = "auto renew period"


@dataclass(frozen=True, slots=True)
class Probes:
    """What a domain check needs from the outside world (all replaceable in tests)."""

    now: dt.datetime
    fetch_certificate: Callable[[str], Certificate]
    transport: httpx.BaseTransport | None = None


DomainCheck = Callable[[Probes], CheckResult]


def domain_checks(facts: Facts) -> dict[str, DomainCheck]:
    """Every configured check by name. Each may raise ``FetchError`` when run."""
    checks: dict[str, DomainCheck] = {}
    registration = facts.domains.registration
    if registration is not None:
        checks[REGISTRATION] = partial(_check_registration, registration)
    for url in facts.domains.redirects:
        name = f"redirect.{url}"
        checks[name] = partial(_check_redirect, name, url, facts.organization.url)
    for certificate in facts.domains.certificates:
        name = f"certificate.{certificate.host}"
        checks[name] = partial(_check_certificate, name, certificate)
    return checks


def _check_time_left(
    name: str, subject: str, expires: dt.datetime, fact: ExpiryFact, now: dt.datetime
) -> CheckResult:
    """``OK`` if ``expires`` is at least ``fact.min_days_left`` whole days after ``now``."""
    remaining = expires - now
    expected = f"at least {fact.min_days_left} days left"
    observed = f"expires {expires.date().isoformat()}"
    if remaining < dt.timedelta(days=fact.min_days_left):
        when = (
            f"expired on {expires.date().isoformat()}"
            if remaining <= dt.timedelta(0)
            else f"expires on {expires.date().isoformat()}, in {remaining.days} day(s)"
        )
        return CheckResult.mismatch(
            SITE,
            name,
            expected=expected,
            observed=observed,
            summary=f"{subject} {when} (want {expected})",
        )
    return CheckResult.ok(
        SITE,
        name,
        expected=expected,
        observed=observed,
        summary=f"{observed}, in {remaining.days} days",
    )


# --- registration -------------------------------------------------------------------


def _check_registration(fact: ExpiryFact, probes: Probes) -> CheckResult:
    domain = fact.host
    result = fetch(
        _RDAP_DOMAIN_URL + domain, transport=probes.transport, accept_statuses=frozenset({404})
    )
    if result.blocked:
        return CheckResult.blocked(SITE, REGISTRATION, detail=result.block_reason or "blocked")
    record = _json_object(result.text)
    if record is None:
        return _registry_changed("the registry's response is not a JSON object")
    if result.status_code == httpx.codes.NOT_FOUND:
        return _unregistered(domain, record)
    if str(record.get("ldhName", "")).lower() != domain:
        return _registry_changed(f"response is about {record.get('ldhName')!r}, not {domain!r}")
    return _judge_registration(fact, record, probes.now)


def _judge_registration(fact: ExpiryFact, record: dict[str, Any], now: dt.datetime) -> CheckResult:
    """Judge a registry record already confirmed to be about our domain."""
    statuses = _lowercased_strings(record.get("status"))
    if not statuses:
        return _registry_changed("the registry's response has no domain status")
    lapsed = sorted(statuses & _LAPSED_STATUSES)
    if lapsed:
        return CheckResult.mismatch(
            SITE,
            REGISTRATION,
            expected="an active registration",
            observed=", ".join(lapsed),
            summary=f"{fact.host} registration has a problem: status is {', '.join(lapsed)}",
        )
    if _AUTO_RENEWED in statuses:
        return CheckResult.parse_error(
            SITE,
            REGISTRATION,
            detail=f"{fact.host} just reached its expiry date and the registry extended it "
            "automatically; confirm with the registrar that the renewal was paid",
        )

    dates = _expiration_dates(record)
    if len(dates) != 1:
        return _registry_changed(f"expected one expiration event, found {len(dates)}")
    try:
        expires = dt.datetime.fromisoformat(dates[0])
    except TypeError, ValueError:
        return _unreadable_expiry(dates[0])
    if expires.tzinfo is None:
        return _unreadable_expiry(dates[0])
    return _check_time_left(REGISTRATION, f"{fact.host} registration", expires, fact, now)


def _unregistered(domain: str, record: dict[str, Any]) -> CheckResult:
    """A 404 is an answer only when it is the registry's own "no such domain" error."""
    errors = record.get("errors")
    codes = [e.get("errorCode") for e in errors if isinstance(e, dict)] if errors else []
    if _RDAP_NOT_FOUND not in codes:
        return _registry_changed("unrecognized HTTP 404 from the registry")
    return CheckResult.mismatch(
        SITE,
        REGISTRATION,
        expected="an active registration",
        observed="not registered",
        summary=f"{domain} is not registered",
    )


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _lowercased_strings(value: Any) -> set[str]:
    """The lowercased strings in a JSON list (empty if it isn't one)."""
    return {v.lower() for v in value if isinstance(v, str)} if isinstance(value, list) else set()


def _expiration_dates(record: dict[str, Any]) -> list[Any]:
    """The domain's own expiration dates (nested entities carry unrelated events)."""
    events = record.get("events")
    if not isinstance(events, list):
        return []
    return [
        event.get("eventDate")
        for event in events
        if isinstance(event, dict) and event.get("eventAction") == "expiration"
    ]


def _registry_changed(detail: str) -> CheckResult:
    return CheckResult.structure_changed(SITE, REGISTRATION, detail=detail)


def _unreadable_expiry(value: Any) -> CheckResult:
    return CheckResult.parse_error(
        SITE, REGISTRATION, detail=f"unreadable expiration date: {value!r}"
    )


# --- redirects ----------------------------------------------------------------------


def _check_redirect(name: str, url: str, destination: str, probes: Probes) -> CheckResult:
    """``OK`` if a visitor to ``url`` ends up at exactly ``destination``."""
    if is_blank(destination):
        return CheckResult.skipped(SITE, name, summary="organization.url is not set")
    result = fetch(url, transport=probes.transport)
    # Arriving is the whole question, so it is settled before the page's content is
    # considered: a homepage that merely mentions a captcha still has working redirects.
    if normalize.exact_url(result.url) == normalize.exact_url(destination):
        return CheckResult.ok(SITE, name, expected=destination, observed=result.url)
    if result.blocked:
        return CheckResult.blocked(SITE, name, detail=result.block_reason or "blocked")
    return CheckResult.mismatch(
        SITE,
        name,
        expected=destination,
        observed=result.url,
        summary=f"{url} ends up at {result.url}, not {destination}",
    )


# --- certificates -------------------------------------------------------------------


def _check_certificate(name: str, fact: ExpiryFact, probes: Probes) -> CheckResult:
    certificate = probes.fetch_certificate(fact.host)
    if isinstance(certificate, InvalidCertificate):
        return CheckResult.mismatch(
            SITE,
            name,
            expected="a valid certificate",
            observed=certificate.reason,
            summary=f"https://{fact.host} shows visitors a security warning: {certificate.reason}",
        )
    return _check_time_left(name, f"{fact.host} certificate", certificate.expires, fact, probes.now)
