"""The ``webwatch`` command-line interface.

Thin layer: parse arguments, call :mod:`webwatch.run`, render with
:mod:`webwatch.report`, and exit with the code from :func:`webwatch.result.exit_code`.
``check`` reports and is side-effect-free; ``notify`` (the cron entry point) also
tracks state and emails on transitions.
"""

from __future__ import annotations

import datetime as dt
import smtplib
from zoneinfo import ZoneInfo

import click

from webwatch import __version__, config, domains
from webwatch import facts as facts_module
from webwatch.checks import registry as checks_registry
from webwatch.facts import FactsError
from webwatch.holiday_hours import check_names as holiday_check_names
from webwatch.notify.email import EmailContent, render_digest, render_email, send_from_config
from webwatch.report import render_json, render_matrix, render_text
from webwatch.result import exit_code
from webwatch.run import register_builtins, run_checks
from webwatch.sources import registry as sources_registry
from webwatch.state import (
    alerting_checks,
    apply_results,
    latest_statuses,
    load_state,
    mark_notified,
    save_state,
)


@click.group()
@click.version_option(__version__, prog_name="webwatch")
def cli() -> None:
    """Monitor where The Flip appears on the web and report out-of-sync info."""


@cli.command()
@click.option("--site", "site", default=None, help="Only run checks for this site.")
@click.option("--fact", "fact", default=None, help="Only run this fact/check field.")
@click.option("--all", "run_all", is_flag=True, help="Run every registered check (the default).")
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json"]),
    default="text",
    show_default=True,
    help="Report format.",
)
@click.option(
    "--today",
    "today",
    type=click.DateTime(formats=["%Y-%m-%d"]),
    default=None,
    help="Judge date-dependent checks (holiday hours, expired events, expiring domains and certificates) as of this date.",
)
def check(
    site: str | None,
    fact: str | None,
    run_all: bool,
    output_format: str,
    today: dt.datetime | None,
) -> None:
    """Run checks, print a report, and set the exit code.

    Exit codes: 0 all OK, 1 a MISMATCH (data out of sync), 2 a checker condition
    (could not read/fetch). See ``webwatch.result``. ``--today`` previews what the
    live pages would be judged as on another date (e.g. the day after a holiday).
    """
    try:
        facts = facts_module.load_facts()
    except FactsError as err:
        raise click.ClickException(str(err)) from err

    now = None
    if today is not None:
        # Noon local: unambiguously "that day" in the museum's timezone.
        now = today.replace(hour=12, tzinfo=ZoneInfo(config.TIMEZONE))
    results = run_checks(facts, site=site, fact=fact, now=now)
    output = render_json(results) if output_format == "json" else render_text(results)
    click.echo(output)
    raise SystemExit(exit_code(results))


@cli.command(name="list")
def list_checks() -> None:
    """List the registered sites and their checks."""
    try:
        facts = facts_module.load_facts()
    except FactsError as err:
        raise click.ClickException(str(err)) from err

    register_builtins()
    for source in sources_registry.all_sources():
        click.echo(f"{source.name}  ({source.url})")
        for check_spec in checks_registry.checks_for(source.name):
            click.echo(f"  - {check_spec.field}")
        if source.provides_holiday_hours:
            for name in holiday_check_names(dated=source.holiday_hours_dated):
                click.echo(f"  - {name}")
    domain_check_names = list(domains.domain_checks(facts))
    if domain_check_names:
        click.echo(f"{domains.SITE}  (registration, redirects, and certificates)")
        for name in domain_check_names:
            click.echo(f"  - {name}")


@cli.command()
@click.option("--validate", is_flag=True, help="Validate the facts file and exit.")
def facts(validate: bool) -> None:
    """Show or validate the loaded facts.yaml and rules."""
    try:
        loaded = facts_module.load_facts()
    except FactsError as err:
        raise click.ClickException(str(err)) from err

    if validate:
        click.echo(
            f"facts.yaml is valid: organization {loaded.organization.name!r}, {len(loaded.rules)} rule(s)."
        )
        return

    org = loaded.organization
    click.echo(f"Organization: {org.name}")
    click.echo(
        f"  address: {org.address.street}, {org.address.city}, {org.address.region} {org.address.postal_code}"
    )
    click.echo(f"  phone: {org.phone or '(unset)'}    email: {org.email or '(unset)'}")
    click.echo(f"  donation_url: {org.donation_url or '(unset)'}")
    click.echo(f"Rules: {len(loaded.rules)}")
    for rule in loaded.rules:
        state = "enabled" if rule.enabled else "disabled"
        click.echo(f"  - {rule.id} ({rule.type}, {state})")


@cli.command()
@click.option(
    "--dry-run/--send",
    "dry_run",
    default=None,
    help="Print the email instead of sending it (default: WEBWATCH_EMAIL_DRY_RUN).",
)
@click.option(
    "--test",
    "send_test",
    is_flag=True,
    help="Send a fixed test email to verify SMTP, then exit (runs no checks).",
)
def notify(dry_run: bool | None, send_test: bool) -> None:
    """Run checks, update state, and email on state transitions (the cron entry point).

    Email fires only when a check newly fails or recovers, after the configured
    consecutive-failure threshold. Exit code matches ``check``.

    ``--test`` instead sends a one-off test message (use ``--test --send`` to
    actually deliver it) so you can verify SMTP without waiting for a real problem.
    """
    resolved_dry_run = config.EMAIL_DRY_RUN if dry_run is None else dry_run

    if send_test:
        test_content = EmailContent(
            "[webwatch] test email",
            "If you received this, webwatch email notifications are working.",
        )
        try:
            if send_from_config(test_content, dry_run=resolved_dry_run, printer=click.echo):
                click.echo("Test email sent.")
        except (smtplib.SMTPException, OSError) as err:
            raise click.ClickException(f"failed to send test email: {err}") from err
        return

    try:
        facts = facts_module.load_facts()
    except FactsError as err:
        raise click.ClickException(str(err)) from err

    results = run_checks(facts)
    click.echo(render_text(results))

    previous = load_state()
    new_state, transitions = apply_results(previous, results)

    content = render_email(transitions, results)
    if content is None:
        click.echo("No notifications to send (no state transitions).")
    else:
        try:
            delivered = send_from_config(content, dry_run=resolved_dry_run, printer=click.echo)
            if delivered:
                click.echo("Notification email sent.")
            # The notification was handled (sent or printed) without error; record
            # it so it doesn't re-fire. A raised error skips this -> retry next run.
            mark_notified(new_state, transitions)
        except (smtplib.SMTPException, OSError) as err:
            click.echo(f"Warning: failed to send notification email: {err}", err=True)

    # Save after the send attempt so `notified` reflects whether it succeeded.
    save_state(new_state)
    raise SystemExit(exit_code(results))


@cli.command()
@click.option(
    "--dry-run/--send",
    "dry_run",
    default=None,
    help="Print the email instead of sending it (default: WEBWATCH_EMAIL_DRY_RUN).",
)
@click.option(
    "--only-problems",
    is_flag=True,
    help="Send nothing when there are no open problems (suppress the all-clear heartbeat).",
)
def digest(dry_run: bool | None, only_problems: bool) -> None:
    """Email a standing summary of currently-open problems (read from saved state).

    Reads the state that ``notify`` maintains — it does *not* re-run checks — and
    lists every check still alerting. Run on a slower cadence (e.g. weekly)
    alongside daily ``notify``. Exits 0 whenever the digest is delivered, even if it
    lists problems; a non-zero exit means the tool itself failed.
    """
    state = load_state()
    open_problems = alerting_checks(state)
    if only_problems and not open_problems:
        click.echo("No open problems; nothing to send.")
        return

    register_builtins()
    site_labels = {source.name: source.display_name for source in sources_registry.all_sources()}
    site_labels[domains.SITE] = domains.LABEL
    matrix = render_matrix(latest_statuses(state), site_labels) if state else ""
    content = render_digest(open_problems, total=len(state), matrix=matrix)
    resolved_dry_run = config.EMAIL_DRY_RUN if dry_run is None else dry_run
    try:
        if send_from_config(content, dry_run=resolved_dry_run, printer=click.echo):
            click.echo("Digest email sent.")
    except (smtplib.SMTPException, OSError) as err:
        raise click.ClickException(f"failed to send digest email: {err}") from err


def main() -> None:
    """Console-script entry point (see ``[project.scripts]`` in pyproject.toml)."""
    cli()


if __name__ == "__main__":
    main()
