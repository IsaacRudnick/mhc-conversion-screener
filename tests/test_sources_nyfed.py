"""sources/nyfed.py -- the NY Fed S&LHC list PDF (design.md 4.1). Parser only.

The fixture is a real two-page slice of the March 31 2026 edition; the live list
has 133 data rows across 5 pages with an effective date of 2026-03-31 and 48
rows carrying a ticker. Pages 1 and 3 were kept because they hold the two stale
legal names design.md 4.1 and 11 turn on.

NOTHING here goes near the network: ``parse_slhc_pdf`` takes bytes.
"""

from __future__ import annotations

from datetime import date

import pytest

from models import Candidate
from sources.nyfed import SLHC_LIST_URL, NyFedResult, parse_slhc_pdf

from conftest import read_fixture_bytes

PDF = read_fixture_bytes("nyfed_slhc_2026-03-31_pages1and3.pdf")


@pytest.fixture(scope="module")
def parsed() -> NyFedResult:
    return parse_slhc_pdf(PDF)


# --------------------------------------------------------------------------- #
# Shape
# --------------------------------------------------------------------------- #


def test_parse_yields_candidates_from_the_trimmed_pdf(parsed):
    assert parsed.available is True
    assert len(parsed.candidates) == 51
    assert all(isinstance(c, Candidate) for c in parsed.candidates)
    assert {c.source for c in parsed.candidates} == {"nyfed"}


def test_the_effective_date_is_extracted_for_the_run_metadata_sheet(parsed):
    """design.md 10.3 / 12.6: a stale result must be diagnosable."""
    assert parsed.effective_date == date(2026, 3, 31)


def test_the_repeated_page_header_never_becomes_a_data_row(parsed):
    """design.md 4.1: "The header repeats on every page." The fixture is pages 1
    and 3, so a page-1-only header filter would leak page 3's header through."""
    names = [c.name.lower() for c in parsed.candidates]
    for fragment in ("name of holding company", "name of institution", "ticker",
                     "rssd", "nonconfidential", "federal reserve bank of new york"):
        assert not any(fragment in n for n in names), fragment


def test_every_candidate_has_a_name_and_almost_all_have_an_rssd(parsed):
    assert all(c.name.strip() for c in parsed.candidates)
    with_rssd = [c for c in parsed.candidates if c.rssd]
    assert len(with_rssd) == len(parsed.candidates)
    assert all(c.rssd.isdigit() for c in with_rssd)


def test_tickers_are_parsed_where_present(parsed):
    by_name = {c.name: c for c in parsed.candidates}
    assert by_name["1895 Bancorp of Wisconsin, MHC"].ticker == "BCOW"
    assert by_name["First Seacoast Bancorp, MHC"].ticker == "FSEA"
    with_ticker = [c for c in parsed.candidates if c.ticker]
    assert len(with_ticker) == 23
    assert all(t.isupper() for t in (c.ticker for c in with_ticker))


def test_the_footnote_asterisk_is_stripped_from_a_ticker(parsed):
    """The PDF marks non-regulatory-investable S&LHCs with a trailing asterisk
    (AMP*); it is a footnote marker, not part of the symbol."""
    ameriprise = next(c for c in parsed.candidates if c.name.startswith("Ameriprise"))
    assert ameriprise.ticker == "AMP"
    assert ameriprise.raw["asterisked"] is True


def test_a_row_with_no_ticker_yields_none_not_an_empty_string(parsed):
    blank = [c for c in parsed.candidates if not c.ticker]
    assert blank, "expected some rows with no ticker"
    assert all(c.ticker is None for c in blank)


def test_the_raw_record_keeps_the_untouched_cells_for_the_audit_sheet(parsed):
    """design.md 5: "Log every unmatched seed row to the audit sheet rather than
    dropping it silently"."""
    bcow = next(c for c in parsed.candidates if c.ticker == "BCOW")
    assert bcow.raw["holding_company_name"] == "1895 Bancorp of Wisconsin, MHC"
    assert bcow.raw["institution_name"] == "Pyramax Bank, FSB"
    assert bcow.raw["bank_name"] == "Pyramax Bank, FSB"
    assert bcow.raw["source_url"] == SLHC_LIST_URL
    assert bcow.raw["effective_date"] == "2026-03-31"


def test_wrapped_cells_are_joined_into_one_line(parsed):
    """design.md 4.1: "rows wrap across lines, so join continuation lines". The
    Auburn row's name cell wraps."""
    auburn = next(c for c in parsed.candidates if c.ticker == "ABBB")
    assert auburn.name == (
        "Auburn Bancorp, Mutual Holding Company, parent of Auburn Bancorp, Inc."
    )
    assert "\n" not in auburn.name
    assert "  " not in auburn.name


# --------------------------------------------------------------------------- #
# THE STALE-NAME TRAP (design.md 4.1, 11, 13)
# --------------------------------------------------------------------------- #


def test_the_stale_mhc_names_are_emitted_as_candidates(parsed):
    """design.md 4.1: the list still names "1895 Bancorp of Wisconsin, MHC" (BCOW,
    second step completed 2021) and "First Seacoast Bancorp, MHC" (FSEA, likewise
    completed). Both must come through as CANDIDATES -- dropping them here would
    hide them from the audit sheet, and design.md 12.4 requires them to be
    visible there with an exclusion_reason."""
    names = {c.name for c in parsed.candidates}
    assert "1895 Bancorp of Wisconsin, MHC" in names
    assert "First Seacoast Bancorp, MHC" in names


def test_nothing_downstream_treats_the_name_as_evidence(parsed):
    """design.md 4.1: "Never classify on the name containing 'MHC'."

    A Candidate has no is-MHC field of any kind, and the parser sets no flag
    that could be mistaken for one. Assert that structurally, so a future
    "convenience" boolean cannot be added without this failing.
    """
    fields = set(vars(parsed.candidates[0]))
    assert fields == {"source", "name", "ticker", "cik", "rssd", "fdic_cert", "state", "raw"}
    for candidate in parsed.candidates:
        keys = {k.lower() for k in candidate.raw}
        assert not any("mhc" in k or "is_mhc" in k for k in keys), candidate.raw
        assert not any(
            isinstance(v, bool) and "mhc" in k.lower() for k, v in candidate.raw.items()
        )


def test_mhc_named_and_non_mhc_named_rows_are_treated_identically(parsed):
    """The parser must be blind to the name. A row named "..., MHC" and one that
    is not differ in no structural way."""
    mhc_named = [c for c in parsed.candidates if c.name.rstrip().endswith("MHC")]
    plain = [c for c in parsed.candidates if not c.name.rstrip().endswith("MHC")]
    assert mhc_named and plain
    assert {type(c) for c in mhc_named} == {type(c) for c in plain} == {Candidate}
    assert {c.source for c in mhc_named} == {c.source for c in plain} == {"nyfed"}
    assert set(vars(mhc_named[0])) == set(vars(plain[0]))


def test_the_notes_record_the_parse_method_and_counts(parsed):
    assert "parsed 51 rows" in parsed.notes
    assert "rows carry a ticker" in parsed.notes
    assert "extract_table" in parsed.notes


# --------------------------------------------------------------------------- #
# Degradation
# --------------------------------------------------------------------------- #


def test_a_non_pdf_payload_raises_rather_than_returning_garbage():
    """``parse_slhc_pdf`` is allowed to raise; ``fetch_slhc_list`` is the layer
    that turns a failure into ``available=False``."""
    with pytest.raises(Exception):
        parse_slhc_pdf(b"this is not a pdf")
