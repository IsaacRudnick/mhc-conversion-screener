"""The only network path in the project (design.md 4.3, 8, 12.7).

Everything -- EDGAR, FFIEC/NIC, the NY Fed PDF, FDIC BankFind -- goes through
:class:`Fetcher`. That is what makes acceptance criterion 12.7 ("EDGAR requests
carry the configured User-Agent and stay under 10 req/sec") checkable in one
place, and what lets :class:`~models.RunMetadata` record the vintage of every
upstream source from a single log.

Guarantees:

* **User-Agent is mandatory** (design.md 3, 4.3). A missing or placeholder UA
  raises ``ValueError`` at construction; the spec explicitly forbids silently
  proceeding with a fake UA.
* **One shared token bucket for the whole process**, default 8 req/sec against
  SEC's cap of 10. Guarded by a lock so the limit holds even if a caller threads.
* **Retry with exponential backoff + jitter** on 403 / 429 / 5xx via ``tenacity``,
  honoring ``Retry-After``. ``ffiec.gov`` throttles aggressively and starts
  returning 403 after a handful of requests, so it gets a much more generous
  backoff schedule rather than being hammered.
* **Conditional requests** (design.md 8): ``If-None-Match`` / ``If-Modified-Since``
  come from the cache meta; a 304 calls :meth:`Cache.touch` and returns the
  cached body with ``from_cache=True``.
* **A cache hit never touches the network.**
"""

from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Mapping
from urllib.parse import urlsplit

import requests
from tenacity import RetryCallState, RetryError, Retrying, stop_after_attempt, stop_after_delay
from tenacity import wait_exponential_jitter

from cache import Cache

# The User-Agent rule lives in config.py (it is interview question 1) and is
# re-exported here so the HTTP layer and the interview can never disagree.
from config import validate_user_agent

logger = logging.getLogger(__name__)

__all__ = ["Fetcher", "FetchResult", "FetchError", "RateLimiter", "validate_user_agent"]


# --------------------------------------------------------------------------- #
# Results and errors
# --------------------------------------------------------------------------- #


@dataclass
class FetchResult:
    """A successful fetch, from the network or from the cache."""

    url: str
    status: int
    body: bytes
    headers: dict = field(default_factory=dict)
    from_cache: bool = False
    fetched_at: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    @property
    def text(self) -> str:
        """Decoded body. Uses the charset from ``Content-Type`` when present,
        else UTF-8, always with ``errors="replace"`` -- EDGAR HTML is dirty and a
        decode error must never abort a run."""
        encoding = "utf-8"
        ctype = ""
        for key, value in self.headers.items():
            if str(key).lower() == "content-type":
                ctype = str(value)
                break
        match = re.search(r"charset=([\w\-]+)", ctype, re.IGNORECASE)
        if match:
            encoding = match.group(1)
        try:
            return self.body.decode(encoding, errors="replace")
        except LookupError:
            return self.body.decode("utf-8", errors="replace")


class FetchError(Exception):
    """Raised on final failure for a URL, after retries are exhausted.

    ``status`` is the last HTTP status seen (``None`` for transport-level
    failures such as a timeout, or for a JSON decode failure in
    :meth:`Fetcher.get_json`).
    """

    def __init__(self, message: str, url: str = "", status: int | None = None) -> None:
        super().__init__(message)
        self.url = url
        self.status = status


class _RetryableStatus(Exception):
    """Internal: an HTTP status worth retrying (403 / 429 / 5xx)."""

    def __init__(self, status: int, url: str, retry_after: float | None = None) -> None:
        super().__init__(f"HTTP {status} for {url}")
        self.status = status
        self.url = url
        self.retry_after = retry_after


# --------------------------------------------------------------------------- #
# Shared rate limiter (design.md 12.7)
# --------------------------------------------------------------------------- #


class RateLimiter:
    """Thread-safe token bucket.

    One instance is shared process-wide (see :func:`_shared_limiter`) so that N
    Fetchers, or N threads inside one Fetcher, still add up to a single
    ``rps`` ceiling. SEC's documented cap is 10 req/sec; the default is 8.
    """

    def __init__(self, rps: float, burst: float | None = None) -> None:
        if rps <= 0:
            raise ValueError("rps must be > 0")
        self._lock = threading.Lock()
        self._rps = float(rps)
        self._capacity = float(burst if burst is not None else max(1.0, min(rps, 4.0)))
        self._tokens = self._capacity
        self._updated = time.monotonic()

    @property
    def rps(self) -> float:
        return self._rps

    def tighten(self, rps: float) -> None:
        """Lower the shared rate if a caller asks for something slower.

        The process-wide limiter always runs at the most conservative rate any
        caller requested; it is never raised, so one careless caller cannot lift
        the ceiling for everyone.
        """
        with self._lock:
            if rps < self._rps:
                logger.debug("rate limit tightened %.2f -> %.2f req/s", self._rps, rps)
                self._rps = float(rps)
                self._capacity = max(1.0, min(self._capacity, self._rps))
                self._tokens = min(self._tokens, self._capacity)

    def acquire(self, tokens: float = 1.0) -> None:
        """Block until ``tokens`` are available, then consume them."""
        while True:
            with self._lock:
                now = time.monotonic()
                elapsed = now - self._updated
                self._updated = now
                self._tokens = min(self._capacity, self._tokens + elapsed * self._rps)
                if self._tokens >= tokens:
                    self._tokens -= tokens
                    return
                deficit = tokens - self._tokens
                sleep_for = deficit / self._rps
            time.sleep(min(sleep_for, 1.0))


#: The one shared bucket. This lock plus its bucket is the only global mutable
#: state in the project (design.md 12.7 requires a process-wide ceiling).
_LIMITER_LOCK = threading.Lock()
_LIMITER: RateLimiter | None = None


def _shared_limiter(rps: float) -> RateLimiter:
    global _LIMITER
    with _LIMITER_LOCK:
        if _LIMITER is None:
            _LIMITER = RateLimiter(rps)
        else:
            _LIMITER.tighten(rps)
        return _LIMITER


# --------------------------------------------------------------------------- #
# Retry policy
# --------------------------------------------------------------------------- #

RETRYABLE_STATUSES = frozenset({403, 429, 500, 502, 503, 504, 507, 509})

#: Hosts that throttle hard and answer 403 rather than 429. design.md 4.2's bulk
#: NIC download lives here; back off generously instead of hammering.
_SLOW_HOSTS = ("ffiec.gov", "npw.ffiec.gov")

# Normal budget: ~5 attempts, ~60s wall clock per URL (design.md 4.3 "back off on
# 403/429"). Slow hosts get longer waits and a longer ceiling.
_NORMAL_ATTEMPTS = 5
_NORMAL_MAX_SECONDS = 60.0
_SLOW_ATTEMPTS = 6
_SLOW_MAX_SECONDS = 240.0


def _is_slow_host(url: str) -> bool:
    host = (urlsplit(url).hostname or "").lower()
    return any(host == h or host.endswith("." + h) for h in _SLOW_HOSTS)


def _parse_retry_after(value: str | None) -> float | None:
    """Parse a ``Retry-After`` header: delta-seconds or an HTTP-date."""
    if not value:
        return None
    text = str(value).strip()
    try:
        return max(0.0, float(text))
    except ValueError:
        pass
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return max(0.0, (when - datetime.now(timezone.utc)).total_seconds())


def _make_wait(slow: bool):
    """Backoff: exponential with jitter, overridden upward by ``Retry-After``."""
    base = wait_exponential_jitter(
        initial=5.0 if slow else 1.0,
        max=60.0 if slow else 20.0,
        exp_base=2.0,
        jitter=3.0 if slow else 1.0,
    )

    def _wait(retry_state: RetryCallState) -> float:
        delay = float(base(retry_state))
        outcome = retry_state.outcome
        exc = outcome.exception() if outcome is not None else None
        if isinstance(exc, _RetryableStatus) and exc.retry_after is not None:
            delay = max(delay, min(exc.retry_after, 120.0))
        return delay

    return _wait


# --------------------------------------------------------------------------- #
# Fetcher
# --------------------------------------------------------------------------- #


class Fetcher:
    """Cache-aware, rate-limited, retrying HTTP client.

    Args:
        user_agent: SEC-compliant ``Name email@domain`` string from the startup
            interview. Validated eagerly; a placeholder raises ``ValueError``.
        cache: the :class:`~cache.Cache` instance; its mode governs read bypass.
        rps: requests per second for the process-wide bucket (default 8, SEC cap 10).
        timeout: per-request socket timeout in seconds.
    """

    def __init__(
        self,
        user_agent: str,
        cache: Cache,
        rps: float = 8.0,
        timeout: float = 30.0,
    ) -> None:
        self.user_agent = validate_user_agent(user_agent)
        self.cache = cache
        self.timeout = float(timeout)
        self.limiter = _shared_limiter(float(rps))
        self._log: list[dict] = []
        self._log_lock = threading.Lock()
        self.session = requests.Session()
        self.session.headers.update(
            {
                "User-Agent": self.user_agent,
                "Accept-Encoding": "gzip, deflate",
                "Connection": "keep-alive",
            }
        )

    # ------------------------------------------------------------------ #
    # Public API
    # ------------------------------------------------------------------ #

    @property
    def log(self) -> list[dict]:
        """Every request made, in order.

        Each entry: ``{"url", "status", "from_cache", "fetched_at", "kind"}``.
        Feed this to :meth:`models.RunMetadata.record_fetch_log` so the Run
        Metadata sheet can show the vintage of every source (design.md 10.3, 12.6).
        """
        with self._log_lock:
            return list(self._log)

    def get(
        self,
        url: str,
        *,
        kind: str = "edgar",
        ttl_days: float = 7,
        binary: bool = False,
        headers: dict | None = None,
        allow_cache: bool = True,
    ) -> FetchResult:
        """Fetch ``url``, preferring a fresh cache entry.

        Args:
            kind: cache subdirectory (``edgar``, ``nic``, ``nyfed``, ``fdic``...).
                Also drives ``refresh_edgar`` mode.
            ttl_days: cache freshness window for this URL. design.md 8: 7 days
                (config default) for filings, 30 for NIC bulk and the NY Fed PDF.
            binary: hint that the payload is a PDF/ZIP; suppresses charset
                sniffing in logs. ``FetchResult.body`` is always bytes either way.
            headers: extra request headers merged over the session defaults.
            allow_cache: ``False`` bypasses the cache for both reading and
                writing (a genuinely one-off fetch).

        Raises:
            FetchError: on a non-retryable 4xx, or after retries are exhausted.
        """
        if allow_cache:
            entry = self.cache.get(url, ttl_days, kind=kind)
            if entry is not None:
                # design.md 8: a cache hit does not touch the network at all.
                logger.debug("cache hit (%s): %s", kind, url)
                self._record(url, entry.status, True, entry.fetched_at, kind)
                return FetchResult(
                    url=url,
                    status=entry.status,
                    body=entry.body,
                    headers=entry.headers,
                    from_cache=True,
                    fetched_at=entry.fetched_at,
                )

        request_headers: dict[str, str] = dict(headers or {})
        if allow_cache:
            # design.md 8: honor ETag / Last-Modified.
            request_headers.update(self.cache.conditional_headers(url, kind=kind))

        slow = _is_slow_host(url)
        retryer = Retrying(
            stop=(
                stop_after_attempt(_SLOW_ATTEMPTS if slow else _NORMAL_ATTEMPTS)
                | stop_after_delay(_SLOW_MAX_SECONDS if slow else _NORMAL_MAX_SECONDS)
            ),
            wait=_make_wait(slow),
            retry=lambda rs: isinstance(
                rs.outcome.exception() if rs.outcome else None,
                (_RetryableStatus, requests.RequestException),
            ),
            reraise=False,
        )
        try:
            return retryer(
                self._attempt,
                url,
                kind=kind,
                request_headers=request_headers,
                binary=binary,
                allow_cache=allow_cache,
            )
        except RetryError as exc:
            # Retries exhausted: surface the underlying cause as a FetchError.
            last = exc.last_attempt
            inner = last.exception() if last is not None and last.failed else None
            if isinstance(inner, _RetryableStatus):
                raise FetchError(
                    f"giving up on {url} after retries (last status {inner.status})",
                    url=url,
                    status=inner.status,
                ) from inner
            raise FetchError(f"giving up on {url} after retries: {inner}", url=url) from inner
        except requests.RequestException as exc:
            # Non-retryable transport failure (e.g. an invalid URL).
            raise FetchError(f"transport failure for {url}: {exc}", url=url) from exc

    def get_json(self, url: str, *, kind: str = "edgar", ttl_days: float = 7) -> Any:
        """Fetch ``url`` and parse it as JSON.

        Used for EDGAR full-text search, ``submissions``, ``company_tickers.json``
        and the FDIC BankFind API (design.md 4.3, 4.4).

        Raises:
            FetchError: on a bad response, or when the body is not valid JSON
                (SEC serves an HTML throttle page with a 200 in some conditions,
                which must not be mistaken for data).
        """
        result = self.get(url, kind=kind, ttl_days=ttl_days, headers={"Accept": "application/json"})
        try:
            return json.loads(result.text)
        except (json.JSONDecodeError, UnicodeDecodeError) as exc:
            preview = result.text[:200].replace("\n", " ")
            raise FetchError(
                f"invalid JSON from {url}: {exc}; body starts {preview!r}",
                url=url,
                status=result.status,
            ) from exc

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    def _attempt(
        self,
        url: str,
        *,
        kind: str,
        request_headers: Mapping[str, str],
        binary: bool,
        allow_cache: bool,
    ) -> FetchResult:
        """One network attempt. Raises :class:`_RetryableStatus` to trigger backoff."""
        self.limiter.acquire()
        logger.debug("GET %s (kind=%s binary=%s)", url, kind, binary)
        response = self.session.get(url, headers=dict(request_headers), timeout=self.timeout)
        status = response.status_code
        headers = dict(response.headers)
        now = datetime.now(timezone.utc)

        # design.md 8: 304 refreshes the meta timestamp without re-downloading.
        if status == 304 and allow_cache:
            self.cache.touch(url, kind=kind)
            entry = self.cache.get(url, math.inf, kind=kind)
            if entry is not None:
                self._record(url, 304, True, entry.fetched_at, kind)
                return FetchResult(
                    url=url,
                    status=entry.status,
                    body=entry.body,
                    headers=entry.headers or headers,
                    from_cache=True,
                    fetched_at=entry.fetched_at,
                )
            # 304 with nothing cached (mode bypass / evicted body): retry clean.
            logger.debug("304 for %s but no cached body; retrying unconditionally", url)
            raise _RetryableStatus(304, url, retry_after=0.0)

        if status in RETRYABLE_STATUSES:
            retry_after = _parse_retry_after(response.headers.get("Retry-After"))
            self._record(url, status, False, now, kind)
            logger.info(
                "retryable HTTP %s for %s (Retry-After=%s)", status, url, retry_after
            )
            raise _RetryableStatus(status, url, retry_after=retry_after)

        if status >= 400:
            # 404 / 400: retrying will not help, fail immediately.
            self._record(url, status, False, now, kind)
            raise FetchError(f"HTTP {status} for {url}", url=url, status=status)

        body = response.content
        if allow_cache:
            self.cache.put(url, body, headers, status, kind=kind)
        self._record(url, status, False, now, kind)
        return FetchResult(
            url=url,
            status=status,
            body=body,
            headers=headers,
            from_cache=False,
            fetched_at=now,
        )

    def _record(
        self, url: str, status: int, from_cache: bool, fetched_at: datetime, kind: str
    ) -> None:
        entry = {
            "url": url,
            "status": status,
            "from_cache": from_cache,
            "fetched_at": fetched_at.isoformat(),
            "kind": kind,
        }
        with self._log_lock:
            self._log.append(entry)
