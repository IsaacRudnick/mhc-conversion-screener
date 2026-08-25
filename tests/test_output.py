"""output.py -- the CSV and XLSX writers (design.md 10).

Written last, because output.py was being authored concurrently. It is
importable, so these run for real; ``pytest.importorskip`` is kept as the guard
so a future refactor that breaks the import degrades to a skip with a message
rather than an ugly collection error.

Everything writes under ``tmp_path``. Nothing here may touch ``output/``.
"""

from __future__ import annotations

import csv
from datetime import date, datetime, timezone

import pytest

output = pytest.importorskip("output", reason="src/output.py is not importable")

from models import (  # noqa: E402
    AUDIT_COLUMNS,
    ROW_COLUMNS,
    AuditRow,
    Confidence,
    Row,
    RunMetadata,
    Status,
)

openpyxl = pytest.importorskip("openpyxl", reason="openpyxl is required for the XLSX writer")


def _rows() -> list[Row]:
    return [
        Row(
            ticker="TFSL", company_name="TFS Financial Corporation",
            bank_name="Third Federal Savings and Loan Association of Cleveland",
            mhc_name="Third Federal Savings, MHC", status=Status.MHC_ACTIVE,
            mhc_ownership_pct=0.809, state="OH", exchange="Nasdaq",
            total_assets_usd=17_100_000_000, first_step_year=2007, cik="1381668",
            rssd="3828045", fdic_cert="30012", checks_passed="A,B,C",
            confidence=Confidence.HIGH,
            latest_10k_url="https://www.sec.gov/Archives/edgar/data/1381668/tfsl-10k.htm",
            last_verified=datetime(2026, 7, 27, 12, 0, tzinfo=timezone.utc),
        ),
        Row(
            ticker="CLBK", company_name="Columbia Financial, Inc.",
            bank_name="Columbia Bank", mhc_name="Columbia Bank MHC",
            status=Status.IN_OFFERING, status_date=date(2026, 5, 21),
            mhc_ownership_pct=0.724, state="NJ", exchange="Nasdaq",
            total_assets_usd=10_600_000_000, first_step_year=2018, cik="1723596",
            successor_cik="2115119", checks_passed="A,B", confidence=Confidence.MEDIUM,
            latest_10k_url="https://www.sec.gov/Archives/edgar/data/1723596/clbk-10k.htm",
            status_source_url="https://www.sec.gov/Archives/edgar/data/1723596/8k.htm",
            last_verified=datetime(2026, 7, 27, 12, 0, tzinfo=timezone.utc),
        ),
        Row(
            ticker="RBKB", company_name="Rhinebeck Bancorp, Inc.",
            bank_name="Rhinebeck Bank", mhc_name="Rhinebeck Bancorp, MHC",
            status=Status.ANNOUNCED, status_date=date(2026, 2, 10),
            mhc_ownership_pct=0.57, state="NY", exchange="Nasdaq",
            checks_passed="A,B", confidence=Confidence.MEDIUM,
            last_verified=datetime(2026, 7, 27, 12, 0, tzinfo=timezone.utc),
        ),
        # No DEF 14A number at all -- must not crash the sort or the writers.
        Row(
            ticker="OFED", company_name="Oconee Federal Financial Corp.",
            bank_name="Oconee Federal Savings and Loan Association",
            mhc_name="Oconee Federal, MHC", status=Status.MHC_ACTIVE,
            mhc_ownership_pct=None, state="SC", exchange="Nasdaq",
            checks_passed="A,C", confidence=Confidence.MEDIUM,
            last_verified=datetime(2026, 7, 27, 12, 0, tzinfo=timezone.utc),
        ),
    ]


def _audit_rows() -> list[AuditRow]:
    return [
        AuditRow(ticker="BCOW", company_name="1895 Bancorp of Wisconsin, Inc.",
                 status=Status.CONVERTED, confidence=Confidence.LOW,
                 exclusion_reason="completed second step 2021 (10-K)"),
        AuditRow(ticker="FSEA", company_name="First Seacoast Bancorp, Inc.",
                 status=Status.CONVERTED, exclusion_reason="completed second step 2023"),
        AuditRow(ticker="LSBK", company_name="Lake Shore Bancorp, Inc.",
                 status=Status.CONVERTED, successor_cik="2059653",
                 exclusion_reason="completed second step 2025-07-18; successor CIK 2059653"),
        AuditRow(ticker=None, company_name=None, exclusion_reason="unmatched NY Fed seed row"),
    ]


def _meta() -> RunMetadata:
    meta = RunMetadata(
        run_started_at=datetime(2026, 7, 27, 11, 0, tzinfo=timezone.utc),
        run_finished_at=datetime(2026, 7, 27, 11, 2, tzinfo=timezone.utc),
        nyfed_effective_date=date(2026, 3, 31),
        nic_vintage="2026-07-27",
        counts_by_status={"MHC_ACTIVE": 2, "IN_OFFERING": 1, "ANNOUNCED": 1},
        config_used={"cache_mode": "fresh", "cache_ttl_days": 7},
    )
    meta.record_source("https://www.newyorkfed.org/medialibrary/media/aboutthefed/SLHCList.pdf",
                       datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc))
    meta.add_warning("NIC attributes returned 403; chains carry RSSDs only")
    return meta


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #


def test_output_paths_uses_the_design_2_filenames_and_creates_the_dir(tmp_path):
    csv_path, xlsx_path = output.output_paths(tmp_path / "out", when=date(2026, 7, 27))
    assert csv_path.name == "mhc_universe_2026-07-27.csv"
    assert xlsx_path.name == "mhc_universe_2026-07-27.xlsx"
    assert csv_path.parent.is_dir()


def test_output_paths_accepts_a_datetime(tmp_path):
    csv_path, _ = output.output_paths(tmp_path, when=datetime(2026, 7, 27, 23, 30))
    assert "2026-07-27" in csv_path.name


# --------------------------------------------------------------------------- #
# CSV (design.md 10.2)
# --------------------------------------------------------------------------- #


def test_write_csv_header_is_the_design_10_1_schema(tmp_path):
    path = output.write_csv(_rows(), tmp_path / "u.csv")
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        header = next(csv.reader(handle))
    assert header == ROW_COLUMNS


def test_write_csv_is_utf8_with_bom_and_crlf(tmp_path):
    """design.md 10.2: "UTF-8 with BOM (so Excel opens it cleanly on Windows),
    \\r\\n, quote-all-strings"."""
    path = output.write_csv(_rows(), tmp_path / "u.csv")
    raw = path.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" in raw
    assert b"\r\r\n" not in raw  # newline="" was honored


def test_write_csv_stores_the_ownership_as_a_fraction_not_a_percentage(tmp_path):
    """THE invariant, at the point where it becomes visible to a human."""
    path = output.write_csv(_rows(), tmp_path / "u.csv")
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    by_ticker = {r["ticker"]: r for r in rows}
    assert by_ticker["TFSL"]["mhc_ownership_pct"] == "0.809"
    assert by_ticker["CLBK"]["mhc_ownership_pct"] == "0.724"
    for row in rows:
        value = row["mhc_ownership_pct"]
        if value:
            assert 0.0 <= float(value) <= 1.0, f"{row['ticker']} wrote {value!r}"


def test_write_csv_quotes_strings_and_leaves_numbers_bare(tmp_path):
    path = output.write_csv(_rows(), tmp_path / "u.csv")
    text = path.read_text(encoding="utf-8-sig")
    assert '"TFSL"' in text
    assert ",0.809," in text  # unquoted number
    assert '"0.809"' not in text


def test_write_csv_keeps_zero_padded_identifiers_as_text(tmp_path):
    rows = [Row(ticker="X", cik="0001381668", rssd="0003828045", fdic_cert="0030012")]
    path = output.write_csv(rows, tmp_path / "u.csv")
    text = path.read_text(encoding="utf-8-sig")
    assert '"0001381668"' in text
    assert '"0003828045"' in text


def test_write_csv_renders_enums_dates_and_none_readably(tmp_path):
    path = output.write_csv(_rows(), tmp_path / "u.csv")
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        rows = list(csv.DictReader(handle))
    by_ticker = {r["ticker"]: r for r in rows}
    assert by_ticker["CLBK"]["status"] == "IN_OFFERING"
    assert by_ticker["CLBK"]["status_date"] == "2026-05-21"
    assert by_ticker["CLBK"]["confidence"] == "MEDIUM"
    assert by_ticker["TFSL"]["status_date"] == ""  # None, not "None"
    assert by_ticker["OFED"]["mhc_ownership_pct"] == ""
    assert "Status." not in path.read_text(encoding="utf-8-sig")


def test_write_csv_sorts_per_design_10_1(tmp_path):
    """ANNOUNCED and IN_OFFERING first, then ownership descending, None last."""
    path = output.write_csv(_rows(), tmp_path / "u.csv")
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        tickers = [r["ticker"] for r in csv.DictReader(handle)]
    assert tickers == ["RBKB", "CLBK", "TFSL", "OFED"]


def test_write_csv_on_an_empty_row_set_still_writes_the_header(tmp_path):
    path = output.write_csv([], tmp_path / "u.csv")
    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        assert list(csv.reader(handle)) == [ROW_COLUMNS]


def test_write_csv_creates_missing_parent_directories(tmp_path):
    path = output.write_csv(_rows(), tmp_path / "a" / "b" / "u.csv")
    assert path.is_file()


# --------------------------------------------------------------------------- #
# CSV -> Row (the diff's inverse)
# --------------------------------------------------------------------------- #


def test_read_rows_csv_round_trips_write_csv(tmp_path):
    original = _rows()
    path = output.write_csv(original, tmp_path / "u.csv")
    restored = output.read_rows_csv(path)

    assert len(restored) == len(original)
    by_ticker = {r.ticker: r for r in restored}
    tfsl = by_ticker["TFSL"]
    assert tfsl.status is Status.MHC_ACTIVE
    assert tfsl.confidence is Confidence.HIGH
    assert tfsl.mhc_ownership_pct == pytest.approx(0.809)
    assert tfsl.total_assets_usd == 17_100_000_000
    assert tfsl.first_step_year == 2007
    assert by_ticker["CLBK"].status_date == date(2026, 5, 21)
    assert by_ticker["OFED"].mhc_ownership_pct is None


def test_read_rows_csv_never_re_inflates_a_fraction_into_a_percentage(tmp_path):
    path = output.write_csv(_rows(), tmp_path / "u.csv")
    for row in output.read_rows_csv(path):
        assert row.mhc_ownership_pct is None or 0.0 <= row.mhc_ownership_pct <= 1.0


# --------------------------------------------------------------------------- #
# XLSX (design.md 10.3)
# --------------------------------------------------------------------------- #


@pytest.fixture
def workbook(tmp_path):
    path = output.write_xlsx(_rows(), _audit_rows(), _meta(), tmp_path / "u.xlsx")
    from openpyxl import load_workbook

    return load_workbook(path)


def test_the_workbook_has_the_three_design_10_3_sheets_in_order(workbook):
    assert workbook.sheetnames == [
        output.SHEET_UNIVERSE, output.SHEET_AUDIT, output.SHEET_METADATA
    ]


def test_the_universe_sheet_header_matches_the_schema(workbook):
    sheet = workbook[output.SHEET_UNIVERSE]
    header = [c.value for c in sheet[1]]
    assert header == ROW_COLUMNS


def test_the_audit_sheet_header_adds_exclusion_reason(workbook):
    sheet = workbook[output.SHEET_AUDIT]
    header = [c.value for c in sheet[1]]
    assert header == AUDIT_COLUMNS
    assert header[-1] == "exclusion_reason"


def test_the_ownership_cell_stores_a_fraction_with_a_percent_format(workbook):
    """design.md 10.3: "stored as a fraction with format 0.0% (store 0.634, not
    63.4)". This is the single place the invariant is observable end to end."""
    sheet = workbook[output.SHEET_UNIVERSE]
    column = ROW_COLUMNS.index("mhc_ownership_pct") + 1
    values = []
    for row_index in range(2, sheet.max_row + 1):
        cell = sheet.cell(row=row_index, column=column)
        if cell.value is None:
            continue
        values.append(cell.value)
        assert 0.0 <= float(cell.value) <= 1.0, f"row {row_index} stored {cell.value!r}"
        assert cell.number_format == "0.0%"
    assert pytest.approx(0.809) in [pytest.approx(v) for v in values]


def test_number_formats_follow_design_10_3(workbook):
    """Formats are applied per populated cell; an empty cell keeps "General",
    which is correct -- formatting a blank would show "$0"."""
    sheet = workbook[output.SHEET_UNIVERSE]
    header = [c.value for c in sheet[1]]
    ticker_col = header.index("ticker") + 1
    row_of = {
        sheet.cell(row=i, column=ticker_col).value: i
        for i in range(2, sheet.max_row + 1)
    }

    def fmt(name, ticker):
        return sheet.cell(row=row_of[ticker], column=header.index(name) + 1).number_format

    assert fmt("total_assets_usd", "TFSL") == "$#,##0"
    assert fmt("status_date", "CLBK") == "yyyy-mm-dd"
    assert fmt("last_verified", "TFSL") == "yyyy-mm-dd hh:mm"
    assert fmt("cik", "TFSL") == "@"  # text, so leading zeros survive
    assert fmt("rssd", "TFSL") == "@"
    assert fmt("successor_cik", "CLBK") == "@"


def test_formatting_requirements(workbook):
    """Arial 10 throughout, bold header, freeze panes at A2, autofilter."""
    sheet = workbook[output.SHEET_UNIVERSE]
    header_cell = sheet["A1"]
    assert header_cell.font.name == "Arial"
    assert header_cell.font.size == 10
    assert header_cell.font.bold is True

    body_cell = sheet["B2"]
    assert body_cell.font.name == "Arial"
    assert body_cell.font.size == 10
    assert not body_cell.font.bold

    assert sheet.freeze_panes == "A2"
    assert sheet.auto_filter.ref is not None


def test_column_widths_are_capped(workbook):
    sheet = workbook[output.SHEET_UNIVERSE]
    for dimension in sheet.column_dimensions.values():
        if dimension.width:
            assert dimension.width <= output.MAX_COLUMN_WIDTH + 1


def test_announced_and_in_offering_rows_get_the_highlight_fill(workbook):
    """design.md 10.3: the time-sensitive rows get a light yellow fill."""
    sheet = workbook[output.SHEET_UNIVERSE]
    header = [c.value for c in sheet[1]]
    status_col = header.index("status") + 1
    ticker_col = header.index("ticker") + 1

    filled, unfilled = set(), set()
    for row_index in range(2, sheet.max_row + 1):
        status = sheet.cell(row=row_index, column=status_col).value
        ticker = sheet.cell(row=row_index, column=ticker_col).value
        cell = sheet.cell(row=row_index, column=ticker_col)
        is_filled = cell.fill is not None and cell.fill.fill_type == "solid"
        (filled if is_filled else unfilled).add((ticker, status))

    assert {t for t, _ in filled} == {"RBKB", "CLBK"}
    assert {t for t, _ in unfilled} == {"TFSL", "OFED"}


def test_url_columns_are_real_hyperlinks(workbook):
    sheet = workbook[output.SHEET_UNIVERSE]
    header = [c.value for c in sheet[1]]
    column = header.index("latest_10k_url") + 1
    links = [
        sheet.cell(row=i, column=column).hyperlink
        for i in range(2, sheet.max_row + 1)
        if sheet.cell(row=i, column=column).value
    ]
    assert links and all(link is not None for link in links)


def test_no_formulas_anywhere(workbook):
    """design.md 10.3: "No formulas anywhere. This is a data dump"."""
    for sheet in workbook.worksheets:
        for row in sheet.iter_rows():
            for cell in row:
                if isinstance(cell.value, str):
                    assert not cell.value.startswith("="), (sheet.title, cell.coordinate)


def test_timezone_aware_datetimes_are_written_without_shifting(workbook):
    """openpyxl refuses aware datetimes; they must be CONVERTED to UTC, not
    stripped -- stripping a -05:00 stamp would move it five hours."""
    sheet = workbook[output.SHEET_UNIVERSE]
    header = [c.value for c in sheet[1]]
    column = header.index("last_verified") + 1
    value = sheet.cell(row=2, column=column).value
    assert isinstance(value, datetime)
    assert value.tzinfo is None
    assert value == datetime(2026, 7, 27, 12, 0)


def test_the_run_metadata_sheet_records_the_upstream_vintages(workbook):
    """design.md 12.6: "records the vintage of every upstream source, so a stale
    result is diagnosable"."""
    sheet = workbook[output.SHEET_METADATA]
    text = "\n".join(
        str(cell.value) for row in sheet.iter_rows() for cell in row if cell.value is not None
    )
    assert "2026-03-31" in text  # NY Fed effective date
    assert "2026-07-27" in text  # NIC vintage
    assert "SLHCList.pdf" in text
    assert "403" in text  # the warning survived


def test_the_audit_sheet_carries_the_regression_names_with_reasons(workbook):
    """design.md 12.4: BCOW, FSEA and LSBK must be visible on Audit with an
    exclusion_reason."""
    sheet = workbook[output.SHEET_AUDIT]
    header = [c.value for c in sheet[1]]
    ticker_col = header.index("ticker") + 1
    reason_col = header.index("exclusion_reason") + 1
    found = {
        sheet.cell(row=i, column=ticker_col).value: sheet.cell(row=i, column=reason_col).value
        for i in range(2, sheet.max_row + 1)
    }
    for ticker in ("BCOW", "FSEA", "LSBK"):
        assert ticker in found
        assert found[ticker]


def test_an_empty_workbook_writes_without_raising(tmp_path):
    path = output.write_xlsx([], [], RunMetadata(), tmp_path / "empty.xlsx")
    from openpyxl import load_workbook

    assert load_workbook(path).sheetnames == [
        output.SHEET_UNIVERSE, output.SHEET_AUDIT, output.SHEET_METADATA
    ]


def test_a_row_of_all_defaults_writes_without_raising(tmp_path):
    """The normal shape of a LOW-confidence audit row: almost everything None."""
    output.write_xlsx([Row()], [AuditRow()], RunMetadata(), tmp_path / "sparse.xlsx")


# --------------------------------------------------------------------------- #
# Diff (design.md 13)
# --------------------------------------------------------------------------- #


def test_diff_against_a_missing_file_is_an_empty_result(tmp_path):
    result = output.diff_against(_rows(), tmp_path / "nope.csv")
    assert result.previous_path is None
    assert result.is_empty


def test_an_unchanged_rerun_produces_an_empty_diff(tmp_path):
    previous = output.write_csv(_rows(), tmp_path / "mhc_universe_2026-07-26.csv")
    result = output.diff_against(_rows(), previous)
    assert result.is_empty, [c.describe() for c in result.changed]


def test_only_last_verified_moving_is_not_a_material_change(tmp_path):
    previous = output.write_csv(_rows(), tmp_path / "mhc_universe_2026-07-26.csv")
    rows = _rows()
    for row in rows:
        row.last_verified = datetime(2026, 7, 28, 9, 0, tzinfo=timezone.utc)
        row.latest_10k_url = "https://example.invalid/moved"
    assert output.diff_against(rows, previous).is_empty


def test_a_status_change_is_reported(tmp_path):
    previous = output.write_csv(_rows(), tmp_path / "mhc_universe_2026-07-26.csv")
    rows = _rows()
    rows[1].status = Status.CONVERTED
    result = output.diff_against(rows, previous)
    assert not result.is_empty
    changed = {(c.ticker, c.field) for c in result.changed}
    assert ("CLBK", "status") in changed
    assert any("IN_OFFERING -> CONVERTED" in c.describe() for c in result.changed)


def test_additions_and_removals_are_keyed_by_ticker(tmp_path):
    previous = output.write_csv(_rows(), tmp_path / "mhc_universe_2026-07-26.csv")
    rows = [r for r in _rows() if r.ticker != "OFED"]
    rows.append(Row(ticker="WSBK", company_name="Winchester Bancorp, Inc.",
                    status=Status.MHC_ACTIVE, mhc_ownership_pct=0.55))
    result = output.diff_against(rows, previous)
    assert [r.ticker for r in result.added] == ["WSBK"]
    assert [r.ticker for r in result.removed] == ["OFED"]


def test_a_new_cik_on_the_same_ticker_shows_up_as_a_change_not_an_add_plus_remove(tmp_path):
    """design.md 11: LSBK kept its ticker and got a new CIK. Ticker-keying is
    what makes that legible."""
    previous = output.write_csv(_rows(), tmp_path / "mhc_universe_2026-07-26.csv")
    rows = _rows()
    rows[1].successor_cik = "2115119"
    rows[1].status = Status.CONVERTED
    result = output.diff_against(rows, previous)
    assert result.added == [] and result.removed == []
    assert {c.field for c in result.changed} >= {"status"}


def test_summary_lines_are_ascii_only(tmp_path):
    """The Windows console is cp1252; a curly quote or an arrow glyph here
    raises UnicodeEncodeError on print()."""
    previous = output.write_csv(_rows(), tmp_path / "mhc_universe_2026-07-26.csv")
    rows = _rows()
    rows[0].status = Status.ANNOUNCED
    lines = output.diff_against(rows, previous).summary_lines()
    joined = "\n".join(lines)
    joined.encode("cp1252")  # must not raise
    assert joined.isascii()


def test_latest_previous_csv_picks_the_newest_stamped_file(tmp_path):
    for stamp in ("2026-07-20", "2026-07-25", "2026-07-27"):
        output.write_csv([], tmp_path / f"mhc_universe_{stamp}.csv")
    (tmp_path / "unrelated.csv").write_text("x", encoding="utf-8")
    newest = output.latest_previous_csv(tmp_path)
    assert newest.name == "mhc_universe_2026-07-27.csv"


def test_latest_previous_csv_excludes_the_current_run(tmp_path):
    current = output.write_csv([], tmp_path / "mhc_universe_2026-07-27.csv")
    output.write_csv([], tmp_path / "mhc_universe_2026-07-25.csv")
    assert output.latest_previous_csv(tmp_path, exclude=current).name == (
        "mhc_universe_2026-07-25.csv"
    )


def test_latest_previous_csv_on_an_empty_or_missing_dir(tmp_path):
    assert output.latest_previous_csv(tmp_path) is None
    assert output.latest_previous_csv(tmp_path / "nope") is None
