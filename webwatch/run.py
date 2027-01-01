"""Run the registered checks against their sources and collect results.

Orchestration only — argument parsing lives in ``cli.py`` and rendering in
``report.py``. A page is fetched once per source; a fetch failure becomes one
``FETCH_ERROR`` per check on that source (not many independent failures, and
never a false mismatch).
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from zoneinfo import ZoneInfo

import httpx

from webwatch import config, domains, rules, tls
from webwatch.checks import registry as checks_registry
from webwatch.checks.base import fetch_error_results
from webwatch.checks.registry import PrerequisiteGate
from webwatch.expiry import check_expired_events
from webwatch.facts import Facts
from webwatch.fetch import FetchError
from webwatch.holiday_hours import check_holiday_hours
from webwatch.holiday_hours import check_names as holiday_check_names
from webwatch.result import CheckResult
from webwatch.sources import registry as sources_registry
from webwatch.sources.apple_maps import CHECKS as APPLE_MAPS_CHECKS
from webwatch.sources.apple_maps import SOURCE as APPLE_MAPS_SOURCE
from webwatch.sources.base import Observation
from webwatch.sources.google_maps import CHECKS as GOOGLE_MAPS_CHECKS
from webwatch.sources.google_maps import SOURCE as GOOGLE_MAPS_SOURCE
from webwatch.sources.square_donation import CHECKS as SQUARE_DONATION_CHECKS
from webwatch.sources.square_donation import SOURCE as SQUARE_DONATION_SOURCE
from webwatch.sources.theflip_museum import CHECKS as THEFLIP_CHECKS
from webwatch.sources.theflip_museum import SOURCE as THEFLIP_SOURCE
from webwatch.sources.theflip_museum_donate import CHECKS as DONATE_CHECKS
from webwatch.sources.theflip_museum_donate import SOURCE as DONATE_SOURCE
from webwatch.sources.theflip_museum_visit import CHECKS as VISIT_CHECKS
from webwatch.sources.theflip_museum_visit import SOURCE as VISIT_SOURCE

_EXPIRED_EVENTS = "expired_events"

_BUILTINS = [
    (THEFLIP_SOURCE, THEFLIP_CHECKS),
    (VISIT_SOURCE, VISIT_CHECKS),
    (DONATE_SOURCE, DONATE_CHECKS),
    (SQUARE_DONATION_SOURCE, SQUARE_DONATION_CHECKS),
    (APPLE_MAPS_SOURCE, APPLE_MAPS_CHECKS),
    (GOOGLE_MAPS_SOURCE, GOOGLE_MAPS_CHECKS),
]


def register_builtins() -> None:
    """Register the built-in sources and their checks (idempotent)."""
    for source, checks in _BUILTINS:
        if sources_registry.get_source(source.name) is None:
            sources_registry.register_source(source)
            checks_registry.register(source.name, checks)


def run_checks(
    facts: Facts,
    *,
    site: str | None = None,
    fact: str | None = None,
    transport: httpx.BaseTransport | None = None,
    now: dt.datetime | None = None,
    fetch_certificate: Callable[[str], tls.Certificate] | None = None,
) -> list[CheckResult]:
    """Fetch each (filtered) source once and run its checks against ``facts``.

    ``site`` limits to one source (or ``domains``); ``fact`` limits to one check field,
    rule id, ``expired_events``, ``holiday_hours.*``, or domain check. ``transport`` and
    ``fetch_certificate`` are for tests (inject an ``httpx.MockTransport`` and a fake).
    ``now`` is the reference time for time-dependent checks (defaults to the museum's
    local now); tests pin it.
    """
    register_builtins()
    if now is None:
        now = dt.datetime.now(ZoneInfo(config.TIMEZONE))
    results: list[CheckResult] = []

    for source in sources_registry.all_sources():
        if site is not None and source.name != site:
            continue
        # The gate sees every check on the source, so a prerequisite that --fact
        # filters out of the report is still evaluated.
        all_checks = checks_registry.checks_for(source.name)
        checks = all_checks if fact is None else [c for c in all_checks if c.field == fact]

        # Sources that read an events list also get the recurring-event rules and the
        # expired-events check run against them.
        event_rules = []
        run_expiry = False
        if getattr(source, "provides_events", False):
            event_rules = [r for r in facts.rules if r.type == "recurring_event"]
            run_expiry = fact is None or fact == _EXPIRED_EVENTS
            if fact is not None:
                event_rules = [r for r in event_rules if r.id == fact]

        holiday_names: list[str] = []
        if source.provides_holiday_hours:
            holiday_names = holiday_check_names(dated=source.holiday_hours_dated)
            if fact is not None:
                holiday_names = [n for n in holiday_names if n == fact]

        if not checks and not event_rules and not run_expiry and not holiday_names:
            continue

        try:
            observation = source.fetch(transport=transport)
        except FetchError as err:
            names = [c.field for c in checks] + [r.id for r in event_rules]
            if run_expiry:
                names.append(_EXPIRED_EVENTS)
            names.extend(holiday_names)
            results.extend(fetch_error_results(source.name, names, str(err)))
            continue

        # Each check/rule is run defensively: a drastic page change can make
        # extraction raise (e.g. AttributeError), and catching it per item keeps one
        # broken check from killing the whole run (agy Phase E review).
        gate = PrerequisiteGate(all_checks, observation, facts)
        for check in checks:
            try:
                results.append(gate.run(check))
            except Exception as err:
                results.append(_crashed(source.name, check.field, err))
        for rule in event_rules:
            try:
                results.append(rules.evaluate(rule, observation.events, site=source.name))
            except Exception as err:
                results.append(_crashed(source.name, rule.id, err))
        if run_expiry:
            try:
                results.append(check_expired_events(observation.events, now=now, site=source.name))
            except Exception as err:
                results.append(_crashed(source.name, _EXPIRED_EVENTS, err))
        if holiday_names:
            results.extend(
                _holiday_results(
                    observation,
                    facts,
                    now=now,
                    site=source.name,
                    dated=source.holiday_hours_dated,
                    names=holiday_names,
                )
            )

    if site is None or site == domains.SITE:
        probes = domains.Probes(
            now=now,
            fetch_certificate=fetch_certificate or tls.fetch_certificate,
            transport=transport,
        )
        results.extend(_domain_results(facts, probes, fact=fact))
    return results


def _domain_results(facts: Facts, probes: domains.Probes, *, fact: str | None) -> list[CheckResult]:
    """Run each domain check on its own, so one unreachable host can't hide the others."""
    results: list[CheckResult] = []
    for name, check in domains.domain_checks(facts).items():
        if fact is not None and name != fact:
            continue
        try:
            results.append(check(probes))
        except FetchError as err:
            results.extend(fetch_error_results(domains.SITE, [name], str(err)))
        except Exception as err:
            results.append(_crashed(domains.SITE, name, err))
    return results


def _holiday_results(
    observation: Observation,
    facts: Facts,
    *,
    now: dt.datetime,
    site: str,
    dated: bool,
    names: list[str],
) -> list[CheckResult]:
    """The holiday-hours results named in ``names``; a crash becomes STRUCTURE_CHANGED."""
    try:
        results = check_holiday_hours(
            observation.holiday_hours, facts, now=now, site=site, dated=dated
        )
    except Exception as err:
        return [_crashed(site, name, err) for name in names]
    return [r for r in results if r.name in names]


def _crashed(site: str, name: str, err: Exception) -> CheckResult:
    """An unexpected crash in a check becomes a STRUCTURE_CHANGED result, not a traceback."""
    return CheckResult.structure_changed(site, name, detail=f"unexpected error: {err!r}")
