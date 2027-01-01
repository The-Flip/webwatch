"""Load and validate ``facts.yaml`` — webwatch's canonical source of truth.

Returns a typed :class:`Facts` structure. Malformed *shape* fails loudly with
:class:`FactsError`; *empty* values are allowed and meaningful — a blank static
fact or a disabled rule means "not verified / don't check this", which checks map
to ``SKIPPED`` rather than asserting against a blank. See ``docs/Facts.md``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from webwatch import config, holidays, normalize


class FactsError(Exception):
    """``facts.yaml`` is missing or structurally invalid."""


@dataclass(frozen=True, slots=True)
class Address:
    street: str = ""
    city: str = ""
    region: str = ""
    postal_code: str = ""
    country: str = ""


@dataclass(frozen=True, slots=True)
class Organization:
    name: str = ""
    url: str = ""
    address: Address = field(default_factory=Address)
    phone: str = ""
    email: str = ""
    #: other names listing sites may legitimately show (e.g. a longer descriptive name)
    listing_names: tuple[str, ...] = ()
    #: whether the business is open at all, as listings report it (e.g. "operational")
    business_status: str = ""
    #: the online donation checkout the museum's donate page should link to
    donation_url: str = ""
    #: weekday name -> raw hours value ("closed", a window dict, or a list of them)
    hours: dict[str, Any] = field(default_factory=dict)
    #: holiday name (from :data:`webwatch.holidays.NAMES`) -> raw hours value, as ``hours``
    holiday_hours: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Rule:
    id: str
    type: str
    description: str = ""
    enabled: bool = True
    #: type-specific fields (everything besides id/type/description/enabled)
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ExpiryFact:
    """A hostname or domain whose certificate/registration must not be close to expiring."""

    host: str
    min_days_left: int


@dataclass(frozen=True, slots=True)
class Domains:
    registration: ExpiryFact | None = None
    #: addresses that must all lead visitors to ``organization.url``
    redirects: tuple[str, ...] = ()
    certificates: tuple[ExpiryFact, ...] = ()


@dataclass(frozen=True, slots=True)
class Facts:
    organization: Organization = field(default_factory=Organization)
    domains: Domains = field(default_factory=Domains)
    rules: tuple[Rule, ...] = ()


_RULE_RESERVED = {"id", "type", "description", "enabled"}
# DNS limits: labels of 1-63 characters that don't start or end with "-", 253 in all.
_DNS_LABEL = r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?"
_HOSTNAME = re.compile(rf"(?=.{{1,253}}$){_DNS_LABEL}(\.{_DNS_LABEL})+")


def is_blank(value: Any) -> bool:
    """True if a fact value is unset and a check should be ``SKIPPED``."""
    if value is None:
        return True
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, dict | list | tuple):
        return len(value) == 0
    return False


def _require_mapping(value: Any, where: str) -> dict[str, Any]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise FactsError(f"{where} must be a mapping, got {type(value).__name__}")
    return value


def _parse_address(data: Any) -> Address:
    mapping = _require_mapping(data, "organization.address")
    return Address(
        street=str(mapping.get("street", "")),
        city=str(mapping.get("city", "")),
        region=str(mapping.get("region", "")),
        postal_code=str(mapping.get("postal_code", "")),
        country=str(mapping.get("country", "")),
    )


def _parse_listing_names(data: Any) -> tuple[str, ...]:
    if data is None:
        return ()
    if not isinstance(data, list) or not all(isinstance(n, str) for n in data):
        raise FactsError("organization.listing_names must be a list of strings")
    return tuple(data)


def _parse_holiday_hours(data: Any) -> dict[str, Any]:
    """Holiday name -> hours, validated now so a typo or bad value fails at load.

    An unknown name would otherwise never be checked, and an unparseable value would
    surface every run as a ``PARSE_ERROR`` that looks like the page's fault.
    """
    mapping = _require_mapping(data, "organization.holiday_hours")
    for name, value in mapping.items():
        if name not in holidays.NAMES:
            known = ", ".join(holidays.NAMES)
            raise FactsError(
                f"organization.holiday_hours: unknown holiday {name!r} (known: {known})"
            )
        if is_blank(value):
            continue
        try:
            normalize.day_hours(value)
        except ValueError as err:
            raise FactsError(f"organization.holiday_hours.{name}: {err}") from err
    return mapping


def _parse_organization(data: Any) -> Organization:
    mapping = _require_mapping(data, "organization")
    listing_names = _parse_listing_names(mapping.get("listing_names"))
    # Alternatives to a blank name would let a listing's name check pass (and
    # un-gate its other checks) on an alternative alone, hiding the missing name.
    if listing_names and is_blank(mapping.get("name")):
        raise FactsError("organization.listing_names requires organization.name to be set")
    return Organization(
        name=str(mapping.get("name", "")),
        url=str(mapping.get("url", "")),
        address=_parse_address(mapping.get("address")),
        phone=str(mapping.get("phone", "")),
        email=str(mapping.get("email", "")),
        business_status=str(mapping.get("business_status", "")),
        donation_url=str(mapping.get("donation_url", "")),
        listing_names=listing_names,
        hours=_require_mapping(mapping.get("hours"), "organization.hours"),
        holiday_hours=_parse_holiday_hours(mapping.get("holiday_hours")),
    )


def _reject_unknown_keys(mapping: dict[str, Any], known: set[str], where: str) -> None:
    """A misspelled section would otherwise silently switch its checks off."""
    unknown = sorted(str(key) for key in mapping if key not in known)
    if unknown:
        raise FactsError(
            f"{where}: unknown key(s) {', '.join(unknown)} (known: {', '.join(sorted(known))})"
        )


def _parse_string_list(data: Any, where: str) -> tuple[str, ...]:
    if data is None:
        return ()
    if not isinstance(data, list) or not all(isinstance(v, str) and v.strip() for v in data):
        raise FactsError(f"{where} must be a list of non-empty strings")
    return tuple(v.strip() for v in data)


def _parse_min_days_left(mapping: dict[str, Any], where: str) -> int:
    days = mapping.get("min_days_left")
    if not isinstance(days, int) or isinstance(days, bool) or days <= 0:
        raise FactsError(f"{where}.min_days_left must be a positive whole number, got {days!r}")
    return days


def _require_hostname(value: Any, where: str) -> str:
    if not isinstance(value, str) or not _HOSTNAME.fullmatch(value.strip().lower()):
        raise FactsError(f"{where}: {value!r} is not a hostname (no scheme, port, or path)")
    return value.strip().lower()


def _require_web_url(value: str, where: str) -> None:
    """Our own malformed URL must fail here, not surface later as the site's fault."""
    problem = f"{where}: {value!r} is not a full http:// or https:// URL"
    try:
        parts = urlsplit(value.strip())
        _ = parts.port  # parsed, and so validated, only when read
    except ValueError as err:
        raise FactsError(f"{problem}: {err}") from err
    if parts.scheme.lower() not in {"http", "https"} or not parts.hostname:
        raise FactsError(problem)


def _parse_registration(data: Any) -> ExpiryFact | None:
    where = "domains.registration"
    mapping = _require_mapping(data, where)
    if not mapping:
        return None
    _reject_unknown_keys(mapping, {"domain", "min_days_left"}, where)
    domain = _require_hostname(mapping.get("domain"), f"{where}.domain")
    if not domain.endswith(".museum"):
        raise FactsError(f"{where}.domain: only .museum domains can be looked up, got {domain!r}")
    return ExpiryFact(domain, _parse_min_days_left(mapping, where))


def _parse_certificates(data: Any) -> tuple[ExpiryFact, ...]:
    where = "domains.certificates"
    mapping = _require_mapping(data, where)
    if not mapping:
        return ()
    _reject_unknown_keys(mapping, {"hosts", "min_days_left"}, where)
    min_days_left = _parse_min_days_left(mapping, where)
    hosts = _parse_string_list(mapping.get("hosts"), f"{where}.hosts")
    if not hosts:
        raise FactsError(f"{where}.hosts is empty; remove {where} to stop checking certificates")
    return tuple(
        ExpiryFact(_require_hostname(host, f"{where}.hosts"), min_days_left) for host in hosts
    )


def _parse_domains(data: Any) -> Domains:
    mapping = _require_mapping(data, "domains")
    _reject_unknown_keys(mapping, {"registration", "redirects", "certificates"}, "domains")
    redirects = _parse_string_list(mapping.get("redirects"), "domains.redirects")
    for url in redirects:
        _require_web_url(url, "domains.redirects")
    return Domains(
        registration=_parse_registration(mapping.get("registration")),
        redirects=redirects,
        certificates=_parse_certificates(mapping.get("certificates")),
    )


def _parse_rule(data: Any, index: int) -> Rule:
    mapping = _require_mapping(data, f"rules[{index}]")
    if "id" not in mapping or "type" not in mapping:
        raise FactsError(f"rules[{index}] must have 'id' and 'type'")
    params = {k: v for k, v in mapping.items() if k not in _RULE_RESERVED}
    return Rule(
        id=str(mapping["id"]),
        type=str(mapping["type"]),
        description=str(mapping.get("description", "")),
        enabled=bool(mapping.get("enabled", True)),
        params=params,
    )


def parse_facts(data: Any) -> Facts:
    """Build :class:`Facts` from already-loaded YAML data (no I/O)."""
    top = _require_mapping(data, "facts")
    _reject_unknown_keys(top, {"organization", "domains", "rules"}, "facts")
    rules_data = top.get("rules") or []
    if not isinstance(rules_data, list):
        raise FactsError("rules must be a list")
    rules = tuple(_parse_rule(rule, i) for i, rule in enumerate(rules_data))
    organization = _parse_organization(top.get("organization"))
    domains = _parse_domains(top.get("domains"))
    if domains.redirects and not is_blank(organization.url):
        _require_web_url(organization.url, "organization.url")
    return Facts(organization=organization, domains=domains, rules=rules)


def load_facts(path: str | Path | None = None) -> Facts:
    """Load, parse, and validate ``facts.yaml`` from ``path`` (default from config)."""
    facts_path = Path(path) if path is not None else Path(config.FACTS_PATH)
    if not facts_path.exists():
        raise FactsError(f"facts file not found: {facts_path}")
    try:
        data = yaml.safe_load(facts_path.read_text(encoding="utf-8"))
    except yaml.YAMLError as err:
        raise FactsError(f"could not parse {facts_path}: {err}") from err
    return parse_facts(data)
