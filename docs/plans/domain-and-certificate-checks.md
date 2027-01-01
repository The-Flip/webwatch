# Domain, redirect, and HTTPS certificate checks

## Context

The certificate for the bare domain `theflip.museum` expired and nothing told us. Add checks so domain expiry, broken redirects, and expiring certificates alert through the normal `notify` email.

Live state on 2027-01-01:

| Thing                                                | State                                                                  |
| ---------------------------------------------------- | ---------------------------------------------------------------------- |
| `theflip.museum` cert (Amazon, served by CloudFront) | **Expired Dec 20, 2026**                                               |
| `www` / `juice` / `flipfix` certs (Let's Encrypt)    | Valid to Mar 4 / Feb 18 / Mar 1, 2027                                  |
| Domain registration (Marcaria)                       | Expires Apr 27, 2027                                                   |
| Redirects                                            | Configured correctly, but both bare-domain routes hit the expired cert |

**This work detects the problem; it does not fix it.** Someone with AWS access must fix the cert in Certificate Manager. Amazon certs normally auto-renew, so first check whether the cert's DNS validation record is still in Route 53. Until it is fixed, the new checks will correctly fail.

## Checks

All appear under one site, `domains` ("Domains"), so the digest table gains one column and three rows.

| Check                    | OK                                         | MISMATCH                                                       | Checker problem                                                                                                        |
| ------------------------ | ------------------------------------------ | -------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------- |
| `domain_registration`    | 31+ days left                              | Fewer, or expired                                              | Registry unreachable: `FETCH_ERROR`. Wrong domain or no expiration event: `STRUCTURE_CHANGED`. Bad date: `PARSE_ERROR` |
| `redirect.<url>` (4)     | Final URL is `https://www.theflip.museum/` | Ends anywhere else                                             | Fetch or TLS failure: `FETCH_ERROR`. Challenge page: `BLOCKED`                                                         |
| `certificate.<host>` (4) | Trusted, 14+ days left                     | Fewer days, expired, not yet valid, revoked, or wrong hostname | Unreachable, or trust failure that could be our CA store: `FETCH_ERROR`                                                |

- Redirects cover http and https for both the bare and `www` hosts. The canonical URL is included to catch it redirecting away.
- While the bare cert is expired, expect one certificate `MISMATCH` plus two redirect `FETCH_ERROR`s whose detail names the cert. Visitors really don't arrive, so this is right; we will not disable TLS verification to get a pass.

## Design

**`facts.yaml`**: new top-level section. The redirect target is the existing `organization.url`.

```yaml
domains:
  registration: { domain: 'theflip.museum', min_days_left: 31 }
  redirects:
    [
      'http://theflip.museum/',
      'https://theflip.museum/',
      'http://www.theflip.museum/',
      'https://www.theflip.museum/',
    ]
  certificates:
    min_days_left: 14
    hosts:
      ['theflip.museum', 'www.theflip.museum', 'juice.theflip.museum', 'flipfix.theflip.museum']
```

**`webwatch/facts.py`**: frozen `Domains` dataclass on `Facts`. Bad shapes, non-positive thresholds, and non-absolute URLs raise `FactsError`. A missing section or empty list means no such checks.

**`webwatch/tls.py`** (new): the only non-HTTP network access. `fetch_certificate(host)` does a verified handshake using stdlib `ssl` with `httpx.create_ssl_context()`, the same trust store as page fetches. No new dependency.

- Returns either the expiry time or a definite "invalid" reason (OpenSSL codes: expired, not yet valid, revoked, hostname mismatch).
- Retries network errors using the existing `config` timeout and retry values, then raises the existing `FetchError`.

**`webwatch/domains.py`** (new): reads and judges, with `now` injected as in `expiry.py`.

- Registration uses the .museum registry's RDAP JSON API (`https://rdap.nic.museum/domain/<domain>`) via `fetch()`. Confirmed working; it is structured, unlike whois text. Confirm `ldhName` matches before trusting the date.
- Redirects use `fetch()` and compare `FetchResult.url`.
- **Do not use `normalize.url` for redirects.** It drops `www.`, so a bare domain that never redirects would falsely pass. Add a strict `normalize.exact_url` that keeps scheme and host and only tolerates case and a trailing slash.
- Each check catches its own `FetchError`, so one dead host doesn't hide the others.
- Exposes `SITE`, `LABEL`, and `check_names(facts)`.

**Wiring**

- `run.py`: run these after the sources, honoring `--site` and `--fact`, with crashes going through `_crashed`. Add a `certificate_probe` parameter alongside `transport`.
- This sits outside `Source`, as the holiday check sits outside `Check`: `Source` models one HTML page, and this is nine independent probes.
- `cli.py`: `list` shows the new checks (it now loads facts); `digest` gets the column label; `--today` help mentions expiry.
- `report.py`: collapse `redirect.*` and `certificate.*` into one row each, showing the worst, like `hours.*`.

State, alerts, and exit codes need no changes. With the default threshold, an alert is sent on the second failing daily run.

## Review feedback incorporated

`agy` was not installed, so with the user's agreement a fresh Claude agent reviewed this plan instead. Where this section disagrees with the text above, this section wins.

- **Incident over.** The bare-domain certificate was replaced on 2027-01-01 (valid to 2027-07-18) during planning. Live, all nine checks should be `OK`; with `--today 2027-04-01`, the registration and the other three certificates should be `MISMATCH`.
- **The expiry date alone isn't proof of registration.** Registries extend it at expiry, before payment. Redemption, pending-delete, and hold statuses are `MISMATCH`. `auto renew period` is `PARSE_ERROR` ("confirm the renewal was paid"), since it may also follow a paid renewal. No status at all is `STRUCTURE_CHANGED`.
- **Unregistered domain.** The registry's own "not found" 404 is `MISMATCH`; any other 404 is `STRUCTURE_CHANGED`.
- **No revocation check.** Stdlib `ssl` doesn't do it, so the claim was dropped.
- **Self-signed certificates** are `MISMATCH`. Other untrusted chains stay `FETCH_ERROR`, as the cause may be our CA bundle.
- **Typos can't disable checks.** Unknown keys in `facts.yaml` (top level and under `domains`) are rejected, and a test pins the nine check names.
- **Arriving decides a redirect check** before block detection, so a captcha on the homepage can't fail it.
- **Alert text** names the host, date, and days left.
- **Hermetic guard** uses `pytest.fail`, which the run loop can't swallow.
- **Accepted limit: no escalation.** A certificate that alerts at 14 days sends no second email when it expires, because alerts fire once per unhealthy streak. The weekly digest keeps listing it.

## Steps

1. Branch. Save this as `docs/plans/domain-and-certificate-checks.md` and run `make review-plan PLAN=docs/plans/domain-and-certificate-checks.md`. Address and record the feedback before coding. `agy` was not on PATH in my shell; if it can't run, stop and tell the user.
2. Capture the RDAP response as a fixture, trimmed to the fields used.
3. Build tests first: facts, `exact_url`, `tls`, `domains`, then wiring.
4. Update `Facts.md`, `Checks.md`, `Operations.md` (what to do for each alert), `Architecture.md`, `Project_Structure.md`, `Python.md`, `Testing.md`, and `docs/AGENTS.src.md`, then `make agent-docs`. The "one fetch boundary" wording must now name `tls.py`.

## Verification

- **Tests** (`tests/test_domains.py`, `tests/test_tls.py`): every status in the table, by mutating the RDAP fixture, mocked redirect chains, and a fake probe. Include:
  - exact 31-day and 14-day boundaries
  - bare domain serving 200 without redirecting is `MISMATCH`
  - ending on `http://www` is `MISMATCH`
  - one unreachable host leaves the other checks intact
  - each OpenSSL code maps to the right outcome
- **Hermetic guard**: an autouse fixture in `conftest.py` makes a real TLS probe fail loudly. Extend the router in `test_run.py` for the new URLs.
- `make quality && make test`, then `/pre-pr-check`.
- **Live**: `uv run webwatch check --site domains`. Until the cert is fixed: `certificate.theflip.museum` is `MISMATCH`, the two bare-domain redirects are `FETCH_ERROR`, the other six are `OK`.
- **Live, future date**: add `--today 2027-04-01`; registration (26 days left) and all certificates should be `MISMATCH`.
