"""sources/nic.py -- FFIEC NPW / NIC bulk structure data (design.md 4.2).

Parser tests only; no network. The CSV slices under ``tests/fixtures/`` are
zipped in memory here, which is exactly the shape ``_parse_*`` receives from
``Fetcher``.

The second half of this file pins the locked product decision: **an FFIEC 403
with a cold cache must return ``available=False`` with notes and never raise.**
FFIEC throttles hard and answers 403 rather than 429, so this is the normal
degraded path, not an edge case.
"""

from __future__ import annotations

import io
import zipfile
from datetime import date

import pytest

from http_client import FetchError
from models import Candidate
from sources.nic import (
    NIC_URLS,
    RELATIONSHIPS_URL,
    NicChain,
    NicResult,
    fetch_nic,
    terminated_rssds,
)
from sources.nic import (
    _parse_attributes,
    _parse_relationships,
    _parse_transformations,
    _walk_chains,
)

from conftest import FakeCache, FakeFetcher, read_fixture


def _zip_of(member_name: str, fixture_name: str) -> bytes:
    """Wrap a committed CSV slice in a zip, the way FFIEC serves it."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(member_name, read_fixture(fixture_name))
    return buffer.getvalue()


RELATIONSHIPS_ZIP = _zip_of("CSV_RELATIONSHIPS.CSV", "nic_relationships_slice.csv")
ATTRIBUTES_ZIP = _zip_of("CSV_ATTRIBUTES_ACTIVE.CSV", "nic_attributes_slice.csv")
TRANSFORMATIONS_ZIP = _zip_of("CSV_TRANSFORMATIONS.CSV", "nic_transformations_slice.csv")


# --------------------------------------------------------------------------- #
# CSV -> parsed subsets
# --------------------------------------------------------------------------- #


def test_relationships_parse_keeps_only_currently_effective_edges():
    """design.md 4.2 / 8: the live file holds ~288k historical rows of which
    ~36k are open. Only open edges (``DT_END == 99991231``) survive."""
    subset = _parse_relationships(RELATIONSHIPS_ZIP)
    edges = subset["edges"]
    assert subset["row_count"] == 15
    # The two 20210714-terminated edges are dropped.
    assert len(edges) == 13
    parents = {e[0] for e in edges}
    assert "7100001" not in parents
    assert {"3828036", "2728595", "5423547", "6006899"} <= parents


def test_relationships_parse_normalizes_the_leading_hash_on_the_first_column():
    """The live header's first column is ``#ID_RSSD_PARENT``."""
    subset = _parse_relationships(RELATIONSHIPS_ZIP)
    assert subset["edges"][0][0] == "3828036"
    assert subset["edges"][0][1] == "3828045"
    assert subset["edges"][0][2] == pytest.approx(81.0)


def test_attributes_parse_keeps_only_the_requested_rssds():
    keep = {"3828036", "3828045", "915878"}
    subset = _parse_attributes(ATTRIBUTES_ZIP, keep=keep)
    assert set(subset["entities"]) == keep
    assert subset["entities"]["3828045"]["name"] == "TFS FINANCIAL CORPORATION"
    assert subset["entities"]["915878"]["state"] == "OH"


def test_attributes_parse_without_a_keep_set_returns_everything():
    subset = _parse_attributes(ATTRIBUTES_ZIP)
    assert len(subset["entities"]) == 18


def test_transformations_parse_preserves_the_code_verbatim():
    subset = _parse_transformations(TRANSFORMATIONS_ZIP)
    records = subset["terminations"]
    assert len(records) == 5
    assert records[0]["predecessor_rssd"] == "7100001"
    assert records[0]["trnsfm_cd"] == "1"


def test_terminated_rssds_keeps_the_latest_date_per_rssd():
    """design.md 4.2: "When an MHC's RSSD terminates, that is a structural
    second-step signal." 7100001 appears twice; the later date wins."""
    result = NicResult(transformations=_parse_transformations(TRANSFORMATIONS_ZIP)["terminations"])
    terminated = terminated_rssds(result)
    assert terminated["7100001"] == date(2023, 1, 19)
    assert terminated["7100002"] == date(2021, 7, 14)
    assert "7900002" not in terminated  # no usable date


def test_terminated_rssds_on_an_empty_result_is_an_empty_dict():
    assert terminated_rssds(NicResult()) == {}


# --------------------------------------------------------------------------- #
# The chain walk (design.md 4.2: "This is the key file")
# --------------------------------------------------------------------------- #


def _chains(include_wholly_owned=False):
    rel = _parse_relationships(RELATIONSHIPS_ZIP)
    attrs = _parse_attributes(ATTRIBUTES_ZIP)["entities"]
    return _walk_chains(rel["edges"], entities=attrs, fallback_names={},
                        include_wholly_owned=include_wholly_owned)


def test_the_walk_finds_top_tier_to_mid_tier_to_bank_chains():
    chains, total = _chains()
    by_mid = {c.mid_rssd: c for c in chains}
    assert {"3828045", "2728607", "5423510", "6007421"} <= set(by_mid)

    tfsl = by_mid["3828045"]
    assert isinstance(tfsl, NicChain)
    assert tfsl.parent_rssd == "3828036"
    assert tfsl.bank_rssd == "915878"
    assert tfsl.pct_equity == pytest.approx(81.0)
    assert tfsl.mid_name == "TFS FINANCIAL CORPORATION"
    assert tfsl.state == "OH"


def test_the_walk_covers_the_state_chartered_names_the_ny_fed_list_misses():
    """design.md 4.2: NIC "closes the coverage gap" -- Bogota (NJ) and
    Winchester (MA) are regulated as bank holding companies and never appear on
    the NY Fed S&LHC PDF."""
    chains, _ = _chains()
    mids = {c.mid_name for c in chains}
    assert "BOGOTA FINANCIAL CORP." in mids
    assert "WINCHESTER BANCORP, INC." in mids


def test_a_wholly_owned_mid_tier_is_excluded_by_default():
    """design.md 1: a first step sells a MINORITY to the public, so the
    structural signature is a 50-99% top-tier stake. A 100% stake is ordinary
    holding-company plumbing."""
    default_chains, total = _chains(include_wholly_owned=False)
    all_chains, total_all = _chains(include_wholly_owned=True)

    assert total == total_all  # the same chains were found...
    assert len(all_chains) > len(default_chains)  # ...but fewer were emitted
    assert "7000002" not in {c.mid_rssd for c in default_chains}
    assert "7000002" in {c.mid_rssd for c in all_chains}


def test_an_unreported_zero_percent_stake_is_kept_for_recall():
    """NIC leaves PCT_EQUITY at 0.00 on a meaningful minority of controlling
    relationships; a missed seed is worse than an extra one."""
    chains, _ = _chains()
    assert "7200002" in {c.mid_rssd for c in chains}


def test_a_non_controlling_minority_edge_starts_no_chain():
    chains, _ = _chains()
    assert "7300002" not in {c.mid_rssd for c in chains}


def test_a_mid_tier_with_no_bank_beneath_it_is_not_a_chain():
    """design.md 4.2 wants the three-level structure, not a two-level one."""
    edges = [["9000001", "9000002", 55.0, "1", "20240101", "1"]]
    chains, total = _walk_chains(edges, entities={}, fallback_names={},
                                 include_wholly_owned=False)
    assert chains == [] and total == 0


def test_the_top_tier_must_not_itself_be_controlled():
    edges = [
        # 8000000 is the genuine top tier; 8000001 is a mid-tier that also has
        # children, so a naive walk would emit it as a top tier too.
        ["8000000", "8000001", 55.0, "1", "20240101", "1"],
        ["8000001", "8000002", 100.0, "1", "20240101", "1"],
        ["8000002", "8000003", 100.0, "1", "20240101", "1"],
    ]
    chains, _ = _walk_chains(edges, entities={}, fallback_names={},
                             include_wholly_owned=False)
    assert [c.parent_rssd for c in chains] == ["8000000"]
    assert [c.mid_rssd for c in chains] == ["8000001"]


def test_chains_become_candidates_keyed_on_the_mid_tier():
    """design.md 4.2 / Stage 1: the mid-tier is what carries a ticker and files
    with EDGAR, so it is the pipeline candidate."""
    fetcher = FakeFetcher(
        cache=FakeCache(),
        results={
            RELATIONSHIPS_URL: _Response(RELATIONSHIPS_ZIP),
            NIC_URLS["attributes"]: _Response(ATTRIBUTES_ZIP),
            NIC_URLS["transformations"]: _Response(TRANSFORMATIONS_ZIP),
        },
    )
    result = fetch_nic(fetcher)
    assert result.available is True
    assert all(isinstance(c, Candidate) for c in result.candidates)
    assert {c.source for c in result.candidates} == {"nic"}

    tfsl = next(c for c in result.candidates if c.rssd == "3828045")
    assert tfsl.name == "TFS FINANCIAL CORPORATION"
    assert tfsl.ticker is None  # NIC carries no ticker
    assert tfsl.raw["parent_rssd"] == "3828036"
    assert tfsl.raw["bank_rssd"] == "915878"
    assert tfsl.raw["pct_equity"] == pytest.approx(81.0)


def test_no_name_based_classification_happens_anywhere_in_nic():
    """design.md 4.2 / 6: this module reasons about structure and equity only.

    Half the fixture's mid-tiers have a parent literally named "..., MHC" and
    half do not; the emitted candidates must be structurally identical.
    """
    chains, _ = _chains()
    mhc_parented = [c for c in chains if "MHC" in c.parent_name]
    plain = [c for c in chains if "MHC" not in c.parent_name]
    assert mhc_parented and plain
    for chain in chains:
        keys = {k.lower() for k in chain.as_dict()}
        assert not any("mhc" in k for k in keys)


class _Response:
    """Minimal stand-in for ``http_client.FetchResult``."""

    def __init__(self, body: bytes) -> None:
        self.body = body
        self.headers: dict[str, str] = {}
        self.from_cache = False


# --------------------------------------------------------------------------- #
# GRACEFUL DEGRADATION -- a 403 with a cold cache (locked product decision)
# --------------------------------------------------------------------------- #


def test_a_403_with_a_cold_cache_returns_unavailable_and_never_raises():
    """FFIEC "throttles hard and answers 403, not 429". A run with no NIC data
    is degraded, not wrong -- design.md 4.3/6 puts the determination in EDGAR."""
    fetcher = FakeFetcher(
        error=FetchError("403 Forbidden", url=RELATIONSHIPS_URL, status=403),
        cache=FakeCache(),
    )
    result = fetch_nic(fetcher)  # must not raise

    assert isinstance(result, NicResult)
    assert result.available is False
    assert result.candidates == []
    assert result.relationships == []
    assert result.notes
    assert "403" in result.notes
    assert "--skip-nic" in result.notes  # the documented escape hatch
    assert result.file_available.get("relationships") is False


def test_every_other_failure_mode_is_also_survivable():
    for error in (
        FetchError("429 Too Many Requests", url=RELATIONSHIPS_URL, status=429),
        FetchError("500 Server Error", url=RELATIONSHIPS_URL, status=500),
        FetchError("connection reset", url=RELATIONSHIPS_URL),
    ):
        result = fetch_nic(FakeFetcher(error=error, cache=FakeCache()))
        assert result.available is False
        assert result.notes


def test_a_partial_failure_still_returns_what_did_come_back():
    """"relationships ok, attributes 403" is a materially different run from
    "NIC entirely unavailable", and the Run Metadata sheet must say which."""

    class _PartialFetcher(FakeFetcher):
        def get(self, url, **kwargs):
            self.calls.append(url)
            if url == RELATIONSHIPS_URL:
                return _Response(RELATIONSHIPS_ZIP)
            raise FetchError("403 Forbidden", url=url, status=403)

    result = fetch_nic(_PartialFetcher(cache=FakeCache()))
    assert result.available is True
    assert result.candidates  # chains derived from relationships alone
    assert result.file_available["relationships"] is True
    assert result.file_available["attributes"] is False
    assert result.file_available["transformations"] is False
    assert "chains carry RSSDs only" in result.notes
    # Names are empty in the degraded mode, but the RSSDs still make rows matchable.
    assert any(c.name.startswith("RSSD ") for c in result.candidates)


def test_a_corrupt_zip_is_survivable():
    fetcher = FakeFetcher(
        cache=FakeCache(),
        results={url: _Response(b"not a zip file") for url in NIC_URLS.values()},
    )
    result = fetch_nic(fetcher)
    assert result.available is False
    assert "could not be parsed" in result.notes


def test_skip_short_circuits_before_any_request():
    fetcher = FakeFetcher(cache=FakeCache())
    result = fetch_nic(fetcher, skip=True)
    assert result.available is False
    assert fetcher.calls == []
    assert "--skip-nic" in result.notes
    assert result.file_available == {k: False for k in NIC_URLS}


def test_a_stale_cached_subset_beats_nothing_when_ffiec_is_refusing():
    """design.md 8: the parsed subset is the only reliable defense against a
    throttling window."""
    stale = dict(_parse_relationships(RELATIONSHIPS_ZIP))
    stale["cached_at"] = "2020-01-01T00:00:00+00:00"  # far outside any TTL
    cache = FakeCache({"nic_relationships_subset": stale})
    fetcher = FakeFetcher(
        error=FetchError("403 Forbidden", url=RELATIONSHIPS_URL, status=403), cache=cache
    )

    result = fetch_nic(fetcher)
    assert result.candidates, "a stale subset should still seed candidates"
    assert "stale cached subset" in result.notes


def test_a_fresh_cached_subset_means_no_request_at_all():
    from datetime import datetime, timezone

    fresh = dict(_parse_relationships(RELATIONSHIPS_ZIP))
    fresh["cached_at"] = datetime.now(timezone.utc).isoformat()
    cache = FakeCache({"nic_relationships_subset": fresh})
    fetcher = FakeFetcher(
        error=FetchError("403 Forbidden", url=RELATIONSHIPS_URL, status=403), cache=cache
    )

    result = fetch_nic(fetcher)
    assert RELATIONSHIPS_URL not in fetcher.calls
    assert result.candidates
