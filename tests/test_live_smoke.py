"""The one opt-in live test, plus the self-test for the offline network guard.

The live test is deselected by default (``pytest.ini`` sets
``addopts = -m "not live"``). Run it deliberately:

    set SEC_USER_AGENT=MHC Screener euen@phosphites.com
    .venv\\Scripts\\python.exe -m pytest tests/ -m live

It asserts a stable fact -- CIK 1381668 resolves to TFS Financial's submissions
JSON -- rather than anything that moves quarter to quarter, so a failure means
"EDGAR or our access to it broke", not "the data changed".
"""

from __future__ import annotations

import os

import pytest

from conftest import NetworkAccessAttempted

TFS_FINANCIAL_CIK = 1381668
SUBMISSIONS_URL = f"https://data.sec.gov/submissions/CIK{TFS_FINANCIAL_CIK:010d}.json"


# --------------------------------------------------------------------------- #
# Guard self-test -- offline, and the reason the rest of the suite is trustworthy
# --------------------------------------------------------------------------- #


def test_the_network_guard_actually_blocks_requests():
    """If this ever passes silently, every "offline" test in the suite is a lie.

    Both entry points are checked: ``requests.get`` (which funnels through
    ``Session.request``) and the module-level ``requests.request``.
    """
    requests = pytest.importorskip("requests")

    with pytest.raises(NetworkAccessAttempted):
        requests.get("https://www.sec.gov/files/company_tickers.json", timeout=5)

    with pytest.raises(NetworkAccessAttempted):
        requests.request("GET", SUBMISSIONS_URL, timeout=5)

    with pytest.raises(NetworkAccessAttempted):
        requests.Session().get(SUBMISSIONS_URL, timeout=5)

    with pytest.raises(NetworkAccessAttempted):
        requests.post("https://example.invalid/", data={}, timeout=5)


def test_the_guard_is_restored_between_tests():
    """monkeypatch undoes the patch after each test; assert the guard is
    re-applied to THIS test rather than leaking a live session in."""
    requests = pytest.importorskip("requests")
    with pytest.raises(NetworkAccessAttempted):
        requests.get("https://data.sec.gov/", timeout=5)


def test_the_default_run_needs_no_config_yaml_and_no_sec_user_agent():
    """The locked testing decision, asserted directly."""
    assert os.environ.get("SEC_USER_AGENT") is None


# --------------------------------------------------------------------------- #
# The live smoke test
# --------------------------------------------------------------------------- #


@pytest.mark.live
def test_edgar_submissions_for_tfs_financial_resolve():
    """design.md 4.3: submissions live at
    ``https://data.sec.gov/submissions/CIK##########.json``, zero-padded to 10,
    and every request must carry the configured User-Agent.

    TFSL is design.md 11's largest golden-set name (~81% MHC stake), so its CIK
    is about as stable a fact as EDGAR offers.
    """
    user_agent = os.environ.get("SEC_USER_AGENT", "").strip()
    if not user_agent:
        pytest.skip(
            "SEC_USER_AGENT is not set. Export it before running the live test, e.g. "
            '"MHC Screener euen@phosphites.com" -- SEC 403s anonymous clients.'
        )

    requests = pytest.importorskip("requests")
    response = requests.get(
        SUBMISSIONS_URL,
        headers={"User-Agent": user_agent, "Accept-Encoding": "gzip, deflate"},
        timeout=30,
    )
    assert response.status_code == 200, response.text[:400]

    payload = response.json()
    assert str(payload["cik"]).lstrip("0") == str(TFS_FINANCIAL_CIK)
    assert "TFS FINANCIAL" in payload["name"].upper()
    assert payload["tickers"] == ["TFSL"] or "TFSL" in payload["tickers"]
    assert "10-K" in set(payload["filings"]["recent"]["form"])
