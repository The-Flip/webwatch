"""Tests for loading and validating facts.yaml."""

from __future__ import annotations

import pytest

from webwatch import facts
from webwatch.facts import FactsError, is_blank, load_facts, parse_facts


def test_parse_minimal_organization() -> None:
    data = {
        "organization": {
            "name": "The Flip",
            "address": {"street": "123 Main St", "city": "Springfield"},
            "hours": {"saturday": {"open": "10:00", "close": "17:00"}},
        }
    }
    result = parse_facts(data)
    assert result.organization.name == "The Flip"
    assert result.organization.address.street == "123 Main St"
    assert result.organization.hours["saturday"] == {"open": "10:00", "close": "17:00"}


def test_parse_rules_separates_params() -> None:
    data = {
        "rules": [
            {
                "id": "weekly-repair-day",
                "type": "recurring_event",
                "description": "Repair day",
                "enabled": False,
                "frequency": "weekly",
                "weekday": "saturday",
            }
        ]
    }
    (rule,) = parse_facts(data).rules
    assert rule.id == "weekly-repair-day"
    assert rule.enabled is False
    assert rule.params == {"frequency": "weekly", "weekday": "saturday"}


def test_rule_requires_id_and_type() -> None:
    with pytest.raises(FactsError):
        parse_facts({"rules": [{"description": "no id or type"}]})


def test_bad_top_level_shape_raises() -> None:
    with pytest.raises(FactsError):
        parse_facts([1, 2, 3])  # not a mapping


@pytest.mark.parametrize("value", ["", "   ", None, {}, []])
def test_is_blank_true(value: object) -> None:
    assert is_blank(value)


@pytest.mark.parametrize("value", ["x", {"a": 1}, ["a"], 0])
def test_is_blank_false(value: object) -> None:
    assert not is_blank(value)


def test_load_missing_file_raises() -> None:
    with pytest.raises(FactsError):
        load_facts("/nonexistent/facts.yaml")


def test_load_real_facts_template(tmp_path) -> None:
    path = tmp_path / "facts.yaml"
    path.write_text("organization:\n  name: The Flip\nrules: []\n", encoding="utf-8")
    result = load_facts(path)
    assert result.organization.name == "The Flip"
    assert result.rules == ()


def test_repo_facts_yaml_parses() -> None:
    """The committed facts.yaml template must always be valid."""
    result = load_facts("facts.yaml")
    assert result.organization.name == "The Flip"
    assert any(rule.id == "weekly-repair-day" for rule in result.rules)


def test_module_exposes_dataclasses() -> None:
    assert facts.Address().street == ""


def test_listing_names_parse_as_a_tuple() -> None:
    parsed = parse_facts(
        {"organization": {"name": "The Flip", "listing_names": ["The Flip Museum"]}}
    )
    assert parsed.organization.listing_names == ("The Flip Museum",)


def test_listing_names_default_to_empty() -> None:
    assert parse_facts({"organization": {"name": "The Flip"}}).organization.listing_names == ()


@pytest.mark.parametrize("bad", ["The Flip Museum", [1, 2], {"a": "b"}])
def test_listing_names_must_be_a_list_of_strings(bad: object) -> None:
    with pytest.raises(FactsError, match="listing_names"):
        parse_facts({"organization": {"listing_names": bad}})


def test_listing_names_require_a_name() -> None:
    with pytest.raises(FactsError, match=r"requires organization\.name"):
        parse_facts({"organization": {"name": "", "listing_names": ["The Flip Museum"]}})


def test_donation_url_parses() -> None:
    url = "https://checkout.square.site/merchant/M/checkout/L"
    parsed = parse_facts({"organization": {"donation_url": url}})
    assert parsed.organization.donation_url == url


def test_donation_url_defaults_to_blank() -> None:
    assert is_blank(parse_facts({"organization": {}}).organization.donation_url)


def _holiday_facts(holiday_hours: object) -> facts.Facts:
    return parse_facts({"organization": {"name": "The Flip", "holiday_hours": holiday_hours}})


def test_holiday_hours_parse() -> None:
    parsed = _holiday_facts({"thanksgiving": "closed", "christmas_eve": "10:00 - 15:00"})
    assert parsed.organization.holiday_hours == {
        "thanksgiving": "closed",
        "christmas_eve": "10:00 - 15:00",
    }


def test_holiday_hours_default_to_empty() -> None:
    assert parse_facts({"organization": {"name": "The Flip"}}).organization.holiday_hours == {}


def test_holiday_hours_blank_value_is_allowed() -> None:
    # Blank means "not verified" -> the check is SKIPPED, not a load error.
    assert _holiday_facts({"christmas": ""}).organization.holiday_hours == {"christmas": ""}


def test_holiday_hours_unknown_holiday_raises() -> None:
    with pytest.raises(FactsError, match="christmass"):
        _holiday_facts({"christmass": "closed"})


def test_holiday_hours_unparseable_hours_raise() -> None:
    with pytest.raises(FactsError, match="thanksgiving"):
        _holiday_facts({"thanksgiving": "ten-ish"})


def test_holiday_hours_must_be_a_mapping() -> None:
    with pytest.raises(FactsError, match="holiday_hours"):
        _holiday_facts(["thanksgiving"])


def test_holiday_hours_with_no_windows_raise() -> None:
    with pytest.raises(FactsError, match="thanksgiving"):
        _holiday_facts({"thanksgiving": ", ,"})


# --- domains ------------------------------------------------------------------------


def test_domains_parse() -> None:
    domains = parse_facts(
        {
            "domains": {
                "registration": {"domain": "A.museum", "min_days_left": 31},
                "redirects": ["http://a.museum/"],
                "certificates": {"hosts": ["a.museum", "b.a.museum"], "min_days_left": 14},
            }
        }
    ).domains
    assert domains.registration == facts.ExpiryFact("a.museum", 31)
    assert domains.redirects == ("http://a.museum/",)
    assert domains.certificates == (
        facts.ExpiryFact("a.museum", 14),
        facts.ExpiryFact("b.a.museum", 14),
    )


@pytest.mark.parametrize(
    "bad",
    [
        {"domain": {}},  # misspelled top-level section
        {"domains": {"certificate": {}}},
        {"domains": {"certificates": {"host": ["a.museum"], "min_days_left": 14}}},
        {"domains": {"certificates": {"hosts": ["a.museum"]}}},
        {"domains": {"certificates": {"hosts": ["a.museum"], "min_days_left": 0}}},
        {"domains": {"certificates": {"hosts": ["a.museum"], "min_days_left": True}}},
        {"domains": {"certificates": {"hosts": ["https://a.museum/"], "min_days_left": 14}}},
        {"domains": {"certificates": {"hosts": "a.museum", "min_days_left": 14}}},
        {"domains": {"registration": {"min_days_left": 31}}},
        {"domains": {"registration": {"domain": "a.org", "min_days_left": 31}}},
        {"domains": {"certificates": {"min_days_left": 14}}},
        {"domains": {"certificates": {"hosts": [], "min_days_left": 14}}},
        {"domains": {"redirects": ["a.museum"]}},
        {"domains": {"redirects": ["http://"]}},
        {"domains": {"redirects": ["https://[a.museum/"]}},
        {"domains": {"redirects": ["https://a.museum:abc/"]}},
        {"domains": {"redirects": ["https://a.museum:65536/"]}},
        {
            "organization": {"url": "www.a.museum"},
            "domains": {"redirects": ["http://a.museum/"]},
        },
        {"domains": []},
    ],
)
def test_bad_domains_raise(bad: dict) -> None:
    with pytest.raises(FactsError):
        parse_facts(bad)


@pytest.mark.parametrize(
    ("host", "valid"),
    [
        ("a-b.museum", True),
        ("a" * 63 + ".museum", True),
        ("-a.museum", False),
        ("a-.museum", False),
        ("a..museum", False),
        ("museum", False),
        ("a" * 64 + ".museum", False),
        ("a." * 124 + "museum", False),  # 254 characters
    ],
)
def test_certificate_hosts_must_be_valid_hostnames(host: str, valid: bool) -> None:
    data = {"domains": {"certificates": {"hosts": [host], "min_days_left": 14}}}
    if valid:
        assert parse_facts(data).domains.certificates[0].host == host
    else:
        with pytest.raises(FactsError, match="not a hostname"):
            parse_facts(data)
