"""FFIEC NPW / NIC bulk structure data (design.md 4.2, Stage 1 seed).

design.md 4.2 calls this the "structural truth" that "closes the coverage gap"
left by the NY Fed S&LHC list: NIC covers bank holding companies and savings &
loan holding companies alike, so the state-chartered savings banks in MHC form
that never appear on the NY Fed PDF -- Bogota (NJ), Rhinebeck (NY), Winchester
(MA) -- are reachable here.

Endpoints
---------
design.md 4.2 names ``/npw/StaticData/DataDownload/*.zip`` paths. **Those 404.**
The live download endpoints, verified against ffiec.gov, are::

    https://www.ffiec.gov/npw/FinancialReport/ReturnRelationshipsZipFileCSV     -> CSV_RELATIONSHIPS.zip    (~4.7 MB, ~47 MB unzipped)
    https://www.ffiec.gov/npw/FinancialReport/ReturnAttributesActiveZipFileCSV  -> CSV_ATTRIBUTES_ACTIVE.zip
    https://www.ffiec.gov/npw/FinancialReport/ReturnTransformationZipFileCSV    -> CSV_TRANSFORMATIONS.zip  (~0.6 MB)

FFIEC throttles hard and answers **403**, not 429
-------------------------------------------------
Measured behavior: it serves one or two of these zips, then 403s every
subsequent request from the same client for a long window -- a Referer header
does not help. ``http_client`` already gives ``ffiec.gov`` a much more generous
backoff schedule, and this module makes the remaining 403s *survivable*:

* the three files are fetched **sequentially**, never in parallel;
* a :class:`~http_client.FetchError` on any one of them logs a warning, records
  the reason in :attr:`NicResult.notes`, flags that portion unavailable and
  **returns partial results**;
* nothing here ever raises or aborts the run. NIC only widens the candidate
  seed -- design.md 4.3/6 puts the actual determination in EDGAR -- so a run
  with no NIC data is degraded, not wrong;
* ``skip=True`` (main.py's ``--skip-nic``) short-circuits before any request.

Caching (design.md 8)
---------------------
"the bulk file is large (hundreds of MB unzipped); cache the parsed subset, not
the raw ZIP." So the zips are fetched with ``allow_cache=False`` and what lands
on disk is a filtered extraction via ``Cache.put_parsed`` -- the ~36k currently
open relationship edges rather than the ~288k historical rows. A re-run inside
the 30-day TTL (design.md 8: NIC bulk is quarterly-ish, so 30 days) reads the
parsed subset and never touches FFIEC, which is also the best available defense
against the 403s.

=============================================================================
NO NAME-BASED CLASSIFICATION HERE (design.md 4.2, 4.1, 6)
=============================================================================
This module reasons about **structure and equity percentages only**. It never
looks at whether an entity's name contains "MHC" -- design.md 6: "Do not
classify on entity name alone. That is the single largest source of false
positives", and design.md 4.1 documents live counterexamples (BCOW, FSEA).
``classify.py`` decides from EDGAR filings; everything emitted here is a
*candidate*.
"""

from __future__ import annotations

import csv
import io
import logging
import zipfile
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from typing import Any, Iterable, Iterator, Mapping, Sequence

from http_client import FetchError, Fetcher
from models import Candidate

logger = logging.getLogger(__name__)

__all__ = [
    "NIC_URLS",
    "RELATIONSHIPS_URL",
    "ATTRIBUTES_URL",
    "TRANSFORMATIONS_URL",
    "OPEN_DT_END",
    "NicResult",
    "NicChain",
    "fetch_nic",
    "terminated_rssds",
]

# --------------------------------------------------------------------------- #
# Endpoints (verified live; design.md 4.2's StaticData paths 404)
# --------------------------------------------------------------------------- #

RELATIONSHIPS_URL = "https://www.ffiec.gov/npw/FinancialReport/ReturnRelationshipsZipFileCSV"
ATTRIBUTES_URL = "https://www.ffiec.gov/npw/FinancialReport/ReturnAttributesActiveZipFileCSV"
TRANSFORMATIONS_URL = "https://www.ffiec.gov/npw/FinancialReport/ReturnTransformationZipFileCSV"

#: Logical name -> URL, mirrored into :attr:`NicResult.url_map` for Run Metadata.
NIC_URLS: dict[str, str] = {
    "relationships": RELATIONSHIPS_URL,
    "attributes": ATTRIBUTES_URL,
    "transformations": TRANSFORMATIONS_URL,
}

#: design.md 8: NIC bulk data gets a 30-day TTL (it refreshes on a slow cadence).
DEFAULT_TTL_DAYS = 30

#: NIC's sentinel for "this relationship is still in effect".
OPEN_DT_END = "99991231"

#: Parsed-subset cache keys (design.md 8: cache the parsed subset, not the ZIP).
_KEY_RELATIONSHIPS = "nic_relationships_subset"
_KEY_ATTRIBUTES = "nic_attributes_subset"
_KEY_TRANSFORMATIONS = "nic_transformations_subset"

#: A relationship at or above this equity share is a controlling stake.
MAJORITY_PCT = 50.0

# --------------------------------------------------------------------------- #
# Column aliases
# --------------------------------------------------------------------------- #
# NIC header spellings drift between releases and the first column carries a
# leading '#'. Headers are normalized (strip, upper, drop leading '#') and every
# column is located by alias, tolerating absence -- design.md 4.2's files are the
# only place in the pipeline where the upstream schema is not under our control.

_REL_PARENT = ("ID_RSSD_PARENT", "IDRSSD_PARENT", "ID_RSSD_PAR")
_REL_OFFSPRING = ("ID_RSSD_OFFSPRING", "IDRSSD_OFFSPRING", "ID_RSSD_OFF")
_REL_PCT = ("PCT_EQUITY", "PCT_EQ", "EQUITY_PCT")
_REL_CTRL = ("CTRL_IND", "CONTROL_IND", "CTRL")
_REL_DT_START = ("DT_START", "D_DT_START")
_REL_DT_END = ("DT_END", "D_DT_END")
_REL_LEVEL = ("RELN_LVL", "RELATION_LEVEL", "RELN_LEVEL")
# design.md 4.2 mentions name columns on the relationships file; the current
# release has none, so names come from ATTRIBUTES. Read them if they reappear.
_REL_PARENT_NAME = ("NM_LGL_PARENT", "PARENT_NM_LGL", "NM_PARENT", "PARENT_NAME")
_REL_OFFSPRING_NAME = ("NM_LGL_OFFSPRING", "OFFSPRING_NM_LGL", "NM_OFFSPRING", "OFFSPRING_NAME")

_ATTR_RSSD = ("ID_RSSD", "IDRSSD", "RSSD")
_ATTR_LEGAL_NAME = ("NM_LGL", "NM_LEGAL", "LEGAL_NAME", "NM_LGL_ENTITY")
_ATTR_SHORT_NAME = ("NM_SHORT", "NM_SHRT", "SHORT_NAME", "NM_SRCH_CD")
_ATTR_STATE = (
    "STATE_ABBR_NM", "STATE_HQ_ABBR_NM", "STATE_ABBR", "STATE_HQ_NM", "STATE_NM", "STATE_CD",
)
_ATTR_CITY = ("CITY", "CITY_HQ", "CITY_NM", "NM_CITY")
_ATTR_ENTITY_TYPE = ("ENTITY_TYPE", "ENTITY_TYPE_CD", "ENTITY_TYPE_DESC", "ENTITY_TYP")
_ATTR_CHARTER_TYPE = ("CHTR_TYPE_CD", "CHARTER_TYPE", "CHTR_TYPE", "CHTR_AUTH_CD")

_TRN_PREDECESSOR = ("ID_RSSD_PREDECESSOR", "ID_RSSD_PRED", "PREDECESSOR_RSSD")
_TRN_SUCCESSOR = ("ID_RSSD_SUCCESSOR", "ID_RSSD_SUCC", "SUCCESSOR_RSSD")
_TRN_DATE = ("DT_TRANS", "D_DT_TRANS", "TRANS_DT")
_TRN_CODE = ("TRNSFM_CD", "TRANSFORM_CD", "TRNSFM_CODE")


# --------------------------------------------------------------------------- #
# Results
# --------------------------------------------------------------------------- #


@dataclass
class NicChain:
    """One ``top-tier holder -> mid-tier holding co -> bank`` chain (design.md 4.2).

    All three entities are joined by relationships that are *currently effective*
    (``DT_END == 99991231``) and controlling.

    ``pct_equity`` is the top-tier's stake **in the mid-tier** -- the number that
    matters, because a first-step conversion is exactly the case where the
    top-tier keeps 51%+ and the rest was sold to the public. Verified examples
    from the live file: 3828036 -> 3828045 @ 81% -> 915878 (Third Federal),
    2728595 -> 2728607 @ 54% -> 214106 (Greene County), 5423547 -> 5423510 @ 55%
    -> 927479 (Bogota, which is absent from the NY Fed list), 6006899 -> 6007421
    @ 55% -> 899008 (Winchester, likewise absent).
    """

    parent_rssd: str
    mid_rssd: str
    bank_rssd: str
    pct_equity: float | None
    mid_pct_of_bank: float | None = None
    parent_name: str = ""
    mid_name: str = ""
    bank_name: str = ""
    state: str | None = None
    dt_start: str | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "parent_rssd": self.parent_rssd,
            "mid_rssd": self.mid_rssd,
            "bank_rssd": self.bank_rssd,
            "pct_equity": self.pct_equity,
            "mid_pct_of_bank": self.mid_pct_of_bank,
            "parent_name": self.parent_name,
            "mid_name": self.mid_name,
            "bank_name": self.bank_name,
            "state": self.state,
            "dt_start": self.dt_start,
        }


@dataclass
class NicResult:
    """Partial-tolerant result of the NIC pull (design.md 4.2).

    ``available`` is the overall verdict: True when *anything* usable came back.
    Per-file availability lives in :attr:`file_available` so main.py can put an
    accurate line on the Run Metadata sheet (design.md 10.3 / 12.6) --
    "relationships ok, attributes 403" is a materially different run from
    "NIC entirely unavailable".
    """

    candidates: list[Candidate] = field(default_factory=list)
    relationships: list[NicChain] = field(default_factory=list)
    transformations: list[dict] = field(default_factory=list)
    vintage: str | None = None
    url_map: dict = field(default_factory=lambda: dict(NIC_URLS))
    available: bool = False
    notes: str = ""
    #: ``{"relationships": bool, "attributes": bool, "transformations": bool}``
    file_available: dict = field(default_factory=dict)
    #: RSSD -> ``{"name", "short_name", "state", "city", "entity_type", "charter_type"}``
    entities: dict = field(default_factory=dict)

    def __len__(self) -> int:
        return len(self.candidates)


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def fetch_nic(
    fetcher: Fetcher,
    ttl_days: float = DEFAULT_TTL_DAYS,
    skip: bool = False,
    include_wholly_owned: bool = False,
) -> NicResult:
    """Pull the NIC bulk files and derive holding-company chains (design.md 4.2).

    Args:
        fetcher: the project's only network path. Fetched with ``kind="nic"``.
        ttl_days: freshness window for the **parsed subsets** (design.md 8: 30
            days for NIC bulk). The raw zips are deliberately not cached.
        skip: main.py's ``--skip-nic``. Returns an empty, ``available=False``
            result immediately without touching the network -- the documented
            escape hatch for an FFIEC throttling window.
        include_wholly_owned: when False (the default), chains whose top edge is
            a 100% stake are excluded from the emitted seed. A first step sells a
            *minority* to the public (design.md 1), so the structural signature
            is a 50-99% top-tier stake; wholly owned mid-tiers are ordinary
            holding-company plumbing and would inflate the seed roughly 15x
            (~1,650 mid-tiers instead of ~380). Set True for a full structural
            dump. This is an *equity* filter, never a name filter (design.md 4.2).

    Returns:
        A :class:`NicResult`. **Never raises.** Any file that 403s (the expected
        FFIEC failure) is reported in ``notes`` and ``file_available`` while the
        rest of the result is still returned.
    """
    result = NicResult(url_map=dict(NIC_URLS))
    notes: list[str] = []

    if skip:
        note = "NIC skipped by request (--skip-nic); seeding from NY Fed + EDGAR only"
        logger.info("%s", note)
        result.notes = note
        result.file_available = {k: False for k in NIC_URLS}
        return result

    # --- 1. relationships: the key file (design.md 4.2) --------------------
    rel_subset = _load_subset(
        fetcher,
        key=_KEY_RELATIONSHIPS,
        url=RELATIONSHIPS_URL,
        ttl_days=ttl_days,
        parse=_parse_relationships,
        label="relationships",
        notes=notes,
    )
    result.file_available["relationships"] = rel_subset is not None
    edges: list[Sequence[Any]] = list((rel_subset or {}).get("edges") or [])
    if rel_subset and rel_subset.get("vintage"):
        result.vintage = str(rel_subset["vintage"])
    rel_names: dict[str, str] = dict((rel_subset or {}).get("names") or {})

    # --- 2. attributes: names / state for the chain members ---------------
    # Fetched only when there is a graph to annotate. FFIEC throttles per client,
    # so spending a request on a file we cannot use would only make the next
    # failure more likely.
    if edges:
        rssds_in_graph = {str(e[0]) for e in edges} | {str(e[1]) for e in edges}
        attr_subset = _load_subset(
            fetcher,
            key=_KEY_ATTRIBUTES,
            url=ATTRIBUTES_URL,
            ttl_days=ttl_days,
            parse=lambda body, headers: _parse_attributes(body, headers, keep=rssds_in_graph),
            label="attributes",
            notes=notes,
        )
        result.file_available["attributes"] = attr_subset is not None
        if attr_subset:
            result.entities = dict(attr_subset.get("entities") or {})
            if result.vintage is None and attr_subset.get("vintage"):
                result.vintage = str(attr_subset["vintage"])
        else:
            # design.md 4.2 fallback: emit candidates from relationships alone
            # with whatever names are available.
            notes.append("no NIC entity names available; chains carry RSSDs only")
    else:
        result.file_available["attributes"] = False
        if rel_subset is None:
            notes.append("attributes not requested (relationships unavailable, nothing to name)")

    # --- 3. transformations: structural second-step signals ----------------
    trn_subset = _load_subset(
        fetcher,
        key=_KEY_TRANSFORMATIONS,
        url=TRANSFORMATIONS_URL,
        ttl_days=ttl_days,
        parse=_parse_transformations,
        label="transformations",
        notes=notes,
    )
    result.file_available["transformations"] = trn_subset is not None
    if trn_subset:
        result.transformations = list(trn_subset.get("terminations") or [])
        if result.vintage is None and trn_subset.get("vintage"):
            result.vintage = str(trn_subset["vintage"])

    # --- derive chains -----------------------------------------------------
    if edges:
        chains, total_chains = _walk_chains(
            edges,
            entities=result.entities,
            fallback_names=rel_names,
            include_wholly_owned=include_wholly_owned,
        )
        result.relationships = chains
        result.candidates = [_chain_to_candidate(c) for c in chains]
        notes.append(
            f"{len(edges)} open relationships -> {total_chains} three-level control chains, "
            f"{len(chains)} emitted as candidates "
            f"({'including' if include_wholly_owned else 'excluding'} wholly-owned mid-tiers)"
        )
        logger.info(
            "NIC: %d open relationships, %d three-level chains, %d candidates emitted",
            len(edges), total_chains, len(chains),
        )

    result.available = bool(result.candidates or result.transformations)
    result.notes = "; ".join(notes)
    if not result.available:
        logger.warning("NIC produced no usable data: %s", result.notes)
    return result


def terminated_rssds(nic_result: NicResult) -> dict[str, date]:
    """RSSD -> termination date, from ``CSV_TRANSFORMATIONS`` (design.md 4.2).

    design.md 4.2: "When an MHC's RSSD terminates, that is a structural
    second-step signal." A transformation record's *predecessor* is the entity
    that ceased to exist, so its RSSD maps to the transformation date. When one
    RSSD appears more than once the latest date wins.

    This is raw structural data, deliberately not interpreted here -- an MHC
    dissolving, a bank merging away and a charter conversion all land in this
    file, and design.md 13 warns that "charter conversions ride along with
    second steps... Do not treat a charter-class change as evidence of anything
    by itself". ``status.py`` (design.md 7) decides what a termination means.

    Returns an empty dict when the transformations file was unavailable.
    """
    out: dict[str, date] = {}
    for record in nic_result.transformations or []:
        try:
            rssd = str(record.get("predecessor_rssd") or "").strip()
            when = _parse_nic_date(record.get("dt_trans"))
        except AttributeError:  # a malformed record must never break a caller
            continue
        if not rssd or when is None:
            continue
        existing = out.get(rssd)
        if existing is None or when > existing:
            out[rssd] = when
    logger.debug("NIC transformations yield %d terminated RSSDs", len(out))
    return out


# --------------------------------------------------------------------------- #
# Fetch + parsed-subset cache (design.md 8)
# --------------------------------------------------------------------------- #


def _load_subset(
    fetcher: Fetcher,
    key: str,
    url: str,
    ttl_days: float,
    parse: Any,
    label: str,
    notes: list[str],
) -> dict | None:
    """Return a parsed subset from cache, else download the zip and parse it.

    design.md 8: "cache the parsed subset, not the raw ZIP". The cache lookup
    happens first and, on a hit inside the TTL, no request is made -- which is
    also the only reliable way to survive an FFIEC throttling window. Cache mode
    is respected implicitly: ``Cache.get_parsed`` already returns ``None`` under
    ``full_rebuild``.

    Returns ``None`` on any failure, after logging and appending to ``notes``.
    Never raises.
    """
    cached = fetcher.cache.get_parsed(key)
    if cached is not None and _subset_is_fresh(cached, ttl_days):
        logger.info("NIC %s: using cached parsed subset (%s)", label, cached.get("vintage"))
        return cached
    if cached is not None:
        logger.debug("NIC %s: parsed subset older than %s days; refetching", label, ttl_days)

    try:
        response = fetcher.get(url, kind="nic", ttl_days=ttl_days, binary=True, allow_cache=False)
    except FetchError as exc:
        status = getattr(exc, "status", None)
        hint = (
            " (FFIEC throttles hard and answers 403; retry later or run with --skip-nic)"
            if status == 403
            else ""
        )
        note = f"NIC {label} unavailable: {exc}{hint}"
        logger.warning("%s", note)
        notes.append(note)
        if cached is not None:
            # A stale subset beats nothing when FFIEC is refusing to serve.
            logger.info("NIC %s: falling back to the stale cached subset", label)
            notes.append(f"NIC {label} served from a stale cached subset")
            return cached
        return None
    except Exception as exc:  # pragma: no cover - defensive; must never abort a run
        note = f"NIC {label} fetch failed unexpectedly: {exc!r}"
        logger.warning("%s", note, exc_info=True)
        notes.append(note)
        return cached

    try:
        subset = parse(response.body, response.headers)
    except Exception as exc:
        note = f"NIC {label} could not be parsed: {exc!r}"
        logger.warning("%s", note, exc_info=True)
        notes.append(note)
        return cached

    subset["url"] = url
    subset["cached_at"] = datetime.now(timezone.utc).isoformat()
    try:
        fetcher.cache.put_parsed(key, subset)
    except OSError as exc:
        logger.warning("could not write NIC %s parsed subset: %s", label, exc)
    return subset


def _subset_is_fresh(subset: Mapping[str, Any], ttl_days: float) -> bool:
    """TTL check for a parsed subset (the raw zip is not cached, so this is ours)."""
    stamp = subset.get("cached_at")
    if not stamp:
        return False
    try:
        when = datetime.fromisoformat(str(stamp))
    except ValueError:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    age_days = (datetime.now(timezone.utc) - when).total_seconds() / 86400.0
    return age_days <= float(ttl_days)


# --------------------------------------------------------------------------- #
# ZIP / CSV helpers
# --------------------------------------------------------------------------- #


def _zip_rows(body: bytes) -> Iterator[tuple[dict[str, str], str]]:
    """Stream ``(row, member_name)`` from every CSV inside an in-memory zip.

    The unzipped relationships file is ~47 MB, so members are streamed through
    :class:`io.TextIOWrapper` rather than read whole (design.md 4.2 warns the
    bulk file is large). Headers are normalized: stripped, upper-cased, with the
    leading ``#`` on the first column removed.
    """
    with zipfile.ZipFile(io.BytesIO(body)) as archive:
        members = [n for n in archive.namelist() if n.lower().endswith(".csv")] or archive.namelist()
        for name in members:
            with archive.open(name) as raw:
                stream = io.TextIOWrapper(raw, encoding="utf-8", errors="replace", newline="")
                reader = csv.reader(stream)
                try:
                    header = next(reader)
                except StopIteration:
                    continue
                columns = [_normalize_header(h) for h in header]
                for values in reader:
                    if not values:
                        continue
                    yield dict(zip(columns, values)), name


def _normalize_header(raw: str) -> str:
    """``'#ID_RSSD_PARENT '`` -> ``'ID_RSSD_PARENT'``.

    Column names vary in case and carry a leading ``#`` on the first column.
    """
    return str(raw or "").strip().lstrip("#").strip().upper()


def _pick(row: Mapping[str, str], aliases: Iterable[str]) -> str:
    """First non-empty value among ``aliases``; ``""`` when the column is absent."""
    for alias in aliases:
        value = row.get(alias)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _zip_vintage(body: bytes, headers: Mapping[str, str] | None) -> str | None:
    """Best available "data as of" stamp for a bulk file.

    Preference order: the response ``Last-Modified`` header, then the zip
    member's own modification time (FFIEC stamps it with the build time -- the
    live relationships zip carries 2026-07-27 04:01). design.md 10.3 / 12.6
    require the vintage of every upstream source on the Run Metadata sheet.
    """
    for key, value in dict(headers or {}).items():
        if str(key).lower() == "last-modified" and value:
            try:
                when = parsedate_to_datetime(str(value))
            except (TypeError, ValueError):
                when = None
            if when is not None:
                return when.date().isoformat()
    try:
        with zipfile.ZipFile(io.BytesIO(body)) as archive:
            stamps = [info.date_time for info in archive.infolist() if info.date_time]
        if stamps:
            newest = max(stamps)
            return date(newest[0], newest[1], newest[2]).isoformat()
    except (zipfile.BadZipFile, ValueError, OSError) as exc:
        logger.debug("could not read a vintage from the zip: %r", exc)
    return None


def _parse_nic_date(value: Any) -> date | None:
    """Parse NIC's date encodings: ``20250131``, ``01/31/2025``, ISO.

    ``99991231`` (NIC's open-ended sentinel) is returned as a real date so
    callers can compare it; :func:`_is_open` is the right test for "still in
    effect".
    """
    text = str(value or "").strip()
    if not text:
        return None
    text = text.split(" ")[0]
    if len(text) == 8 and text.isdigit():
        try:
            return date(int(text[:4]), int(text[4:6]), int(text[6:8]))
        except ValueError:
            return None
    for fmt in ("%m/%d/%Y", "%Y-%m-%d", "%m-%d-%Y"):
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def _to_float(value: Any) -> float | None:
    text = str(value or "").strip().replace(",", "").rstrip("%")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def _is_open(dt_end: str) -> bool:
    """True when a relationship is currently effective (design.md 4.2).

    ``99991231`` is the usual sentinel; a blank end date and any date far in the
    future are treated the same way.
    """
    text = str(dt_end or "").strip()
    if not text or text.startswith(OPEN_DT_END[:4]):
        return True
    parsed = _parse_nic_date(text)
    if parsed is None:
        return True  # unparseable: keep it rather than silently dropping a chain
    return parsed >= date.today()


# --------------------------------------------------------------------------- #
# Parsers -> parsed subsets
# --------------------------------------------------------------------------- #


def _parse_relationships(body: bytes, headers: Mapping[str, str] | None = None) -> dict:
    """Extract the currently-effective edges from ``CSV_RELATIONSHIPS.CSV``.

    design.md 8's "cache the parsed subset" in practice: the live file holds
    ~288k historical rows, of which ~36k are open. Only the open ones, and only
    six fields each, are kept.

    Each edge is ``[parent_rssd, offspring_rssd, pct_equity, ctrl_ind,
    dt_start, reln_lvl]``.
    """
    edges: list[list[Any]] = []
    names: dict[str, str] = {}
    total = 0
    for row, _member in _zip_rows(body):
        total += 1
        if not _is_open(_pick(row, _REL_DT_END)):
            continue
        parent = _pick(row, _REL_PARENT)
        offspring = _pick(row, _REL_OFFSPRING)
        if not parent or not offspring:
            continue
        edges.append(
            [
                parent,
                offspring,
                _to_float(_pick(row, _REL_PCT)),
                _pick(row, _REL_CTRL),
                _pick(row, _REL_DT_START),
                _pick(row, _REL_LEVEL),
            ]
        )
        # design.md 4.2 mentions name columns; absent from the current release,
        # harvested opportunistically if a future one restores them.
        parent_name = _pick(row, _REL_PARENT_NAME)
        if parent_name:
            names.setdefault(parent, parent_name)
        offspring_name = _pick(row, _REL_OFFSPRING_NAME)
        if offspring_name:
            names.setdefault(offspring, offspring_name)

    logger.info("NIC relationships: %d rows -> %d currently effective", total, len(edges))
    return {
        "edges": edges,
        "names": names,
        "row_count": total,
        "vintage": _zip_vintage(body, headers),
    }


def _parse_attributes(
    body: bytes,
    headers: Mapping[str, str] | None = None,
    keep: set[str] | None = None,
) -> dict:
    """Extract names / state / type from ``CSV_ATTRIBUTES_ACTIVE.CSV`` (design.md 4.2).

    Args:
        keep: when given, only these RSSDs are retained -- normally the RSSDs
            appearing in the open relationship graph, which is what keeps the
            parsed subset small (design.md 8).

    Column names are located by alias, so a release that renames ``NM_LGL`` or
    moves the state column still yields whatever it can rather than failing.
    """
    entities: dict[str, dict[str, str]] = {}
    total = 0
    for row, _member in _zip_rows(body):
        total += 1
        rssd = _pick(row, _ATTR_RSSD)
        if not rssd:
            continue
        if keep is not None and rssd not in keep:
            continue
        entities[rssd] = {
            "name": _pick(row, _ATTR_LEGAL_NAME) or _pick(row, _ATTR_SHORT_NAME),
            "short_name": _pick(row, _ATTR_SHORT_NAME),
            "state": _pick(row, _ATTR_STATE),
            "city": _pick(row, _ATTR_CITY),
            "entity_type": _pick(row, _ATTR_ENTITY_TYPE),
            "charter_type": _pick(row, _ATTR_CHARTER_TYPE),
        }
    logger.info("NIC attributes: %d rows -> %d entities retained", total, len(entities))
    return {"entities": entities, "row_count": total, "vintage": _zip_vintage(body, headers)}


def _parse_transformations(body: bytes, headers: Mapping[str, str] | None = None) -> dict:
    """Extract mergers / dissolutions / charter changes (design.md 4.2).

    Live header: ``#ID_RSSD_PREDECESSOR, ID_RSSD_SUCCESSOR, D_DT_TRANS,
    TRNSFM_CD, ACCT_METHOD, DT_TRANS``. The transformation code is preserved
    verbatim and left uninterpreted -- see :func:`terminated_rssds`.
    """
    terminations: list[dict[str, str]] = []
    for row, _member in _zip_rows(body):
        predecessor = _pick(row, _TRN_PREDECESSOR)
        if not predecessor:
            continue
        terminations.append(
            {
                "predecessor_rssd": predecessor,
                "successor_rssd": _pick(row, _TRN_SUCCESSOR),
                "dt_trans": _pick(row, _TRN_DATE),
                "trnsfm_cd": _pick(row, _TRN_CODE),
            }
        )
    logger.info("NIC transformations: %d records", len(terminations))
    return {
        "terminations": terminations,
        "row_count": len(terminations),
        "vintage": _zip_vintage(body, headers),
    }


# --------------------------------------------------------------------------- #
# The chain walk (design.md 4.2: "This is the key file")
# --------------------------------------------------------------------------- #


def _is_control_edge(pct: float | None, ctrl: str) -> bool:
    """True when a parent controls an offspring.

    Either a majority equity stake or NIC's control indicator (``CTRL_IND == 1``)
    qualifies; NIC reports a 0.00 equity share for plenty of relationships it
    nonetheless flags as controlling, and dropping those would lose real chains.
    """
    if pct is not None and pct >= MAJORITY_PCT:
        return True
    return str(ctrl).strip() == "1"


def _is_first_step_shaped(pct: float | None) -> bool:
    """True when a top-tier stake looks like a completed **first step**.

    design.md 1: a first step sells a *minority* (typically 40-49%) to the
    public while the top-tier keeps 51%+. So the structural signature is a
    partial majority -- ``50 <= pct < 100``. A 100% stake means no public
    minority exists at all and is ordinary holding-company plumbing.

    An unreported stake (0 or blank, paired with a control indicator) is kept
    for recall: NIC leaves ``PCT_EQUITY`` at 0.00 on a meaningful minority of
    controlling relationships, and a missed seed is worse than an extra one.

    This is an **equity** test. design.md 4.2 permits "structure and equity
    percentages only"; nothing here reads a name.
    """
    if pct is None or pct <= 0.0:
        return True
    return MAJORITY_PCT <= pct < 100.0


def _walk_chains(
    edges: Sequence[Sequence[Any]],
    entities: Mapping[str, Mapping[str, str]],
    fallback_names: Mapping[str, str],
    include_wholly_owned: bool,
) -> tuple[list[NicChain], int]:
    """Find ``top-tier -> mid-tier -> bank`` chains (design.md 4.2).

    A chain qualifies when:

    1. every edge is currently effective (already guaranteed -- only open edges
       reach this function) and controlling;
    2. the top-tier holder has **no** controlling parent of its own, i.e. it is
       genuinely the top of the structure;
    3. the mid-tier has at least one controlled subsidiary (the bank).

    Returns ``(emitted_chains, total_chains_found)`` so the caller can report
    how much the equity filter removed.
    """
    children: dict[str, list[tuple[str, float | None, str, str]]] = {}
    controlled_by: dict[str, list[str]] = {}
    for edge in edges:
        parent = str(edge[0])
        offspring = str(edge[1])
        pct = edge[2] if len(edge) > 2 else None
        pct = float(pct) if isinstance(pct, (int, float)) else _to_float(pct)
        ctrl = str(edge[3]) if len(edge) > 3 else ""
        dt_start = str(edge[4]) if len(edge) > 4 else ""
        if not _is_control_edge(pct, ctrl):
            continue
        children.setdefault(parent, []).append((offspring, pct, ctrl, dt_start))
        controlled_by.setdefault(offspring, []).append(parent)

    chains: list[NicChain] = []
    total = 0
    seen: set[tuple[str, str, str]] = set()
    for top, mids in children.items():
        if controlled_by.get(top):
            continue  # not a top-tier holder; it is controlled by someone else
        for mid_rssd, top_pct, _ctrl, dt_start in mids:
            banks = children.get(mid_rssd) or []
            if not banks:
                continue  # a two-level structure, not the chain design.md 4.2 wants
            for bank_rssd, mid_pct, _bctrl, _bstart in banks:
                total += 1
                if not include_wholly_owned and not _is_first_step_shaped(top_pct):
                    continue
                key = (top, mid_rssd, bank_rssd)
                if key in seen:
                    continue
                seen.add(key)
                chains.append(
                    NicChain(
                        parent_rssd=top,
                        mid_rssd=mid_rssd,
                        bank_rssd=bank_rssd,
                        pct_equity=top_pct,
                        mid_pct_of_bank=mid_pct,
                        parent_name=_name_of(top, entities, fallback_names),
                        mid_name=_name_of(mid_rssd, entities, fallback_names),
                        bank_name=_name_of(bank_rssd, entities, fallback_names),
                        state=_state_of(mid_rssd, bank_rssd, entities),
                        dt_start=dt_start or None,
                    )
                )
    chains.sort(key=lambda c: (c.mid_name or "", c.mid_rssd))
    return chains, total


def _name_of(
    rssd: str, entities: Mapping[str, Mapping[str, str]], fallback: Mapping[str, str]
) -> str:
    record = entities.get(rssd) or {}
    return str(record.get("name") or record.get("short_name") or fallback.get(rssd) or "")


def _state_of(
    mid_rssd: str, bank_rssd: str, entities: Mapping[str, Mapping[str, str]]
) -> str | None:
    """Prefer the mid-tier's state, fall back to the bank's."""
    for rssd in (mid_rssd, bank_rssd):
        state = str((entities.get(rssd) or {}).get("state") or "").strip()
        if state:
            return state.upper()[:2] if len(state) <= 2 else state
    return None


def _chain_to_candidate(chain: NicChain) -> Candidate:
    """Emit the **mid-tier** as the pipeline candidate (design.md 4.2, Stage 1).

    The mid-tier stock holding company is the entity that would carry a ticker
    and file with EDGAR, so it is what Stage 3 maps and Stage 4 classifies. The
    top-tier and bank RSSDs ride along in ``raw`` -- Stage 3 needs the bank to
    bridge through FDIC (design.md 5), and status.py needs the top-tier RSSD to
    ask whether it terminated (:func:`terminated_rssds`).

    ``name`` may be empty when ``CSV_ATTRIBUTES_ACTIVE`` was unavailable; that is
    the documented degraded mode, and the RSSDs still make the row matchable.
    """
    return Candidate(
        source="nic",
        name=chain.mid_name or f"RSSD {chain.mid_rssd}",
        ticker=None,  # NIC carries no ticker; design.md 4.3 supplies it
        cik=None,
        rssd=chain.mid_rssd,
        fdic_cert=None,
        state=chain.state,
        raw={
            "parent_rssd": chain.parent_rssd,
            "bank_rssd": chain.bank_rssd,
            "pct_equity": chain.pct_equity,
            "mid_pct_of_bank": chain.mid_pct_of_bank,
            "parent_name": chain.parent_name,
            "mid_name": chain.mid_name,
            "bank_name": chain.bank_name,
            "dt_start": chain.dt_start,
            "source_url": RELATIONSHIPS_URL,
        },
    )
