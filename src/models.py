"""Frozen data contracts for the MHC screener.

Every other module in this project (sources/, classify.py, status.py, output.py,
main.py) codes against the names in this file. Field names and, for :class:`Row`,
field *order* are part of the public contract -- see design.md 10.1, whose column
order is reproduced verbatim by :data:`ROW_COLUMNS`.

Key invariant (design.md 10.3): ``mhc_ownership_pct`` is ALWAYS a fraction.
Store ``0.634`` for 63.4%. Use :func:`to_fraction` on anything scraped.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field, fields
from datetime import date, datetime, timezone
from enum import Enum
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "Status",
    "Confidence",
    "Candidate",
    "Row",
    "AuditRow",
    "ClassifyResult",
    "StatusResult",
    "RunMetadata",
    "ROW_COLUMNS",
    "AUDIT_COLUMNS",
    "STATUS_SORT_RANK",
    "to_fraction",
    "row_sort_key",
    "utcnow",
]


def utcnow() -> datetime:
    """Timezone-aware 'now'. Used as the default for ``last_verified``."""
    return datetime.now(timezone.utc)


# --------------------------------------------------------------------------- #
# Enums
# --------------------------------------------------------------------------- #


class Status(str, Enum):
    """Second-step state machine (design.md 7).

    ``CONVERTED`` rows are dropped from the primary sheet and land on the audit
    sheet instead; they still exist as a status so status.py can report *why* a
    candidate left the universe.
    """

    ANNOUNCED = "ANNOUNCED"
    IN_OFFERING = "IN_OFFERING"
    MHC_ACTIVE = "MHC_ACTIVE"
    CONVERTED = "CONVERTED"


class Confidence(str, Enum):
    """design.md 6 / 10.1: HIGH = 3 checks agreed, MEDIUM = 2, LOW = 1 (audit only)."""

    HIGH = "HIGH"
    MEDIUM = "MEDIUM"
    LOW = "LOW"


# --------------------------------------------------------------------------- #
# Percentage normalization
# --------------------------------------------------------------------------- #

_NUMERIC_RE = re.compile(r"[-+]?\d*\.?\d+")


def to_fraction(pct: float | str | None) -> float | None:
    """Normalize a percentage-ish value to a FRACTION.

    design.md 10.3: ``mhc_ownership_pct`` is stored as ``0.634``, never ``63.4``.
    Excel applies the ``0.0%`` number format on top of the fraction.

    Accepts ``"63.4%"``, ``"63.4"``, ``" ~63.4 % "``, ``"approximately 63.4%"``,
    ``63.4``, and ``0.634`` -- all become ``0.634``. Thousands separators are
    stripped before parsing, and the first numeric token in the string wins.

    Rule: any value greater than 1.5 is treated as already-in-percent and divided
    by 100. 1.5 is the cutoff rather than 1.0 because a fraction above 1.0 is
    never legitimate here (an MHC cannot own more than 100%), while a stray
    ``"1.2%"`` should not be mistaken for 120%.

    Returns ``None`` for ``None``, empty/unparseable text, NaN, or a negative
    value. Never raises.
    """
    if pct is None:
        return None

    value: float
    if isinstance(pct, bool):  # bool is an int subclass; refuse it explicitly
        return None
    elif isinstance(pct, (int, float)):
        value = float(pct)
    else:
        text = str(pct).strip().replace(",", "")
        if not text:
            return None
        match = _NUMERIC_RE.search(text)
        if match is None:
            logger.debug("to_fraction: unparseable value %r", pct)
            return None
        try:
            value = float(match.group(0))
        except ValueError:  # pragma: no cover - regex guarantees a float literal
            return None

    if value != value or value in (float("inf"), float("-inf")):  # NaN / inf
        return None
    if value < 0:
        logger.debug("to_fraction: negative ownership %r rejected", pct)
        return None
    if value > 1.5:
        value = value / 100.0
    return value


# --------------------------------------------------------------------------- #
# Candidate (pipeline stages 1-3)
# --------------------------------------------------------------------------- #


@dataclass
class Candidate:
    """A possible universe member emitted by a source module (design.md 5, stages 1-3).

    ``source`` is the provenance tag: ``"nyfed"``, ``"nic"``, ``"edgar_fts"`` or
    ``"seed"``. ``raw`` carries the untouched upstream record so the audit sheet
    can explain an unmatched seed row instead of dropping it silently.
    """

    source: str
    name: str
    ticker: str | None = None
    cik: str | None = None
    rssd: str | None = None
    fdic_cert: str | None = None
    state: str | None = None
    raw: dict = field(default_factory=dict)


# --------------------------------------------------------------------------- #
# Row / AuditRow (design.md 10.1)
# --------------------------------------------------------------------------- #


@dataclass
class Row:
    """One line of the ``MHC Universe`` sheet.

    FIELD ORDER IS THE COLUMN ORDER of design.md 10.1 and must not be changed;
    :data:`ROW_COLUMNS` is derived from it so output.py cannot drift from the spec.

    ``mhc_ownership_pct`` is a FRACTION (``0.634`` == 63.4%). A value like ``63.4``
    is a bug -- pass scraped text through :func:`to_fraction` before assigning.

    Every field has a default so a row can be built incrementally as the pipeline
    enriches it (classify -> status -> FDIC enrichment).
    """

    ticker: str = ""
    company_name: str = ""
    bank_name: str = ""
    mhc_name: str = ""
    status: Status = Status.MHC_ACTIVE
    status_date: date | None = None
    mhc_ownership_pct: float | None = None
    state: str = ""
    exchange: str = ""
    total_assets_usd: int | None = None
    first_step_year: int | None = None
    cik: str = ""
    successor_cik: str | None = None
    rssd: str = ""
    fdic_cert: str = ""
    checks_passed: str = ""
    confidence: Confidence = Confidence.LOW
    latest_10k_url: str = ""
    status_source_url: str = ""
    last_verified: datetime = field(default_factory=utcnow)


@dataclass
class AuditRow:
    """One line of the ``Audit`` sheet (design.md 10.3, sheet 2).

    Same columns as :class:`Row`, but every value is best-effort -- audit rows
    exist precisely because the pipeline could not populate them fully (unmatched
    seed rows, LOW confidence, completed second steps, non-stock MHCs). The extra
    ``exclusion_reason`` column is the last column and explains the drop.
    """

    ticker: str | None = ""
    company_name: str | None = ""
    bank_name: str | None = ""
    mhc_name: str | None = ""
    status: Status | None = None
    status_date: date | None = None
    mhc_ownership_pct: float | None = None
    state: str | None = ""
    exchange: str | None = ""
    total_assets_usd: int | None = None
    first_step_year: int | None = None
    cik: str | None = ""
    successor_cik: str | None = None
    rssd: str | None = ""
    fdic_cert: str | None = ""
    checks_passed: str | None = ""
    confidence: Confidence | None = None
    latest_10k_url: str | None = ""
    status_source_url: str | None = ""
    last_verified: datetime | None = None
    exclusion_reason: str = ""


#: design.md 10.1 column names, in order, derived from :class:`Row`.
ROW_COLUMNS: list[str] = [f.name for f in fields(Row)]

#: Audit sheet column names: the Row columns plus ``exclusion_reason``.
AUDIT_COLUMNS: list[str] = [f.name for f in fields(AuditRow)]

# Sanity: AuditRow must be Row's columns plus exactly one extra, in the same order.
assert AUDIT_COLUMNS[: len(ROW_COLUMNS)] == ROW_COLUMNS
assert AUDIT_COLUMNS[len(ROW_COLUMNS) :] == ["exclusion_reason"]


#: Sort precedence for design.md 10.1: "ANNOUNCED and IN_OFFERING first, since
#: those are the actionable ones", then MHC_ACTIVE. CONVERTED sorts last; it is
#: never on the primary sheet, but audit output benefits from a total order.
STATUS_SORT_RANK: dict[Status, int] = {
    Status.ANNOUNCED: 0,
    Status.IN_OFFERING: 1,
    Status.MHC_ACTIVE: 2,
    Status.CONVERTED: 3,
}


def row_sort_key(row: Any) -> tuple:
    """Sort key implementing design.md 10.1's ordering.

    Sort ascending with this key (``sorted(rows, key=row_sort_key)``):

    1. status bucket -- ANNOUNCED, then IN_OFFERING, then MHC_ACTIVE, then CONVERTED;
    2. ``mhc_ownership_pct`` DESCENDING, with ``None`` sorted last within a bucket;
    3. ticker then company_name as a stable, deterministic tiebreak.

    Works on :class:`Row` and :class:`AuditRow` (and anything with those
    attributes); a missing or unknown status sorts into the last bucket.
    """
    status = getattr(row, "status", None)
    rank = STATUS_SORT_RANK.get(status, len(STATUS_SORT_RANK))

    pct = getattr(row, "mhc_ownership_pct", None)
    if pct is None:
        pct_missing, pct_desc = 1, 0.0
    else:
        pct_missing, pct_desc = 0, -float(pct)

    ticker = (getattr(row, "ticker", None) or "").upper()
    name = (getattr(row, "company_name", None) or "").upper()
    return (rank, pct_missing, pct_desc, ticker, name)


# --------------------------------------------------------------------------- #
# Stage results (classify.py / status.py)
# --------------------------------------------------------------------------- #


@dataclass
class ClassifyResult:
    """Output of Stage 4 (design.md 6).

    ``checks_passed`` is the comma-joined set of checks that fired, e.g. ``"A,B"``
    (A = 10-K boilerplate, B = DEF 14A ownership table, C = Forms 3/4). At least
    two must agree before ``is_mhc`` is True; ``confidence`` is HIGH/MEDIUM/LOW
    for 3/2/1 checks.

    ``mhc_ownership_pct`` is a FRACTION -- see :func:`to_fraction`.
    ``evidence_urls`` maps a check letter or label to the URL that supports it,
    e.g. ``{"A": "<10-K url>", "B": "<DEF 14A url>"}``.
    """

    is_mhc: bool
    checks_passed: str
    confidence: Confidence
    mhc_ownership_pct: float | None
    mhc_name: str
    first_step_year: int | None
    evidence_urls: dict[str, str]
    notes: str = ""


@dataclass
class StatusResult:
    """Output of Stage 5 (design.md 7).

    ``status_source_url`` and ``status_date`` must be populated for every
    non-``MHC_ACTIVE`` status. ``successor_cik`` is the newly formed registrant's
    CIK once a second step is in flight (design.md 7: new CIK, often same ticker).
    """

    status: Status
    status_date: date | None
    status_source_url: str
    successor_cik: str | None
    notes: str = ""


# --------------------------------------------------------------------------- #
# Run metadata (design.md 10.3, sheet 3)
# --------------------------------------------------------------------------- #


@dataclass
class RunMetadata:
    """Backs the ``Run Metadata`` XLSX sheet (design.md 10.3) and acceptance
    criterion 12.6: "records the vintage of every upstream source, so a stale
    result is diagnosable".

    ``source_urls`` maps url -> ISO-8601 fetched_at string; feed it from
    ``Fetcher.log`` (see http_client.py).
    """

    run_started_at: datetime = field(default_factory=utcnow)
    run_finished_at: datetime | None = None
    source_urls: dict[str, str] = field(default_factory=dict)
    nyfed_effective_date: date | None = None
    nic_vintage: str | None = None
    appraisal_url: str | None = None
    appraisal_date: date | None = None
    appraisal_names: list[str] = field(default_factory=list)
    counts_by_status: dict = field(default_factory=dict)
    config_used: dict = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)

    def record_source(self, url: str, fetched_at: datetime | str) -> None:
        """Record (or refresh) the fetch timestamp for an upstream URL."""
        stamp = fetched_at.isoformat() if isinstance(fetched_at, datetime) else str(fetched_at)
        self.source_urls[url] = stamp

    def record_fetch_log(self, log: list[dict]) -> None:
        """Bulk-load from ``Fetcher.log`` entries (``url``/``fetched_at`` keys)."""
        for entry in log:
            url = entry.get("url")
            if url:
                self.record_source(url, entry.get("fetched_at") or "")

    def add_warning(self, message: str) -> None:
        """Append a warning; these render as rows on the Run Metadata sheet."""
        logger.warning("run warning: %s", message)
        self.warnings.append(message)
