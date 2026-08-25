"""FDIC BankFind institution API (design.md 4.4, Stage 6 enrichment).

Endpoint::

    https://banks.data.fdic.gov/api/institutions
        ?filters=...&search=...
        &fields=CERT,NAME,CITY,STALP,ASSET,CHARTER,BKCLASS,ACTIVE,FED_RSSD
        &limit=...

=============================================================================
CRITICAL -- FDIC HAS NO MHC FLAG. NEVER CLASSIFY FROM THIS MODULE. (4.4)
=============================================================================

design.md 4.4 is emphatic: BankFind "has no MHC flag. Use it for assets, state,
charter class, and to sanity-check that the bank is still active. Do not classify
from it." Nothing in this module infers, guesses, or reports mutual-holding-company
status, and nothing here may ever be promoted into an ``IS_MHC`` decision. The
determination is made in ``classify.py`` from EDGAR filings alone (design.md 6).

This module has exactly three jobs:

1. **Stage 6 enrichment** (design.md 5) -- ``total_assets_usd``, ``state`` and
   charter class for the output schema (design.md 10.1).
2. **The is-the-bank-still-active check** -- design.md 6's negative filter "Bank
   subsidiary inactive per FDIC -> drop" reads :attr:`FdicInstitution.active`.
   Inactive institutions are still *returned* (ranked lower) so the caller can
   record the exclusion on the Audit sheet rather than silently losing the row.
3. **The RSSD <-> CERT bridge for Stage 3** (design.md 5) -- ``FED_RSSD`` comes
   back on the same record as ``CERT`` for free, and design.md 5 calls the FDIC
   CERT bridge one of the two ways to confirm an RSSD-to-CIK match. Note the
   RSSD returned is the *bank's*, not the mid-tier holding company's.

design.md 13 warns that a charter conversion rides along with a second step
(Lake Shore went from a federal savings bank to a NY commercial bank), so
``charter_class`` is reported for the audit trail and must not be treated as
evidence of anything by itself.

Network access goes through :class:`~http_client.Fetcher` with ``kind="fdic"``
(design.md 4.3/8) -- that is where the shared rate limiter and the mandatory
User-Agent live. This module never constructs a session of its own.

Failure policy: enrichment is optional. Every public function catches
:class:`~http_client.FetchError`, logs a warning and returns ``None`` / ``[]``.
A BankFind outage costs the run an assets column, not the run.

Live API notes (verified against the ``institutions_20260724`` index):

* The response nests each record one level deep::

      {"meta": {...}, "data": [{"data": {...field values...}, "score": 0}], "totals": {"count": N}}

  ``_records`` unwraps that and tolerates a flat ``data`` list too.
* ``ASSET`` is denominated in **thousands of dollars** and is absent entirely on
  some (mostly long-inactive) institutions -- see :func:`_asset_to_usd`.
* ``CERT`` comes back as a JSON *number*, ``FED_RSSD`` as a *string*. Both are
  normalized to ``str`` here because design.md 10.1 types them as strings.
* ``ACTIVE`` is ``1``/``0``, not a JSON boolean.
* The fuzzy ``search`` parameter caps its candidate set at ~10 records regardless
  of ``limit``, and a ``filters=STALP:XX`` clause is applied *after* that cap --
  so a one-word query can be crowded out entirely (``NAME:"winchester"`` +
  ``STALP:MA`` returns nothing even though Winchester Savings Bank, MA exists).
  :func:`search_by_name` works around this by probing several query forms; see
  :func:`_query_probes`.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import urlencode

from http_client import FetchError, Fetcher

logger = logging.getLogger(__name__)

__all__ = [
    "BANKFIND_URL",
    "FDIC_FIELDS",
    "DEFAULT_TTL_DAYS",
    "FdicInstitution",
    "lookup_by_cert",
    "search_by_name",
    "normalize_bank_name",
    "score_name_match",
]

#: design.md 4.4. Verified live: 200, JSON, no auth, no API key.
BANKFIND_URL = "https://banks.data.fdic.gov/api/institutions"

#: The design.md 4.4 field list, plus two additions:
#:
#: * ``FED_RSSD`` -- the cheapest RSSD <-> CERT bridge for Stage 3 (design.md 5).
#: * ``BKCLASS`` -- the actual FDIC *charter class* ("SA", "SB", "NM", "N", ...).
#:   design.md 4.4 asks for "charter class"; the ``CHARTER`` field is the OCC/OTS
#:   charter *number* (e.g. "704544", or "0" for state charters), which is not it.
#:   Both are requested and :attr:`FdicInstitution.charter_class` prefers BKCLASS.
FDIC_FIELDS = "CERT,NAME,CITY,STALP,ASSET,CHARTER,BKCLASS,ACTIVE,FED_RSSD"

#: Cache TTL (design.md 8). Institution attributes move on the call-report cycle,
#: so this source is treated like the other quarterly feeds rather than like a
#: filing document. Callers may pass the config TTL instead.
DEFAULT_TTL_DAYS = 30

#: Rows requested per query. The fuzzy ``search`` backend returns at most ~10
#: candidates whatever this says; it only binds on ``filters``-only queries.
_SEARCH_LIMIT = 25

#: A candidate at or above this score is a confident enough hit to stop probing
#: alternate query forms. Tuned against the design.md 11 golden set.
_STRONG_MATCH = 0.75


# --------------------------------------------------------------------------- #
# Name normalization (exported -- Stage 3 reuses it)
# --------------------------------------------------------------------------- #

#: Corporate wrappers and the generic banking words design.md's Stage 3 name
#: match must see through. A holding company ("Greene County Bancorp") and its
#: bank ("The Bank of Greene County") share only the distinctive core, so the
#: core is what both sides get reduced to.
_CORPORATE_TOKENS = frozenset(
    {
        "bancorp", "bancorporation", "bancorpinc", "bancshares", "bankshares",
        "banc", "bank", "banks", "banking", "savings", "saving", "financial",
        "finance", "corp", "corporation", "incorporated", "inc", "company",
        "companies", "co", "holding", "holdings", "group", "ltd", "limited",
        "llc", "plc", "mhc",
    }
)

#: Structural filler: articles, prepositions and charter-form suffixes. These
#: carry no identifying signal on either side of a match.
_STOPWORDS = frozenset(
    {
        "the", "of", "and", "a", "an", "at", "for", "in", "on", "to",
        "association", "associations", "assn", "assoc", "loan", "loans",
        "na", "fsb", "ssb", "sb", "fa", "sla",
    }
)

#: Everything dropped by the aggressive pass. Kept separate so the lighter
#: fallback pass (below) can drop only the structural half.
_DROP_TOKENS = _CORPORATE_TOKENS | _STOPWORDS

_PUNCT_RE = re.compile(r"[^\w\s]+")
_WS_RE = re.compile(r"\s+")


def normalize_bank_name(name: str) -> str:
    """Reduce a bank or holding-company name to its distinctive core.

    Exported because design.md 5 makes Stage 3 ("RSSD <-> CIK <-> ticker (name
    fuzzy-match + FDIC CERT bridge)") the hard stage, and both sides of that
    match must be normalized the same way or the comparison is meaningless.

    The transform, in order:

    1. lowercase, expand ``&`` to ``and``, strip punctuation (so ``"M.H.C."``,
       ``"Bank, N.A."`` and ``"Savings & Loan"`` all tokenize cleanly);
    2. drop corporate wrappers -- ``The``, ``Bank``, ``Savings``, ``Financial``,
       ``Bancorp`` and their relatives (see :data:`_CORPORATE_TOKENS`);
    3. drop structural filler -- ``of``, ``and``, ``Association``, ``N.A.``,
       ``FSB`` (see :data:`_STOPWORDS`);
    4. collapse whitespace.

    ``"Greene County Bancorp"`` and ``"The Bank of Greene County"`` both become
    ``"greene county"``, which is the whole point.

    Deliberately *not* dropped: ``federal``, ``national``, ``state``, ``trust``,
    ``first``, ``community`` and the like. They read as filler but they are the
    only thing separating dozens of otherwise identical names, and removing them
    manufactures false ties.

    Degradation: if the aggressive pass consumes every token (``"The Savings
    Bank"``), it retries dropping only the structural filler, then falls back to
    the punctuation-stripped original. The result is never empty for non-empty
    input, so a caller can always build a query from it.
    """
    if not name:
        return ""

    text = str(name).lower().replace("&", " and ")
    text = _PUNCT_RE.sub(" ", text)
    tokens = [t for t in _WS_RE.split(text) if t]
    if not tokens:
        return ""

    core = [t for t in tokens if t not in _DROP_TOKENS]
    if not core:
        # "The Savings Bank" / "Bancorp Inc" -- keep the banking words rather
        # than return nothing at all.
        core = [t for t in tokens if t not in _STOPWORDS]
    if not core:
        core = tokens
    return " ".join(core)


def score_name_match(query: str, candidate: str) -> float:
    """Score ``candidate`` against ``query`` on their normalized forms, 0.0-1.0.

    Exported alongside :func:`normalize_bank_name` so Stage 3 can re-score a
    candidate without a second API call, and so the accept/reject threshold lives
    with the ranking rather than being reinvented per call site.

    Three signals, blended:

    * **containment** -- what fraction of the query's tokens appear in the
      candidate. Weighted highest, because the FDIC name is routinely *longer*
      than the query ("Third Federal Savings and Loan Association of Cleveland"
      for "Third Federal Savings") and length alone must not be penalized.
    * **Jaccard** -- symmetric token overlap, which does penalize extra tokens,
      so "Greene County Commercial Bank" ranks below "The Bank of Greene County".
    * **character ratio** -- :class:`difflib.SequenceMatcher` on the normalized
      strings, to survive spelling and spacing drift.

    An exact normalized match returns ``1.0``; anything else is capped just below
    it, so an exact hit always sorts first. A whole-phrase containment bonus
    lifts substring matches above coincidental token overlap.
    """
    q = normalize_bank_name(query)
    c = normalize_bank_name(candidate)
    if not q or not c:
        return 0.0
    if q == c:
        return 1.0

    q_tokens = set(q.split())
    c_tokens = set(c.split())
    shared = q_tokens & c_tokens
    containment = len(shared) / len(q_tokens)
    jaccard = len(shared) / len(q_tokens | c_tokens)
    ratio = SequenceMatcher(None, q, c).ratio()

    score = 0.45 * containment + 0.25 * jaccard + 0.30 * ratio
    if q in c or c in q:
        score += 0.10
    return min(score, 0.99)


# --------------------------------------------------------------------------- #
# Result
# --------------------------------------------------------------------------- #


@dataclass
class FdicInstitution:
    """One BankFind institution record (design.md 4.4).

    Enrichment only. There is no MHC field on this dataclass and there must never
    be one -- see the module docstring.

    Attributes:
        cert: FDIC certificate number as a string (design.md 10.1 ``fdic_cert``).
        name: the institution's legal name as FDIC carries it -- the *bank*, not
            the mid-tier holding company that files with EDGAR.
        city: ``CITY``.
        state: ``STALP``, the two-letter state code (design.md 10.1 ``state``).
        total_assets_usd: total assets in **dollars** (design.md 10.1). ``None``
            when FDIC omits ``ASSET``, which happens on some inactive records.
        charter_class: ``BKCLASS`` when present ("SA" federal savings, "SB" state
            savings, "NM"/"SM" state commercial, "N" national), else the raw
            ``CHARTER`` number. design.md 13: not evidence of anything alone.
        active: ``ACTIVE == 1``. This is the only thing design.md 4.4 lets this
            module gate on -- design.md 6's "Bank subsidiary inactive per FDIC
            -> drop" negative filter.
        rssd: ``FED_RSSD``, the *bank's* RSSD -- the Stage 3 CERT bridge
            (design.md 5). ``None`` when FDIC has no RSSD on file.
        match_score: how well :func:`search_by_name` thought this row matched the
            query, 0.0-1.0; ``1.0`` for a direct :func:`lookup_by_cert`. Stage 3
            should threshold on this rather than trusting rank order blindly.
    """

    cert: str
    name: str
    city: str
    state: str
    total_assets_usd: int | None
    charter_class: str
    active: bool
    rssd: str | None
    match_score: float = 1.0


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def lookup_by_cert(
    fetcher: Fetcher,
    cert: str | int,
    *,
    ttl_days: float = DEFAULT_TTL_DAYS,
) -> FdicInstitution | None:
    """Fetch one institution by FDIC certificate number (design.md 4.4).

    The exact-key path: when Stage 3 already has a CERT (from a 10-K, or from a
    previous run's output), this is the cheap way to refresh assets, state and
    the active flag, and to pick up ``FED_RSSD`` for the RSSD bridge.

    Args:
        fetcher: the project's only network path. Used with ``kind="fdic"``.
        cert: certificate number; ``"30012"``, ``30012`` and ``"CERT 30012"`` all
            work -- non-digits are stripped.
        ttl_days: cache freshness window (design.md 8).

    Returns:
        The :class:`FdicInstitution`, or ``None`` if the cert is unparseable,
        unknown to FDIC, or the API call failed. Never raises on an ordinary
        upstream failure -- design.md 4.4 makes this enrichment, so a miss
        degrades a column rather than the run.
    """
    digits = re.sub(r"\D", "", str(cert or ""))
    if not digits:
        logger.warning("FDIC lookup_by_cert: %r contains no digits; skipping", cert)
        return None

    url = _build_url({"filters": f"CERT:{digits}", "limit": 1})
    records = _query(fetcher, url, ttl_days=ttl_days) or []
    if not records:
        logger.info("FDIC: no institution for CERT %s", digits)
        return None

    institution = _to_institution(records[0], match_score=1.0)
    if institution is None:
        return None
    logger.debug(
        "FDIC CERT %s -> %s (%s, %s) active=%s rssd=%s",
        institution.cert, institution.name, institution.city, institution.state,
        institution.active, institution.rssd,
    )
    return institution


def search_by_name(
    fetcher: Fetcher,
    name: str,
    state: str | None = None,
    *,
    ttl_days: float = DEFAULT_TTL_DAYS,
    limit: int = 10,
) -> list[FdicInstitution]:
    """Find institutions by name, ranked best-match first (design.md 5, Stage 3).

    Built for Stage 3 entity linking, where the input is usually a *holding
    company* name from the NY Fed PDF or EDGAR ("Greene County Bancorp") and the
    target is a *bank* name in FDIC's index ("The Bank of Greene County"). The
    query name is therefore reduced with :func:`normalize_bank_name` before it is
    sent, and every result is ranked with :func:`score_name_match` against that
    same normalized form.

    Args:
        fetcher: the project's only network path. Used with ``kind="fdic"``.
        name: the raw name to look up; normalization happens here.
        state: two-letter state code. Passed as ``filters=STALP:XX`` *and*
            re-checked client-side, since the server-side filter is applied after
            the fuzzy search has already truncated its candidate set.
        ttl_days: cache freshness window (design.md 8).
        limit: maximum results to return after ranking.

    Returns:
        Ranked :class:`FdicInstitution` list, best match first; ``[]`` on an
        empty/unusable name, no hits, or an API failure. Never raises on an
        ordinary upstream failure.

    Ranking is ``match_score`` descending, then **active before inactive**, then
    total assets descending. The active tiebreak matters: "The Bank of Greene
    County" (NY, active) and "The Greene County Bank" (MO, closed) normalize
    identically, and design.md 11 wants the live one.

    Inactive institutions are returned, not filtered. design.md 6 drops a
    candidate whose bank is inactive, but design.md 5 insists the drop be logged
    to the Audit sheet rather than happening silently, which needs the record.
    """
    normalized = normalize_bank_name(name)
    if not normalized:
        logger.warning("FDIC search_by_name: %r normalizes to nothing; skipping", name)
        return []

    state_code = _normalize_state(state)
    found: dict[str, FdicInstitution] = {}

    for probe in _query_probes(name, normalized):
        params: dict[str, Any] = {
            "search": f'NAME:"{probe}"',
            "limit": _SEARCH_LIMIT,
        }
        if state_code:
            params["filters"] = f"STALP:{state_code}"

        records = _query(fetcher, _build_url(params), ttl_days=ttl_days)
        if records is None:
            # BankFind is down, not merely silent -- the other probes would only
            # replay the same failure and its retry budget.
            break
        for record in records:
            institution = _to_institution(record, match_score=0.0)
            if institution is None:
                continue
            # Defensive: the server-side STALP filter is unreliable in
            # combination with `search`, so enforce the state here too.
            if state_code and institution.state.upper() != state_code:
                continue
            institution.match_score = score_name_match(normalized, institution.name)
            previous = found.get(institution.cert)
            if previous is None or institution.match_score > previous.match_score:
                found[institution.cert] = institution

        # Stop probing as soon as one query form produced a confident hit; the
        # remaining forms only exist to rescue the misses.
        if any(i.match_score >= _STRONG_MATCH for i in found.values()):
            break

    ranked = sorted(
        found.values(),
        key=lambda i: (-i.match_score, not i.active, -(i.total_assets_usd or 0), i.name),
    )[:limit]

    if ranked:
        logger.info(
            "FDIC search %r (normalized %r, state=%s): %d hits, best %s (cert %s, %.2f)",
            name, normalized, state_code or "-", len(ranked),
            ranked[0].name, ranked[0].cert, ranked[0].match_score,
        )
    else:
        logger.info(
            "FDIC search %r (normalized %r, state=%s): no hits",
            name, normalized, state_code or "-",
        )
    return ranked


# --------------------------------------------------------------------------- #
# Query construction
# --------------------------------------------------------------------------- #

#: Generic bank-name tails appended to the normalized core as escalation probes.
#: FDIC's fuzzy search scores a longer phrase match far higher than a single
#: token, which is what rescues a name whose core is a common place name.
_SUFFIX_PROBES = ("savings bank", "bank")


def _query_probes(raw_name: str, normalized: str) -> list[str]:
    """Ordered query strings to try against ``search=NAME:"..."``.

    ``search`` behaves as a fuzzy *phrase* match on NAME, and its candidate set
    is capped at roughly ten records before ``filters`` is applied. Two failure
    modes follow, and this probe list answers both:

    * A corporate name never appears verbatim in FDIC's index --
      ``NAME:"Greene County Bancorp"`` returns zero rows. Hence the normalized
      core (``"greene county"``) goes first; it is the form that actually hits.
    * A one-word core gets crowded out of the capped set by same-named *cities*
      -- ``NAME:"winchester"`` returns ten Winchester-the-city banks in OH/KY/TN
      and misses Winchester Savings Bank, MA entirely. Hence the suffixed probes
      (``"winchester savings bank"``), which score as a longer phrase and win.

    Order: normalized core, then the punctuation-stripped original when it
    differs (it is the winning form when the input already *is* a bank name, e.g.
    "Bogota Savings Bank"), then the suffixed variants. Callers stop early on a
    confident hit, so the tail probes usually cost nothing, and repeated runs are
    served from the cache either way.
    """
    cleaned = _WS_RE.sub(" ", _PUNCT_RE.sub(" ", str(raw_name).lower())).strip()

    probes: list[str] = [normalized]
    if cleaned and cleaned != normalized:
        probes.append(cleaned)
    for suffix in _SUFFIX_PROBES:
        candidate = f"{normalized} {suffix}"
        if candidate != cleaned:
            probes.append(candidate)

    seen: set[str] = set()
    ordered = [p for p in probes if p and not (p in seen or seen.add(p))]
    logger.debug("FDIC probes for %r: %s", raw_name, ordered)
    return ordered


def _build_url(params: dict[str, Any]) -> str:
    """Build a BankFind URL with a stable parameter order.

    Ordering is deterministic because :class:`~cache.Cache` keys on
    ``sha256(url)`` (design.md 8) -- two logically identical queries must produce
    byte-identical URLs or the cache never hits.
    """
    merged: dict[str, Any] = dict(params)
    merged.setdefault("fields", FDIC_FIELDS)
    merged.setdefault("format", "json")
    return f"{BANKFIND_URL}?{urlencode(sorted(merged.items()), doseq=False)}"


def _normalize_state(state: str | None) -> str | None:
    """Coerce a state argument to a two-letter uppercase code, or ``None``."""
    if not state:
        return None
    code = re.sub(r"[^A-Za-z]", "", str(state)).upper()
    if len(code) != 2:
        logger.warning("FDIC: ignoring unusable state filter %r", state)
        return None
    return code


# --------------------------------------------------------------------------- #
# Transport + parsing
# --------------------------------------------------------------------------- #


def _query(fetcher: Fetcher, url: str, *, ttl_days: float) -> list[dict[str, Any]] | None:
    """Run one BankFind query and return its unwrapped field dicts.

    All network access is via ``Fetcher`` with ``kind="fdic"`` (design.md 4.3/8),
    so the shared rate limiter, the mandatory User-Agent, retries and the cache
    all apply. :class:`~http_client.FetchError` is swallowed with a warning:
    design.md 4.4 makes this source enrichment, and losing it must not abort a run.

    Returns ``None`` -- distinct from ``[]`` -- when the fetch itself failed, so
    :func:`search_by_name` can tell "BankFind is down" from "no such bank" and
    stop burning the retry budget on the remaining probes.
    """
    try:
        payload = fetcher.get_json(url, kind="fdic", ttl_days=ttl_days)
    except FetchError as exc:
        logger.warning("FDIC BankFind unavailable (%s); continuing without enrichment", exc)
        return None

    records = _records(payload)
    logger.debug("FDIC query returned %d records: %s", len(records), url)
    return records


def _records(payload: Any) -> list[dict[str, Any]]:
    """Unwrap BankFind's doubly-nested ``data`` envelope.

    The live shape is ``{"data": [{"data": {...}, "score": 0.0}, ...],
    "totals": {"count": N}}``. A flat ``{"data": [{...}]}`` is accepted too, so a
    future flattening of the API does not break the parser, and anything
    unrecognized yields ``[]`` rather than an exception.
    """
    if not isinstance(payload, dict):
        logger.debug("FDIC: unexpected payload type %s", type(payload).__name__)
        return []
    rows = payload.get("data")
    if not isinstance(rows, list):
        logger.debug("FDIC: payload has no 'data' list")
        return []

    out: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        inner = row.get("data")
        out.append(inner if isinstance(inner, dict) else row)
    return out


def _to_institution(record: dict[str, Any], *, match_score: float) -> FdicInstitution | None:
    """Map one field dict onto :class:`FdicInstitution`, or ``None`` if unusable.

    A record without a CERT cannot be joined to anything downstream, so it is
    dropped with a debug line. Every other field degrades to a default rather
    than failing the batch -- a malformed row must not cost the caller its
    other results.
    """
    if not isinstance(record, dict):
        return None
    cert = _clean(record.get("CERT"))
    if not cert:
        logger.debug("FDIC: skipping record with no CERT: %r", record)
        return None

    # BKCLASS is the charter *class* design.md 4.4 asks for; CHARTER is the
    # OCC/OTS charter number and is only a fallback ("0" for state charters).
    charter_class = _clean(record.get("BKCLASS")) or _clean(record.get("CHARTER"))

    return FdicInstitution(
        cert=cert,
        name=_clean(record.get("NAME")),
        city=_clean(record.get("CITY")),
        state=_clean(record.get("STALP")).upper(),
        total_assets_usd=_asset_to_usd(record.get("ASSET")),
        charter_class=charter_class,
        active=_to_bool(record.get("ACTIVE")),
        rssd=_clean(record.get("FED_RSSD")) or None,
        match_score=match_score,
    )


def _asset_to_usd(value: Any) -> int | None:
    """Convert FDIC's ``ASSET`` to whole dollars.

    **FDIC reports ASSET in THOUSANDS of dollars**, so this multiplies by 1000.
    design.md 10.1 types ``total_assets_usd`` as an int in dollars and design.md
    10.3 formats it ``$#,##0``; shipping the raw field would understate every
    bank in the output by three orders of magnitude. Verified live: Third Federal
    Savings and Loan of Cleveland reports ``ASSET = 17468430``, i.e. $17.5B.

    ``None`` for a missing or unparseable value -- FDIC omits ``ASSET`` entirely
    on some inactive institutions.
    """
    if value is None or value == "":
        return None
    try:
        thousands = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        logger.debug("FDIC: unparseable ASSET value %r", value)
        return None
    if thousands != thousands:  # NaN
        return None
    return int(round(thousands * 1000))  # ASSET is in thousands of dollars


def _to_bool(value: Any) -> bool:
    """Interpret FDIC's ``ACTIVE`` flag, which is ``1``/``0``, not a JSON bool."""
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    text = _clean(value).lower()
    return text in {"1", "y", "yes", "true", "active"}


def _clean(value: Any) -> str:
    """Stringify and collapse whitespace; ``None`` becomes ``""``.

    ``CERT`` arrives as a JSON number and ``FED_RSSD`` as a string; design.md
    10.1 types both as strings, so everything is normalized through here.
    """
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return _WS_RE.sub(" ", str(value)).strip()
