"""Shared fixtures and the offline network guard.

The locked testing decision for this project is: **offline pytest on committed
fixtures, plus one opt-in live smoke test**. A default ``pytest tests/ -q`` run
must complete in seconds, make zero network calls, and pass on a machine with no
``config.yaml`` and no ``SEC_USER_AGENT``.

The guard below is what makes "zero network calls" enforceable rather than
aspirational: every test that is not marked ``@pytest.mark.live`` runs with
``requests.Session.request`` and ``requests.request`` monkeypatched to raise, so
a module that quietly grew a network dependency fails loudly here instead of
passing on a developer machine that happens to be online.

Windows note: the console is cp1252, so every file read/write in the suite
passes ``encoding="utf-8"`` explicitly. Real filing excerpts contain curly
quotes and section signs; printing them without an explicit encoding raises
``UnicodeEncodeError``.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

FIXTURES = Path(__file__).parent / "fixtures"


# --------------------------------------------------------------------------- #
# Network guard
# --------------------------------------------------------------------------- #


class NetworkAccessAttempted(AssertionError):
    """Raised when an offline test tries to open a socket via ``requests``."""


@pytest.fixture(autouse=True)
def _no_network(request, monkeypatch):
    """Make any ``requests`` call raise, except in ``@pytest.mark.live`` tests.

    Autouse and unconditional. ``requests.Session.request`` is the funnel every
    other requests entry point (``get``/``post``/``requests.get``/...) goes
    through, and ``requests.request`` is patched too so a future refactor that
    bypasses ``Session`` is still caught.
    """
    if request.node.get_closest_marker("live") is not None:
        return

    requests = pytest.importorskip("requests")

    def _blocked(*args, **kwargs):
        method = args[1] if len(args) > 1 else kwargs.get("method", "?")
        url = args[2] if len(args) > 2 else kwargs.get("url", "?")
        raise NetworkAccessAttempted(
            f"offline test attempted a network call: {method} {url}. "
            "Tests must run against committed fixtures; mark a genuinely "
            "network-dependent test with @pytest.mark.live."
        )

    def _blocked_module_level(*args, **kwargs):
        method = args[0] if args else kwargs.get("method", "?")
        url = args[1] if len(args) > 1 else kwargs.get("url", "?")
        raise NetworkAccessAttempted(
            f"offline test attempted a network call: {method} {url}"
        )

    monkeypatch.setattr(requests.Session, "request", _blocked, raising=True)
    monkeypatch.setattr(requests, "request", _blocked_module_level, raising=True)


@pytest.fixture(autouse=True)
def _no_ambient_config(request, monkeypatch):
    """Strip the project's env vars so the suite behaves like a clean machine.

    design.md 3 lets ``SEC_USER_AGENT`` and friends configure a run. A developer
    with those exported must still get the same results as CI.

    Exempt for ``@pytest.mark.live``: that test needs the real
    ``SEC_USER_AGENT``, because SEC 403s anonymous clients.
    """
    if request.node.get_closest_marker("live") is not None:
        return
    for name in (
        "SEC_USER_AGENT",
        "MHC_CACHE_MODE",
        "MHC_CACHE_TTL_DAYS",
        "MHC_INCLUDE_ANNOUNCED",
        "MHC_INCLUDE_OTC",
        "MHC_OUTPUT_DIR",
    ):
        monkeypatch.delenv(name, raising=False)


# --------------------------------------------------------------------------- #
# Fixture-file access
# --------------------------------------------------------------------------- #


@pytest.fixture(scope="session")
def fixtures_dir() -> Path:
    return FIXTURES


def read_fixture(name: str) -> str:
    """Read a committed fixture as text. Always UTF-8 -- see the module docstring."""
    path = FIXTURES / name
    assert path.is_file(), f"missing fixture {name!r} (expected at {path})"
    return path.read_text(encoding="utf-8")


def read_fixture_bytes(name: str) -> bytes:
    path = FIXTURES / name
    assert path.is_file(), f"missing fixture {name!r} (expected at {path})"
    return path.read_bytes()


@pytest.fixture(scope="session")
def fixture_text():
    return read_fixture


@pytest.fixture(scope="session")
def fixture_bytes():
    return read_fixture_bytes


# --------------------------------------------------------------------------- #
# Doubles for the network layer (used by the source-module parser tests)
# --------------------------------------------------------------------------- #


class FakeCache:
    """The slice of ``cache.Cache`` the source modules actually touch."""

    def __init__(self, parsed: dict | None = None) -> None:
        self.parsed: dict = dict(parsed or {})
        self.put_calls: list[tuple[str, dict]] = []

    def get_parsed(self, key: str):
        value = self.parsed.get(key)
        return json.loads(json.dumps(value, default=str)) if value is not None else None

    def put_parsed(self, key: str, obj: dict) -> None:
        self.put_calls.append((key, obj))
        self.parsed[key] = obj


class FakeFetcher:
    """A ``Fetcher`` stand-in whose ``get`` raises whatever it is handed.

    Deliberately not a ``MagicMock``: the point of the NIC degradation test is
    that a real ``FetchError`` propagating out of ``fetcher.get`` is swallowed by
    ``sources.nic``, and a mock that silently accepts any attribute would hide a
    signature change.
    """

    def __init__(self, error: Exception | None = None, results: dict | None = None,
                 cache: FakeCache | None = None) -> None:
        self.error = error
        self.results = dict(results or {})
        self.cache = cache if cache is not None else FakeCache()
        self.calls: list[str] = []

    def get(self, url, *, kind="edgar", ttl_days=7, binary=False, allow_cache=True, **kwargs):
        self.calls.append(url)
        if url in self.results:
            return self.results[url]
        if self.error is not None:
            raise self.error
        raise AssertionError(f"FakeFetcher has no canned result for {url!r}")
