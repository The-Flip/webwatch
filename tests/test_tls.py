"""Tests for certificate reading, with the handshake faked (no network)."""

from __future__ import annotations

import contextlib
import datetime as dt
import ssl

import pytest

from webwatch import tls
from webwatch.fetch import FetchError

VALID = tls.ValidCertificate(dt.datetime(2027, 3, 1, tzinfo=dt.UTC))


def _verification_error(code: int) -> ssl.SSLCertVerificationError:
    err = ssl.SSLCertVerificationError(1, "certificate verify failed")
    err.verify_code = code
    err.verify_message = f"openssl message {code}"
    return err


def _failing_then(*outcomes: Exception | tls.ValidCertificate):
    """A handshake that plays back ``outcomes``, and the list of hosts it was called with."""
    calls: list[str] = []
    remaining = list(outcomes)

    def handshake(host: str) -> tls.ValidCertificate:
        calls.append(host)
        outcome = remaining.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return handshake, calls


@pytest.mark.parametrize(
    ("code", "reason"),
    [
        (9, "not valid yet"),
        (10, "expired"),
        (18, "self-signed"),
        (62, "different hostname"),
    ],
)
def test_definite_certificate_faults_are_invalid_and_not_retried(code: int, reason: str) -> None:
    handshake, calls = _failing_then(_verification_error(code))
    certificate = tls.fetch_certificate("a.test", handshake=handshake)
    assert isinstance(certificate, tls.InvalidCertificate)
    assert reason in certificate.reason
    assert len(calls) == 1


@pytest.mark.parametrize("code", [19, 20])
def test_ambiguous_trust_failures_are_fetch_errors(code: int) -> None:
    """An untrusted chain could be our own stale CA bundle, so don't blame the site."""
    handshake, calls = _failing_then(_verification_error(code))
    with pytest.raises(FetchError, match="CA bundle"):
        tls.fetch_certificate("a.test", handshake=handshake)
    assert len(calls) == 1


def test_network_failure_is_retried_then_succeeds() -> None:
    handshake, calls = _failing_then(ConnectionRefusedError("down"), VALID)
    slept: list[float] = []
    certificate = tls.fetch_certificate(
        "a.test", handshake=handshake, max_retries=1, sleep=slept.append
    )
    assert certificate == VALID
    assert calls == ["a.test", "a.test"]
    assert slept == [0.5]


def test_persistent_network_failure_raises() -> None:
    handshake, calls = _failing_then(TimeoutError("slow"), TimeoutError("slow"))
    with pytest.raises(FetchError, match=r"a\.test failed after 2 attempt"):
        tls.fetch_certificate("a.test", handshake=handshake, max_retries=1, sleep=lambda _s: None)
    assert len(calls) == 2


class _FakeConnection:
    def __init__(self, details: dict[str, str]) -> None:
        self._details = details

    def getpeercert(self) -> dict[str, str]:
        return self._details


def _serve_certificate(monkeypatch: pytest.MonkeyPatch, details: dict[str, str]) -> None:
    """Fake the socket and TLS layers beneath the real handshake."""

    class FakeContext:
        def wrap_socket(self, _raw: object, *, server_hostname: str):
            assert server_hostname == "a.test"
            return contextlib.nullcontext(_FakeConnection(details))

    monkeypatch.setattr("socket.create_connection", lambda *_a, **_k: contextlib.nullcontext())
    monkeypatch.setattr("httpx.create_ssl_context", FakeContext)


def test_handshake_reads_the_expiry_as_utc(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve_certificate(monkeypatch, {"notAfter": "Mar  4 00:50:25 2027 GMT"})
    assert tls.fetch_certificate("a.test") == tls.ValidCertificate(
        dt.datetime(2027, 3, 4, 0, 50, 25, tzinfo=dt.UTC)
    )


def test_certificate_without_an_expiry_is_fetch_error(monkeypatch: pytest.MonkeyPatch) -> None:
    _serve_certificate(monkeypatch, {})
    with pytest.raises(FetchError, match="no expiry date"):
        tls.fetch_certificate("a.test")


@pytest.mark.integration
def test_reads_a_live_certificate() -> None:
    certificate = tls.fetch_certificate("www.theflip.museum")
    assert isinstance(certificate, tls.ValidCertificate)
    assert certificate.expires > dt.datetime.now(dt.UTC)
