"""The single HTTP boundary.

Every HTTP request in webwatch goes through :func:`fetch` (reading a certificate goes
through :mod:`webwatch.tls`). It owns the
``User-Agent``, timeout, retry/backoff for transient errors, per-domain
politeness delay, and — crucially — *honest* failure classification:

- a network/HTTP error that persists after retries raises :class:`FetchError`
  (the caller maps it to ``CheckStatus.FETCH_ERROR``);
- a status the caller lists in ``accept_statuses`` (e.g. a 404 for a source whose
  fact *is* "this URL exists") is returned, not raised, so it can be read as an
  answer rather than misreported as a fetch failure;
- a response that is actually a CAPTCHA/challenge/login wall/empty-JS shell is
  detected by :func:`looks_blocked` **on any status code** (Cloudflare often uses
  ``403``/``503``) and returned as a :class:`FetchResult` with ``blocked`` set, so
  the caller can map it to ``CheckStatus.BLOCKED`` rather than chasing a phantom
  layout bug.

The ``transport`` seam lets tests inject ``httpx.MockTransport`` and lets a future
JS-rendering fetcher (e.g. Playwright) slot in per-source.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from webwatch import config

#: Statuses worth retrying — transient by nature.
_RETRYABLE = frozenset({429, 500, 502, 503, 504})

# Markers that betray a challenge/interstitial rather than the real page.
_BLOCK_MARKERS = (
    "just a moment",
    "attention required",
    "cf-browser-verification",
    "challenge-platform",
    "enable javascript and cookies to continue",
    "please verify you are a human",
    "captcha",
    "access denied",
)
_JS_MOUNT = re.compile(r"""<div[^>]+id=["'](root|app|__next)["'][^>]*>\s*</div>""", re.IGNORECASE)
_TAG = re.compile(r"<[^>]+>")


class FetchError(Exception):
    """A page could not be fetched (network/HTTP failure after retries)."""


@dataclass(frozen=True, slots=True)
class FetchResult:
    """A fetched page. ``blocked`` distinguishes an access barrier from real content."""

    url: str
    status_code: int
    text: str
    headers: dict[str, str] = field(default_factory=dict)
    blocked: bool = False
    block_reason: str | None = None


@dataclass
class DomainThrottle:
    """Enforce a minimum delay between requests to the same host.

    Clock and sleep are injectable so tests neither wait nor depend on wall time.
    """

    delay: float
    sleep: Callable[[float], None] = time.sleep
    now: Callable[[], float] = time.monotonic
    _last: dict[str, float] = field(default_factory=dict)

    def wait(self, host: str) -> None:
        previous = self._last.get(host)
        current = self.now()
        if previous is not None:
            elapsed = current - previous
            if elapsed < self.delay:
                self.sleep(self.delay - elapsed)
                current = self.now()
        self._last[host] = current


def _visible_text_length(html: str) -> int:
    return len(_TAG.sub(" ", html).strip())


def looks_blocked(text: str, status_code: int, headers: dict[str, str] | None = None) -> str | None:
    """Return a reason if the response looks like a block/challenge, else ``None``.

    Checks happen regardless of status code (challenges commonly arrive as 403/503).
    A JSON body (an API response) is never a challenge page: its error text is an
    API error to report as such, not a block.
    """
    content_type = {k.lower(): v for k, v in (headers or {}).items()}.get("content-type", "")
    if "json" in content_type.lower():
        return None
    lowered = text.lower()
    for marker in _BLOCK_MARKERS:
        if marker in lowered:
            return f"challenge/interstitial marker: {marker!r}"
    # An empty single-page-app shell: a mount node and scripts, but no real text.
    if _JS_MOUNT.search(text) and _visible_text_length(text) < 64:
        return "empty JS-hydration shell (no server-rendered content)"
    return None


_ERROR_SNIPPET_CHARS = 200


def _error_reason(response: httpx.Response) -> str:
    """A short excerpt of a non-HTML error body (e.g. an API's JSON error), else ``""``.

    API errors explain themselves ("API key not valid"); HTML error pages are noise.
    """
    if "html" in response.headers.get("content-type", "").lower():
        return ""
    body = " ".join(response.text.split())
    if not body:
        return ""
    if len(body) > _ERROR_SNIPPET_CHARS:
        body = body[:_ERROR_SNIPPET_CHARS] + "…"
    return f": {body}"


def _backoff_seconds(response: httpx.Response | None, attempt: int, base: float) -> float:
    """Honor ``Retry-After`` when present, else exponential backoff."""
    if response is not None:
        retry_after = response.headers.get("Retry-After")
        if retry_after and retry_after.isdigit():
            return float(retry_after)
    return base * (2**attempt)


def fetch(
    url: str,
    *,
    headers: dict[str, str] | None = None,
    transport: httpx.BaseTransport | None = None,
    throttle: DomainThrottle | None = None,
    max_retries: int | None = None,
    backoff_base: float = 0.5,
    sleep: Callable[[float], None] = time.sleep,
    accept_statuses: frozenset[int] = frozenset(),
) -> FetchResult:
    """Fetch ``url`` and return a :class:`FetchResult`.

    Retries transient failures (``429``/``5xx`` and transport errors) up to
    ``max_retries`` times, then raises :class:`FetchError`. A block/challenge is
    returned (not raised) with ``blocked=True``. ``headers`` are sent in addition to
    (and may override) the User-Agent — e.g. an API key, which belongs in a header
    and never in ``url``, so it can't leak into error messages. A non-retryable
    status in ``accept_statuses`` is returned like a success (block detection still
    runs first, so a challenge served as a 404 stays ``blocked``).
    """
    retries = config.HTTP_MAX_RETRIES if max_retries is None else max_retries
    if throttle is not None:
        throttle.wait(httpx.URL(url).host)

    request_headers = {"User-Agent": config.USER_AGENT, **(headers or {})}
    last_error: Exception | None = None

    with httpx.Client(
        transport=transport,
        headers=request_headers,
        timeout=config.HTTP_TIMEOUT,
        follow_redirects=True,
    ) as client:
        for attempt in range(retries + 1):
            response: httpx.Response | None = None
            try:
                response = client.get(url)
            except httpx.HTTPError as err:
                last_error = err
            else:
                reason = looks_blocked(response.text, response.status_code, dict(response.headers))
                if reason is not None:
                    return FetchResult(
                        url=str(response.url),
                        status_code=response.status_code,
                        text=response.text,
                        headers=dict(response.headers),
                        blocked=True,
                        block_reason=reason,
                    )
                if response.status_code not in _RETRYABLE:
                    if response.is_success or response.status_code in accept_statuses:
                        return FetchResult(
                            url=str(response.url),
                            status_code=response.status_code,
                            text=response.text,
                            headers=dict(response.headers),
                        )
                    raise FetchError(
                        f"{url} returned HTTP {response.status_code}{_error_reason(response)}"
                    )
                last_error = FetchError(
                    f"{url} returned HTTP {response.status_code}{_error_reason(response)}"
                )

            if attempt < retries:
                sleep(_backoff_seconds(response, attempt, backoff_base))

    reason = f" (last: {last_error})" if last_error is not None else ""
    raise FetchError(
        f"failed to fetch {url} after {retries + 1} attempt(s){reason}"
    ) from last_error
