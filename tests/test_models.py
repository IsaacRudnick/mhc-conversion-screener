"""models.py -- the frozen data contracts (design.md 10.1, 10.3).

Highest value per line in the project: every other module codes against these
names, and ``mhc_ownership_pct`` being a fraction rather than a percentage is an
invariant that is invisible until an Excel column silently reads 6340%.
"""

from __future__ import annotations

import math
from dataclasses import fields

import pytest

from models import (
    AUDIT_COLUMNS,
    ROW_COLUMNS,
    AuditRow,
    Candidate,
    ClassifyResult,
    Confidence,
    Row,
    Status,
    StatusResult,
    row_sort_key,
    to_fraction,
    utcnow,
)


# --------------------------------------------------------------------------- #
# to_fraction (design.md 10.3: store 0.634, never 63.4)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "value, expected",
    [
        ("63.4%", 0.634),
        ("63.4", 0.634),
        (63.4, 0.634),
        (0.634, 0.634),
        (None, None),
        # Real scraped shapes.
        (" ~63.4 % ", 0.634),
        ("approximately 63.4%", 0.634),
        ("80.93%", 0.8093),
        ("1,234", 12.34),  # thousands separator stripped before parsing
        (54, 0.54),
        (0, 0.0),
        (100, 1.0),
    ],
)
def test_to_fraction_normalizes_to_a_fraction(value, expected):
    result = to_fraction(value)
    if expected is None:
        assert result is None
    else:
        assert result == pytest.approx(expected)


def test_to_fraction_boundary_is_1_point_5_exactly():
    """The documented rule is "greater than 1.5 divides by 100".

    1.5 is the cutoff rather than 1.0 so that a stray "1.2%" is not read as
    120%. Pin both sides of the boundary: a future tweak to 1.0 or 2.0 must
    fail here rather than quietly changing every low-stake row.
    """
    assert to_fraction(1.5) == pytest.approx(1.5)  # NOT divided
    assert to_fraction(1.5000001) == pytest.approx(0.015000001)  # divided
    assert to_fraction(1.51) == pytest.approx(0.0151)
    assert to_fraction(1.4) == pytest.approx(1.4)  # NOT divided
    assert to_fraction("1.2%") == pytest.approx(1.2)


@pytest.mark.parametrize(
    "junk",
    [
        "",
        "   ",
        "n/a",
        "not applicable",
        "%",
        "--",
        "no percentage here",
        True,  # bool is an int subclass and must be refused explicitly
        False,
        float("nan"),
        float("inf"),
        float("-inf"),
        -5.0,
        "-5%",
    ],
)
def test_to_fraction_returns_none_for_junk_and_never_raises(junk):
    assert to_fraction(junk) is None


def test_to_fraction_never_raises_on_a_non_string_non_number():
    """Documented contract: "Never raises." It ``str()``s whatever it is given.

    SHARP EDGE, pinned deliberately: because "the first numeric token in the
    string wins", any text carrying an incidental digit yields a number rather
    than ``None`` -- ``str(object())`` contains a hex address, so this returns
    0.0, not None. classify.py never reaches ``to_fraction`` with unvetted text
    (``_PERCENT_CELL_RE`` / ``_NUMBER_CELL_RE`` gate every call), which is what
    keeps this contained. If a future caller feeds it raw cell text, THIS is the
    behavior it will get.
    """
    result = to_fraction(object())  # must not raise
    assert result is None or isinstance(result, float)
    assert to_fraction("(1)") == pytest.approx(1.0)  # a footnote marker, not 100%
    assert to_fraction("Item 8.01") == pytest.approx(0.0801)


def test_to_fraction_takes_the_first_numeric_token():
    assert to_fraction("54.1% of 9,218,528 shares") == pytest.approx(0.541)


# --------------------------------------------------------------------------- #
# THE hard invariant: mhc_ownership_pct is ALWAYS a fraction
# --------------------------------------------------------------------------- #


def _is_fraction(value) -> bool:
    """A legitimate ownership fraction: None, or 0.0 <= x <= 1.0.

    Anything above 1.0 means someone stored a percentage. Values in (1.0, 1.5]
    survive :func:`to_fraction` by design (see the boundary test), so this
    helper is the stricter contract the pipeline actually needs.
    """
    if value is None:
        return True
    return isinstance(value, float) and not math.isnan(value) and 0.0 <= value <= 1.0


@pytest.mark.parametrize(
    "raw",
    ["63.4%", "63.4", 63.4, 0.634, "54.1 %", "80.93%", "approximately 57%", 100, "100%"],
)
def test_mhc_ownership_pct_is_always_a_fraction_via_to_fraction(raw):
    """Every path that produces ``mhc_ownership_pct`` routes through
    :func:`to_fraction`, so this is the contract that must hold. A ``63.4``
    anywhere downstream is a bug."""
    assert _is_fraction(to_fraction(raw)), f"{raw!r} -> {to_fraction(raw)!r} is not a fraction"


def test_mhc_ownership_pct_contract_holds_on_every_producing_path():
    """The three carriers of the value: ClassifyResult, Row, AuditRow.

    Each is checked with the value that a scraper would realistically hand it
    (``"54.1%"`` off an HTML cell), normalized the way classify.py does.
    """
    scraped = "54.1%"
    fraction = to_fraction(scraped)

    result = ClassifyResult(
        is_mhc=True,
        checks_passed="A,B",
        confidence=Confidence.MEDIUM,
        mhc_ownership_pct=fraction,
        mhc_name="Greene County Bancorp, MHC",
        first_step_year=1998,
        evidence_urls={},
    )
    row = Row(ticker="GCBC", mhc_ownership_pct=result.mhc_ownership_pct)
    audit = AuditRow(ticker="GCBC", mhc_ownership_pct=result.mhc_ownership_pct)

    for carrier in (result, row, audit):
        assert _is_fraction(carrier.mhc_ownership_pct)
    assert row.mhc_ownership_pct == pytest.approx(0.541)


def test_row_default_ownership_is_none_not_zero():
    """``None`` means "unknown"; 0.0 would mean "the MHC owns nothing", which is
    a different and wrong claim on the audit sheet."""
    assert Row().mhc_ownership_pct is None
    assert AuditRow().mhc_ownership_pct is None


# --------------------------------------------------------------------------- #
# ROW_COLUMNS / AUDIT_COLUMNS (design.md 10.1)
# --------------------------------------------------------------------------- #

#: design.md 10.1's column table, transcribed by hand from the spec, in order.
#: Asserted as a literal so a field reorder in models.Row fails loudly here
#: rather than silently shifting every column in the CSV and the XLSX.
SPEC_10_1_COLUMNS = [
    "ticker",
    "company_name",
    "bank_name",
    "mhc_name",
    "status",
    "status_date",
    "mhc_ownership_pct",
    "state",
    "exchange",
    "total_assets_usd",
    "first_step_year",
    "cik",
    "successor_cik",
    "rssd",
    "fdic_cert",
    "checks_passed",
    "confidence",
    "latest_10k_url",
    "status_source_url",
    "last_verified",
]


def test_row_columns_match_design_10_1_exactly():
    assert ROW_COLUMNS == SPEC_10_1_COLUMNS
    assert len(ROW_COLUMNS) == 20


def test_row_columns_are_derived_from_the_row_dataclass():
    """ROW_COLUMNS must stay a view of Row, not a hand-maintained parallel list."""
    assert ROW_COLUMNS == [f.name for f in fields(Row)]


def test_audit_columns_are_row_columns_plus_exclusion_reason():
    assert AUDIT_COLUMNS == ROW_COLUMNS + ["exclusion_reason"]
    assert AUDIT_COLUMNS[-1] == "exclusion_reason"


# --------------------------------------------------------------------------- #
# row_sort_key (design.md 10.1)
# --------------------------------------------------------------------------- #


def _row(ticker, status, pct):
    return Row(ticker=ticker, company_name=ticker, status=status, mhc_ownership_pct=pct)


def test_row_sort_key_puts_announced_and_in_offering_first():
    """design.md 10.1: "Sort by status (ANNOUNCED and IN_OFFERING first, since
    those are the actionable ones), then by mhc_ownership_pct descending"."""
    rows = [
        _row("TFSL", Status.MHC_ACTIVE, 0.809),
        _row("CLBK", Status.IN_OFFERING, 0.724),
        _row("RBKB", Status.ANNOUNCED, 0.57),
        _row("LSBK", Status.CONVERTED, 0.634),
    ]
    assert [r.ticker for r in sorted(rows, key=row_sort_key)] == ["RBKB", "CLBK", "TFSL", "LSBK"]


def test_row_sort_key_sorts_ownership_descending_within_a_status_bucket():
    rows = [
        _row("OFED", Status.MHC_ACTIVE, 0.541),
        _row("TFSL", Status.MHC_ACTIVE, 0.809),
        _row("GCBC", Status.MHC_ACTIVE, 0.58),
    ]
    assert [r.ticker for r in sorted(rows, key=row_sort_key)] == ["TFSL", "GCBC", "OFED"]


def test_row_sort_key_sorts_none_percentage_last_within_its_bucket():
    """A row with no DEF 14A number must not crash the sort and must not lead it."""
    rows = [
        _row("NOPCT", Status.MHC_ACTIVE, None),
        _row("TFSL", Status.MHC_ACTIVE, 0.809),
        _row("OFED", Status.MHC_ACTIVE, 0.541),
        _row("ANNNONE", Status.ANNOUNCED, None),
        _row("RBKB", Status.ANNOUNCED, 0.57),
    ]
    ordered = [r.ticker for r in sorted(rows, key=row_sort_key)]
    assert ordered == ["RBKB", "ANNNONE", "TFSL", "OFED", "NOPCT"]


def test_row_sort_key_handles_all_none_percentages_without_raising():
    rows = [_row("B", Status.MHC_ACTIVE, None), _row("A", Status.MHC_ACTIVE, None)]
    assert [r.ticker for r in sorted(rows, key=row_sort_key)] == ["A", "B"]


def test_row_sort_key_works_on_audit_rows_and_missing_status():
    """AuditRow defaults ``status=None``; a missing/unknown status sorts last."""
    rows = [
        AuditRow(ticker="UNKNOWN", status=None, mhc_ownership_pct=0.9),
        AuditRow(ticker="RBKB", status=Status.ANNOUNCED, mhc_ownership_pct=0.57),
    ]
    assert [r.ticker for r in sorted(rows, key=row_sort_key)] == ["RBKB", "UNKNOWN"]


def test_row_sort_key_is_deterministic_on_ties():
    rows = [_row("ZZZZ", Status.MHC_ACTIVE, 0.5), _row("AAAA", Status.MHC_ACTIVE, 0.5)]
    assert [r.ticker for r in sorted(rows, key=row_sort_key)] == ["AAAA", "ZZZZ"]


# --------------------------------------------------------------------------- #
# Enums and misc contracts
# --------------------------------------------------------------------------- #


def test_status_and_confidence_are_str_enums_with_spec_values():
    assert {s.value for s in Status} == {"ANNOUNCED", "IN_OFFERING", "MHC_ACTIVE", "CONVERTED"}
    assert {c.value for c in Confidence} == {"HIGH", "MEDIUM", "LOW"}
    assert Status.ANNOUNCED == "ANNOUNCED"  # str subclass keeps CSV writing simple


def test_utcnow_is_timezone_aware():
    assert utcnow().tzinfo is not None


def test_candidate_defaults_are_independent():
    """``raw`` uses ``default_factory``; two candidates must not share a dict."""
    a, b = Candidate(source="nyfed", name="A"), Candidate(source="nic", name="B")
    a.raw["x"] = 1
    assert b.raw == {}


def test_status_result_carries_a_successor_cik_slot():
    result = StatusResult(
        status=Status.IN_OFFERING,
        status_date=None,
        status_source_url="u",
        successor_cik="2059653",
    )
    assert result.successor_cik == "2059653"
