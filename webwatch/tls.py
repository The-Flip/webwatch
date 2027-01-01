"""Read the HTTPS certificate a host presents — the one non-HTTP network boundary.

:mod:`webwatch.fetch` owns HTTP; this module owns the bare TLS handshake needed to
learn *when* a certificate expires, which an HTTP response doesn't tell us. The
handshake is fully verified against the same trust store page fetches use, so a
certificate we accept is one a visitor's browser would accept, revocation aside.

Honest classification: a failure that is definitely the certificate's fault
(expired, wrong hostname, ...) is an answer, :class:`InvalidCertificate`. A failure
that could equally be ours (network, or an untrusted chain when our own CA bundle may
be stale) raises :class:`~webwatch.fetch.FetchError`. Revocation is *not*
checked: the standard library doesn't do it.
"""

from __future__ import annotations

import datetime as dt
import socket
import ssl
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx

from webwatch import config
from webwatch.fetch import FetchError

_HTTPS_PORT = 443

#: OpenSSL verification codes that can only mean the served certificate is bad.
_INVALID_REASONS = {
    9: "certificate is not valid yet",
    10: "certificate has expired",
    18: "certificate is self-signed",
    62: "certificate is for a different hostname",
}


@dataclass(frozen=True, slots=True)
class ValidCertificate:
    """A certificate that passed verification."""

    expires: dt.datetime


@dataclass(frozen=True, slots=True)
class InvalidCertificate:
    """A certificate visitors' browsers will reject (its dates can't be read)."""

    reason: str


Certificate = ValidCertificate | InvalidCertificate


def classify_verification_error(host: str, err: ssl.SSLCertVerificationError) -> InvalidCertificate:
    """The certificate's fault -> :class:`InvalidCertificate`; ambiguous -> ``FetchError``."""
    reason = _INVALID_REASONS.get(err.verify_code)
    if reason is not None:
        return InvalidCertificate(reason)
    raise FetchError(
        f"could not verify the certificate for {host}: {err.verify_message} "
        "(the server may be sending an incomplete chain, or our CA bundle may be out of date)"
    ) from err


def _handshake(host: str) -> ValidCertificate:
    context = httpx.create_ssl_context()
    with (
        socket.create_connection((host, _HTTPS_PORT), timeout=config.HTTP_TIMEOUT) as raw,
        context.wrap_socket(raw, server_hostname=host) as connection,
    ):
        details = connection.getpeercert()
    not_after = details.get("notAfter") if details else None
    if not isinstance(not_after, str):
        raise FetchError(f"{host} presented a certificate with no expiry date")
    return ValidCertificate(dt.datetime.fromtimestamp(ssl.cert_time_to_seconds(not_after), dt.UTC))


def fetch_certificate(
    host: str,
    *,
    handshake: Callable[[str], ValidCertificate] = _handshake,
    max_retries: int | None = None,
    backoff_base: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
) -> Certificate:
    """The certificate ``host`` serves on port 443.

    Network failures are retried, then raise :class:`~webwatch.fetch.FetchError`; a
    verification failure is definite and is never retried.
    """
    retries = config.HTTP_MAX_RETRIES if max_retries is None else max_retries
    last_error: OSError | None = None
    for attempt in range(retries + 1):
        try:
            return handshake(host)
        except ssl.SSLCertVerificationError as err:  # an OSError, so it must come first
            return classify_verification_error(host, err)
        except OSError as err:
            last_error = err
        if attempt < retries:
            sleep(backoff_base * (2**attempt))
    raise FetchError(
        f"TLS connection to {host} failed after {retries + 1} attempt(s) (last: {last_error})"
    ) from last_error
