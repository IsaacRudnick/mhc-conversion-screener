"""CSV + XLSX writers, and the previous-run diff (design.md 10, 13).

Everything user-visible comes out of this module. Three responsibilities:

* :func:`write_csv` -- design.md 10.2: UTF-8 *with BOM*, ``\\r\\n`` terminators,
  quote-all-strings. Excel on Windows opens it cleanly by double-click.
* :func:`write_xlsx` -- design.md 10.3: three sheets (``MHC Universe``,
  ``Audit``, ``Run Metadata``), Arial 10, frozen header, autofilter, fitted
  columns, percent/currency/date number formats, a yellow fill on the
  time-sensitive rows, and real hyperlinks. No formulas anywhere.
* :func:`diff_against` / :func:`latest_previous_csv` -- design.md 13's
  ``--diff-against``: "given how rarely this list changes, the delta is the
  actual signal".

Column order is never restated here. It is imported from
:data:`models.ROW_COLUMNS` / :data:`models.AUDIT_COLUMNS`, which are themselves
derived from the dataclass field order, so this module cannot drift from
design.md 10.1.

**The percentage invariant (design.md 10.3).** ``mhc_ownership_pct`` is a
FRACTION everywhere -- in the dataclass, in the CSV, and in the XLSX cell.
``0.634`` means 63.4%. The XLSX applies the ``0.0%`` number format *on top of*
the stored fraction; that formatting is what makes Excel render "63.4%". This
module never multiplies by 100 except when building a human-readable string for
a column width or a diff line, and those strings never reach a cell value.
"""

from __future__ import annotations

import csv
import logging
import re
from dataclasses import dataclass, fields, is_dataclass
from datetime import date, datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any, Iterable, Sequence

from models import (
    AUDIT_COLUMNS,
    ROW_COLUMNS,
    AuditRow,
    Confidence,
    Row,
    RunMetadata,
    Status,
    row_sort_key,
)

logger = logging.getLogger(__name__)

__all__ = [
    "CSV_BASENAME_FMT",
    "XLSX_BASENAME_FMT",
    "SHEET_UNIVERSE",
    "SHEET_AUDIT",
    "SHEET_METADATA",
    "MATERIAL_DIFF_FIELDS",
    "HIGHLIGHT_STATUSES",
    "MAX_COLUMN_WIDTH",
    "output_paths",
    "write_csv",
    "write_xlsx",
    "read_rows_csv",
    "RowDiff",
    "DiffResult",
    "diff_against",
    "latest_previous_csv",
]

#: design.md 2: ``output/mhc_universe_YYYY-MM-DD.{csv,xlsx}``.
CSV_BASENAME_FMT = "mhc_universe_{date}.csv"
XLSX_BASENAME_FMT = "mhc_universe_{date}.xlsx"

#: Sheet names, in workbook order (design.md 10.3).
SHEET_UNIVERSE = "MHC Universe"
SHEET_AUDIT = "Audit"
SHEET_METADATA = "Run Metadata"

#: design.md 10.3: the time-sensitive statuses get a light yellow fill.
HIGHLIGHT_STATUSES = frozenset({Status.ANNOUNCED, Status.IN_OFFERING})

#: design.md 10.3: "column widths sized to content (cap at ~45 chars)".
MAX_COLUMN_WIDTH = 45
MIN_COLUMN_WIDTH = 9

_FILL_COLOR = "FFFFF2CC"

#: Columns written to the CSV as real numbers (everything else is quoted text).
#: ``cik``/``rssd``/``fdic_cert`` are deliberately NOT here -- they are
#: zero-padded identifiers, and making them numeric would eat the leading zeros.
_CSV_NUMERIC_COLUMNS = frozenset({"mhc_ownership_pct", "total_assets_usd", "first_step_year"})

#: Columns rendered as clickable hyperlinks on the data sheets (design.md 10.3).
_URL_COLUMNS = ("latest_10k_url", "status_source_url")

#: design.md 10.3 number formats. ``0.0%`` on top of a stored fraction is the
#: entire mechanism behind "store 0.634, not 63.4".
_NUMBER_FORMATS = {
    "mhc_ownership_pct": "0.0%",
    "total_assets_usd": "$#,##0",
    "status_date": "yyyy-mm-dd",
    "last_verified": "yyyy-mm-dd hh:mm",
    # Text format keeps zero-padded identifiers intact and stops Excel from
    # offering to "convert to number".
    "cik": "@",
    "successor_cik": "@",
    "rssd": "@",
    "fdic_cert": "@",
}

#: Fields whose change between runs is worth reporting. Deliberately excludes
#: ``last_verified`` and the URL columns: those move on every run, and a diff
#: that is never empty is a diff nobody reads.
MATERIAL_DIFF_FIELDS: tuple[str, ...] = (
    "status",
    "status_date",
    "mhc_ownership_pct",
    "successor_cik",
    "company_name",
    "mhc_name",
    "total_assets_usd",
    "confidence",
    "checks_passed",
)

_PREVIOUS_CSV_GLOB = "mhc_universe_*.csv"
_DATE_IN_NAME_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")


# --------------------------------------------------------------------------- #
# Paths
# --------------------------------------------------------------------------- #


def output_paths(output_dir: str | Path, when: date | datetime | None = None) -> tuple[Path, Path]:
    """Return ``(csv_path, xlsx_path)`` for a run, creating ``output_dir``.

    ``when`` defaults to today's *local* date; the filename stamp is the
    business-meaningful "as of" date, so local is correct even though
    ``last_verified`` is UTC. Passing a ``datetime`` uses its date part.
    """
    directory = Path(output_dir)
    directory.mkdir(parents=True, exist_ok=True)

    if when is None:
        stamp_date = date.today()
    elif isinstance(when, datetime):
        stamp_date = when.date()
    else:
        stamp_date = when
    stamp = stamp_date.isoformat()

    return (
        directory / CSV_BASENAME_FMT.format(date=stamp),
        directory / XLSX_BASENAME_FMT.format(date=stamp),
    )


# --------------------------------------------------------------------------- #
# Shared value handling
# --------------------------------------------------------------------------- #


def _naive_utc(value: datetime) -> datetime:
    """Drop tzinfo after normalizing to UTC.

    openpyxl refuses to serialize a timezone-aware datetime (the XLSX date
    serial has no timezone concept), so aware values must be converted, never
    just stripped -- stripping a ``-05:00`` timestamp would shift it 5 hours.
    """
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def _csv_value(value: Any, *, numeric: bool) -> str | int | float:
    """Coerce one field to something ``csv.QUOTE_NONNUMERIC`` can write.

    QUOTE_NONNUMERIC quotes every non-``int``/``float`` it is handed and
    ``str()``s it on the way out, so ``None``, ``date`` and ``Enum`` must be
    resolved here or they would land in the file as ``""None""`` /
    ``"Status.ANNOUNCED"``. Numeric columns are passed through untouched so
    they are written unquoted and stay numeric for Excel and for pandas.
    """
    if value is None:
        return ""
    if isinstance(value, Enum):  # Status / Confidence -> "ANNOUNCED" / "HIGH"
        return str(value.value)
    if isinstance(value, datetime):  # must precede date: datetime IS a date
        return value.isoformat()
    if isinstance(value, date):
        return value.isoformat()
    if numeric and isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return str(value)


def _display_text(name: str, value: Any) -> str:
    """Human-readable rendering, used ONLY for column-width measurement.

    Never assigned to a cell -- the cell keeps the fraction and gets the
    ``0.0%`` number format instead (design.md 10.3).
    """
    if value is None:
        return ""
    if isinstance(value, Enum):
        return str(value.value)
    if name == "mhc_ownership_pct" and isinstance(value, (int, float)):
        return f"{value * 100:.1f}%"
    if name == "total_assets_usd" and isinstance(value, (int, float)):
        return f"${value:,.0f}"
    if isinstance(value, datetime):
        return value.strftime("%Y-%m-%d %H:%M")
    if isinstance(value, date):
        return value.isoformat()
    return str(value)


# --------------------------------------------------------------------------- #
# 10.2 CSV
# --------------------------------------------------------------------------- #


def write_csv(rows: Sequence[Row], path: str | Path) -> Path:
    """Write the ``MHC Universe`` rows as CSV (design.md 10.2).

    UTF-8 **with BOM** so Excel on Windows detects the encoding on
    double-click; ``\\r\\n`` terminators; ``QUOTE_NONNUMERIC`` so every string
    is quoted and the two numeric columns are not. Rows are sorted with
    :func:`models.row_sort_key`.

    The file is opened with ``newline=""`` -- mandatory. Without it Python's
    text layer would translate the ``csv`` module's own ``\\r\\n`` into
    ``\\r\\r\\n`` on Windows and every consumer would see phantom blank lines.

    Accepts :class:`~models.AuditRow` too (fields are read by name); the extra
    ``exclusion_reason`` is simply not part of the CSV schema.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows, key=row_sort_key)

    with open(path, "w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle, quoting=csv.QUOTE_NONNUMERIC, lineterminator="\r\n")
        writer.writerow(ROW_COLUMNS)
        for row in ordered:
            writer.writerow(
                [
                    _csv_value(getattr(row, name, None), numeric=name in _CSV_NUMERIC_COLUMNS)
                    for name in ROW_COLUMNS
                ]
            )

    logger.info("wrote %d rows to %s", len(ordered), path)
    return path


# --------------------------------------------------------------------------- #
# CSV -> Row (inverse of write_csv; used by the diff)
# --------------------------------------------------------------------------- #


def _parse_float(text: str) -> float | None:
    text = (text or "").strip().replace(",", "").replace("%", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        logger.debug("unparseable float in CSV: %r", text)
        return None


def _parse_int(text: str) -> int | None:
    value = _parse_float(text)
    return None if value is None else int(round(value))


def _parse_date(text: str) -> date | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return date.fromisoformat(text[:10])
    except ValueError:
        pass
    try:  # tolerate a hand-edited CSV ("3/14/2026")
        from dateutil import parser as _dateutil_parser

        return _dateutil_parser.parse(text).date()
    except Exception:
        logger.debug("unparseable date in CSV: %r", text)
        return None


def _parse_datetime(text: str) -> datetime | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        pass
    try:
        from dateutil import parser as _dateutil_parser

        return _dateutil_parser.parse(text)
    except Exception:
        logger.debug("unparseable datetime in CSV: %r", text)
        return None


def _parse_enum(enum_cls: type[Enum], text: str) -> Any:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return enum_cls(text.upper())
    except ValueError:
        logger.debug("unknown %s value in CSV: %r", enum_cls.__name__, text)
        return None


def read_rows_csv(path: str | Path) -> list[Row]:
    """Parse a CSV previously written by :func:`write_csv` back into rows.

    The inverse of :func:`write_csv`, used by :func:`diff_against`. Tolerates
    the UTF-8 BOM (``utf-8-sig`` strips it, so the first header is ``ticker``
    and not ``\\ufeffticker``), unknown/missing columns, and unparseable cells,
    which degrade to ``None`` rather than aborting the diff.

    Round-trip note: an empty string in an optional column (``successor_cik``)
    comes back as ``None``, because the CSV cannot distinguish the two. The
    diff normalizes them together, so this never shows up as a false change.
    """
    path = Path(path)
    rows: list[Row] = []

    with open(path, "r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        for raw in reader:
            if raw is None:
                continue
            values = {k: ("" if v is None else str(v)) for k, v in raw.items() if k}
            if not any(v.strip() for v in values.values()):
                continue  # blank line
            rows.append(_row_from_mapping(values))

    logger.debug("read %d rows from %s", len(rows), path)
    return rows


def _row_from_mapping(values: dict[str, str]) -> Row:
    """Build a :class:`~models.Row` from raw CSV strings.

    Fields absent (or empty where the dataclass default is meaningful) are left
    to the dataclass default, which is why this assembles kwargs instead of
    assigning after construction.
    """
    kwargs: dict[str, Any] = {}

    for name in ROW_COLUMNS:
        if name not in values:
            continue
        text = values[name]

        if name == "status":
            parsed = _parse_enum(Status, text)
            if parsed is not None:
                kwargs[name] = parsed
        elif name == "confidence":
            parsed = _parse_enum(Confidence, text)
            if parsed is not None:
                kwargs[name] = parsed
        elif name == "status_date":
            kwargs[name] = _parse_date(text)
        elif name == "last_verified":
            parsed_dt = _parse_datetime(text)
            if parsed_dt is not None:
                kwargs[name] = parsed_dt
        elif name == "mhc_ownership_pct":
            kwargs[name] = _parse_float(text)
        elif name in ("total_assets_usd", "first_step_year"):
            kwargs[name] = _parse_int(text)
        elif name == "successor_cik":
            kwargs[name] = text.strip() or None
        else:
            kwargs[name] = text

    return Row(**kwargs)


# --------------------------------------------------------------------------- #
# 10.3 XLSX
# --------------------------------------------------------------------------- #


def write_xlsx(
    rows: Sequence[Row],
    audit_rows: Sequence[AuditRow],
    meta: RunMetadata,
    path: str | Path,
) -> Path:
    """Write the three-sheet workbook (design.md 10.3).

    Sheets, in order: ``MHC Universe`` (the filtered universe), ``Audit``
    (excluded rows plus ``exclusion_reason``), ``Run Metadata`` (source
    vintages, counts, config, warnings).

    Both data sheets get Arial 10 with a bold header, ``freeze_panes="A2"``, an
    autofilter over the used range, content-fitted columns capped at
    :data:`MAX_COLUMN_WIDTH`, the design.md 10.3 number formats, a light yellow
    fill on ANNOUNCED / IN_OFFERING rows, and real hyperlinks on the two URL
    columns. No formulas are emitted anywhere.

    Every optional field may be ``None`` -- that is the normal shape of a LOW
    confidence audit row -- and a half-populated :class:`~models.RunMetadata`
    renders whatever it has rather than raising.
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)

    base_font = Font(name="Arial", size=10)
    bold_font = Font(name="Arial", size=10, bold=True)
    link_font = Font(name="Arial", size=10, color="FF0563C1", underline="single")
    highlight = PatternFill(start_color=_FILL_COLOR, end_color=_FILL_COLOR, fill_type="solid")
    header_align = Alignment(horizontal="left", vertical="center")

    workbook = Workbook()
    universe_ws = workbook.active
    universe_ws.title = SHEET_UNIVERSE
    audit_ws = workbook.create_sheet(SHEET_AUDIT)
    meta_ws = workbook.create_sheet(SHEET_METADATA)

    sorted_rows = sorted(rows, key=row_sort_key)
    sorted_audit = sorted(audit_rows, key=row_sort_key)

    _write_data_sheet(
        universe_ws,
        ROW_COLUMNS,
        sorted_rows,
        base_font=base_font,
        bold_font=bold_font,
        link_font=link_font,
        highlight=highlight,
        header_align=header_align,
        get_column_letter=get_column_letter,
    )
    _write_data_sheet(
        audit_ws,
        AUDIT_COLUMNS,
        sorted_audit,
        base_font=base_font,
        bold_font=bold_font,
        link_font=link_font,
        highlight=highlight,
        header_align=header_align,
        get_column_letter=get_column_letter,
    )
    _write_metadata_sheet(
        meta_ws,
        meta,
        base_font=base_font,
        bold_font=bold_font,
        link_font=link_font,
        get_column_letter=get_column_letter,
    )

    workbook.save(path)
    logger.info(
        "wrote %d universe rows / %d audit rows to %s", len(sorted_rows), len(sorted_audit), path
    )
    return path


def _write_data_sheet(
    worksheet: Any,
    columns: Sequence[str],
    rows: Sequence[Any],
    *,
    base_font: Any,
    bold_font: Any,
    link_font: Any,
    highlight: Any,
    header_align: Any,
    get_column_letter: Any,
) -> None:
    """Render one of the two schema sheets (universe or audit)."""
    widths = [len(name) for name in columns]

    for col_index, name in enumerate(columns, start=1):
        cell = worksheet.cell(row=1, column=col_index, value=name)
        cell.font = bold_font
        cell.alignment = header_align

    for row_offset, row in enumerate(rows):
        excel_row = row_offset + 2
        status = getattr(row, "status", None)
        shade = status in HIGHLIGHT_STATUSES

        for col_index, name in enumerate(columns, start=1):
            raw = getattr(row, name, None)
            cell = worksheet.cell(row=excel_row, column=col_index)
            cell.value = _xlsx_value(raw)
            cell.font = base_font

            number_format = _NUMBER_FORMATS.get(name)
            if number_format and raw is not None:
                cell.number_format = number_format

            if name in _URL_COLUMNS:
                url = str(raw).strip() if raw else ""
                if url:
                    cell.hyperlink = url
                    cell.font = link_font  # still Arial 10, just blue + underlined

            if shade:
                cell.fill = highlight

            text = _display_text(name, raw)
            if len(text) > widths[col_index - 1]:
                widths[col_index - 1] = len(text)

    _apply_widths(worksheet, widths, get_column_letter)

    # design.md 10.3: frozen header + autofilter, on the data sheets only.
    worksheet.freeze_panes = "A2"
    last_column = get_column_letter(len(columns))
    last_row = max(len(rows) + 1, 1)
    worksheet.auto_filter.ref = f"A1:{last_column}{last_row}"


def _xlsx_value(value: Any) -> Any:
    """Coerce a field to something openpyxl can store.

    Enums become their string value, aware datetimes become naive UTC (openpyxl
    cannot serialize tzinfo), and everything else -- including ``None``, dates,
    ints and the ownership fraction -- is written as-is so Excel keeps the
    native type and the number format does the presentation.
    """
    if value is None:
        return None
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, datetime):  # must precede date
        return _naive_utc(value)
    if isinstance(value, date):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return value
    if isinstance(value, str):
        # A leading "=" would make Excel treat the cell as a formula; design.md
        # 10.3 says no formulas anywhere, and this is a data dump.
        return f"'{value}" if value.startswith("=") else value
    return str(value)


def _apply_widths(worksheet: Any, widths: Sequence[int], get_column_letter: Any) -> None:
    """Size columns to content, clamped to [MIN, MAX] (design.md 10.3: cap ~45)."""
    for index, width in enumerate(widths, start=1):
        sized = min(max(int(width) + 2, MIN_COLUMN_WIDTH), MAX_COLUMN_WIDTH)
        worksheet.column_dimensions[get_column_letter(index)].width = sized


# --------------------------------------------------------------------------- #
# 10.3 sheet 3: Run Metadata
# --------------------------------------------------------------------------- #


def _meta_scalar(value: Any) -> str:
    """Render a metadata value as display text (this sheet is key/value text)."""
    if value is None:
        return ""
    if isinstance(value, Enum):
        return str(value.value)
    if isinstance(value, datetime):
        return _naive_utc(value).strftime("%Y-%m-%d %H:%M:%S") + " UTC"
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple, set, frozenset)):
        return ", ".join(_meta_scalar(v) for v in value)
    if isinstance(value, dict):
        return ", ".join(f"{k}={_meta_scalar(v)}" for k, v in value.items())
    return str(value)


def _write_metadata_sheet(
    worksheet: Any,
    meta: RunMetadata,
    *,
    base_font: Any,
    bold_font: Any,
    link_font: Any,
    get_column_letter: Any,
) -> None:
    """Render the two-column key/value ``Run Metadata`` sheet (design.md 10.3).

    Acceptance criterion 12.6 -- "records the vintage of every upstream source,
    so a stale result is diagnosable" -- means this sheet must render whatever
    it is given. Every field of :class:`~models.RunMetadata` is legitimately
    optional on a run that failed early, so nothing here may raise on ``None``
    or on an empty collection; missing sections are simply reported as such.

    Any field added to ``RunMetadata`` later is picked up automatically by the
    trailing generic pass, so a new source vintage cannot silently go missing.
    An optional ``diff_summary`` attribute (a list of strings, set by main.py
    from :meth:`DiffResult.summary_lines`) is rendered as its own section.
    """
    lines: list[tuple[str, str, bool]] = []  # (label, value, is_section_header)

    def section(title: str) -> None:
        if lines:
            lines.append(("", "", False))
        lines.append((title, "", True))

    def item(label: str, value: Any) -> None:
        lines.append((label, _meta_scalar(value), False))

    handled: set[str] = set()

    def take(name: str) -> Any:
        handled.add(name)
        return getattr(meta, name, None)

    # --- Run ---------------------------------------------------------------
    section("Run")
    started = take("run_started_at")
    finished = take("run_finished_at")
    item("Run started (UTC)", started)
    item("Run finished (UTC)", finished)
    if isinstance(started, datetime) and isinstance(finished, datetime):
        try:
            elapsed = _naive_utc(finished) - _naive_utc(started)
            item("Elapsed", f"{elapsed.total_seconds():,.1f} s")
        except Exception:  # pragma: no cover - defensive: never fail a report
            logger.debug("could not compute elapsed run time", exc_info=True)

    # --- Sources (design.md 12.6: vintage of every upstream source) ---------
    section("Source URLs (fetched at)")
    source_urls = take("source_urls") or {}
    if isinstance(source_urls, dict) and source_urls:
        for url, fetched in sorted(source_urls.items(), key=lambda kv: str(kv[0])):
            item(str(url), fetched)
    elif source_urls:
        item("sources", source_urls)
    else:
        item("(none recorded)", "")

    # --- Upstream vintages --------------------------------------------------
    section("Upstream vintages")
    item("NY Fed SLHC list effective date", take("nyfed_effective_date"))
    item("NIC / NPW bulk vintage", take("nic_vintage"))

    # --- Appraisal (design.md 10.3: the EX-99.3 used for the audit diff) ----
    section("Appraisal (EX-99.3)")
    item("Appraisal URL", take("appraisal_url"))
    item("Appraisal date", take("appraisal_date"))
    appraisal_names = take("appraisal_names") or []
    if appraisal_names:
        item("Names in appraisal", f"{len(appraisal_names)} total")
        for name in appraisal_names:
            item("", _meta_scalar(name))
    else:
        item("Names in appraisal", "(none)")

    # --- Counts -------------------------------------------------------------
    section("Counts by status")
    counts = take("counts_by_status") or {}
    if isinstance(counts, dict) and counts:
        total = 0
        for key, value in counts.items():
            item(_meta_scalar(key), value)
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                total += value
        item("TOTAL", total)
    elif counts:
        item("counts", counts)
    else:
        item("(none recorded)", "")

    # --- Config -------------------------------------------------------------
    section("Config used")
    config_used = take("config_used") or {}
    if isinstance(config_used, dict) and config_used:
        for key, value in config_used.items():
            item(str(key), value)
    elif config_used:
        item("config", config_used)
    else:
        item("(none recorded)", "")

    # --- Diff vs previous run (optional; set by main.py) --------------------
    diff_summary = getattr(meta, "diff_summary", None)
    handled.add("diff_summary")
    if diff_summary:
        section("Diff vs previous run")
        if isinstance(diff_summary, str):
            diff_summary = diff_summary.splitlines()
        for line in diff_summary:
            item("", _meta_scalar(line))

    # --- Warnings -----------------------------------------------------------
    section("Warnings")
    warnings = take("warnings") or []
    if warnings:
        for index, warning in enumerate(warnings, start=1):
            item(f"{index}", _meta_scalar(warning))
    else:
        item("(none)", "")

    # --- Anything added to RunMetadata since this was written ---------------
    extras: list[tuple[str, Any]] = []
    if is_dataclass(meta):
        for field_info in fields(meta):
            if field_info.name not in handled:
                extras.append((field_info.name, getattr(meta, field_info.name, None)))
    if extras:
        section("Other")
        for name, value in extras:
            item(name, value)

    # --- Emit ---------------------------------------------------------------
    widths = [0, 0]
    for row_index, (label, value, is_header) in enumerate(lines, start=1):
        label_cell = worksheet.cell(row=row_index, column=1, value=label or None)
        value_cell = worksheet.cell(row=row_index, column=2, value=value or None)
        label_cell.font = bold_font if is_header else base_font
        value_cell.font = base_font
        if isinstance(value, str) and value.lower().startswith(("http://", "https://")):
            try:
                value_cell.hyperlink = value
                value_cell.font = link_font
            except Exception:  # pragma: no cover - never fail a report on a URL
                logger.debug("could not linkify metadata value %r", value, exc_info=True)
        widths[0] = max(widths[0], len(label))
        widths[1] = max(widths[1], len(value))

    _apply_widths(worksheet, widths, get_column_letter)
    # No freeze_panes / auto_filter here: design.md 10.3 asks for those on the
    # data sheets, and a filter dropdown on a key/value dump is just noise.


# --------------------------------------------------------------------------- #
# Diff against a previous run (design.md 13)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class RowDiff:
    """One changed field on one ticker, between two runs."""

    ticker: str
    field: str
    before: object
    after: object

    def describe(self) -> str:
        """One ASCII line: ``CLBK  status: IN_OFFERING -> CONVERTED``."""
        return (
            f"{self.ticker or '(no ticker)'}  {self.field}: "
            f"{_diff_display(self.field, self.before)} -> "
            f"{_diff_display(self.field, self.after)}"
        )


@dataclass(frozen=True)
class DiffResult:
    """The delta between the current rows and a previously written CSV.

    ``added`` / ``removed`` are keyed by ticker; ``changed`` lists per-field
    differences restricted to :data:`MATERIAL_DIFF_FIELDS`, so a re-run that
    only refreshes ``last_verified`` and the evidence URLs produces an empty
    diff -- which is the point (design.md 13: "the delta is the actual signal").
    """

    previous_path: Path | None
    added: list[Row]
    removed: list[Row]
    changed: list[RowDiff]

    @property
    def is_empty(self) -> bool:
        """True when nothing material moved since the previous run."""
        return not (self.added or self.removed or self.changed)

    def summary_lines(self) -> list[str]:
        """Human-readable ASCII lines for stdout and the Run Metadata sheet."""
        if self.previous_path is None:
            return ["No previous CSV found in the output directory; skipping diff."]

        lines = [f"Diff vs {self.previous_path.name}"]
        lines.append(
            f"  {len(self.added)} added, {len(self.removed)} removed, "
            f"{len(self.changed)} field change(s)"
        )
        if self.is_empty:
            lines.append("  No material changes.")
            return lines

        for row in self.added:
            lines.append(f"  + ADDED    {_row_label(row)}")
        for row in self.removed:
            lines.append(f"  - REMOVED  {_row_label(row)}")
        for change in self.changed:
            lines.append(f"  ~ CHANGED  {change.describe()}")
        return lines


def _row_label(row: Any) -> str:
    """``TFSL  TFS Financial Corporation (MHC_ACTIVE)`` -- ASCII only."""
    ticker = (getattr(row, "ticker", "") or "").strip() or "(no ticker)"
    name = (getattr(row, "company_name", "") or "").strip()
    status = getattr(row, "status", None)
    status_text = status.value if isinstance(status, Enum) else (status or "")
    label = f"{ticker}  {name}".rstrip()
    return f"{label} ({status_text})" if status_text else label


def _diff_display(field_name: str, value: Any) -> str:
    """Render a before/after value for a summary line."""
    if value is None or value == "":
        return "(none)"
    return _display_text(field_name, value)


def _diff_key(row: Any) -> str:
    """Ticker, normalized. design.md 11 warns tickers survive a second step
    (LSBK kept its ticker and got a new CIK), which is exactly why the diff is
    ticker-keyed: it makes that CIK change show up as a *changed* row rather
    than as an add plus a remove."""
    return (getattr(row, "ticker", "") or "").strip().upper()


def _diff_normalize(field_name: str, value: Any) -> Any:
    """Canonical form for equality, so formatting noise is not a change.

    ``None`` and ``""`` collapse together (a CSV cannot tell them apart), enums
    reduce to their value, and floats are rounded to a precision far below any
    meaningful ownership move.
    """
    if isinstance(value, Enum):
        return value.value
    if value is None:
        return ""
    if isinstance(value, bool):
        return str(value)
    if isinstance(value, float):
        return round(value, 9)
    if isinstance(value, int):
        return value
    if isinstance(value, datetime):
        return _naive_utc(value).isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    return text


def _index_by_ticker(rows: Iterable[Any]) -> dict[str, Any]:
    index: dict[str, Any] = {}
    for row in rows:
        key = _diff_key(row)
        if key in index:
            logger.warning("duplicate ticker %r while diffing; keeping the first", key or "(blank)")
            continue
        index[key] = row
    return index


def diff_against(rows: Sequence[Row], previous_csv: str | Path) -> DiffResult:
    """Compare current rows against a previously written CSV (design.md 13).

    Returns an empty :class:`DiffResult` (with ``previous_path=None``) when the
    previous file does not exist or cannot be parsed -- a missing baseline is a
    normal first run, not an error.
    """
    previous_path = Path(previous_csv) if previous_csv else None
    if previous_path is None or not previous_path.exists():
        logger.info("no previous CSV at %s; diff skipped", previous_path)
        return DiffResult(previous_path=None, added=[], removed=[], changed=[])

    try:
        previous_rows = read_rows_csv(previous_path)
    except (OSError, csv.Error, UnicodeDecodeError) as exc:
        logger.warning("could not read previous CSV %s (%s); diff skipped", previous_path, exc)
        return DiffResult(previous_path=None, added=[], removed=[], changed=[])

    current_index = _index_by_ticker(sorted(rows, key=row_sort_key))
    previous_index = _index_by_ticker(sorted(previous_rows, key=row_sort_key))

    added = [current_index[k] for k in current_index if k not in previous_index]
    removed = [previous_index[k] for k in previous_index if k not in current_index]

    changed: list[RowDiff] = []
    for key in current_index:
        if key not in previous_index:
            continue
        current_row = current_index[key]
        previous_row = previous_index[key]
        for field_name in MATERIAL_DIFF_FIELDS:
            before = getattr(previous_row, field_name, None)
            after = getattr(current_row, field_name, None)
            if _diff_normalize(field_name, before) != _diff_normalize(field_name, after):
                changed.append(
                    RowDiff(ticker=key, field=field_name, before=before, after=after)
                )

    added.sort(key=row_sort_key)
    removed.sort(key=row_sort_key)
    changed.sort(key=lambda d: (d.ticker, MATERIAL_DIFF_FIELDS.index(d.field)))

    logger.info(
        "diff vs %s: +%d -%d ~%d", previous_path.name, len(added), len(removed), len(changed)
    )
    return DiffResult(
        previous_path=previous_path, added=added, removed=removed, changed=changed
    )


def _name_date_key(path: Path) -> tuple[date, float, str]:
    """Sort key for picking the newest previous CSV.

    The stamped date in the filename wins (that is the run's "as of" date);
    mtime only breaks ties between two files stamped the same day, and the name
    breaks ties after that so the result is deterministic.
    """
    match = _DATE_IN_NAME_RE.search(path.name)
    stamped = date.min
    if match:
        try:
            stamped = date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
        except ValueError:
            stamped = date.min
    try:
        mtime = path.stat().st_mtime
    except OSError:
        mtime = 0.0
    return (stamped, mtime, path.name)


def latest_previous_csv(output_dir: str | Path, exclude: Path | None = None) -> Path | None:
    """Newest ``mhc_universe_*.csv`` in ``output_dir``, or ``None``.

    ``exclude`` (normally the path this run is about to write, or just wrote)
    is skipped so a run never diffs against itself.
    """
    directory = Path(output_dir)
    if not directory.is_dir():
        return None

    excluded = None
    if exclude is not None:
        try:
            excluded = Path(exclude).resolve()
        except OSError:  # pragma: no cover - resolve on a weird path
            excluded = Path(exclude).absolute()

    candidates: list[Path] = []
    for path in directory.glob(_PREVIOUS_CSV_GLOB):
        if not path.is_file():
            continue
        if excluded is not None:
            try:
                if path.resolve() == excluded:
                    continue
            except OSError:  # pragma: no cover
                if path.absolute() == excluded:
                    continue
        candidates.append(path)

    if not candidates:
        return None
    return max(candidates, key=_name_date_key)
