"""Tests for the CLI wiring: argument parsing, rendering, and exit codes.

``check`` is exercised with ``run_checks`` monkeypatched, so these stay hermetic
(no network) and focus on the CLI's own behavior. End-to-end runs over a fixture
transport live in test_run.py.
"""

from __future__ import annotations

import datetime as dt
import smtplib

import pytest
from click.testing import CliRunner

from webwatch import __version__
from webwatch import cli as cli_module
from webwatch.cli import cli
from webwatch.result import EXIT_DATA_PROBLEM, EXIT_OK, CheckResult
from webwatch.state import CheckState, save_state


def test_version() -> None:
    result = CliRunner().invoke(cli, ["--version"])
    assert result.exit_code == 0
    assert __version__ in result.output


def test_help_lists_commands() -> None:
    result = CliRunner().invoke(cli, ["--help"])
    assert result.exit_code == 0
    for command in ("check", "list", "facts"):
        assert command in result.output


def test_check_all_ok_exits_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli_module,
        "run_checks",
        lambda *a, **k: [CheckResult.ok("s", "name", expected="x", observed="x")],
    )
    result = CliRunner().invoke(cli, ["check"])
    assert result.exit_code == EXIT_OK
    assert "1 checks" in result.output


def test_check_mismatch_exits_one(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli_module,
        "run_checks",
        lambda *a, **k: [CheckResult.mismatch("s", "hours", expected="9-5", observed="10-6")],
    )
    result = CliRunner().invoke(cli, ["check"])
    assert result.exit_code == EXIT_DATA_PROBLEM
    assert "mismatch" in result.output


def test_check_json_format(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        cli_module,
        "run_checks",
        lambda *a, **k: [CheckResult.ok("s", "name", expected="x", observed="x")],
    )
    result = CliRunner().invoke(cli, ["check", "--format", "json"])
    assert result.exit_code == EXIT_OK
    assert '"status": "ok"' in result.output


def test_list_shows_theflip_museum() -> None:
    result = CliRunner().invoke(cli, ["list"])
    assert result.exit_code == 0
    assert "theflip_museum" in result.output
    assert "address.street" in result.output


def test_facts_validate() -> None:
    result = CliRunner().invoke(cli, ["facts", "--validate"])
    assert result.exit_code == 0
    assert "valid" in result.output


def test_facts_show() -> None:
    result = CliRunner().invoke(cli, ["facts"])
    assert result.exit_code == 0
    assert "Organization: The Flip" in result.output
    assert "Rules:" in result.output


# --- notify (cron entry point) ------------------------------------------------


def _seed_notify(monkeypatch: pytest.MonkeyPatch, tmp_path, result: CheckResult) -> None:
    """Point notify at a temp state file, alert after one failure, never hit SMTP."""
    monkeypatch.setattr(cli_module, "run_checks", lambda *a, **k: [result])
    monkeypatch.setattr("webwatch.config.STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr("webwatch.config.ALERT_AFTER_FAILURES", 1)
    monkeypatch.setattr("webwatch.config.EMAIL_DRY_RUN", True)
    monkeypatch.setattr("webwatch.notify.email.smtplib.SMTP", _explode)


def _explode(*_a: object, **_k: object) -> object:
    raise AssertionError("default notify must never contact SMTP")


def test_notify_alerts_on_first_failure_then_quiet(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    mismatch = CheckResult.mismatch("s", "hours", expected="9-5", observed="10-6")
    _seed_notify(monkeypatch, tmp_path, mismatch)

    first = CliRunner().invoke(cli, ["notify"])
    assert first.exit_code == EXIT_DATA_PROBLEM
    assert "dry-run" in first.output and "s/hours" in first.output
    assert (tmp_path / "state.json").exists()

    # Second identical run: already alerting, so no new transition -> no email.
    second = CliRunner().invoke(cli, ["notify"])
    assert "No notifications to send" in second.output


def test_notify_no_transitions_when_all_ok(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    ok = CheckResult.ok("s", "hours", expected=1, observed=1)
    _seed_notify(monkeypatch, tmp_path, ok)
    result = CliRunner().invoke(cli, ["notify"])
    assert result.exit_code == EXIT_OK
    assert "No notifications to send" in result.output


def test_notify_test_dry_run_prints_without_sending(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("webwatch.config.EMAIL_DRY_RUN", True)
    monkeypatch.setattr("webwatch.notify.email.smtplib.SMTP", _explode)
    result = CliRunner().invoke(cli, ["notify", "--test"])
    assert result.exit_code == 0
    assert "test email" in result.output


def test_notify_test_send_success(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_module, "send_from_config", lambda *a, **k: True)
    result = CliRunner().invoke(cli, ["notify", "--test", "--send"])
    assert result.exit_code == 0
    assert "Test email sent" in result.output


def test_notify_test_send_failure_is_clean_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(*_a: object, **_k: object) -> bool:
        raise smtplib.SMTPException("bad creds")

    monkeypatch.setattr(cli_module, "send_from_config", boom)
    result = CliRunner().invoke(cli, ["notify", "--test", "--send"])
    assert result.exit_code != 0
    assert "failed to send test email" in result.output


@pytest.mark.parametrize("error", [smtplib.SMTPException("smtp down"), OSError("dns fail")])
def test_notify_retries_when_send_fails(
    monkeypatch: pytest.MonkeyPatch, tmp_path, error: Exception
) -> None:
    """A failed send is caught (no crash) and re-fires next run — no dropped alarm."""
    mismatch = CheckResult.mismatch("s", "hours", expected="9-5", observed="10-6")
    monkeypatch.setattr(cli_module, "run_checks", lambda *a, **k: [mismatch])
    monkeypatch.setattr("webwatch.config.STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr("webwatch.config.ALERT_AFTER_FAILURES", 1)

    def boom(*_a: object, **_k: object) -> bool:
        raise error

    monkeypatch.setattr(cli_module, "send_from_config", boom)

    first = CliRunner().invoke(cli, ["notify", "--send"])
    assert first.exit_code == EXIT_DATA_PROBLEM
    assert "failed to send" in first.output  # caught, not a traceback

    # The alert wasn't recorded as notified, so it re-fires (and re-fails) next run.
    second = CliRunner().invoke(cli, ["notify", "--send"])
    assert "failed to send" in second.output


# --- digest (periodic status summary) ----------------------------------------


def _seed_state(monkeypatch: pytest.MonkeyPatch, tmp_path, state: dict) -> object:
    path = tmp_path / "state.json"
    save_state(state, path)
    monkeypatch.setattr("webwatch.config.STATE_PATH", str(path))
    monkeypatch.setattr("webwatch.config.EMAIL_DRY_RUN", True)
    monkeypatch.setattr("webwatch.notify.email.smtplib.SMTP", _explode)
    return path


def test_digest_lists_open_problems_read_only(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    path = _seed_state(
        monkeypatch, tmp_path, {"s\thours": CheckState(status="mismatch", alerting=True)}
    )
    before = path.read_text(encoding="utf-8")
    result = CliRunner().invoke(cli, ["digest"])
    assert result.exit_code == 0  # exit 0 even though a problem is listed
    assert "open problem" in result.output and "s/hours" in result.output
    assert path.read_text(encoding="utf-8") == before  # digest never writes state


def test_digest_all_clear_when_nothing_alerting(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _seed_state(monkeypatch, tmp_path, {"s\thours": CheckState(status="ok", alerting=False)})
    result = CliRunner().invoke(cli, ["digest"])
    assert result.exit_code == 0
    assert "all clear" in result.output


def test_digest_shows_check_by_site_table(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _seed_state(
        monkeypatch,
        tmp_path,
        {
            "apple_maps\tname": CheckState(status="ok"),
            "google_maps\thours.monday": CheckState(status="mismatch", alerting=True),
        },
    )
    result = CliRunner().invoke(cli, ["digest"])
    assert result.exit_code == 0
    assert "Apple Maps" in result.output and "Google Maps" in result.output  # source labels
    assert any(
        line.split()[:1] == ["hours"] and "MISMATCH" in line for line in result.output.splitlines()
    )


def test_digest_only_problems_suppresses_all_clear(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    _seed_state(monkeypatch, tmp_path, {})
    result = CliRunner().invoke(cli, ["digest", "--only-problems"])
    assert result.exit_code == 0
    assert "nothing to send" in result.output


def test_digest_send_failure_is_clean_error(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _seed_state(monkeypatch, tmp_path, {"s\thours": CheckState(status="mismatch", alerting=True)})

    def boom(*_a: object, **_k: object) -> bool:
        raise smtplib.SMTPException("bad creds")

    monkeypatch.setattr(cli_module, "send_from_config", boom)
    result = CliRunner().invoke(cli, ["digest", "--send"])
    assert result.exit_code != 0
    assert "failed to send digest" in result.output


def test_list_shows_holiday_hours_checks() -> None:
    result = CliRunner().invoke(cli, ["list"])
    assert "holiday_hours.thanksgiving" in result.output
    assert "holiday_hours.expired" in result.output


def test_check_today_pins_the_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def fake_run(*_a: object, **kwargs: object) -> list[CheckResult]:
        seen.update(kwargs)
        return [CheckResult.ok("s", "name", expected="x", observed="x")]

    monkeypatch.setattr(cli_module, "run_checks", fake_run)
    result = CliRunner().invoke(cli, ["check", "--today", "2026-11-27"])
    assert result.exit_code == EXIT_OK
    now = seen["now"]
    assert isinstance(now, dt.datetime)
    assert now.date() == dt.date(2026, 11, 27)
    assert str(now.tzinfo) == "America/Chicago"


def test_check_without_today_uses_the_real_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}
    monkeypatch.setattr(
        cli_module,
        "run_checks",
        lambda *_a, **kw: seen.update(kw) or [CheckResult.ok("s", "n", expected="x", observed="x")],
    )
    CliRunner().invoke(cli, ["check"])
    assert seen["now"] is None


def test_list_shows_domain_checks() -> None:
    result = CliRunner().invoke(cli, ["list"])
    assert "domain_registration" in result.output
    assert "certificate.juice.theflip.museum" in result.output


def test_digest_labels_and_groups_domain_checks(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    _seed_state(
        monkeypatch,
        tmp_path,
        {
            "domains\tcertificate.a.test": CheckState(status="ok"),
            "domains\tcertificate.b.test": CheckState(status="mismatch", alerting=True),
        },
    )
    output = CliRunner().invoke(cli, ["digest"]).output
    assert "Domains" in output
    rows = [line.split() for line in output.splitlines() if line.startswith("certificate")]
    assert rows == [["certificate", "MISMATCH"]]
