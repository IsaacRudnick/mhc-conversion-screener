"""SEC EDGAR access: ticker map, submissions, filing documents, full-text search.

This is the ground-truth source (design.md 4.3). Everything the pipeline decides
in Stage 4 (classification) and Stage 5 (status) is read through here:

* **Stage 2 -- broaden** (design.md 5): :func:`sweep_mhc_candidates` full-text
  searches the MHC boilerplate of design.md 6/13 and returns candidate CIKs.
* **Stage 3 -- map** (design.md 5): :func:`load_ticker_map`, :func:`former_names`
  and :func:`exchange_of` supply the ticker/CIK/former-name material that entity
  linking runs on.
* **Stage 4/5** (design.md 6, 7): :func:`latest_filing`, :func:`filings_of_form`,
  :func:`filing_text` and :func:`filing_exhibits` hand classify.py / status.py the
  10-K, DEF 14A, Forms 3/4, 8-K and S-1 material they regex over.
* **Stage 7 -- audit** (design.md 4.5): :func:`latest_appraisal` locates the newest
  RP Financial EX-99.3 appraisal and parses its publicly-traded-MHC roster.

Rules this module obeys:

* Every public function takes ``fetcher`` first. No module-level network calls and
  no global client -- :class:`~http_client.Fetcher` is the single network path
  (design.md 12.7: the User-Agent and the 10 req/sec ceiling live there).
* CIKs are zero-padded to 10 characters for ``data.sec.gov/submissions``, but the
  **integer** form is used in ``/Archives/edgar/data/`` paths. Getting that
  backwards 404s.
* Ordinary upstream failure is a warning, not an exception: the sweep and the
  appraisal locator catch :class:`~http_client.FetchError`, log, and return
  partial results (design.md 4.5: an audit failure "must degrade to a warning,
  never abort"). Only :func:`load_ticker_map` hard-fails, because without the
  ticker map the negative filter of design.md 6 ("no traded ticker -> drop")
  cannot run at all.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any, Iterable, Sequence
from urllib.parse import urlencode

from http_client import FetchError, Fetcher
from models import Candidate

logger = logging.getLogger(__name__)

__all__ = [
    "Filing",
    "FtsHit",
    "Appraisal",
    "TickerMap",
    "EdgarClient",
    "COMPANY_TICKERS_URL",
    "FTS_URL",
    "SWEEP_QUERIES",
    "load_ticker_map",
    "cik_for_ticker",
    "ticker_for_cik",
    "submissions",
    "latest_filing",
    "filings_of_form",
    "former_names",
    "exchange_of",
    "tickers_of",
    "company_name_of",
    "filing_text",
    "filing_exhibits",
    "fts_search",
    "sweep_mhc_candidates",
    "latest_appraisal",
    "pad_cik",
    "html_to_text",
]

# --------------------------------------------------------------------------- #
# Endpoints (design.md 4.3)
# --------------------------------------------------------------------------- #

COMPANY_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik10}.json"
SUBMISSIONS_FILE_URL = "https://data.sec.gov/submissions/{name}"
ARCHIVES_ROOT = "https://www.sec.gov/Archives/edgar/data"
FTS_URL = "https://efts.sec.gov/LATEST/search-index"

#: design.md 8: the NY Fed PDF and NIC bulk get 30 days; EDGAR reference data that
#: changes daily gets its own short TTL, independent of the filing-document TTL
#: the user chose in the startup interview (design.md 3 question 3).
TICKER_MAP_TTL_DAYS = 7.0
SUBMISSIONS_TTL_DAYS = 1.0
FTS_TTL_DAYS = 1.0

#: EDGAR full-text search paginates with ``from`` up to 10,000 hits (design.md 4.3).
FTS_MAX_FROM = 10000
#: Observed page size of the ``search-index`` endpoint. Pagination advances by the
#: number of hits actually returned, so a server-side change to this is harmless.
FTS_PAGE_SIZE = 100

_CIK_DIGITS_RE = re.compile(r"\d+")
#: ``display_names`` looks like ``"Columbia Financial, Inc.  (CLBK)  (CIK 0001723596)"``.
#: The ticker group is present only sometimes, so both groups are optional.
_DISPLAY_NAME_RE = re.compile(
    r"^(?P<name>.*?)\s*(?:\(\s*(?P<tickers>[A-Z0-9.\-]{1,10}(?:\s*,\s*[A-Z0-9.\-]{1,10})*)\s*\))?"
    r"\s*\(\s*CIK\s*(?P<cik>\d+)\s*\)\s*$"
)


def pad_cik(cik: Any) -> str:
    """Zero-pad a CIK to the 10 characters ``data.sec.gov/submissions`` needs.

    design.md 4.3: ``https://data.sec.gov/submissions/CIK##########.json``.
    Accepts ``1381668``, ``"1381668"``, ``"CIK0001381668"`` or ``"0001381668"``.
    Returns ``""`` when no digits are present rather than raising, so a malformed
    seed row degrades to "unmatched" instead of killing the run.
    """
    if cik is None:
        return ""
    if isinstance(cik, int):
        return f"{cik:010d}"
    match = _CIK_DIGITS_RE.search(str(cik))
    if not match:
        logger.debug("pad_cik: no digits in %r", cik)
        return ""
    return match.group(0).lstrip("0").zfill(10)[-10:] if match.group(0) else ""


def _cik_int(cik: Any) -> str:
    """Integer (unpadded) CIK for ``/Archives/edgar/data/{cik}/`` paths.

    design.md 4.3 uses the padded form for ``submissions`` and the int form for
    Archives; mixing them up 404s.
    """
    padded = pad_cik(cik)
    return str(int(padded)) if padded else ""


def _parse_date(value: Any) -> date | None:
    """``YYYY-MM-DD`` -> :class:`datetime.date`; anything else -> ``None``."""
    if isinstance(value, date):
        return value
    text = str(value or "").strip()[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        logger.debug("unparseable filing date %r", value)
        return None


def _as_date_str(value: date | str | None) -> str | None:
    if value is None:
        return None
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    return text or None


# --------------------------------------------------------------------------- #
# Filing
# --------------------------------------------------------------------------- #


@dataclass
class Filing:
    """One row of a ``submissions`` filing block.

    ``url`` is the primary document, built per design.md 4.3 as
    ``https://www.sec.gov/Archives/edgar/data/{cik_int}/{accession_no_dashes}/{primary_document}``
    -- note the **integer** CIK in the path even though ``cik`` here is padded.

    ``items`` is EDGAR's comma-joined 8-K item list (e.g. ``"8.01,9.01"``), which
    design.md 7 keys the ANNOUNCED transition on.
    """

    form: str
    accession: str
    filing_date: date | None
    primary_document: str
    items: str
    cik: str
    report_date: date | None = None
    primary_doc_description: str = ""

    @property
    def accession_nodash(self) -> str:
        """Accession number without dashes -- the Archives directory name."""
        return self.accession.replace("-", "")

    @property
    def cik_int(self) -> str:
        """Unpadded CIK, as used in Archives paths (design.md 4.3)."""
        return _cik_int(self.cik)

    @property
    def dir_url(self) -> str:
        """Archives directory holding every document of this filing."""
        return f"{ARCHIVES_ROOT}/{self.cik_int}/{self.accession_nodash}"

    @property
    def url(self) -> str:
        """Primary document URL (design.md 10.1 ``latest_10k_url``).

        Falls back to the complete submission text file when EDGAR did not record
        a primary document, so acceptance criterion 12.3 ("every row carries a
        working ``latest_10k_url``") still holds for old filings.
        """
        if self.primary_document:
            return f"{self.dir_url}/{self.primary_document}"
        return f"{self.dir_url}/{self.accession}.txt"

    @property
    def index_url(self) -> str:
        """Human-readable filing index page."""
        return f"{self.dir_url}/{self.accession}-index.htm"

    @property
    def index_json_url(self) -> str:
        """Machine-readable directory listing (see :func:`filing_exhibits`)."""
        return f"{self.dir_url}/index.json"

    @property
    def header_url(self) -> str:
        """SGML header page carrying every document's TYPE/DESCRIPTION."""
        return f"{self.dir_url}/{self.accession}-index-headers.html"

    def to_dict(self) -> dict:
        """JSON-safe view, for the parsed cache and the audit sheet."""
        return {
            "form": self.form,
            "accession": self.accession,
            "filing_date": self.filing_date.isoformat() if self.filing_date else None,
            "primary_document": self.primary_document,
            "items": self.items,
            "cik": self.cik,
            "url": self.url,
            "index_url": self.index_url,
        }


# --------------------------------------------------------------------------- #
# Ticker / CIK map (design.md 4.3)
# --------------------------------------------------------------------------- #


class TickerMap(dict):
    """Two-way ticker/CIK lookup built from ``company_tickers.json``.

    The mapping is flat and keyed both ways, which is unambiguous because CIK keys
    are 10 digits and tickers are alphanumeric symbols::

        tmap["TFSL"]         -> "0001381668"
        tmap["0001381668"]   -> {"ticker": "TFSL", "title": "TFS Financial CORP", ...}

    The same data is also available as the :attr:`by_ticker` / :attr:`by_cik`
    sub-dicts for callers that prefer an explicit direction. A CIK record's
    ``tickers`` key lists every symbol EDGAR maps to that CIK (a handful of filers
    have more than one).

    Membership is the design.md 6 negative filter "no traded ticker -> drop": a
    CIK absent from this map has no symbol in EDGAR's ticker file, which is how
    non-stock MHCs (Dollar Mutual Bancorp, Hometown Financial Group MHC) are
    excluded.
    """

    def __init__(self, by_cik: dict, by_ticker: dict) -> None:
        super().__init__()
        self.by_cik: dict[str, dict] = by_cik
        self.by_ticker: dict[str, str] = by_ticker
        self.update(by_cik)
        self.update(by_ticker)


def load_ticker_map(fetcher: Fetcher, *, ttl_days: float = TICKER_MAP_TTL_DAYS) -> TickerMap:
    """Load ``company_tickers.json`` (design.md 4.3) as a two-way lookup.

    Args:
        fetcher: the shared :class:`~http_client.Fetcher`.
        ttl_days: cache window; the file changes slowly, so ~7 days.

    Returns:
        A :class:`TickerMap`.

    Raises:
        FetchError: this is the one hard failure in the module. Without the ticker
            map the design.md 6 negative filter "no traded ticker -> drop" cannot
            run, and shipping the list without it would readmit every non-stock
            MHC. Every other helper here degrades to a warning instead.
    """
    payload = fetcher.get_json(COMPANY_TICKERS_URL, kind="edgar", ttl_days=ttl_days)

    records: Iterable[Any]
    if isinstance(payload, dict):
        # Normal shape: {"0": {"cik_str": 1045810, "ticker": "NVDA", "title": ...}, ...}
        records = payload.values()
    elif isinstance(payload, list):
        records = payload
    else:
        raise FetchError(
            f"unexpected company_tickers.json shape {type(payload).__name__}",
            url=COMPANY_TICKERS_URL,
        )

    by_cik: dict[str, dict] = {}
    by_ticker: dict[str, str] = {}
    for record in records:
        if not isinstance(record, dict):
            continue
        cik10 = pad_cik(record.get("cik_str") or record.get("cik"))
        ticker = str(record.get("ticker") or "").strip().upper()
        title = str(record.get("title") or "").strip()
        if not cik10 or not ticker:
            continue
        entry = by_cik.setdefault(cik10, {"cik": cik10, "ticker": ticker, "title": title, "tickers": []})
        if ticker not in entry["tickers"]:
            entry["tickers"].append(ticker)
        if not entry.get("title"):
            entry["title"] = title
        by_ticker.setdefault(ticker, cik10)

    if not by_ticker:
        raise FetchError("company_tickers.json contained no usable rows", url=COMPANY_TICKERS_URL)

    logger.info("ticker map: %d CIKs / %d tickers", len(by_cik), len(by_ticker))
    return TickerMap(by_cik, by_ticker)


def cik_for_ticker(ticker_map: TickerMap | dict, ticker: str) -> str | None:
    """Padded CIK for ``ticker``, or ``None``."""
    if not ticker:
        return None
    by_ticker = getattr(ticker_map, "by_ticker", ticker_map)
    value = by_ticker.get(str(ticker).strip().upper())
    return value if isinstance(value, str) else None


def ticker_for_cik(ticker_map: TickerMap | dict, cik: Any) -> str | None:
    """Primary ticker for ``cik``, or ``None`` when the filer has no symbol.

    ``None`` here is exactly the design.md 6 "no traded ticker -> drop" condition.
    """
    by_cik = getattr(ticker_map, "by_cik", ticker_map)
    record = by_cik.get(pad_cik(cik))
    return record.get("ticker") if isinstance(record, dict) else None


# --------------------------------------------------------------------------- #
# Submissions (design.md 4.3)
# --------------------------------------------------------------------------- #

#: Key under which merged spill pages are recorded inside a submissions dict, so
#: the extra files are fetched at most once per run.
_SPILL_KEY = "_mhc_spill_loaded"


def submissions(fetcher: Fetcher, cik: Any, *, ttl_days: float = SUBMISSIONS_TTL_DAYS) -> dict:
    """Fetch ``https://data.sec.gov/submissions/CIK##########.json`` (design.md 4.3).

    ``cik`` is zero-padded to 10 characters here; the Archives URLs built from the
    result use the integer form instead.

    The returned dict caps ``filings.recent`` at ~1,000 filings and spills the rest
    into ``filings.files[]``. :func:`latest_filing` / :func:`filings_of_form` load
    those extra pages on demand when a ``fetcher`` is passed.

    Raises:
        FetchError: on an unobtainable or non-JSON response. Callers sweeping many
            CIKs should catch this per filer -- one bad filer must not kill a run.
    """
    cik10 = pad_cik(cik)
    if not cik10:
        raise FetchError(f"not a CIK: {cik!r}")
    url = SUBMISSIONS_URL.format(cik10=cik10)
    payload = fetcher.get_json(url, kind="edgar", ttl_days=ttl_days)
    if not isinstance(payload, dict):
        raise FetchError(f"unexpected submissions shape for CIK {cik10}", url=url)
    return payload


def company_name_of(submissions_json: dict) -> str:
    """Current EDGAR ``companyName`` for the filer (design.md 5, stage 3)."""
    return str((submissions_json or {}).get("name") or "").strip()


def former_names(submissions_json: dict) -> list[str]:
    """Former EDGAR names, newest first (design.md 5, stage 3).

    Stage 3 confirms an RSSD<->CIK match "via the bank subsidiary name appearing in
    EDGAR's ``submissions`` ``companyName``/former names", and design.md 7's
    second-step successors routinely file under a renamed entity, so the history
    matters as much as the current name.
    """
    entries = (submissions_json or {}).get("formerNames") or []
    names: list[str] = []
    for entry in entries:
        if isinstance(entry, dict):
            name = str(entry.get("name") or "").strip()
        else:
            name = str(entry or "").strip()
        if name and name not in names:
            names.append(name)
    names.reverse()  # EDGAR lists oldest first; callers want the recent one first
    return names


def tickers_of(submissions_json: dict) -> list[str]:
    """Ticker symbols from the ``tickers`` array (may be empty)."""
    return [
        str(t).strip().upper()
        for t in ((submissions_json or {}).get("tickers") or [])
        if str(t or "").strip()
    ]


def exchange_of(submissions_json: dict, ticker: str | None = None) -> str:
    """Listing venue from the ``exchanges`` array, e.g. ``"Nasdaq"`` / ``"OTC"``.

    Feeds design.md 6's negative filter "if ``include_otc`` is false, drop rows
    whose exchange is not Nasdaq/NYSE/NYSE American" (design.md 3 question 5).

    ``exchanges`` is positionally aligned with ``tickers``; pass ``ticker`` to pick
    the venue for a specific symbol. Returns ``""`` when EDGAR records none, which
    design.md 13 warns is normal for filers that dropped to OTC while still filing
    10-Ks -- treat an empty string as unknown, not as "not listed".
    """
    exchanges = [
        str(x).strip() for x in ((submissions_json or {}).get("exchanges") or []) if str(x or "").strip()
    ]
    if not exchanges:
        return ""
    if ticker:
        symbols = tickers_of(submissions_json)
        wanted = str(ticker).strip().upper()
        if wanted in symbols:
            index = symbols.index(wanted)
            if index < len(exchanges):
                return exchanges[index]
    return exchanges[0]


def _iter_block(block: Any, cik10: str) -> list[Filing]:
    """Turn one column-oriented filings block into :class:`Filing` rows."""
    if not isinstance(block, dict):
        return []
    forms = block.get("form") or []
    accessions = block.get("accessionNumber") or []
    dates = block.get("filingDate") or []
    documents = block.get("primaryDocument") or []
    items = block.get("items") or []
    report_dates = block.get("reportDate") or []
    descriptions = block.get("primaryDocDescription") or []

    count = min(len(forms), len(accessions), len(dates))
    out: list[Filing] = []
    for i in range(count):
        out.append(
            Filing(
                form=str(forms[i] or "").strip(),
                accession=str(accessions[i] or "").strip(),
                filing_date=_parse_date(dates[i]),
                primary_document=str(documents[i] or "").strip() if i < len(documents) else "",
                items=str(items[i] or "").strip() if i < len(items) else "",
                cik=cik10,
                report_date=_parse_date(report_dates[i]) if i < len(report_dates) else None,
                primary_doc_description=(
                    str(descriptions[i] or "").strip() if i < len(descriptions) else ""
                ),
            )
        )
    return out


def _recent_filings(submissions_json: dict) -> list[Filing]:
    cik10 = pad_cik(submissions_json.get("cik"))
    filings = (submissions_json or {}).get("filings") or {}
    rows = _iter_block(filings.get("recent"), cik10)
    rows.extend(submissions_json.get(_SPILL_KEY, {}).get("rows", []))
    return rows


def _load_spill(fetcher: Fetcher, submissions_json: dict, *, ttl_days: float) -> list[Filing]:
    """Fetch and merge ``filings.files[]`` -- the older, spilled filing pages.

    design.md 4.3: ``submissions`` caps ``filings.recent``. A company's latest 10-K
    is normally recent, but Forms 3/4 (design.md 6 check C) and older 8-K history
    (design.md 7) frequently are not, so those extra JSON files must be fetched
    before concluding a form does not exist.

    Failures are logged and swallowed: a partial filing history is better than a
    dead run. Results are memoized on the submissions dict.
    """
    state = submissions_json.setdefault(_SPILL_KEY, {"rows": [], "done": False})
    if state.get("done"):
        return state["rows"]

    cik10 = pad_cik(submissions_json.get("cik"))
    files = ((submissions_json.get("filings") or {}).get("files")) or []
    rows: list[Filing] = []
    for entry in files:
        name = str((entry or {}).get("name") or "").strip()
        if not name:
            continue
        url = SUBMISSIONS_FILE_URL.format(name=name)
        try:
            payload = fetcher.get_json(url, kind="edgar", ttl_days=ttl_days)
        except FetchError as exc:
            logger.warning("could not load spilled submissions page %s: %s", url, exc)
            continue
        rows.extend(_iter_block(payload, cik10))
    state["rows"] = rows
    state["done"] = True
    if rows:
        logger.debug("CIK %s: merged %d spilled filings from %d file(s)", cik10, len(rows), len(files))
    return rows


def _form_matches(form: str, wanted: set[str], include_amendments: bool) -> bool:
    normalized = form.strip().upper()
    if normalized in wanted:
        return True
    if include_amendments and normalized.endswith("/A"):
        return normalized[:-2].strip() in wanted
    return False


def filings_of_form(
    submissions_json: dict,
    forms: Iterable[str],
    since: date | None = None,
    *,
    fetcher: Fetcher | None = None,
    include_amendments: bool = False,
    ttl_days: float = SUBMISSIONS_TTL_DAYS,
) -> list[Filing]:
    """All filings of the given ``forms``, newest first.

    Args:
        submissions_json: result of :func:`submissions`.
        forms: e.g. ``["8-K"]``, ``["3", "4"]`` (design.md 6 check C),
            ``["S-1", "424B3"]`` (design.md 7).
        since: drop filings older than this date. Filings with no parseable date
            are kept, since dropping them would silently lose evidence.
        fetcher: when given, ``filings.files[]`` spill pages are fetched if the
            recent block cannot answer the question -- either nothing matched, or
            ``since`` reaches back before the recent block starts (design.md 4.3).
        include_amendments: also match ``FORM/A``.

    Never raises on a spill-page failure; it logs and returns what it has.
    """
    wanted = {str(f).strip().upper() for f in forms if str(f or "").strip()}
    if not wanted:
        return []

    rows = _recent_filings(submissions_json)
    matches = [f for f in rows if _form_matches(f.form, wanted, include_amendments)]

    if fetcher is not None and not submissions_json.get(_SPILL_KEY, {}).get("done"):
        oldest_recent = min((f.filing_date for f in rows if f.filing_date), default=None)
        needs_history = not matches or (
            since is not None and oldest_recent is not None and since < oldest_recent
        )
        if needs_history:
            spilled = _load_spill(fetcher, submissions_json, ttl_days=ttl_days)
            matches.extend(
                f for f in spilled if _form_matches(f.form, wanted, include_amendments)
            )

    if since is not None:
        matches = [f for f in matches if f.filing_date is None or f.filing_date >= since]

    matches.sort(key=lambda f: (f.filing_date or date.min, f.accession), reverse=True)
    return matches


def latest_filing(
    submissions_json: dict,
    form: str,
    *,
    fetcher: Fetcher | None = None,
    include_amendments: bool = False,
    ttl_days: float = SUBMISSIONS_TTL_DAYS,
) -> Filing | None:
    """Most recent filing of ``form`` (``"10-K"``, ``"DEF 14A"``, ``"10-Q"``...).

    design.md 6 classifies on "the latest 10-K + latest DEF 14A"; design.md 10.1's
    ``latest_10k_url`` comes from ``Filing.url``. Returns ``None`` when the filer
    never filed that form (pass ``fetcher`` so the spilled history is consulted
    before concluding that).
    """
    hits = filings_of_form(
        submissions_json,
        [form],
        fetcher=fetcher,
        include_amendments=include_amendments,
        ttl_days=ttl_days,
    )
    return hits[0] if hits else None


# --------------------------------------------------------------------------- #
# Document text (design.md 6, 8)
# --------------------------------------------------------------------------- #

_WHITESPACE_RE = re.compile(r"[\s   ]+")
_SCRIPT_RE = re.compile(rb"(?is)<(script|style)\b.*?</\1>")
_TAG_RE = re.compile(rb"(?s)<[^>]+>")
_HTML_HINT_RE = re.compile(rb"(?i)<(html|body|div|table|p|span|font)\b")


def _collapse(text: str) -> str:
    """Collapse ``&nbsp;`` and every whitespace run to a single space.

    design.md 6's boilerplate regexes (``will,\\s*for\\s*as\\s*long...``) span line
    breaks and non-breaking spaces in the filed HTML. Normalizing to single ASCII
    spaces makes those patterns match without each caller having to think about it.
    """
    return _WHITESPACE_RE.sub(" ", text.replace("­", "")).strip()


def html_to_text(data: bytes | str) -> str:
    """Extract readable text from a filed document. Cheap by design.

    classify.py runs regexes over the result (design.md 6), so structure is not
    preserved -- only the words, whitespace-collapsed. lxml is used when available
    (it handles EDGAR's malformed markup and its ``<?xml ... encoding=...?>``
    declarations, which is why bytes are preferred over ``str``), with a regex
    tag-strip as the last resort so a broken document degrades instead of raising.
    """
    payload = data.encode("utf-8", errors="replace") if isinstance(data, str) else bytes(data)
    if not payload:
        return ""

    if not _HTML_HINT_RE.search(payload[:20000]):
        # Plain-text submission (older filings, .txt exhibits): no parse needed.
        return _collapse(payload.decode("utf-8", errors="replace"))

    try:
        from lxml import html as lxml_html

        doc = lxml_html.fromstring(payload)
        for bad in doc.xpath("//script|//style"):
            bad.getparent().remove(bad)
        return _collapse(doc.text_content())
    except Exception as exc:  # noqa: BLE001 - any parse failure falls through
        logger.debug("lxml could not parse document (%s); falling back", exc)

    try:
        from bs4 import BeautifulSoup

        soup = BeautifulSoup(payload, "html.parser")
        for bad in soup(["script", "style"]):
            bad.decompose()
        return _collapse(soup.get_text(" "))
    except Exception as exc:  # noqa: BLE001
        logger.debug("bs4 could not parse document (%s); regex-stripping tags", exc)

    stripped = _TAG_RE.sub(b" ", _SCRIPT_RE.sub(b" ", payload))
    return _collapse(stripped.decode("utf-8", errors="replace"))


def parsed_cache_key(filing: Filing) -> str:
    """design.md 8's parsed-cache key: ``{cik}_{form}_{accession}``."""
    return f"{filing.cik}_{filing.form}_{filing.accession}"


def filing_text(fetcher: Fetcher, filing: Filing, ttl_days: float = 7) -> str:
    """Return the filing's primary document as whitespace-collapsed text.

    design.md 8: "cache the **parsed** extraction separately from the raw
    document. Re-running with a changed regex should not re-download 400 filings."
    The extracted text is stored under ``cache/parsed/{cik}_{form}_{accession}.json``
    and a hit here never touches the network -- not even for a conditional GET.

    Args:
        ttl_days: TTL for the *raw* document fetch (design.md 3 question 3,
            default 7). The parsed record has no TTL of its own: a filing's text is
            immutable once filed, and cache mode ``refresh_edgar`` /
            ``full_rebuild`` already bypasses parsed reads (see cache.py).

    Returns ``""`` (with a warning) if the document cannot be fetched -- a single
    bad filing must not kill a run.
    """
    key = parsed_cache_key(filing)
    cached = fetcher.cache.get_parsed(key)
    if cached and isinstance(cached.get("text"), str):
        logger.debug("parsed cache hit for %s", key)
        return cached["text"]

    try:
        result = fetcher.get(filing.url, kind="edgar", ttl_days=ttl_days)
    except FetchError as exc:
        logger.warning("could not fetch %s %s (%s): %s", filing.form, filing.accession, filing.url, exc)
        return ""

    text = html_to_text(result.body)
    fetcher.cache.put_parsed(
        key,
        {
            "cik": filing.cik,
            "form": filing.form,
            "accession": filing.accession,
            "filing_date": filing.filing_date.isoformat() if filing.filing_date else None,
            "url": filing.url,
            "text": text,
            "chars": len(text),
        },
    )
    logger.debug("extracted %d chars from %s %s", len(text), filing.form, filing.url)
    return text


_HEADER_DOC_RE = re.compile(
    r"&lt;DOCUMENT&gt;(?P<body>.*?)(?:&lt;/DOCUMENT&gt;|&lt;DOCUMENT&gt;)",
    re.IGNORECASE | re.DOTALL,
)
_HEADER_FIELD_RE = re.compile(r"&lt;(?P<tag>TYPE|SEQUENCE|FILENAME|DESCRIPTION)&gt;(?P<value>[^\r\n<]*)")


def filing_exhibits(fetcher: Fetcher, filing: Filing) -> list[dict]:
    """List the documents of a filing: ``type``, ``description``, ``filename``, ``url``.

    Status detection needs exhibit *titles*: design.md 7 moves a company to
    ANNOUNCED on "an 8-K Item 8.01 with an exhibit titled 'Plan of Conversion and
    Reorganization'", and design.md 4.5's appraisal is the S-1's ``EX-99.3``.

    ``{accession}-index-headers.html`` is read first because it is the only EDGAR
    surface that carries each document's SGML ``TYPE``/``DESCRIPTION``;
    ``index.json`` (a bare directory listing with sizes) is the fallback and
    supplies ``size``/``last_modified`` but no exhibit type.

    Returns ``[]`` and logs a warning on failure -- never raises.
    """
    exhibits: list[dict] = []
    try:
        header = fetcher.get(filing.header_url, kind="edgar", ttl_days=30).text
        for block in _HEADER_DOC_RE.finditer(header):
            fields = {
                m.group("tag").upper(): m.group("value").strip()
                for m in _HEADER_FIELD_RE.finditer(block.group("body"))
            }
            filename = fields.get("FILENAME", "")
            if not filename:
                continue
            exhibits.append(
                {
                    "type": fields.get("TYPE", ""),
                    "sequence": fields.get("SEQUENCE", ""),
                    "filename": filename,
                    "description": fields.get("DESCRIPTION", ""),
                    "url": f"{filing.dir_url}/{filename}",
                }
            )
    except FetchError as exc:
        logger.debug("no index headers for %s (%s); falling back to index.json", filing.accession, exc)

    if exhibits:
        return exhibits

    try:
        payload = fetcher.get_json(filing.index_json_url, kind="edgar", ttl_days=30)
    except FetchError as exc:
        logger.warning("could not list documents for %s: %s", filing.index_url, exc)
        return []

    items = ((payload or {}).get("directory") or {}).get("item") or []
    for item in items:
        name = str((item or {}).get("name") or "").strip()
        if not name:
            continue
        exhibits.append(
            {
                "type": "",
                "sequence": "",
                "filename": name,
                "description": "",
                "url": f"{filing.dir_url}/{name}",
                "size": (item or {}).get("size", ""),
                "last_modified": (item or {}).get("last-modified", ""),
            }
        )
    return exhibits


# --------------------------------------------------------------------------- #
# Full-text search (design.md 4.3, 5 stage 2)
# --------------------------------------------------------------------------- #


@dataclass
class FtsHit:
    """One EDGAR full-text search hit.

    ``cik`` is taken from ``_source.ciks`` (reliable); ``ticker`` is parsed out of
    ``display_names`` (``"Columbia Financial, Inc.  (CLBK)  (CIK 0001723596)"``),
    where the ``(TICKER)`` group is present only sometimes -- absence means
    "unknown", never "no ticker".
    """

    accession: str
    filename: str
    cik: str
    company_name: str
    ticker: str | None
    form: str
    file_date: date | None
    doc_url: str
    root_forms: list[str] = field(default_factory=list)
    items: list[str] = field(default_factory=list)
    display_name: str = ""
    query: str = ""

    @property
    def index_url(self) -> str:
        nodash = self.accession.replace("-", "")
        return f"{ARCHIVES_ROOT}/{_cik_int(self.cik)}/{nodash}/{self.accession}-index.htm"


def _parse_display_name(display_names: Any) -> tuple[str, str | None, str]:
    """``(company_name, ticker, cik)`` from a ``display_names`` array. Defensive.

    Handles the three shapes seen live: with a ticker group, without one, and with
    several comma-separated tickers. Anything unrecognized comes back as the raw
    string with no ticker.
    """
    raw = ""
    if isinstance(display_names, (list, tuple)) and display_names:
        raw = str(display_names[0] or "").strip()
    elif isinstance(display_names, str):
        raw = display_names.strip()
    if not raw:
        return "", None, ""

    match = _DISPLAY_NAME_RE.match(raw)
    if not match:
        return raw, None, ""
    name = (match.group("name") or "").strip()
    tickers = match.group("tickers")
    ticker = tickers.split(",")[0].strip().upper() if tickers else None
    return name, (ticker or None), pad_cik(match.group("cik"))


def _hit_from_source(hit: dict, query: str) -> FtsHit | None:
    source = (hit or {}).get("_source") or {}
    doc_id = str((hit or {}).get("_id") or "")
    accession, _, filename = doc_id.partition(":")
    accession = accession.strip()
    if not accession:
        accession = str(source.get("adsh") or "").strip()
    filename = filename.strip()

    name, ticker, name_cik = _parse_display_name(source.get("display_names"))
    ciks = [pad_cik(c) for c in (source.get("ciks") or []) if pad_cik(c)]
    cik = ciks[0] if ciks else name_cik
    if not cik or not accession:
        logger.debug("skipping FTS hit without cik/accession: %r", doc_id)
        return None

    return FtsHit(
        accession=accession,
        filename=filename,
        cik=cik,
        company_name=name,
        ticker=ticker,
        form=str(source.get("form") or "").strip(),
        file_date=_parse_date(source.get("file_date")),
        doc_url=f"{ARCHIVES_ROOT}/{_cik_int(cik)}/{accession.replace('-', '')}/{filename}"
        if filename
        else f"{ARCHIVES_ROOT}/{_cik_int(cik)}/{accession.replace('-', '')}/{accession}.txt",
        root_forms=[str(f) for f in (source.get("root_forms") or [])],
        items=[str(i) for i in (source.get("items") or [])],
        display_name=(source.get("display_names") or [""])[0] if source.get("display_names") else "",
        query=query,
    )


def fts_search(
    fetcher: Fetcher,
    q: str,
    *,
    forms: str | Sequence[str] | None = None,
    startdt: date | str | None = None,
    enddt: date | str | None = None,
    limit: int = 200,
    ttl_days: float = FTS_TTL_DAYS,
) -> list[FtsHit]:
    """Query EDGAR full-text search (design.md 4.3) and return parsed hits.

    ``https://efts.sec.gov/LATEST/search-index?q=<phrase>&forms=&startdt=&enddt=&from=``
    -- JSON, no auth. Phrases must be in double quotes; URL-encoding is handled
    here, so pass ``'"two-tier mutual holding company structure"'`` literally.
    Multiple quoted phrases in one ``q`` are ANDed by EDGAR.

    Args:
        forms: ``"10-K"`` or ``["10-K", "8-K"]`` (joined with commas).
        startdt/endt: ``date`` or ``YYYY-MM-DD``. FTS only indexes 2001+.
        limit: hard cap on hits returned, so a sweep query that matches thousands
            of documents cannot run away. EDGAR itself stops paginating at 10,000.

    Returns ``[]`` and logs a warning if the endpoint fails; the sweep must survive
    one bad query.
    """
    if isinstance(forms, (list, tuple, set)):
        forms_param = ",".join(str(f).strip() for f in forms if str(f or "").strip())
    else:
        forms_param = str(forms).strip() if forms else ""

    hits: list[FtsHit] = []
    offset = 0
    total: int | None = None
    while len(hits) < limit and offset < FTS_MAX_FROM:
        params: dict[str, str] = {"q": q}
        if forms_param:
            params["forms"] = forms_param
        start = _as_date_str(startdt)
        end = _as_date_str(enddt)
        if start:
            params["startdt"] = start
        if end:
            params["enddt"] = end
        if offset:
            params["from"] = str(offset)

        url = f"{FTS_URL}?{urlencode(params)}"
        try:
            payload = fetcher.get_json(url, kind="edgar", ttl_days=ttl_days)
        except FetchError as exc:
            logger.warning("EDGAR full-text search failed for %s: %s", q, exc)
            break

        block = (payload or {}).get("hits") or {}
        if total is None:
            raw_total = block.get("total")
            total = int(raw_total.get("value", 0)) if isinstance(raw_total, dict) else int(raw_total or 0)
            logger.info("FTS %s forms=%s -> %s hit(s)", q, forms_param or "*", total)

        page = block.get("hits") or []
        if not page:
            break
        for raw_hit in page:
            parsed = _hit_from_source(raw_hit, q)
            if parsed is not None:
                hits.append(parsed)
            if len(hits) >= limit:
                break

        offset += len(page)
        if total is not None and offset >= total:
            break

    if total is not None and total > len(hits):
        logger.debug("FTS %s: capped at %d of %d hits", q, len(hits), total)
    return hits


# --------------------------------------------------------------------------- #
# MHC boilerplate sweep (design.md 5 stage 2, 6, 13)
# --------------------------------------------------------------------------- #

#: ``(query, forms, why)``. Hit counts and recall were tuned against live EDGAR.
#:
#: The plain phrase ``"mutual holding company"`` is deliberately absent: on 10-K it
#: matches every thrift that ever described the structure, historical ones
#: included. These are the distinctive strings from design.md 6 check A plus the
#: dividend-waiver signal of design.md 13 and the second-step trigger of
#: design.md 7. Everything here is a *candidate* only -- classify.py makes the
#: real call, so recall matters more than precision.
SWEEP_QUERIES: list[tuple[str, str, str]] = [
    (
        '"will, for as long as it is in existence, own a majority of the outstanding shares"',
        "10-K",
        "design.md 6 check A: the Luse Gorman / Kilpatrick Townsend MHC boilerplate",
    ),
    (
        '"two-tier mutual holding company structure"',
        "10-K",
        "design.md 6 check A: two-tier structure language",
    ),
    (
        '"the MHC" "mutual holding company"',
        "10-K",
        "design.md 6 check A: a 10-K that names an MHC entity and refers back to it",
    ),
    (
        '"Bancorp, MHC"',
        "10-K",
        'design.md 6 check A: the "<Name>, MHC" entity pattern',
    ),
    (
        '"Financial, MHC"',
        "10-K",
        'design.md 6 check A: the "<Name>, MHC" entity pattern',
    ),
    (
        '"waive the receipt of dividends"',
        "10-K",
        "design.md 13: dividend waivers prove the MHC still exists (catches GCBC)",
    ),
    (
        '"waiver of dividends" "mutual holding company"',
        "8-K",
        "design.md 13: the Federal Reserve non-objection 8-K, a secondary confirmation",
    ),
    (
        '"Plan of Conversion and Reorganization"',
        "8-K",
        "design.md 7: the ANNOUNCED trigger (8-K Item 8.01 exhibit title)",
    ),
    (
        '"Plan of Conversion and Reorganization"',
        "S-1",
        "design.md 7: IN_OFFERING -- an S-1 by the newly formed successor",
    ),
]


def sweep_mhc_candidates(
    fetcher: Fetcher,
    *,
    since_days: int = 1100,
    limit_per_query: int = 200,
    queries: Sequence[tuple[str, str, str]] | None = None,
) -> list[Candidate]:
    """Stage 2: full-text sweep for MHC boilerplate -> candidate CIKs (design.md 5).

    Runs :data:`SWEEP_QUERIES` over 10-K / 8-K / S-1, dedupes by CIK, and returns
    ``Candidate(source="edgar_fts", ...)`` rows.

    Args:
        since_days: how far back to search, default ~3 years. **This window is what
            keeps long-converted companies out of the candidate set** -- FTS matches
            whole documents and only indexes 2001+, so an unbounded sweep surfaces
            every historical filer (design.md 11's BCOW, FSEA, MGYR). A wider window
            trades precision for recall; e.g. OFED deregistered in Aug 2023 and
            needs ~1,450 days to appear at all.
        limit_per_query: per-query hit cap, so one broad phrase cannot run away.
        queries: override the query set (used by tests).

    Never raises: a failing query is logged and skipped (``fts_search`` already
    swallows :class:`~http_client.FetchError`), and partial results are returned.
    Candidates are candidates -- design.md 6 does the classifying, and design.md 11's
    negative cases are expected to appear here and be rejected later.
    """
    start = date.today() - timedelta(days=max(1, int(since_days)))
    end = date.today()
    plan = list(queries) if queries is not None else SWEEP_QUERIES

    by_cik: dict[str, Candidate] = {}
    for query, forms, why in plan:
        hits = fts_search(
            fetcher,
            query,
            forms=forms,
            startdt=start,
            enddt=end,
            limit=limit_per_query,
        )
        logger.info(
            "sweep %-6s %-70s -> %3d hit(s) / %2d CIK(s)  [%s]",
            forms,
            query[:70],
            len(hits),
            len({h.cik for h in hits}),
            why,
        )
        for hit in hits:
            candidate = by_cik.get(hit.cik)
            if candidate is None:
                candidate = Candidate(
                    source="edgar_fts",
                    name=hit.company_name or hit.display_name,
                    ticker=hit.ticker,
                    cik=hit.cik,
                    raw={
                        "queries": [],
                        "forms": [],
                        "hits": [],
                        "latest_file_date": None,
                    },
                )
                by_cik[hit.cik] = candidate
            if not candidate.ticker and hit.ticker:
                candidate.ticker = hit.ticker
            raw = candidate.raw
            if query not in raw["queries"]:
                raw["queries"].append(query)
            if hit.form and hit.form not in raw["forms"]:
                raw["forms"].append(hit.form)
            if len(raw["hits"]) < 10:
                raw["hits"].append(
                    {
                        "form": hit.form,
                        "file_date": hit.file_date.isoformat() if hit.file_date else None,
                        "accession": hit.accession,
                        "url": hit.doc_url,
                        "query": query,
                    }
                )
            stamp = hit.file_date.isoformat() if hit.file_date else None
            if stamp and (raw["latest_file_date"] is None or stamp > raw["latest_file_date"]):
                raw["latest_file_date"] = stamp

    candidates = sorted(by_cik.values(), key=lambda c: (-len(c.raw["queries"]), c.name.upper()))
    logger.info(
        "EDGAR FTS sweep: %d candidate CIK(s) from %d queries since %s",
        len(candidates),
        len(plan),
        start,
    )
    return candidates


# --------------------------------------------------------------------------- #
# Appraisal locator (design.md 4.5, 5 stage 7)
# --------------------------------------------------------------------------- #


@dataclass
class Appraisal:
    """The newest RP Financial / Feldman EX-99.3 appraisal and its MHC roster.

    design.md 4.5: Chapter IV of every thrift conversion appraisal carries an
    explicit table of every publicly-traded MHC on a fully-converted basis (RP's
    Tables 4.5 / 4.6). It is human-audited and refreshed with every new thrift IPO,
    which makes it the free periodic ground truth the pipeline diffs against.

    ``names`` is ``[]`` rather than an exception when the table shape defeats the
    parser; ``notes`` then says why. main.py must degrade to a warning.
    """

    url: str
    filing_date: date | None
    company_name: str
    names: list[str] = field(default_factory=list)
    raw_text: str = ""
    tickers: list[str] = field(default_factory=list)
    cik: str = ""
    accession: str = ""
    notes: str = ""


#: design.md 4.5: "Find the newest one via EDGAR FTS: q="publicly-traded MHCs"&forms=S-1".
APPRAISAL_QUERY = '"publicly-traded MHCs"'
APPRAISAL_FORMS = "S-1"

_APP_TICKER_RE = re.compile(r"^[A-Z]{2,6}$")
_APP_NAME_HINT_RE = re.compile(
    r"(bancorp|bancshares|bancorporation|financial|savings|federal|bank|mutual|holding|"
    r"institution|company|corp|inc)",
    re.IGNORECASE,
)
#: Captions that mark RP's Table 4.5 / 4.6 roster rather than the all-thrift
#: "Weekly Thrift Market Line" exhibit, which also lists tickers and names.
_APP_CONTEXT_RE = re.compile(
    r"(MHC\s+Institutions|Publicly[-\s]Traded\s+MHC|Full\s+Conversion\s+Basis)", re.IGNORECASE
)
#: design.md 4.5 / 13: the real universe is single digits to low teens. A candidate
#: table far outside that is the full thrift universe, not the MHC roster.
_APP_MIN_ROWS = 3
_APP_MAX_ROWS = 30


def _appraisal_cells(row: Any) -> list[str]:
    out = []
    for cell in row.xpath("./td|./th"):
        text = _collapse(cell.text_content())
        if text:
            out.append(text)
    return out


def _appraisal_roster_rows(table: Any) -> list[tuple[str, str]]:
    """``(ticker, name)`` pairs from a table, using the roster row shape.

    RP's tables render as ``[index] | TICKER | Name | City | State | Exchange | ...``;
    the leading index column is not always present, so the ticker is looked for in
    the first three cells and the name is the cell after it.
    """
    pairs: list[tuple[str, str]] = []
    for row in table.xpath(".//tr"):
        cells = _appraisal_cells(row)
        for i, cell in enumerate(cells[:3]):
            if not _APP_TICKER_RE.match(cell) or i + 1 >= len(cells):
                continue
            name = cells[i + 1]
            if len(name) >= 5 and _APP_NAME_HINT_RE.search(name) and not _APP_TICKER_RE.match(name):
                pairs.append((cell, name))
            break
    return pairs


def _appraisal_context(table: Any, chars: int = 600) -> str:
    """Text immediately preceding a table -- where RP puts the table caption."""
    parts: list[str] = []
    node = table
    for _ in range(12):
        previous = node.getprevious()
        while previous is not None and len(parts) < 40:
            parts.append(previous.text_content())
            previous = previous.getprevious()
        node = node.getparent()
        if node is None:
            break
        if sum(len(p) for p in parts) >= chars:
            break
    return _collapse(" ".join(parts))[-chars:]


def parse_appraisal_roster(payload: bytes) -> tuple[list[str], list[str], str]:
    """Parse the publicly-traded-MHC roster out of an appraisal exhibit.

    Returns ``(names, tickers, notes)``. Pragmatic and table-oriented, per
    design.md 4.5: candidate tables are those whose caption (or own text) mentions
    "MHC Institutions" / "Publicly Traded MHC" / "Full Conversion Basis" **and**
    whose roster rows number 3-30 -- the same appraisal also carries a 40-50 row
    all-thrift exhibit that would otherwise be mistaken for the roster. When
    several candidate tables agree (RP prints the roster twice, in Tables 4.5 and
    4.6), the agreed set wins.

    Never raises: on any failure it returns ``([], [], reason)``.
    """
    try:
        from lxml import html as lxml_html

        doc = lxml_html.fromstring(payload)
    except Exception as exc:  # noqa: BLE001
        return [], [], f"could not parse appraisal HTML: {exc}"

    strong: list[list[tuple[str, str]]] = []
    weak: list[list[tuple[str, str]]] = []
    for table in doc.xpath("//table"):
        rows = _appraisal_roster_rows(table)
        if len(rows) < 2:
            continue
        blob = _appraisal_context(table) + " " + _collapse(table.text_content())[:4000]
        if _APP_CONTEXT_RE.search(blob):
            strong.append(rows)
        elif "MHC" in blob:
            weak.append(rows)

    pool = strong or weak
    if not pool:
        return [], [], "no MHC roster table found in the exhibit"

    sized = [rows for rows in pool if _APP_MIN_ROWS <= len(rows) <= _APP_MAX_ROWS]
    if not sized:
        # Nothing plausibly sized: take the smallest candidate and flag it.
        best = min(pool, key=len)
        names = _dedupe([n for _, n in best])
        return names, _dedupe([t for t, _ in best]), (
            f"no candidate table had {_APP_MIN_ROWS}-{_APP_MAX_ROWS} rows; "
            f"used the smallest ({len(best)} rows) -- verify before trusting the diff"
        )

    def agreement(rows: list[tuple[str, str]]) -> int:
        key = tuple(sorted({t for t, _ in rows}))
        return sum(1 for other in sized if tuple(sorted({t for t, _ in other})) == key)

    best = max(sized, key=lambda rows: (agreement(rows), -len(rows)))
    names = _dedupe([n for _, n in best])
    tickers = _dedupe([t for t, _ in best])
    note = "" if agreement(best) > 1 else "roster read from a single table (no corroborating table)"
    return names, tickers, note


def _dedupe(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for value in values:
        key = value.upper()
        if key not in seen:
            seen.add(key)
            out.append(value)
    return out


def latest_appraisal(fetcher: Fetcher, *, ttl_days: float = 30) -> Appraisal | None:
    """Locate and parse the newest thrift-conversion appraisal (design.md 4.5).

    Full-text searches ``q="publicly-traded MHCs"&forms=S-1``, takes the most
    recently filed hit, fetches that exhibit and parses RP Financial's Table 4.5 /
    4.6 roster of publicly-traded MHCs.

    Stage 7 diffs that roster against pipeline output: design.md 4.5 notes the
    Nov 2024 Winchester appraisal listed **nine** MHCs, so "40 means a bug, 2 means
    a coverage gap".

    Returns ``None`` only when no hit can be found or the document cannot be
    fetched. A roster that cannot be parsed still returns an :class:`Appraisal`
    with ``names=[]`` and an explanatory ``notes`` -- design.md 4.5 requires this to
    degrade to a warning, never to abort.
    """
    hits = fts_search(fetcher, APPRAISAL_QUERY, forms=APPRAISAL_FORMS, limit=200)
    if not hits:
        logger.warning("appraisal locator: no FTS hits for %s forms=%s", APPRAISAL_QUERY, APPRAISAL_FORMS)
        return None

    hits.sort(key=lambda h: (h.file_date or date.min, h.accession), reverse=True)
    newest = hits[0]
    logger.info(
        "appraisal: %s %s filed %s -> %s",
        newest.company_name,
        newest.form,
        newest.file_date,
        newest.doc_url,
    )

    try:
        result = fetcher.get(newest.doc_url, kind="edgar", ttl_days=ttl_days)
    except FetchError as exc:
        logger.warning("appraisal document unobtainable (%s): %s", newest.doc_url, exc)
        return None

    key = f"{newest.cik}_APPRAISAL_{newest.accession}"
    cached = fetcher.cache.get_parsed(key)
    if cached and isinstance(cached.get("names"), list):
        names = [str(n) for n in cached["names"]]
        tickers = [str(t) for t in (cached.get("tickers") or [])]
        notes = str(cached.get("notes") or "")
        logger.debug("appraisal roster from parsed cache (%d names)", len(names))
    else:
        names, tickers, notes = parse_appraisal_roster(result.body)
        fetcher.cache.put_parsed(
            key,
            {
                "url": newest.doc_url,
                "filing_date": newest.file_date.isoformat() if newest.file_date else None,
                "company_name": newest.company_name,
                "names": names,
                "tickers": tickers,
                "notes": notes,
            },
        )

    if not names:
        logger.warning("appraisal roster could not be parsed (%s): %s", newest.doc_url, notes)
    else:
        logger.info("appraisal roster: %d publicly-traded MHC(s): %s", len(names), ", ".join(tickers or names))

    return Appraisal(
        url=newest.doc_url,
        filing_date=newest.file_date,
        company_name=newest.company_name,
        names=names,
        raw_text=html_to_text(result.body),
        tickers=tickers,
        cik=newest.cik,
        accession=newest.accession,
        notes=notes,
    )


# --------------------------------------------------------------------------- #
# Convenience wrapper
# --------------------------------------------------------------------------- #


class EdgarClient:
    """Thin binding of ``fetcher`` to the module functions.

    Purely ergonomic: ``EdgarClient(fetcher).latest_filing(sub, "10-K")`` also gets
    spill handling for free, because the fetcher is always passed through. The
    module-level functions remain the primary API.
    """

    def __init__(self, fetcher: Fetcher, *, ttl_days: float = 7) -> None:
        self.fetcher = fetcher
        self.ttl_days = float(ttl_days)

    def load_ticker_map(self) -> TickerMap:
        return load_ticker_map(self.fetcher)

    def submissions(self, cik: Any) -> dict:
        return submissions(self.fetcher, cik)

    def latest_filing(self, submissions_json: dict, form: str, **kwargs: Any) -> Filing | None:
        kwargs.setdefault("fetcher", self.fetcher)
        return latest_filing(submissions_json, form, **kwargs)

    def filings_of_form(
        self, submissions_json: dict, forms: Iterable[str], since: date | None = None, **kwargs: Any
    ) -> list[Filing]:
        kwargs.setdefault("fetcher", self.fetcher)
        return filings_of_form(submissions_json, forms, since, **kwargs)

    def filing_text(self, filing: Filing, ttl_days: float | None = None) -> str:
        return filing_text(self.fetcher, filing, self.ttl_days if ttl_days is None else ttl_days)

    def filing_exhibits(self, filing: Filing) -> list[dict]:
        return filing_exhibits(self.fetcher, filing)

    def fts_search(self, q: str, **kwargs: Any) -> list[FtsHit]:
        return fts_search(self.fetcher, q, **kwargs)

    def sweep_mhc_candidates(self, **kwargs: Any) -> list[Candidate]:
        return sweep_mhc_candidates(self.fetcher, **kwargs)

    def latest_appraisal(self) -> Appraisal | None:
        return latest_appraisal(self.fetcher)
