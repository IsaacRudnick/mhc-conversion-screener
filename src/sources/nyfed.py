"""NY Fed supervised Savings & Loan Holding Company list (design.md 4.1, Stage 1 seed).

Source::

    https://www.newyorkfed.org/medialibrary/media/aboutthefed/SLHCList.pdf

A quarterly PDF with four columns: *Name of Holding Company or Mid-Tier Stock
Holding Company* | *Name of Institution* | *Ticker Symbol* | *RSSD*.

=============================================================================
CRITICAL -- THIS IS A SEED ONLY. NEVER CLASSIFY FROM IT. (design.md 4.1)
=============================================================================

design.md 4.1 calls this list a "good seed, unusable as ground truth", for two
reasons this module is built around:

1. **Stale legal names.** Entity names persist on the list long after the MHC
   itself has dissolved. The list still names *"1895 Bancorp of Wisconsin, MHC"*
   (BCOW, second step completed 2021) and *"First Seacoast Bancorp, MHC"*
   (FSEA, completed after its Aug 2022 announcement) -- both verified present in
   the March 31 2026 edition. design.md 11 makes BCOW and FSEA hard regression
   failures. Therefore this module **does not filter rows on the name containing
   "MHC" and sets no is-MHC flag of any kind**. Every row on the PDF is emitted
   as a :class:`~models.Candidate`; ``classify.py`` (design.md 6, Stage 4) makes
   the determination from EDGAR filings, never from a name.

2. **Coverage gap.** The list covers savings & loan holding companies only.
   State-chartered savings banks in MHC form are regulated as *bank* holding
   companies and never appear -- design.md 4.1 names Bogota (NJ), Rhinebeck (NY)
   and Winchester (MA) as examples, and estimates the list misses roughly a
   third of the universe. NIC (design.md 4.2, :mod:`sources.nic`) closes that
   gap. An absent name here is expected, not a parsing bug.

Caching (design.md 8): the PDF updates quarterly, so it gets a 30-day TTL, and
the fetch goes through ``Fetcher`` with ``kind="nyfed"``.

The list's effective date is extracted into :attr:`NyFedResult.effective_date`
because the Run Metadata sheet must record the vintage of every upstream source
(design.md 10.3 sheet 3, acceptance criterion 12.6).
"""

from __future__ import annotations

import io
import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Iterable, Sequence

from http_client import FetchError, Fetcher
from models import Candidate

logger = logging.getLogger(__name__)

__all__ = ["SLHC_LIST_URL", "NyFedResult", "fetch_slhc_list", "parse_slhc_pdf"]

#: design.md 4.1. Verified 200 / ``application/pdf``.
SLHC_LIST_URL = "https://www.newyorkfed.org/medialibrary/media/aboutthefed/SLHCList.pdf"

#: design.md 8: "the NY Fed PDF get[s] a 30-day TTL since [it] update[s] quarterly".
DEFAULT_TTL_DAYS = 30

# --------------------------------------------------------------------------- #
# Recognizers
# --------------------------------------------------------------------------- #

#: An RSSD as printed on this PDF: a bare 5-10 digit run.
_RSSD_RE = re.compile(r"^\d{5,10}$")

#: A ticker cell. The PDF marks non-regulatory-investable S&LHCs with a trailing
#: asterisk (e.g. ``AMP*``); the asterisk is a footnote marker, not part of the
#: symbol, and is stripped.
_TICKER_RE = re.compile(r"^[A-Z][A-Z0-9]{0,5}(?:[.\-][A-Z]{1,2})?\*?$")

#: Values that mean "no ticker" (design.md 4.1: the cell is often blank or N/A).
_BLANK_TICKERS = frozenset({"", "-", "--", "n/a", "na", "n.a.", "none", "not applicable"})

#: The header block, repeated on EVERY page (design.md 4.1) -- matched on
#: normalized text so it is skipped on every page, not just page 1.
_HEADER_FRAGMENTS = (
    "name of holding company",
    "or mid-tier stock holding company",
    "name of institution",
    "ticker",
    "symbol",
    "rssd",
)

#: Page furniture that must never become a data row.
_NOISE_FRAGMENTS = (
    "nonconfidential",
    "federal reserve bank of new york",
    "list of supervised savings and loan holding companies",
    "entries that are noted with an asterisk",
)

_MONTHS = (
    "january|february|march|april|may|june|july|august|september|october|november|december"
)

#: "Effective March 31, 2026" (the wording used on the current edition) and
#: "as of December 31, 2025" (the wording quoted in design.md 4.1) both parse.
_EFFECTIVE_DATE_RES = (
    re.compile(rf"(?:effective|as\s+of)\s*(?:date)?\s*:?\s*({_MONTHS})\s+(\d{{1,2}}),?\s+(\d{{4}})", re.I),
    re.compile(rf"({_MONTHS})\s+(\d{{1,2}}),?\s+(\d{{4}})\s*(?:list|edition)", re.I),
)
_MONTH_NUMBER = {
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11, "december": 12,
}
_NUMERIC_DATE_RE = re.compile(r"(?:effective|as\s+of)\s*(?:date)?\s*:?\s*(\d{1,2})/(\d{1,2})/(\d{2,4})", re.I)


# --------------------------------------------------------------------------- #
# Result
# --------------------------------------------------------------------------- #


@dataclass
class NyFedResult:
    """Everything Stage 1 needs from the NY Fed PDF.

    Attributes:
        candidates: one :class:`~models.Candidate` per PDF row, unfiltered
            (design.md 4.1 -- see the module docstring).
        effective_date: the list's stated effective date, for the Run Metadata
            sheet (design.md 10.3 / 12.6). ``None`` if the PDF wording changes.
        url: the URL fetched, for provenance.
        notes: human-readable parse diagnostics (method used, rows dropped),
            surfaced on the Run Metadata / Audit sheets.
        available: ``False`` when the PDF could not be fetched or parsed. Like
            NIC, this source is a seed, so a failure degrades the run rather
            than aborting it.
    """

    candidates: list[Candidate] = field(default_factory=list)
    effective_date: date | None = None
    url: str = SLHC_LIST_URL
    notes: str = ""
    available: bool = True

    def __len__(self) -> int:
        return len(self.candidates)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def fetch_slhc_list(fetcher: Fetcher, ttl_days: float = DEFAULT_TTL_DAYS) -> NyFedResult:
    """Fetch and parse the NY Fed S&LHC list (design.md 4.1, Stage 1).

    Args:
        fetcher: the project's only network path (design.md 4.3/8). Fetched with
            ``kind="nyfed"`` so the body lands in ``cache/nyfed/``.
        ttl_days: cache freshness window; 30 days per design.md 8, since the
            list is quarterly.

    Returns:
        An :class:`NyFedResult`. On a fetch or parse failure it returns an empty
        result with ``available=False`` and the reason in ``notes`` -- the NY Fed
        list only seeds candidates (NIC and the EDGAR FTS sweep seed the rest),
        so losing it must not abort the run.

    Every row on the PDF is emitted. No name-based MHC filtering happens here.
    """
    logger.info("fetching NY Fed S&LHC list: %s", SLHC_LIST_URL)
    try:
        result = fetcher.get(SLHC_LIST_URL, kind="nyfed", ttl_days=ttl_days, binary=True)
    except FetchError as exc:
        note = f"NY Fed S&LHC PDF unavailable ({exc}); seeding from NIC/EDGAR only"
        logger.warning("%s", note)
        return NyFedResult(candidates=[], effective_date=None, url=SLHC_LIST_URL, notes=note,
                           available=False)

    logger.debug("NY Fed PDF: %s bytes (from_cache=%s)", len(result.body), result.from_cache)
    try:
        return parse_slhc_pdf(result.body, url=SLHC_LIST_URL)
    except Exception as exc:  # pdfplumber raises a wide variety of errors
        note = f"NY Fed S&LHC PDF could not be parsed ({exc!r}); seeding from NIC/EDGAR only"
        logger.warning("%s", note, exc_info=True)
        return NyFedResult(candidates=[], effective_date=None, url=SLHC_LIST_URL, notes=note,
                           available=False)


def parse_slhc_pdf(pdf_bytes: bytes, url: str = SLHC_LIST_URL) -> NyFedResult:
    """Parse the S&LHC PDF bytes into candidates (design.md 4.1).

    Strategy, in order:

    1. ``page.extract_table()`` on every page. On the current edition this is
       clean: pdfplumber's ruling-line detection returns one cell per column and
       joins a wrapped row's continuation lines inside the cell with ``"\\n"``,
       which removes the whole class of line-joining bugs. Verified against the
       March 31 2026 edition: 143 table rows = 133 data rows + 2 header rows on
       each of the 5 pages.
    2. If that yields implausibly few rows (a future edition drops its ruling
       lines), fall back to :func:`_parse_by_words`, which reconstructs columns
       from word x-coordinates and folds continuation lines into the column they
       physically sit under.

    Column roles are inferred from the data rather than hardcoded to cell
    indices, so an edition that adds or shifts a column still parses.
    """
    import pdfplumber  # lazy: keeps this module importable before deps install

    candidates: list[Candidate] = []
    effective_date: date | None = None
    notes: list[str] = []

    with pdfplumber.open(io.BytesIO(pdf_bytes)) as pdf:
        page_count = len(pdf.pages)
        raw_rows: list[dict[str, Any]] = []
        table_rows: list[Sequence[Any]] = []

        for page_no, page in enumerate(pdf.pages, start=1):
            text = page.extract_text() or ""
            if effective_date is None:
                effective_date = _extract_effective_date(text)
            try:
                table = page.extract_table()
            except Exception as exc:  # a malformed page must not kill the parse
                logger.debug("extract_table failed on page %s: %r", page_no, exc)
                table = None
            if table:
                # design.md 4.1: the header repeats on EVERY page. Filtering runs
                # per page, so page 2..N headers are dropped too.
                table_rows.extend(row for row in table if not _is_header_or_noise(row))

        if table_rows:
            raw_rows = _rows_from_table(table_rows)
            method = "pdfplumber extract_table"
        else:
            raw_rows = []
            method = ""

        if len(raw_rows) < 20:
            logger.info(
                "extract_table produced %d usable rows on %d pages; falling back to "
                "word-position parsing",
                len(raw_rows),
                page_count,
            )
            word_rows = _parse_by_words(pdf)
            if len(word_rows) > len(raw_rows):
                raw_rows = word_rows
                method = "word-position fallback"
                if effective_date is None:
                    joined = "\n".join((p.extract_text() or "") for p in pdf.pages)
                    effective_date = _extract_effective_date(joined)

    for row in raw_rows:
        candidate = _to_candidate(row, url=url, effective_date=effective_date)
        if candidate is not None:
            candidates.append(candidate)

    notes.append(f"parsed {len(candidates)} rows from {page_count} pages via {method}")
    if effective_date is None:
        notes.append("effective date not found in PDF text")
        logger.warning("NY Fed PDF: could not extract an effective date")
    else:
        logger.info(
            "NY Fed S&LHC list: %d rows, effective %s", len(candidates), effective_date.isoformat()
        )
    with_ticker = sum(1 for c in candidates if c.ticker)
    notes.append(f"{with_ticker} rows carry a ticker")
    logger.debug("NY Fed rows with a ticker symbol: %d/%d", with_ticker, len(candidates))

    return NyFedResult(
        candidates=candidates,
        effective_date=effective_date,
        url=url,
        notes="; ".join(notes),
        available=bool(candidates),
    )


# --------------------------------------------------------------------------- #
# Row -> Candidate
# --------------------------------------------------------------------------- #


def _to_candidate(row: dict[str, Any], url: str, effective_date: date | None) -> Candidate | None:
    """Build one seed :class:`~models.Candidate`.

    design.md 4.1: no filtering, no MHC flag. ``raw`` keeps the untouched cells
    so an unmatched seed row can be explained on the Audit sheet (design.md 5).
    """
    name = _clean_text(row.get("name"))
    if not name:
        return None
    institution = _clean_text(row.get("institution"))
    rssd = _clean_text(row.get("rssd")) or None
    ticker = _normalize_ticker(row.get("ticker"))

    ticker_raw = _clean_text(row.get("ticker"))
    raw = {
        "holding_company_name": name,
        "institution_name": institution,
        "ticker_raw": ticker_raw,
        "rssd": rssd,
        "source_url": url,
        "effective_date": effective_date.isoformat() if effective_date else None,
        # design.md 4.1 footnote: the asterisk marks S&LHCs whose banking-related
        # subsidiaries are <15% of consolidated assets (Ameriprise, Schwab,
        # Deere). Recorded for the audit trail, never acted on here.
        "asterisked": name.endswith("*") or ticker_raw.endswith("*"),
    }
    if institution:
        raw["bank_name"] = institution

    return Candidate(
        source="nyfed",
        name=name,
        ticker=ticker,
        cik=None,
        rssd=rssd,
        fdic_cert=None,
        state=None,  # the PDF carries no state column
        raw=raw,
    )


def _normalize_ticker(value: Any) -> str | None:
    """design.md 4.1: the ticker cell is often blank or ``N/A`` -- normalize to None.

    The trailing footnote asterisk (``AMP*``) is stripped; it marks a
    <15%-banking-assets S&LHC, not part of the symbol.
    """
    text = _clean_text(value)
    if not text or text.lower() in _BLANK_TICKERS:
        return None
    text = text.rstrip("*").strip()
    if not text or text.lower() in _BLANK_TICKERS:
        return None
    upper = text.upper()
    if not _TICKER_RE.match(upper):
        logger.debug("NY Fed: ignoring implausible ticker cell %r", value)
        return None
    return upper


def _clean_text(value: Any) -> str:
    """Collapse a wrapped cell (``"Auburn Bancorp,\\nparent of ..."``) into one line.

    This is design.md 4.1's "rows wrap across lines, so join continuation lines"
    requirement: extract_table keeps a wrapped row's continuation inside the same
    cell separated by a newline, so joining happens here rather than by guessing
    which physical line belongs to which record.
    """
    if value is None:
        return ""
    text = str(value).replace("­", "")  # soft hyphen
    text = re.sub(r"-\n(?=[a-z])", "", text)  # rejoin a hyphen-split word
    return " ".join(text.split())


# --------------------------------------------------------------------------- #
# extract_table path
# --------------------------------------------------------------------------- #


def _is_header_or_noise(row: Sequence[Any]) -> bool:
    """True for the repeated column header and for page furniture.

    design.md 4.1: "The header repeats on every page." Both physical header
    lines are matched (``Name of Holding Company ... Ticker ... RSSD`` and its
    ``or Mid-Tier Stock Holding Company ... Symbol`` continuation).
    """
    joined = " ".join(str(c) for c in row if c).lower()
    joined = " ".join(joined.split())
    if not joined:
        return True
    if any(fragment in joined for fragment in _NOISE_FRAGMENTS):
        return True
    return any(fragment in joined for fragment in _HEADER_FRAGMENTS)


def _rows_from_table(rows: Iterable[Sequence[Any]]) -> list[dict[str, Any]]:
    """Map raw table cells onto ``name`` / ``institution`` / ``ticker`` / ``rssd``.

    Column *indices* are inferred from the whole document instead of hardcoded,
    because pdfplumber's cell grid depends on the PDF's ruling lines and a future
    edition may produce a different width. On the March 31 2026 edition every row
    is 8 cells wide with content only at indices 0 (name), 3 (institution),
    4 (ticker, often empty) and 7 (RSSD).
    """
    rows = [r for r in rows if any(c is not None and str(c).strip() for c in r)]
    if not rows:
        return []

    digit_counts: Counter[int] = Counter()
    value_counts: Counter[int] = Counter()
    ticker_counts: Counter[int] = Counter()
    for row in rows:
        for idx, cell in enumerate(row):
            text = _clean_text(cell)
            if not text:
                continue
            value_counts[idx] += 1
            if _RSSD_RE.match(text):
                digit_counts[idx] += 1
            if _TICKER_RE.match(text.upper()) and not _RSSD_RE.match(text):
                ticker_counts[idx] += 1

    if not digit_counts:
        logger.debug("no RSSD-looking column found in table output")
        return []
    rssd_idx = digit_counts.most_common(1)[0][0]

    remaining = [i for i in sorted(value_counts) if i != rssd_idx]
    if not remaining:
        return []
    name_idx = remaining[0]

    # The ticker column is the one (other than name/RSSD) where nearly every
    # value looks like a symbol; the institution column is the widest remainder.
    ticker_idx: int | None = None
    best_ratio = 0.0
    for idx in remaining[1:]:
        ratio = ticker_counts[idx] / max(1, value_counts[idx])
        if ratio >= 0.8 and ratio > best_ratio:
            ticker_idx, best_ratio = idx, ratio
    institution_idx: int | None = None
    for idx in remaining[1:]:
        if idx == ticker_idx:
            continue
        if institution_idx is None or value_counts[idx] > value_counts[institution_idx]:
            institution_idx = idx

    logger.debug(
        "NY Fed column map: name=%s institution=%s ticker=%s rssd=%s",
        name_idx, institution_idx, ticker_idx, rssd_idx,
    )

    out: list[dict[str, Any]] = []
    for row in rows:
        def cell(idx: int | None) -> str:
            if idx is None or idx >= len(row):
                return ""
            return _clean_text(row[idx])

        rssd = cell(rssd_idx)
        if rssd and not _RSSD_RE.match(rssd):
            rssd = ""
        record = {
            "name": cell(name_idx),
            "institution": cell(institution_idx),
            "ticker": cell(ticker_idx),
            "rssd": rssd,
        }
        if not record["name"]:
            logger.debug("NY Fed: dropping table row with no holding-company name: %r", row)
            continue
        if not record["rssd"]:
            # Keep it: design.md 5 says log unmatched seed rows rather than
            # dropping them silently. A missing RSSD only costs Stage 3 a bridge.
            logger.debug("NY Fed: row without an RSSD: %s", record["name"])
        out.append(record)
    return out


# --------------------------------------------------------------------------- #
# Word-position fallback
# --------------------------------------------------------------------------- #

#: Horizontal gap (points) that separates two columns. Within a name, word gaps
#: run ~3-6pt; the narrowest inter-column gap on the current edition is ~18pt.
_COLUMN_GAP_PT = 12.0


def _parse_by_words(pdf: Any) -> list[dict[str, Any]]:
    """Reconstruct rows from word x-coordinates when ``extract_table`` fails.

    design.md 4.1's "rows wrap across lines, so join continuation lines before
    splitting on whitespace-runs" is handled physically rather than textually: a
    line containing an RSSD starts a new record, and every following line without
    one is a continuation whose text is appended to whichever column its words
    sit under (the wrap may belong to the holding-company name *or* to the
    institution name -- e.g. "Home Federal Savings & Loan / Association of Grand
    Island" -- so a text-only join would attach it to the wrong field).
    """
    records: list[dict[str, Any]] = []
    for page in pdf.pages:
        try:
            words = page.extract_words(use_text_flow=False, keep_blank_chars=False)
        except Exception as exc:
            logger.debug("extract_words failed: %r", exc)
            continue

        lines: dict[int, list[dict]] = {}
        for word in words:
            key = int(round(float(word["top"]) / 3.0))
            lines.setdefault(key, []).append(word)

        current: dict[str, Any] | None = None
        anchors: list[tuple[float, str]] = []
        for key in sorted(lines):
            line_words = sorted(lines[key], key=lambda w: float(w["x0"]))
            text = " ".join(str(w["text"]) for w in line_words)
            if _is_header_or_noise([text]):
                continue
            groups = _group_words(line_words)
            if not groups:
                continue
            last_text = groups[-1][2]
            if _RSSD_RE.match(last_text):
                current = _record_from_groups(groups)
                if current is None:
                    continue
                anchors = [(x0, field_) for x0, field_ in current.pop("_anchors")]
                records.append(current)
            elif current is not None and anchors:
                # continuation: attach each group to the nearest column anchor
                for x0, _x1, group_text in groups:
                    field_ = min(anchors, key=lambda a: abs(a[0] - x0))[1]
                    current[field_] = f"{current[field_]} {group_text}".strip()
    return records


def _group_words(line_words: Sequence[dict]) -> list[tuple[float, float, str]]:
    """Split one physical line into column groups on horizontal gaps."""
    groups: list[tuple[float, float, str]] = []
    start_x: float | None = None
    prev_x1: float | None = None
    parts: list[str] = []
    for word in line_words:
        x0, x1 = float(word["x0"]), float(word["x1"])
        if prev_x1 is not None and (x0 - prev_x1) > _COLUMN_GAP_PT:
            groups.append((start_x or x0, prev_x1, " ".join(parts)))
            parts = []
            start_x = x0
        if start_x is None:
            start_x = x0
        parts.append(str(word["text"]))
        prev_x1 = x1
    if parts and start_x is not None and prev_x1 is not None:
        groups.append((start_x, prev_x1, " ".join(parts)))
    return groups


def _record_from_groups(groups: Sequence[tuple[float, float, str]]) -> dict[str, Any] | None:
    """Turn one anchor line's column groups into a record + its column anchors."""
    *left, rssd_group = groups
    if not left:
        return None
    name_x, _, name = left[0]
    institution = ""
    institution_x = name_x
    ticker = ""
    if len(left) >= 2:
        institution_x, _, institution = left[1]
    if len(left) >= 3:
        # Anything past name/institution that looks like a symbol is the ticker;
        # otherwise it is more institution text that a wide gap split apart.
        tail = left[2:]
        for _x0, _x1, text in tail:
            if _TICKER_RE.match(text.upper()):
                ticker = text
            else:
                institution = f"{institution} {text}".strip()
    record: dict[str, Any] = {
        "name": name,
        "institution": institution,
        "ticker": ticker,
        "rssd": rssd_group[2],
        "_anchors": [(name_x, "name"), (institution_x, "institution")],
    }
    return record


# --------------------------------------------------------------------------- #
# Effective date (design.md 10.3 / 12.6)
# --------------------------------------------------------------------------- #


def _extract_effective_date(text: str) -> date | None:
    """Pull the list's effective date out of the PDF text.

    The current edition prints ``Effective March 31, 2026`` on every page;
    design.md 4.1 quotes an earlier edition's ``as of December 31, 2025``
    wording. Both forms, plus a numeric ``3/31/2026``, are recognized.
    """
    if not text:
        return None
    for pattern in _EFFECTIVE_DATE_RES:
        match = pattern.search(text)
        if match:
            month = _MONTH_NUMBER.get(match.group(1).lower())
            if not month:
                continue
            try:
                return date(int(match.group(3)), month, int(match.group(2)))
            except ValueError:
                logger.debug("implausible effective date in PDF: %r", match.group(0))
    match = _NUMERIC_DATE_RE.search(text)
    if match:
        month, day, year = (int(g) for g in match.groups())
        if year < 100:
            year += 2000
        try:
            return date(year, month, day)
        except ValueError:
            logger.debug("implausible numeric effective date: %r", match.group(0))
    return None
