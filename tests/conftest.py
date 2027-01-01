"""Shared test fixtures and helpers.

All HTTP is mocked at the transport boundary (``httpx.MockTransport``) so the
suite is hermetic — no network. Pages under test are served from committed HTML
fixtures in ``tests/fixtures/``; negative cases are produced by mutating that
golden HTML in-memory rather than committing separate broken copies. See
``docs/Testing.md``.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import httpx
import pytest

FIXTURES_DIR = Path(__file__).parent / "fixtures"

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _no_live_network(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Fail any non-integration test that opens a real connection (e.g. an unfaked TLS probe).

    ``pytest.fail`` raises a ``BaseException``, which the run loop's crash handling
    can't turn into a check result.
    """
    if request.node.get_closest_marker("integration"):
        return

    def refuse(address: tuple[str, int], *_args: object, **_kwargs: object) -> None:
        pytest.fail(
            f"test tried a live connection to {address}; pass transport=/fetch_certificate="
        )

    monkeypatch.setattr("socket.create_connection", refuse)


def load_fixture(name: str) -> str:
    """Return the text of a committed fixture under ``tests/fixtures/``."""
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


@pytest.fixture
def fixtures_dir() -> Path:
    return FIXTURES_DIR


@pytest.fixture
def make_transport() -> Callable[[Handler], httpx.MockTransport]:
    """Return a factory that builds an ``httpx.MockTransport`` from a handler."""

    def _make(handler: Handler) -> httpx.MockTransport:
        return httpx.MockTransport(handler)

    return _make


@pytest.fixture
def serve_html() -> Callable[[str], httpx.MockTransport]:
    """Return a factory: given an HTML string, build a transport that serves it 200."""

    def _make(html: str, *, status_code: int = 200) -> httpx.MockTransport:
        def handler(_request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, html=html)

        return httpx.MockTransport(handler)

    return _make
