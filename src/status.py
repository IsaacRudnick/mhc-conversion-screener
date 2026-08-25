"""Stage 5: the second-step conversion state machine (design.md 7).

PURE MODULE -- no network, no ``http_client`` import, no disk I/O.

Like classify.py, everything here is a function of filing metadata and filing
text that ``main.py`` has already fetched and cached. design.md 8 requires that
"re-running with a changed regex should not re-download 400 filings", and that is
only true if the matching logic is completely separable from the fetching layer.
Importing classify.py is fine -- it is pure too.

The machine (design.md 7)::

    MHC_ACTIVE
       -> ANNOUNCED     8-K carrying a "Plan of Conversion and Reorganization"
       -> IN_OFFERING   S-1/424B3 for the conversion, usually by a NEW CIK
       -> CONVERTED     affirmative completion evidence  -> dropped from primary

Three things verified against live EDGAR shaped this module, and each is called
out at its constant:

1. **The successor is not always a new entity.** Rhinebeck (RBKB, design.md 11)
   filed its own second-step S-1 on 2026-03-13 under its *existing* CIK 1751783,
   because the mid-tier was already a Maryland corporation and only the MHC has
   to disappear. :func:`find_successor` correctly returns ``None`` for RBKB, so
   IN_OFFERING must also be reachable from a same-CIK offering document.

2. **The announcement 8-K is not always Item 8.01.** design.md 7 keys ANNOUNCED
   on "8-K Item 8.01"; Columbia's plan-adoption 8-K of 2026-02-02 is Item
   1.01/7.01. The exhibit/body phrase is therefore the trigger and the item list
   is corroboration -- see :data:`ANNOUNCEMENT_ITEMS`.

3. **A successor's first 10-Q does NOT mean CONVERTED.** design.md 7 says it
   does; live filings say otherwise. See :data:`SHELL_REGISTRANT_PATTERNS`.

Note for main.py: ``company_tickers.json`` re-points the ticker at the SUCCESSOR
as soon as one registers (CLBK -> 2115119, LSBK -> 2059653) while the incumbent
keeps filing under its own CIK. Key the pipeline on the incumbent CIK and take
``successor_cik`` from :class:`~models.StatusResult`, never from the ticker map.

Every regex is a module-level named constant carrying a comment that quotes the
real filing text it was measured against (design.md 13: "Optimize for
auditability over throughput").
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import Any, Iterable, Pattern, Sequence

from classify import describes_completed_second_step, normalize_text
from models import Status, StatusResult

logger = logging.getLogger(__name__)

__all__ = [
    # public API
    "determine_status",
    "find_successor",
    # individually testable pieces
    "StatusEvidence",
    "normalize_name",
    "name_cores",
    "successor_name_patterns",
    "looks_like_shell_registrant",
    # tuning constants
    "SUCCESSOR_CIK_FLOOR",
    "SUCCESSOR_CIK_MIN_GAP",
    "SUCCESSOR_S1_PATTERNS",
    "SUCCESSOR_ENTITY_SUFFIXES",
    "MARYLAND_SUFFIX_RE",
    "PLAN_OF_CONVERSION_RE",
    "ANNOUNCEMENT_ITEMS",
    "OFFERING_COMMENCED_PATTERNS",
    "OFFERING_FORMS",
    "SHARES_BEGAN_TRADING_PATTERNS",
    "COMPLETION_ITEMS",
    "SHELL_REGISTRANT_PATTERNS",
    "FORWARD_LOOKING_GUARD_RE",
    "STATUS_RANK",
    "FORM_8K12B",
    "FORM_15_FAMILY",
    "FORM_25_FAMILY",
    "STRUCTURAL_FORMS",
    "HOLDERS_OF_RECORD_NONE_RE",
    "AS_SUCCESSOR_TO_RE",
]


def _c(pattern: str) -> Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


#: Monotonic ordering of the design.md 7 machine. A company advances through
#: these in sequence and never moves backwards, which is why
#: :func:`determine_status` resolves competing evidence by taking the highest
#: rank reached rather than simply the newest filing: an incumbent keeps issuing
#: routine Item 8.01 8-Ks while its offering is live, and those must not demote
#: an already-evidenced IN_OFFERING back to ANNOUNCED. Within the winning rank,
#: the EARLIEST dated evidence supplies ``status_date`` / ``status_source_url``,
#: because design.md 10.1 defines status_date as "Date of the triggering filing"
#: -- the filing that caused the transition, not the newest one restating it.
STATUS_RANK: dict[Status, int] = {
    Status.MHC_ACTIVE: 0,
    Status.ANNOUNCED: 1,
    Status.IN_OFFERING: 2,
    Status.CONVERTED: 3,
}


# --------------------------------------------------------------------------- #
# Forward-looking guard
#
# Announcement and pre-closing 8-Ks describe the completion in the future tense
# using almost the same words as the completion 8-K itself. The two Lake Shore
# filings ten days apart are the canonical pair:
#
#   2025-07-08 (NOT complete): "announcing that the conversion of Lake Shore,
#     MHC from mutual to stock form and the related stock offering ... is
#     expected to close on July 18, 2025"
#   2025-07-18 (COMPLETE):     "announce the closing of the conversion of Lake
#     Shore, MHC from mutual to stock form, the related stock offering by the
#     Company ..."
#
# and Columbia's successor 8-K of 2026-07-17 says "The transactions are
# scheduled to close on July 20, 2026." -- still not closed.
# --------------------------------------------------------------------------- #

#: How far back of a match to inspect for future-tense markers.
GUARD_WINDOW_CHARS = 180

#: Future/conditional markers that veto a completion match.
#:
#: ``upon``, ``following`` and ``pending`` are load-bearing and were each added
#: after a measured false CONVERTED on a real filing:
#:   CLBK 8-K 2026-02-02: "**Upon the** completion of the Conversion, the Holding
#:     Company will succeed to the rights and obligations of the MHC"
#:   CLBK 8-K 2026-05-11: "to acquire Northfield Bancorp ... immediately **upon**
#:     completion of the second-step conversion"
#:   LSBK 8-K 2025-06-27: "**Upon** consummation of the Conversion, the Registrant
#:     will own all of the issued and outstanding shares"
#:   LSBK 8-K 2025-03-14: "**Following** completion of the second-step conversion,
#:     the Company intends to resume paying cash dividends"
#: -- note the bare "Following completion", with no "the", which is why the
#: marker is the single word and not the phrase.
FORWARD_LOOKING_GUARD_RE = _c(
    r"\b(?:expects?\s+to|expected\s+to|anticipat\w+|scheduled\s+to|intends?\s+to|"
    r"proposed?|proposes|planned|plans\s+to|upon|following|once|when|"
    r"if|would|could|may|might|subject\s+to|pending|prior\s+to|before|until)\b"
    r"|\bwill\b"
)

#: Past-tense cues that override the guard. A genuine completion sentence often
#: opens with a temporal clause that reads as forward-looking -- "Upon completion
#: of the conversion, **which occurred on** July 14, 2021, ..." -- so an explicit
#: past-tense marker in the same clause wins. Mirrors
#: :data:`classify.PAST_COMPLETION_OVERRIDE_RE`; kept local so status.py's guard
#: stays independently tunable.
PAST_COMPLETION_OVERRIDE_RE = _c(
    r"\b(?:which\s+occurred\s+on|occurred\s+on|was\s+completed|were\s+completed|"
    r"has\s+been\s+completed|have\s+been\s+completed|was\s+consummated|"
    r"were\s+consummated|became\s+effective|closed\s+on|announce\s+the\s+closing)\b"
)

_SENTENCE_BOUNDARY_RE = re.compile(r"[.;:]\s")


def _guard_window(text: str, start: int) -> str:
    """The clause immediately preceding ``start``, trimmed at a sentence break."""
    window = text[max(0, start - GUARD_WINDOW_CHARS) : start]
    boundaries = list(_SENTENCE_BOUNDARY_RE.finditer(window))
    if boundaries:
        window = window[boundaries[-1].end() :]
    return window


def _is_forward_looking(text: str, start: int) -> bool:
    """True when the match at ``start`` sits inside future-tense language."""
    window = _guard_window(text, start)
    if not FORWARD_LOOKING_GUARD_RE.search(window):
        return False
    return not PAST_COMPLETION_OVERRIDE_RE.search(window)


def _first_unguarded(patterns: Iterable[tuple[str, Pattern[str]]], text: str) -> tuple[str, str] | None:
    """First ``(pattern_name, matched_phrase)`` that survives the guard."""
    for name, rx in patterns:
        for m in rx.finditer(text):
            if _is_forward_looking(text, m.start()):
                logger.debug("status pattern %s suppressed as forward-looking", name)
                continue
            return name, m.group(0)[:200]
    return None


# --------------------------------------------------------------------------- #
# Name normalization (used only for successor matching, never to classify)
# --------------------------------------------------------------------------- #

#: Corporate/charter noise stripped before comparing entity names. ``MD`` is here
#: because EDGAR appends "/MD/" to a reincorporated registrant's name; that
#: suffix is captured separately as a positive signal by :data:`MARYLAND_SUFFIX_RE`.
_NAME_NOISE_RE = _c(
    r"\b(?:inc|incorporated|corp|corporation|company|co|llc|the|new|old|"
    r"md|de|ny|nj|ma|sc|wi|nh)\b\.?"
)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9 ]+")
_WS_RE = re.compile(r"\s+")

#: Words that make a name an *institution* rather than the holding company, and
#: which must be stripped to recover the brand core: "Lake Shore Savings Bank"
#: -> "lake shore", "Columbia Bank" -> "columbia".
_INSTITUTION_WORDS_RE = _c(
    r"\b(?:savings|saving|bank|banking|federal|national|association|"
    r"mutual|holding|trust|financial|bancorp|bancorporation|bancshares|"
    r"bankshares|mhc|s&l|loan)\b"
)

#: Holding-company suffixes a successor uses, per design.md 7: "search EDGAR
#: company names for ``<bank name> Bancorp`` / ``<bank name> Financial``".
#: Bancshares/Bankshares are included because the same drafting firms use them
#: interchangeably.
SUCCESSOR_ENTITY_SUFFIXES: tuple[str, ...] = (
    "bancorp",
    "financial",
    "bancshares",
    "bankshares",
    "bancorporation",
)

#: EDGAR marks a reincorporated registrant with a "/MD/" (or "/DE/", ...) state
#: suffix. Both verified second-step successors carry it -- "Lake Shore Bancorp,
#: Inc. /MD/" (CIK 2059653) and "Columbia Financial, Inc./MD/" (CIK 2115119) --
#: because the successor is a brand-new Maryland corporation (design.md 7).
#: CORROBORATION ONLY, never a requirement: Winchester Bancorp, Inc./MD/ (CIK
#: 2047235) carries the same suffix and is a 2025 FIRST-step registrant, so this
#: signal cannot distinguish the two on its own.
MARYLAND_SUFFIX_RE = _c(r"/\s*MD\s*/")


def normalize_name(name: str | None) -> str:
    """Lower-case, de-punctuate and drop corporate noise words from an entity name."""
    text = _NON_ALNUM_RE.sub(" ", str(name or "").lower())
    text = _NAME_NOISE_RE.sub(" ", text)
    return _WS_RE.sub(" ", text).strip()


def name_cores(*names: str | None) -> list[str]:
    """Distinct brand cores for the given company/bank/MHC names, longest first.

    "Lake Shore Savings Bank" and "Lake Shore Bancorp, Inc." both reduce to
    ``"lake shore"``; "Columbia Bank" and "Columbia Financial, Inc." both reduce
    to ``"columbia"``. That core is what a successor's name is built on.
    """
    cores: list[str] = []
    for name in names:
        normalized = normalize_name(name)
        if not normalized:
            continue
        core = _WS_RE.sub(" ", _INSTITUTION_WORDS_RE.sub(" ", normalized)).strip()
        for candidate in (core, normalized):
            if len(candidate) >= 3 and candidate not in cores:
                cores.append(candidate)
    cores.sort(key=len, reverse=True)
    return cores


def successor_name_patterns(company_name: str, bank_name: str, mhc_name: str = "") -> list[str]:
    """The ``"<core> <suffix>"`` name forms a successor is expected to use.

    design.md 7: "``<bank name> Bancorp`` / ``<bank name> Financial``". Returned
    as plain lower-case strings so the caller can log exactly what was compared.
    """
    return [
        f"{core} {suffix}"
        for core in name_cores(bank_name, company_name, mhc_name)
        for suffix in SUCCESSOR_ENTITY_SUFFIXES
    ]


# --------------------------------------------------------------------------- #
# Successor detection (design.md 7 -- "your cleanest detector")
# --------------------------------------------------------------------------- #

#: A successor CIK must be at least this high. design.md 7 / verified: 2025-26
#: registrants sit around 2,0xx,xxx while incumbent mid-tiers are typically below
#: 1,900,000 (Lake Shore 1341318, Columbia 1723596, Rhinebeck 1751783,
#: Magyar 1337068, TFS 1381668). Named rather than inlined so a future maintainer
#: can raise it as CIK issuance advances -- design.md 13.
SUCCESSOR_CIK_FLOOR = 1_900_000

#: ...and it must also be this much higher than the incumbent's, so that two
#: contemporaneous registrants (e.g. an MHC and its mid-tier, registered days
#: apart) are never mistaken for an incumbent/successor pair. Verified gaps:
#: Lake Shore 2059653 - 1341318 = 718,335; Columbia 2115119 - 1723596 = 391,523.
SUCCESSOR_CIK_MIN_GAP = 100_000

#: The design.md 7 prospectus sentence, in the three real spellings observed.
#: A successor's S-1 states the conversion on its cover page; this is the pattern
#: that separates a genuine second-step registrant from a same-named entity.
#:
#: PRECISION NOTE -- this is why the pattern insists on the words "the mutual
#: holding company" and not merely "mutual to stock". A FIRST-step S-1 also
#: discusses a second step, hypothetically:
#:   WSBK S-1 (2024, first step): "Possible Conversion of Winchester Bancorp,
#:     MHC to Stock Form. In the future, Winchester Bancorp, MHC may convert from
#:     the mutual to stock form of ownership, in a transaction commonly referred
#:     to as a second-step conversion."
#:   BSBK S-1 (2019, first step): "...or the conversion of Bogota Financial, MHC
#:     from mutual to stock form and a contemporaneous stock offering..."
#: Measured: the patterns below score 0 hits on both of those first-step S-1s and
#: 6-7 hits on the LSBK and RBKB second-step S-1s.
SUCCESSOR_S1_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (
        # LSBK successor S-1 (CIK 2059653), cover page -- design.md 7 verbatim:
        #   "in connection with the conversion of Lake Shore, MHC from the mutual
        #    holding company to the stock holding company form of organization"
        # CLBK successor S-1 (CIK 2115119):
        #   "in connection with the conversion of Columbia Bank MHC from the
        #    mutual holding company form of organization to the stock form of
        #    organization"
        # RBKB S-1 (same CIK 1751783 -- no successor entity exists):
        #   "in connection with the conversion of Rhinebeck Bancorp, MHC, a New
        #    York mutual holding company, from the mutual holding company
        #    structure to a fully public stock holding company structure"
        "conversion_from_mhc_to_stock_form",
        _c(
            r"\bfrom\s+the\s+mutual\s+holding\s+company\s*"
            r"(?:structure|form|corporate\s+structure)?\s*"
            r"(?:of\s+organization\s*)?to\s+(?:the\s+|a\s+)?"
            r"(?:fully[-\s]public\s+|full\s+)?stock\s+"
            r"(?:holding\s+company|form)\b"
        ),
    ),
    (
        # Same sentence anchored on the MHC entity instead, for prospectuses that
        # word the destination differently but always name the MHC being
        # converted: "the conversion of <X>, MHC from the mutual holding company".
        "conversion_of_named_mhc",
        _c(
            r"\bconversion\s+of\s+[\w\s,\.'&-]{0,70}?M\.?\s?H\.?\s?C\.?(?![A-Za-z])"
            r"[^.]{0,90}?\bfrom\s+the\s+mutual\s+holding\s+company\b"
        ),
    ),
    (
        # LSBK/CLBK cover pages: "Lake Shore Bancorp is a newly formed Maryland
        # corporation", "Columbia Financial, Inc., a newly formed Maryland
        # corporation". Only ever true of a successor shell; a first-step
        # prospectus says the mid-tier is newly formed but pairs it with
        # "reorganization into the two-tier mutual holding company structure",
        # so this pattern is corroboration and never fires alone (see
        # :func:`find_successor`).
        "newly_formed_successor_corporation",
        _c(
            r"\b(?:newly[-\s](?:formed|organized|chartered)|proposed\s+(?:new\s+)?successor)"
            r"[^.]{0,60}?(?:Maryland|Delaware)?\s*(?:corporation|holding\s+company)\b"
        ),
    ),
]

#: Patterns 0 and 1 are decisive; the rest corroborate. Kept as an index set so a
#: future maintainer editing SUCCESSOR_S1_PATTERNS sees the distinction.
_DECISIVE_S1_PATTERNS = SUCCESSOR_S1_PATTERNS[:2]


def find_successor(
    company_name: str,
    bank_name: str,
    mhc_name: str,
    incumbent_cik: str,
    edgar_name_matches: Sequence[dict] | None,
) -> dict | None:
    """The newly formed second-step successor registrant, or ``None``.

    design.md 7: "In a second step, a brand-new Maryland corporation is formed as
    successor and gets its own CIK, while frequently **keeping the same
    ticker**... If you key on ticker alone, a converted company looks unchanged."

    Args:
        company_name: the incumbent mid-tier's name, e.g. "Lake Shore Bancorp, Inc.".
        bank_name: the operating bank, e.g. "Lake Shore Savings Bank".
        mhc_name: the top-tier MHC, e.g. "Lake Shore, MHC".
        incumbent_cik: the mid-tier's CIK; the successor's must be much higher.
        edgar_name_matches: candidate registrants main.py found by name search --
            ``[{"cik", "company_name", "forms": [...], "s1_text": str | None}]``.

    Returns the winning candidate dict, augmented with ``matched_name``,
    ``matched_patterns`` and ``why``, or ``None``.

    A candidate must clear **all** of:

    1. a name built on the same brand core with a holding-company suffix
       (:func:`successor_name_patterns`);
    2. a CIK at or above :data:`SUCCESSOR_CIK_FLOOR` **and** at least
       :data:`SUCCESSOR_CIK_MIN_GAP` above the incumbent's;
    3. an S-1/424B3 whose body matches a decisive
       :data:`SUCCESSOR_S1_PATTERNS` entry -- unless no ``s1_text`` was supplied
       at all, in which case having filed an S-1 plus 1 and 2 is accepted and the
       weaker basis is recorded in ``why``.

    Returns ``None`` for RBKB and for every first-step registrant. Rhinebeck's
    second step is run by the incumbent itself (its own S-1, CIK 1751783), so
    ``None`` here is a correct answer, not a miss -- :func:`determine_status`
    reaches IN_OFFERING for it by the same-CIK route.
    """
    if not edgar_name_matches:
        return None

    try:
        incumbent = int(re.sub(r"\D", "", str(incumbent_cik) or "0") or 0)
    except ValueError:  # pragma: no cover - the sub guarantees digits
        incumbent = 0

    wanted = successor_name_patterns(company_name, bank_name, mhc_name)
    if not wanted:
        logger.debug("find_successor: no usable name core from %r / %r", company_name, bank_name)
        return None

    best: dict | None = None
    best_score: tuple[int, int] = (-1, -1)

    for candidate in edgar_name_matches:
        if not isinstance(candidate, dict):
            continue
        raw_name = str(candidate.get("company_name") or "")
        normalized = normalize_name(raw_name)
        matched_name = next((w for w in wanted if w and w in normalized), None)
        if matched_name is None:
            continue

        try:
            cik = int(re.sub(r"\D", "", str(candidate.get("cik") or "0")) or 0)
        except ValueError:  # pragma: no cover
            continue
        if cik == incumbent or cik < SUCCESSOR_CIK_FLOOR or cik - incumbent < SUCCESSOR_CIK_MIN_GAP:
            logger.debug(
                "find_successor: %s (CIK %d) rejected -- not far enough above incumbent %d "
                "(floor %d, gap %d)",
                raw_name, cik, incumbent, SUCCESSOR_CIK_FLOOR, SUCCESSOR_CIK_MIN_GAP,
            )
            continue

        forms = {str(f).upper().strip() for f in (candidate.get("forms") or [])}
        filed_offering_doc = any(f.startswith(_OFFERING_FORM_PREFIXES) for f in forms)

        s1_text = candidate.get("s1_text")
        matched_patterns: list[str] = []
        if s1_text:
            text = normalize_text(str(s1_text))
            matched_patterns = [name for name, rx in SUCCESSOR_S1_PATTERNS if rx.search(text)]
            decisive = {name for name, _ in _DECISIVE_S1_PATTERNS}
            if not decisive.intersection(matched_patterns):
                logger.debug(
                    "find_successor: %s (CIK %d) rejected -- S-1 body has no second-step "
                    "conversion sentence (matched only %s)",
                    raw_name, cik, matched_patterns or "nothing",
                )
                continue
            why = "name + CIK gap + S-1 conversion language"
        elif filed_offering_doc:
            why = "name + CIK gap + filed S-1/424B (no S-1 text supplied to confirm)"
        else:
            logger.debug("find_successor: %s (CIK %d) rejected -- no S-1/424B on file", raw_name, cik)
            continue

        if MARYLAND_SUFFIX_RE.search(raw_name):
            why += "; EDGAR /MD/ reincorporation suffix"

        score = (len(matched_patterns), cik)
        if score > best_score:
            best_score = score
            best = dict(candidate)
            best["matched_name"] = matched_name
            best["matched_patterns"] = matched_patterns
            best["why"] = why

    if best is not None:
        logger.info(
            "successor of CIK %s: %s (CIK %s) -- %s",
            incumbent_cik, best.get("company_name"), best.get("cik"), best.get("why"),
        )
    return best


# --------------------------------------------------------------------------- #
# ANNOUNCED (design.md 7)
# --------------------------------------------------------------------------- #

#: design.md 7's trigger: an exhibit titled "Plan of Conversion and
#: Reorganization". Matched against exhibit titles AND against the 8-K body,
#: because EDGAR's index-headers page records the exhibit's DESCRIPTION as the
#: bare "EXHIBIT 2.1" for Rhinebeck's 2026-02-10 announcement -- the human title
#: exists only inside the document.
#:   RBKB 8-K 2026-02-10: "the board of directors of Rhinebeck Bancorp, MHC ...
#:     adopted a Plan of Conversion and Reorganization (the 'Plan') pursuant to
#:     which the MHC will undertake a 'second-step' conversion"
#:   CLBK 8-K 2026-02-02: "the Boards of Directors ... adopted a Plan of
#:     Conversion and Reorganization (the 'Plan')"
PLAN_OF_CONVERSION_RE = _c(r"\bplan\s+of\s+conversion(?:\s+and\s+reorganization)?\b")

#: design.md 7 names Item 8.01. CORROBORATION ONLY -- Columbia's plan-adoption
#: 8-K of 2026-02-02 is Item **1.01/7.01** (the Plan was adopted alongside a
#: merger agreement), so requiring 8.01 would miss a design.md 11 case outright.
#: The item is recorded in ``notes``; the phrase above is what actually fires.
ANNOUNCEMENT_ITEMS: frozenset[str] = frozenset({"8.01", "1.01", "2.01", "7.01"})


# --------------------------------------------------------------------------- #
# IN_OFFERING (design.md 7)
# --------------------------------------------------------------------------- #

#: Forms that carry a live offering. 424B3 is a filed prospectus and only exists
#: once the registration statement is effective.
OFFERING_FORMS: tuple[str, ...] = ("S-1", "S-1/A", "S-1MEF", "424B3", "424B4", "424B1")

#: Prefix test for :data:`OFFERING_FORMS`. Written out rather than derived so
#: that S-4 (merger registration) and S-8 (benefit plans) -- both common for
#: these filers and neither a conversion offering -- can never slip through.
_OFFERING_FORM_PREFIXES: tuple[str, ...] = ("S-1", "424B")

#: Offering-commencement language in an 8-K, for issuers whose S-1 text main.py
#: did not fetch.
#:   CLBK 8-K 2026-05-11 (Item 8.01): "announcing that Columbia Financial, Inc.,
#:     a newly formed Maryland corporation ... is commencing its offering of
#:     common stock on or about May 21, 2026 in connection with the proposed
#:     second-step conversion of Columbia Bank MHC from the mutual holding
#:     company to the stock holding company form of organization"
#:
#: These require an ACTIVE verb ("is commencing", "commenced", "expired"). An
#: earlier draft also accepted the bare noun phrase "subscription offering"; that
#: fired on the plan-adoption 8-K itself, since a Plan of Conversion always
#: describes the subscription offering it intends to run --
#:   CLBK 8-K 2026-02-02: "...subscription rights to subscribe for shares of
#:   Holding Company Common Stock in a subscription offering **to be undertaken**
#:   in connection with the Conversion"
#: -- which would have skipped a freshly announced company straight past
#: ANNOUNCED, the bucket design.md 1 says "investors care most about".
#:
#: Every hit is additionally gated on conversion context; see
#: :func:`determine_status`.
OFFERING_COMMENCED_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (
        "commencing_the_offering",
        _c(
            r"\b(?:is\s+|has\s+|have\s+)?commenc(?:ing|ed)\s+(?:its\s+|the\s+|a\s+)?"
            r"(?:subscription\s+|community\s+|syndicated\s+|stock\s+|common\s+stock\s+)*offering\b"
        ),
    ),
    (
        # "the subscription offering commenced on May 21, 2026", "the
        # subscription offering expired at noon on ..."
        "subscription_offering_underway",
        _c(
            r"\b(?:subscription|community|syndicated\s+community)\s+"
            r"(?:and\s+community\s+)?offering\s+"
            r"(?:commenced|began|expired|closed|was\s+extended|is\s+underway|period)\b"
        ),
    ),
    (
        # "the firm commitment underwritten offering", used only once the
        # syndicated phase begins (design.md 11: CLBK "firm-commitment offering
        # began week of 7/6/2026"). No first-step offering is ever
        # firm-commitment underwritten.
        "firm_commitment_offering",
        _c(r"\bfirm\s+commitment\s+(?:underwritten\s+)?offering\b"),
    ),
]


# --------------------------------------------------------------------------- #
# CONVERTED (design.md 7)
#
# SINGLE AUTHORITY, per the 2026-07-28 fix: this module used to carry its own
# parallel copy of "does this prose describe a completed second step" as
# COMPLETION_PATTERNS, run under FORWARD_LOOKING_GUARD_RE. It drifted from
# classify.py's version -- classify.describes_completed_second_step() was
# independently hardened against charter conversions ("completed its
# conversion to a national bank"), bare/unqualified "completed its
# conversion" with no second-step qualifier, and first-step "into the mutual
# holding company form" language, and status.py's copy never received that
# hardening. Root-caused live: PBFS (Pioneer Bancorp, CIK 1769663), a
# required design.md 11 golden-set row, was wrongly resolved CONVERTED by
# status.py's own ``completed_its_conversion``/``closing_of_the_conversion``
# entries firing on its 2024-04-01 8-K --
#   "Pioneer Bank ... completed its conversion to a national bank following
#    approval of the conversion by the Office of the Comptroller of the
#    Currency" -- a CHARTER conversion, not a second step (design.md 13: LSBK
#    changed federal-savings-bank -> NY commercial bank charter in the SAME
#    transaction as its real second step, and the charter change alone proves
#    nothing).
# classify.describes_completed_second_step() already returned False on that
# exact sentence; status.py's own patterns did not. Rather than re-patch a
# second copy, :func:`_prose_completion` below calls classify.py's function
# directly -- see the module-level ``from classify import
# describes_completed_second_step`` at the top of this file. classify.py does
# not import status.py, so this introduces no cycle.
# --------------------------------------------------------------------------- #

#: The one status.py-specific completion wording with NO classify.py
#: equivalent (confirmed by inspection 2026-07-28):
#: classify.COMPLETED_SECOND_STEP_PATTERNS / CORROBORATED_SECOND_STEP_PATTERNS
#: have nothing that matches design.md 7's "shares began trading". Everything
#: else status.py used to carry (closing/completion of the conversion,
#: conversion-was-completed-on, completed its second-step conversion, stock
#: offering closed, MHC ceased to exist) has a classify.py equivalent -- in
#: most cases a STRICTER one, which is the point of routing through it -- and
#: was removed rather than kept as a shadow copy. Kept here as a narrow
#: supplement, run through the same :data:`FORWARD_LOOKING_GUARD_RE` as
#: everything else in this module so it cannot fire on a prospectus's "shares
#: are expected to begin trading on the Nasdaq Global Market". Flagged to the
#: coordinator rather than silently duplicated or dropped; it may belong in
#: classify.py instead.
SHARES_BEGAN_TRADING_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (
        "shares_began_trading",
        _c(
            r"\bshares\s+(?:of\s+[\w\s]{0,40}?common\s+stock\s+)?(?:began|commenced)\s+trading\b"
            r"|\bbegan\s+trading\s+on\s+the\s+(?:Nasdaq|NYSE|New\s+York)\b"
        ),
    ),
]


def _prose_completion(text: str) -> tuple[bool, str]:
    """Second-step completion evidence in 8-K prose.

    classify.describes_completed_second_step() is the single authority (see
    the section docstring above). Its :class:`~classify.SecondStepFinding` is
    truthy exactly when it found decisive or corroborated completion language,
    with the tense/first-step/charter-conversion guards already applied.
    :data:`SHARES_BEGAN_TRADING_PATTERNS` is the one supplement with no
    classify.py equivalent.

    Returns ``(matched, description)`` where ``description`` is ready to drop
    straight into a note/evidence string.
    """
    finding = describes_completed_second_step(text)
    if finding:
        return True, finding.phrase
    hit = _first_unguarded(SHARES_BEGAN_TRADING_PATTERNS, text)
    if hit:
        return True, f"{hit[0]}: {hit[1]!r}"
    return False, ""


#: design.md 7 names Items 8.01 and 2.01 for the completion 8-K. Corroboration
#: only, recorded in ``notes``; :func:`_prose_completion` is what actually
#: decides.
COMPLETION_ITEMS: frozenset[str] = frozenset({"8.01", "2.01", "5.03", "3.03"})

#: A newly formed successor files SHELL periodic reports BEFORE the conversion
#: closes, so design.md 7's "first 10-Q under the new registrant -> CONVERTED"
#: is wrong as written and would drop a design.md 11 case from the primary sheet.
#:
#: VERIFIED: Columbia's successor (CIK 2115119, "Columbia Financial, Inc./MD/")
#: filed a 10-Q on 2026-06-09 whose explanatory note reads
#:   "As of March 31, 2026, the conversion had not been completed, and, as of
#:    that date, the Company had no assets or liabilities and had not conducted
#:    any business other than that of an organizational nature."
#: Contrast Lake Shore's successor (CIK 2059653), which filed a real operating
#: 10-K on 2026-03-17 after its conversion closed on 2025-07-18. Distinguishing
#: those two is exactly what the CONVERTED test has to do.
#:
#: These patterns VETO a CONVERTED verdict for the document they appear in and
#: are themselves evidence of IN_OFFERING -- a shell registrant exists precisely
#: because an offering is in flight.
SHELL_REGISTRANT_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (
        "conversion_not_completed",
        _c(r"\bconversion\s+had\s+not\s+(?:yet\s+)?been\s+completed\b"),
    ),
    (
        "no_assets_or_liabilities",
        _c(r"\b(?:had|has)\s+no\s+assets\s+(?:or|and)\s+(?:no\s+)?liabilities\b"),
    ),
    (
        "organizational_nature_only",
        _c(
            r"\b(?:had|has)\s+not\s+(?:yet\s+)?conducted\s+any\s+business\b"
            r"[^.]{0,80}?organizational\s+nature\b"
            r"|\bother\s+than\s+(?:that\s+)?of\s+an\s+organizational\s+nature\b"
        ),
    ),
    (
        # The successor's shell reports carry no financials at all.
        "no_financial_statements_yet",
        _c(r"\bhas\s+not\s+(?:yet\s+)?commenced\s+(?:any\s+)?operations\b"),
    ),
]


def looks_like_shell_registrant(text: str | None) -> tuple[bool, str]:
    """Is this a pre-conversion shell filing by a newly formed successor?

    Returns ``(matched, pattern_name)``. See :data:`SHELL_REGISTRANT_PATTERNS`
    for the Columbia evidence this exists for. Never guarded -- shell language is
    always a statement of present fact.
    """
    normalized = normalize_text(text)
    if not normalized:
        return False, ""
    for name, rx in SHELL_REGISTRANT_PATTERNS:
        if rx.search(normalized):
            return True, name
    return False, ""


# --------------------------------------------------------------------------- #
# Structural completion signals: Form 8-K12B / Form 15 family / Form 25
#
# Gap confirmed live 2026-07-27: neither the incumbent's nor the successor's
# 8-K prose says "completed" before a second step actually closes. Columbia
# Financial (CLBK) closed 2026-07-20, but:
#   - the incumbent's newest 8-K (CIK 1723596, 2026-07-02) reports only the
#     SHAREHOLDER VOTE;
#   - the successor's 8-K of 2026-07-16 says the transaction "is scheduled to
#     close on July 20, 2026" -- future tense, killed by FORWARD_LOOKING_GUARD_RE.
# The only unambiguous completion evidence is structural:
#   - successor CIK 2115119 filed Form 8-K12B on 2026-07-21 (registers
#     securities under Exchange Act 12(b) -- a shell registrant does not do
#     this, only a real operating successor does);
#   - incumbent CIK 1723596 filed Form 15-12G the same day: "Approximate
#     number of holders of record ...: None", signed "Columbia Financial,
#     Inc., a Maryland corporation (as successor to Columbia Financial, Inc.,
#     a Delaware corporation)".
# Form 15/25 filings are frequently one-page forms with no usable body text,
# so this logic keys on FORM TYPE and the CIK RELATIONSHIP, never on prose --
# that is the entire point (contrast _prose_completion() above, which is
# prose by design). :data:`STRUCTURAL_FORMS` is therefore excluded from the
# prose-based ANNOUNCED/IN_OFFERING/CONVERTED passes in determine_status() and
# handled in its own pass.
# --------------------------------------------------------------------------- #

#: Successor registers its own securities under Exchange Act 12(b). Filed by a
#: DIFFERENT CIK than the incumbent, this is itself the anti-shell signal: a
#: pre-closing shell (see SHELL_REGISTRANT_PATTERNS) has nothing to register.
FORM_8K12B = "8-K12B"

#: Deregistration BY THE INCUMBENT. Suspends/terminates Exchange Act reporting.
#: On its own this is AMBIGUOUS between "second step completed, successor took
#: over reporting" and "going dark, no successor" -- see
#: :data:`HOLDERS_OF_RECORD_NONE_RE` and :data:`AS_SUCCESSOR_TO_RE`, which is
#: what breaks the tie.
FORM_15_FAMILY: frozenset[str] = frozenset({"15-12G", "15-12B", "15F-12G"})

#: Voluntary delisting. NOT by itself a second-step signal: OFED (Oconee
#: Federal, CIK 1501078) filed a Form 25 on 2023-07-31 and a Form 15-12G on
#: 2023-08-10 and is STILL a live MHC (design.md 11 golden set). A company can
#: voluntarily delist to OTC and keep filing/reporting as an MHC.
FORM_25_FAMILY: frozenset[str] = frozenset({"25-NSE", "25"})

#: Every form handled by the structural pass instead of the prose passes.
STRUCTURAL_FORMS: frozenset[str] = frozenset({FORM_8K12B}) | FORM_15_FAMILY | FORM_25_FAMILY

#: "Approximate number of holders of record ...: None" -- the literal Columbia
#: Form 15-12G text. A near-zero/None holder count on a deregistration filing
#: is what a successor-driven second step looks like; a going-dark filer
#: (OFED) still has hundreds of holders on the same form.
HOLDERS_OF_RECORD_NONE_RE = _c(r"holders?\s+of\s+record\b[^.\n]{0,60}?:?\s*\b(?:none|0|zero)\b")

#: "Columbia Financial, Inc., a Maryland corporation (AS SUCCESSOR TO Columbia
#: Financial, Inc., a Delaware corporation)" -- the Form 15 signature block
#: names the successor directly.
AS_SUCCESSOR_TO_RE = _c(r"\bas\s+successor\s+to\b")


# --------------------------------------------------------------------------- #
# Evidence collection
# --------------------------------------------------------------------------- #


@dataclass
class StatusEvidence:
    """One piece of evidence for a state transition.

    ``rank`` is :data:`STATUS_RANK` of ``status`` and drives resolution;
    ``why`` is the human-readable line that ends up in ``StatusResult.notes``,
    which design.md 10.3 calls "how you debug the classifier without re-running
    it".
    """

    status: Status
    when: date | None
    url: str
    why: str
    successor_cik: str | None = None

    @property
    def rank(self) -> int:
        return STATUS_RANK.get(self.status, 0)

    def sort_key(self) -> tuple:
        return (self.rank, self.when or date.min, self.url)


def _as_date(value: Any) -> date | None:
    """``date`` / ``"YYYY-MM-DD"`` -> :class:`datetime.date`; anything else ``None``."""
    if isinstance(value, date):
        return value
    text = str(value or "").strip()[:10]
    if not text:
        return None
    try:
        return date.fromisoformat(text)
    except ValueError:
        logger.debug("status: unparseable filing date %r", value)
        return None


def _items_of(filing: dict) -> set[str]:
    raw = filing.get("items")
    if isinstance(raw, (list, tuple, set)):
        parts: Iterable[str] = raw
    else:
        parts = str(raw or "").split(",")
    return {str(p).strip() for p in parts if str(p).strip()}


def _titles_of(filing: dict) -> list[str]:
    raw = filing.get("exhibit_titles") or []
    if isinstance(raw, str):
        raw = [raw]
    return [str(t) for t in raw if str(t or "").strip()]


def _cik_int(value: Any) -> int:
    digits = re.sub(r"\D", "", str(value or ""))
    return int(digits) if digits else 0


# --------------------------------------------------------------------------- #
# Stage 5 entry point
# --------------------------------------------------------------------------- #


def determine_status(
    *,
    eightk_filings: list[dict],
    s1_filings: list[dict],
    company_cik: str,
    company_name: str,
    bank_name: str,
    mhc_name: str,
    successor_candidates: list[dict] | None = None,
    tenk_text: str | None = None,
) -> StatusResult:
    """Stage 5 (design.md 7): where in the second-step machine this company sits.

    Every argument is a pre-fetched payload -- no network access happens here.

    Args:
        eightk_filings: ``[{"accession", "date", "items", "url",
            "exhibit_titles": [...], "text": str | None}]`` for the incumbent
            **and**, when known, the successor. Text is optional; exhibit titles
            alone can still reach ANNOUNCED.
        s1_filings: forms S-1 / S-1/A / 424B3. **May be from a different CIK** --
            in a classic second step they are the successor's, but Rhinebeck
            filed its own (see module docstring). Same dict shape.
        company_cik: the incumbent mid-tier's CIK.
        company_name / bank_name / mhc_name: used only for successor name
            matching and for the notes trail, never to decide a status.
        successor_candidates: ``[{"cik", "company_name", "forms": [...],
            "s1_text": str | None}]`` from an EDGAR company-name search, passed
            straight to :func:`find_successor`.
        tenk_text: the latest 10-K's text. Accepted as CONVERTED evidence via
            :func:`classify.describes_completed_second_step`, which is the
            design.md 11 regression gate for BCOW / FSEA / LSBK / MGYR.

    Returns:
        A :class:`~models.StatusResult`. ``status_date`` and
        ``status_source_url`` are populated for every non-``MHC_ACTIVE`` result
        (design.md 7 requires this); ``notes`` carries the full reasoning trail.

    Defaults to ``MHC_ACTIVE`` when nothing fires -- the safe answer, since a
    false CONVERTED silently deletes a real universe member from the output.
    """
    label = company_name or bank_name or company_cik or "<unnamed>"
    eightk_filings = list(eightk_filings or [])
    s1_filings = list(s1_filings or [])

    evidence: list[StatusEvidence] = []
    notes: list[str] = []

    # ---- successor registrant (design.md 7's cleanest signal) ------------- #
    successor = find_successor(company_name, bank_name, mhc_name, company_cik, successor_candidates)
    successor_cik = str(successor.get("cik")) if successor else None
    incumbent_int = _cik_int(company_cik)
    successor_int = _cik_int(successor_cik)
    if successor:
        notes.append(
            f"successor={successor.get('company_name')!r} CIK={successor_cik} ({successor.get('why')})"
        )
        # A registered successor that has filed an offering document is, by
        # construction, an offering in flight.
        forms = {str(f).upper().strip() for f in (successor.get("forms") or [])}
        if any(f.startswith(_OFFERING_FORM_PREFIXES) for f in forms):
            evidence.append(
                StatusEvidence(
                    Status.IN_OFFERING,
                    None,
                    "",
                    f"successor CIK {successor_cik} has filed {sorted(forms)}",
                    successor_cik,
                )
            )
    else:
        notes.append("successor=none found by name/CIK/S-1 match")

    # ---- structural fallback: a Form 8-K12B sibling in this same batch ---- #
    # find_successor() only identifies a successor when successor_candidates
    # (an EDGAR name search) was supplied. A Form 8-K12B is enough on its own:
    # a DIFFERENT CIK registering securities under 12(b) inside the SAME
    # eightk_filings batch as the incumbent's Form 15 IS the successor: no name
    # matching required. See the CLBK case in the module docstring above.
    if not successor_cik:
        for _filing in eightk_filings:
            if not isinstance(_filing, dict):
                continue
            if str(_filing.get("form") or "").upper().strip() != FORM_8K12B:
                continue
            _filer = _cik_int(_filing.get("cik"))
            if _filer and _filer != incumbent_int:
                successor_cik = str(_filing.get("cik"))
                successor_int = _filer
                notes.append(f"successor_cik populated from Form 8-K12B filer {successor_cik}")
                break

    # ---- 8-K pass 1: ANNOUNCED --------------------------------------------- #
    # Done first because "has a second step been announced at all?" gates the
    # offering evidence in pass 2 and the same-CIK S-1 rule below.
    for filing in eightk_filings:
        if not isinstance(filing, dict):
            continue
        if str(filing.get("form") or "").upper().strip() in STRUCTURAL_FORMS:
            continue  # handled by the structural pass below, never on prose
        titles = _titles_of(filing)
        text = normalize_text(filing.get("text"))
        title_hit = next((t for t in titles if PLAN_OF_CONVERSION_RE.search(t)), None)
        body_hit = PLAN_OF_CONVERSION_RE.search(text) if text else None
        if not (title_hit or body_hit):
            continue
        items = _items_of(filing)
        where = f"exhibit title {title_hit!r}" if title_hit else "8-K body"
        item_note = (
            f"Item {'/'.join(sorted(items & ANNOUNCEMENT_ITEMS))}"
            if items & ANNOUNCEMENT_ITEMS
            else f"items {sorted(items) or 'none'} (outside design.md 7's set)"
        )
        evidence.append(
            StatusEvidence(
                Status.ANNOUNCED,
                _as_date(filing.get("date")),
                str(filing.get("url") or ""),
                f"8-K {item_note}: Plan of Conversion and Reorganization in {where}",
            )
        )

    announced_dates = [e.when for e in evidence if e.status is Status.ANNOUNCED and e.when]
    earliest_announcement = min(announced_dates) if announced_dates else None
    is_announced = bool(evidence)

    # ---- 8-K pass 2: IN_OFFERING / CONVERTED -------------------------------- #
    for filing in eightk_filings:
        if not isinstance(filing, dict):
            continue
        if str(filing.get("form") or "").upper().strip() in STRUCTURAL_FORMS:
            continue  # handled by the structural pass below, never on prose
        text = normalize_text(filing.get("text"))
        if not text:
            continue
        when = _as_date(filing.get("date"))
        url = str(filing.get("url") or "")
        items = _items_of(filing)
        from_successor = successor_int and _cik_int(filing.get("cik")) == successor_int

        # A shell periodic/current report proves an offering, not a completion.
        is_shell, shell_pattern = looks_like_shell_registrant(text)
        if is_shell:
            evidence.append(
                StatusEvidence(
                    Status.IN_OFFERING,
                    when,
                    url,
                    f"shell registrant filing ({shell_pattern}) -- offering not yet closed",
                    successor_cik,
                )
            )

        # IN_OFFERING -- an offering has commenced, AND it is demonstrably the
        # SECOND-step offering. Without that second condition a first-step IPO
        # reads as a second step:
        #   WSBK 8-K 2025-03-20 (Item 8.01): "announcing that the Company has
        #   commenced a community offering in connection with the proposed mutual
        #   holding company REORGANIZATION of Winchester Savings Bank"
        # -- Winchester is a 2025 first-step registrant and a design.md 11
        # MHC_ACTIVE case, not an in-flight second step.
        offering = _first_unguarded(OFFERING_COMMENCED_PATTERNS, text)
        if offering:
            conversion_context = next(
                (name for name, rx in _DECISIVE_S1_PATTERNS if rx.search(text)), None
            )
            if is_announced or conversion_context:
                basis = (
                    f"conversion sentence '{conversion_context}' in the same 8-K"
                    if conversion_context
                    else f"Plan of Conversion announced {earliest_announcement}"
                )
                evidence.append(
                    StatusEvidence(
                        Status.IN_OFFERING,
                        when,
                        url,
                        f"8-K offering language ({offering[0]}): {offering[1]!r} [{basis}]",
                        successor_cik,
                    )
                )
            else:
                notes.append(
                    f"offering language in {url} ignored: no Plan of Conversion announced and "
                    f"no second-step conversion sentence in the same filing (first-step offering?)"
                )

        # CONVERTED -- affirmative, past-tense completion, never in a shell doc.
        # classify.describes_completed_second_step() is the single authority;
        # see _prose_completion()'s docstring and the section note above it.
        completed, completion_desc = _prose_completion(text)
        if completed and not is_shell:
            item_note = (
                f"Item {'/'.join(sorted(items & COMPLETION_ITEMS))}"
                if items & COMPLETION_ITEMS
                else f"items {sorted(items) or 'none'}"
            )
            who = "successor" if from_successor else "incumbent"
            evidence.append(
                StatusEvidence(
                    Status.CONVERTED,
                    when,
                    url,
                    f"{who} 8-K {item_note} completion: {completion_desc}",
                    successor_cik,
                )
            )
        elif completed and is_shell:
            notes.append(
                f"completion language in {url} ignored: shell registrant marker "
                f"{shell_pattern!r} present (see SHELL_REGISTRANT_PATTERNS)"
            )

    # ---- structural pass: Form 8-K12B / Form 15 family / Form 25 ---------- #
    # Rules 1-3 of the 2026-07-27 gap. Never gated on ``text`` truthiness the
    # way pass 2 is -- a Form 15 is often a one-page form with no usable body.
    for filing in eightk_filings:
        if not isinstance(filing, dict):
            continue
        form = str(filing.get("form") or "").upper().strip()
        if form not in STRUCTURAL_FORMS:
            continue
        when = _as_date(filing.get("date"))
        url = str(filing.get("url") or "")
        filer = _cik_int(filing.get("cik"))
        text = normalize_text(filing.get("text"))

        if form == FORM_8K12B:
            # Rule 1: a DIFFERENT CIK filing 8-K12B registered its own
            # securities under Exchange Act 12(b) -- strong completion
            # evidence, the successor is a real operating entity.
            if not filer or filer == incumbent_int:
                notes.append(f"Form 8-K12B {url} filed by the incumbent CIK itself -- ignored")
                continue
            # GUARD: run the shell-registrant veto where text is available,
            # but absence of text must NOT block the conclusion -- the
            # 8-K12B is itself the anti-shell signal.
            is_shell, shell_pattern = looks_like_shell_registrant(text) if text else (False, "")
            if is_shell:
                notes.append(
                    f"Form 8-K12B {url} from CIK {filer} still reads as a shell registrant "
                    f"({shell_pattern}) -- treated as IN_OFFERING, not CONVERTED"
                )
                evidence.append(
                    StatusEvidence(
                        Status.IN_OFFERING, when, url,
                        f"successor CIK {filer} filed Form 8-K12B but shell-registrant "
                        f"language ({shell_pattern}) vetoes completion",
                        str(filer),
                    )
                )
            else:
                evidence.append(
                    StatusEvidence(
                        Status.CONVERTED, when, url,
                        f"successor CIK {filer} filed Form 8-K12B (registered securities "
                        f"under Exchange Act 12(b); only a real operating successor does "
                        f"this, never a shell)",
                        str(filer),
                    )
                )
            continue

        if form in FORM_15_FAMILY:
            # Rule 2 only applies to the INCUMBENT deregistering.
            if not filer or filer != incumbent_int:
                notes.append(
                    f"Form {form} {url} filed by non-incumbent CIK {filer or 'unknown'} -- ignored"
                )
                continue
            # Rule 2/3: require corroboration. A bare Form 15 with no
            # successor anywhere is GOING DARK (OFED: Form 25 2023-07-31 +
            # Form 15-12G 2023-08-10, no successor registrant, still a live
            # MHC per design.md 11) and must NOT read as a second step.
            holders_none = bool(text) and bool(HOLDERS_OF_RECORD_NONE_RE.search(text))
            names_successor = bool(text) and bool(AS_SUCCESSOR_TO_RE.search(text))
            if successor_cik or holders_none or names_successor:
                basis = []
                if successor_cik:
                    basis.append(f"successor registrant CIK {successor_cik} identified")
                if holders_none:
                    basis.append("'holders of record' count of none/zero")
                if names_successor:
                    basis.append("'as successor to' named in filing text")
                evidence.append(
                    StatusEvidence(
                        Status.CONVERTED, when, url,
                        f"incumbent Form {form} deregistration, corroborated by "
                        f"{'; '.join(basis)}",
                        successor_cik,
                    )
                )
            else:
                notes.append(
                    f"Form {form} {url} NOT treated as CONVERTED: no successor registrant "
                    f"found and no 'as successor to' / 'holders of record: none' in text -- "
                    f"this reads as going dark, not a second step (design.md 11 OFED "
                    f"regression guard)"
                )
            continue

        if form in FORM_25_FAMILY:
            # Rule 3: delisting alone is not a second step -- a company can
            # voluntarily delist to OTC and remain a live MHC (OFED).
            notes.append(
                f"Form {form} {url}: delisting only, not treated as second-step evidence "
                f"on its own (a company can voluntarily delist and remain a live MHC)"
            )
            continue

    # ---- S-1 / 424B3 sweep ------------------------------------------------ #

    for filing in s1_filings:
        if not isinstance(filing, dict):
            continue
        form = str(filing.get("form") or "").upper().strip()
        if form and not form.startswith(_OFFERING_FORM_PREFIXES):
            continue
        when = _as_date(filing.get("date"))
        url = str(filing.get("url") or "")
        filer = _cik_int(filing.get("cik"))
        text = normalize_text(filing.get("text"))

        matched = [name for name, rx in SUCCESSOR_S1_PATTERNS if text and rx.search(text)]
        decisive = {name for name, _ in _DECISIVE_S1_PATTERNS}.intersection(matched)

        if decisive:
            evidence.append(
                StatusEvidence(
                    Status.IN_OFFERING,
                    when,
                    url,
                    f"{form or 'S-1'} conversion prospectus ({', '.join(sorted(decisive))})",
                    successor_cik or (str(filer) if filer and filer != incumbent_int else None),
                )
            )
            continue

        if successor_int and filer == successor_int:
            evidence.append(
                StatusEvidence(
                    Status.IN_OFFERING,
                    when,
                    url,
                    f"{form or 'S-1'} filed by successor CIK {successor_cik}",
                    successor_cik,
                )
            )
            continue

        # Same-CIK offering document. Only counts once a Plan of Conversion has
        # been announced -- otherwise a filer's own FIRST-step prospectus (BSBK's
        # 424B3 of 2019, WSBK's S-1 of 2024) would read as a second step.
        if earliest_announcement and when and when >= earliest_announcement:
            evidence.append(
                StatusEvidence(
                    Status.IN_OFFERING,
                    when,
                    url,
                    f"{form or 'S-1'} filed by the incumbent after the Plan of Conversion "
                    f"was announced on {earliest_announcement}",
                )
            )
        elif not text:
            notes.append(
                f"{form or 'S-1'} {url} skipped: no body text supplied and no announcement to date it against"
            )

    # ---- 10-K negative filter (design.md 6 / 11) -------------------------- #
    if tenk_text:
        finding = describes_completed_second_step(tenk_text)
        if finding:
            evidence.append(
                StatusEvidence(
                    Status.CONVERTED,
                    None,
                    "",
                    f"latest 10-K describes a completed second step [{finding.phrase[:160]}]",
                    successor_cik,
                )
            )

    # ---- resolve ---------------------------------------------------------- #
    if not evidence:
        notes.append("no ANNOUNCED/IN_OFFERING/CONVERTED evidence; defaulting to MHC_ACTIVE")
        result = StatusResult(
            status=Status.MHC_ACTIVE,
            status_date=None,
            status_source_url="",
            successor_cik=successor_cik,
            notes="; ".join(notes),
        )
        logger.info("status %s -> MHC_ACTIVE (no evidence)", label)
        return result

    evidence.sort(key=StatusEvidence.sort_key)
    winner = evidence[-1]

    for item in evidence:
        notes.append(f"[{item.status.value} {item.when or 'n/a'}] {item.why}")

    # WHICH state: the highest rank reached (the machine is monotonic, so the
    # most advanced evidence is also the most recent state).
    # WHICH date/url: design.md 10.1 defines status_date as "Date of the
    # triggering filing", so it is the EARLIEST dated evidence for that state --
    # the filing that caused the transition -- not the newest restatement of it.
    # For LSBK that is the completion 8-K of 2025-07-18 (design.md 11's date),
    # not the successor's 10-Q of 2026-05-12 that merely recites it again.
    same_state = [e for e in evidence if e.status is winner.status]
    trigger = next((e for e in same_state if e.when), None) or winner
    notes.append(
        f"resolved to {winner.status.value} from {len(same_state)} matching signal(s); "
        f"status_date/url taken from the earliest (triggering) one"
    )

    # design.md 7: every non-MHC_ACTIVE row must carry both. Fall back to any
    # dated/URL-bearing evidence of the same status if the trigger lacks one --
    # the 10-K and successor-registration signals have no filing URL of their own.
    status_date = trigger.when or next((e.when for e in same_state if e.when), None)
    status_url = trigger.url or next((e.url for e in same_state if e.url), "")
    if winner.status is not Status.MHC_ACTIVE and not status_url:
        notes.append("WARNING: no source URL available for this status (design.md 7 wants one)")

    result = StatusResult(
        status=winner.status,
        status_date=status_date,
        status_source_url=status_url,
        successor_cik=successor_cik or trigger.successor_cik or winner.successor_cik,
        notes="; ".join(notes),
    )
    logger.info(
        "status %s -> %s on %s (successor=%s) via %s",
        label, result.status.value, result.status_date, result.successor_cik, winner.why,
    )
    return result
