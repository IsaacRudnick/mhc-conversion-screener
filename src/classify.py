"""Stage 4: MHC / not-MHC determination (design.md 6).

PURE MODULE -- no network, no ``http_client`` import, no disk I/O.

Everything here is a function of text or HTML that ``main.py`` has already
fetched and cached. design.md 8 requires that "re-running with a changed regex
should not re-download 400 filings"; that is only achievable if the matching
logic is completely separable from the fetching layer. It also means every
pattern in this file is unit-testable offline against a saved filing.

Three checks, per design.md 6:

======  ==========================================================  ====================
Check   Evidence                                                    Produces
======  ==========================================================  ====================
A       10-K boilerplate                                            ``mhc_name`` (fallback), ``first_step_year``
B       DEF 14A beneficial-ownership table                          ``mhc_ownership_pct`` (the headline column), ``mhc_name``
C       Forms 3/4 reporting owner                                   tiebreaker only
======  ==========================================================  ====================

At least **two** must fire before ``is_mhc`` is True. ``confidence`` is
HIGH/MEDIUM/LOW for 3/2/1 checks (design.md 10.1: LOW is audit-only).

**Entity name is never evidence.** design.md 6: "Do not classify on entity name
alone. That is the single largest source of false positives" -- the NY Fed list
still calls BCOW "1895 Bancorp of Wisconsin, MHC" five years after that MHC was
dissolved (design.md 4.1, 11). Name matching in this module is used for exactly
two things, both of which are extraction rather than classification:

1. finding the holder row inside the DEF 14A ownership table (Check B), and
2. extracting ``mhc_name`` for the output column.

Neither ever sets ``is_mhc`` on its own.

Regexes are module-level named constants so tests and future tuning target them
directly rather than re-deriving them from ``classify()`` (design.md 13:
"Optimize for auditability over throughput").
"""

from __future__ import annotations

import logging
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date
from typing import Iterable, NamedTuple, Pattern

from models import ClassifyResult, Confidence, to_fraction

logger = logging.getLogger(__name__)

__all__ = [
    # public API
    "classify",
    "describes_completed_second_step",
    "looks_like_standard_conversion",
    # individually testable pieces
    "normalize_text",
    "check_tenk_boilerplate",
    "extract_mhc_ownership_from_def14a",
    "check_ownership_filings",
    "extract_mhc_name",
    "extract_first_step_year",
    "SecondStepFinding",
    "CheckAResult",
    "CheckBResult",
    "CheckCResult",
    # pattern tables
    "STRONG_MHC_PATTERNS",
    "WEAK_MHC_NAME_PATTERN",
    "PRESENT_TENSE_MAJORITY_PATTERNS",
    "COMPLETED_SECOND_STEP_PATTERNS",
    "CORROBORATED_SECOND_STEP_PATTERNS",
    "SECOND_STEP_COMPLETION_CUE_RE",
    "CONDITIONAL_GUARD_RE",
    "PAST_COMPLETION_OVERRIDE_RE",
    "STANDARD_CONVERSION_PATTERNS",
    "MHC_HOLDER_NAME_RE",
    "FIRST_STEP_YEAR_PATTERNS_TIER1",
    "FIRST_STEP_YEAR_PATTERNS_TIER2",
]


# --------------------------------------------------------------------------- #
# Text normalization
# --------------------------------------------------------------------------- #

#: Characters EDGAR filings use that break naive regexes. ``&nbsp;`` has usually
#: already been collapsed to a space by the extractor, but smart quotes and
#: en/em dashes survive and would defeat e.g. ``non-stock`` or ``Company's``.
_PUNCT_FOLD = {
    "\xa0": " ",
    "‘": "'",
    "’": "'",
    "“": '"',
    "”": '"',
    "–": "-",
    "—": "-",
    "‐": "-",
    "‑": "-",
    "−": "-",
    "​": "",
    "﻿": "",
}

_WS_RE = re.compile(r"\s+")


def normalize_text(text: str | None) -> str:
    """Fold entity/punctuation noise and collapse all whitespace to single spaces.

    Every pattern in this module is written against normalized text. Filings
    arrive with ``&nbsp;`` collapsed to spaces, line breaks stripped, and smart
    quotes intact; normalizing once here means the patterns never need
    ``[\\s\\u00a0]*`` noise sprinkled through them.
    """
    if not text:
        return ""
    for bad, good in _PUNCT_FOLD.items():
        if bad in text:
            text = text.replace(bad, good)
    return _WS_RE.sub(" ", text).strip()


def _c(pattern: str) -> Pattern[str]:
    return re.compile(pattern, re.IGNORECASE)


# --------------------------------------------------------------------------- #
# Shared name fragments
# --------------------------------------------------------------------------- #

#: "MHC", "M.H.C.", "M. H. C." or the spelled-out form. Used ONLY for locating a
#: holder row in the DEF 14A table (Check B), matching Form 3/4 reporting owners
#: (Check C) and extracting ``mhc_name`` -- never to set ``is_mhc``.
#: Real names it must catch: "Greene County Bancorp, MHC",
#: "Third Federal Savings and Loan Association of Cleveland, MHC",
#: "First Carolina Bancshares, M.H.C." (FSGB, design.md 11).
MHC_HOLDER_NAME_RE = _c(r"\bM\.?\s?H\.?\s?C\.?(?![A-Za-z])|\bmutual\s+holding\s+compan(?:y|ies)\b")

#: Bare "<Name>, MHC" token used both by Check A's weak pattern and by
#: :func:`extract_mhc_name`. Kept separate from the holder regex because this one
#: anchors on the comma that precedes the suffix in a legal entity name.
_MHC_SUFFIX_RE = _c(r",\s*M\.?\s?H\.?\s?C\.?(?![A-Za-z])")

#: Words allowed *inside* an entity name between capitalized tokens, so that
#: "Third Federal Savings and Loan Association of Cleveland, MHC" survives the
#: backwards walk in :func:`extract_mhc_name`.
_NAME_CONNECTIVES = {"of", "and", "the", "for", "at", "&", "de", "du"}

#: Trailing-period tokens that are an abbreviation *inside* a name rather than
#: the end of a sentence. Distinguishing "St. Landry Homestead, MHC" (keep
#: "St.") from "Federal Reserve Board. Greene County Bancorp, MHC" (stop before
#: "Board.") can't be done from local punctuation alone -- both are a period
#: followed by whitespace and a capitalized word. Two shapes are treated as
#: abbreviations and never trigger a stop:
#: 1. multi-initial abbreviations -- "F.S.B.", "U.S.", "N.A." (two or more
#:    single letters each followed by a period, no spaces between them); and
#: 2. short title/geographic abbreviations -- "St.", "Mt.", "Ft.", "Dr.", "Jr.",
#:    "Sr.", "Mr.", "Mrs.", "Ms." (<= 3 letters before the period). A genuine
#:    sentence-ending word ("Board.", "Commission.", "Association.") is
#:    essentially never this short.
_NAME_INITIALS_RE = re.compile(r"^(?:[A-Za-z]\.){2,}$")
_NAME_SHORT_ABBREV_RE = re.compile(r"^[A-Za-z]{1,3}\.$")


def _is_name_internal_abbreviation(token: str) -> bool:
    return bool(_NAME_INITIALS_RE.match(token) or _NAME_SHORT_ABBREV_RE.match(token))


# --------------------------------------------------------------------------- #
# Conditional / forward-looking guard
#
# This guard is the single most important piece of precision machinery in the
# file. An MHC-form company's routine risk factors are FULL of second-step
# language in the subjunctive:
#
#   TFSL 10-K: "... Third Federal Savings, MHC, may prevent the sale of control
#   or merger of the Company or its subsidiaries, or a second-step conversion of
#   Third Federal Savings, MHC, even if such a transaction were favored ..."
#
#   RBKB 8-K:  "Following the conversion and reorganization, the MHC ... will
#   cease to exist."
#
# Both would otherwise read as "this company completed a second step". The guard
# takes the ~160 characters preceding a candidate match, trims back to the last
# sentence boundary inside that window, and rejects the match if a conditional
# or future-tense marker appears in the remaining clause.
#
# The override exists because a genuine completion sentence often *also* opens
# with a temporal clause that looks conditional:
#
#   BCOW 10-K: "Upon completion of the conversion, which occurred on July 14,
#   2021, the MHC and Old 1895 Bancorp ceased to exist ..."
#
# An explicit past-tense completion cue ("occurred on", "was completed", "were
# canceled") in the same window therefore overrides the guard.
# --------------------------------------------------------------------------- #

#: How far back to look for conditional markers. Long enough to cover a clause,
#: short enough that an unrelated earlier "may" in the same sentence-free run of
#: text does not veto a real completion statement.
GUARD_WINDOW_CHARS = 160

#: How far FORWARD to look for conditional markers, capped for the same reason
#: as :data:`GUARD_WINDOW_CHARS` but larger: the marker that matters is often the
#: predicate of the sentence the match opens, which can run longer than a clause.
#: LSBK's 2025-07-08 8-K is the motivating case -- "the conversion of Lake
#: Shore, MHC from mutual to stock form and the related stock offering by ...
#: is expected to close on July 18, 2025" puts "is expected to close" ~190
#: characters after the end of the match, still inside the same sentence.
GUARD_WINDOW_FORWARD_CHARS = 400

#: Subjunctive / future markers. "will" is included deliberately: prospectus and
#: plan-announcement language is uniformly future tense ("the MHC will cease to
#: exist", "we will convert to the fully public form").
CONDITIONAL_GUARD_RE = _c(
    r"\b(?:if|may|might|could|would|shall|were\s+to|in\s+the\s+event|unless|"
    r"whether|assuming|hypothetical\w*|potential\w*|propose[ds]?|proposing|"
    r"intends?\s+to|intended\s+to|expect(?:s|ed|ing)?\s+to|scheduled\s+to|"
    r"anticipat\w+|contemplat\w+|"
    r"pending|seeks?\s+to|plans?\s+to|announced\s+(?:its|a|the)\s+intention)\b"
    r"|\bwill\b"
)

#: Past-tense completion cues that veto the conditional guard.
PAST_COMPLETION_OVERRIDE_RE = _c(
    r"\b(?:occurred|was\s+completed|were\s+completed|has\s+been\s+completed|"
    r"have\s+been\s+completed|was\s+consummated|were\s+consummated|"
    r"was\s+effective|became\s+effective|closed\s+on)\b"
)

_SENTENCE_BOUNDARY_RE = re.compile(r"[.;:]\s")

#: A SECOND step means the MHC ceases to exist (design.md 7): the mid-tier
#: dissolves and 100% of the stock goes public. A sentence that instead
#: describes a conversion INTO mutual holding company form/structure is
#: therefore, by definition, describing the FIRST step -- the MHC's own
#: creation -- and can never be second-step completion evidence, no matter
#: what past-tense/dated language surrounds it:
#:   "The Company completed its conversion in 2005 into the mutual holding
#:    company structure." -- the date anchor is real, but the direction of
#:    the conversion (INTO the MHC, not out of it) makes this a first step.
#: Deliberately "into"/"to" only, not bare "in": "operated in the mutual
#: holding company form since 1998" describes an ongoing state, not a
#: transition, and must not trip this.
FIRST_STEP_INTO_MHC_FORM_RE = _c(
    r"\b(?:into|to)\s+(?:the\s+|a\s+)?(?:two[-\s]?tier\s+)?mutual\s+holding\s+company\s+"
    r"(?:form|structure|organization)\b"
)


def _describes_entry_into_mhc_form(text: str, start: int, end: int) -> bool:
    """True when the sentence around ``[start, end)`` describes a conversion
    INTO mutual holding company form -- always a first step, never a second-
    step completion. Reuses :func:`_guard_window`'s bounded, sentence-scoped
    forward scan rather than a second window mechanism."""
    window = _guard_window(text, start, end)
    return bool(FIRST_STEP_INTO_MHC_FORM_RE.search(window))


def _guard_window(text: str, start: int, end: int) -> str:
    """The clause surrounding ``[start, end)``, trimmed at sentence breaks.

    Looks BOTH directions from the match, each bounded by the nearest sentence
    boundary (or the respective window cap if none is found): a forward-looking
    marker can precede the match ("... will cease to exist") or follow it
    ("the conversion ... is expected to close on July 18, 2025"). Concatenating
    the two clauses is sufficient because :data:`CONDITIONAL_GUARD_RE` and
    :data:`PAST_COMPLETION_OVERRIDE_RE` are searched for anywhere in the result,
    not anchored to a position.
    """
    back = text[max(0, start - GUARD_WINDOW_CHARS) : start]
    back_boundaries = list(_SENTENCE_BOUNDARY_RE.finditer(back))
    if back_boundaries:
        back = back[back_boundaries[-1].end() :]

    fwd = text[end : min(len(text), end + GUARD_WINDOW_FORWARD_CHARS)]
    fwd_boundary = _SENTENCE_BOUNDARY_RE.search(fwd)
    if fwd_boundary:
        fwd = fwd[: fwd_boundary.start()]

    return back + fwd


def _is_conditional(text: str, start: int, end: int) -> bool:
    """True when the match spanning ``[start, end)`` sits inside forward-looking
    language, whether the marker precedes or follows the matched phrase."""
    window = _guard_window(text, start, end)
    if not CONDITIONAL_GUARD_RE.search(window):
        return False
    # An explicit past-tense completion cue beats the conditional marker.
    return not PAST_COMPLETION_OVERRIDE_RE.search(window)


def _unguarded_matches(rx: Pattern[str], text: str) -> list[re.Match[str]]:
    """All matches of ``rx`` that survive the conditional guard."""
    return [m for m in rx.finditer(text) if not _is_conditional(text, m.start(), m.end())]


# --------------------------------------------------------------------------- #
# CHECK A -- 10-K boilerplate (design.md 6)
#
# The four patterns in design.md 6 were used as the starting point. Two of them
# (the "for as long as it is in existence" sentence and the "will be a non-stock
# company" sentence) are prospectus/S-1 language and do NOT appear in the FY2025
# 10-Ks of TFSL or GCBC, so they are retained but cannot carry the check alone.
# The pattern that actually fires on real MHC 10-Ks is the present-tense
# ownership sentence, added below as A2.
# --------------------------------------------------------------------------- #

#: Strong patterns. Any ONE of these firing (unguarded) passes Check A.
#: Each entry is ``(name, compiled_regex)`` so ``notes`` can say which fired.
STRONG_MHC_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (
        # design.md 6 pattern 1, whitespace-relaxed. Luse Gorman house style:
        # "... , MHC will, for as long as it is in existence, own a majority of
        #  the outstanding shares of common stock of the Company."
        # Common in first-step prospectuses and in MHC risk factors.
        "majority_for_as_long_as_it_exists",
        _c(
            r"will,?\s*for\s*as\s*long\s*as\s*it\s*is\s*in\s*existence,?\s*"
            r"own\s*a\s*majority\s*of\s*the\s*outstanding\s*shares"
        ),
    ),
    (
        # ADDED (not in design.md 6): present-tense majority ownership. This is
        # the pattern that actually fires on live MHC 10-Ks and is absent from
        # the 10-Ks of companies that already converted.
        #   GCBC FY2025 10-K: "Greene County Bancorp, MHC owns 54.1% of the
        #     issued and outstanding common stock of Greene County Bancorp, Inc."
        #   TFSL FY2025 10-K: "Third Federal Savings, MHC, the mutual holding
        #     company that owns approximately 80.9% of the outstanding stock of
        #     the Company"
        # Present tense only -- "owned" and "ownership interest" must NOT match,
        # because that is exactly how a converted filer's residual liquidation-
        # account boilerplate reads (MGYR FY2025 10-K).
        "mhc_owns_majority_present_tense",
        _c(
            r"(?:M\.?\s?H\.?\s?C\.?(?![A-Za-z])|mutual\s+holding\s+company)"
            r"[^.]{0,140}?\bowns?\b[^.]{0,90}?"
            r"(?:a\s+majority|the\s+majority|\d{1,3}(?:\.\d+)?\s*%)"
            r"[^.]{0,90}?(?:outstanding|issued|common\s+stock)"
        ),
    ),
    (
        # design.md 6 pattern 3. Guarded below against the *past* usage
        # "conversion from the two-tier mutual holding company structure to a
        # fully converted stock holding company" (BCOW FY2023 10-K).
        #   TFSL: "the Association reorganized into its current two-tier mutual
        #     holding company structure"
        "two_tier_structure",
        _c(r"two[-\s]?tier\s+mutual\s+holding\s+company\s+(?:structure|form|organization)"),
    ),
    (
        # design.md 6 pattern 4, relaxed to accept "is" as well as "will be" and
        # the "nonstock" spelling.
        #   "As a mutual holding company, Rhinebeck Bancorp, MHC is a non-stock
        #    company ..."
        "mhc_is_non_stock_company",
        _c(
            r"as\s+a\s+mutual\s+holding\s+company,?\s*[\w\s,\.'&-]{0,70}?"
            r"(?:will\s+be|is)\s+a\s+non-?\s?stock\s+(?:compan|corporat|entit)\w*"
        ),
    ),
    (
        # ADDED: the mid-tier describing its parent in the present tense.
        #   TFSL FY2025 10-K: "Third Federal Savings, MHC, our mutual holding
        #     company parent, held and continues to hold, the remainder of our
        #     outstanding common stock"
        #   RBKB 8-K: "Rhinebeck Bancorp, MHC ..., the parent mutual holding
        #     company of Rhinebeck Bancorp, Inc."
        "mhc_parent_present_tense",
        _c(
            r"\b(?:our|the|its)\s+(?:parent\s+mutual\s+holding\s+company"
            r"|mutual\s+holding\s+company\s+parent)\b"
        ),
    ),
    (
        # ADDED: MHC named as the controlling stockholder, present tense.
        #   "Greene County Bancorp, MHC, our majority stockholder, ..."
        "mhc_majority_stockholder",
        _c(
            r"(?:M\.?\s?H\.?\s?C\.?(?![A-Za-z])|mutual\s+holding\s+company)"
            r"[^.]{0,60}?\b(?:majority|controlling)\s+(?:stockholder|shareholder|owner)\b"
        ),
    ),
]

#: Extra guard for ``two_tier_structure``: reject the match when the clause moves
#: AWAY from the two-tier form. BCOW FY2023 10-K reads "... our reorganization
#: and conversion **from the** two-tier mutual holding company structure to a
#: fully converted stock holding company ...", which describes a completed second
#: step, not a live MHC.
_TWO_TIER_AWAY_FROM_RE = _c(r"\b(?:from|out\s+of)\s+(?:its|our|the|this|a)?\s*$")

#: design.md 6 pattern 2 -- the bare "<Name>, MHC" token. Explicitly treated as
#: WEAKER than the strong set: it is the pattern that fires on a stale legal name
#: (design.md 4.1) and on residual liquidation-account boilerplate in a converted
#: filer's 10-K (MGYR: "the mutual-to-stock conversion of Magyar Bancorp, MHC").
WEAK_MHC_NAME_PATTERN: tuple[str, Pattern[str]] = (
    "bare_x_mhc_name",
    _c(r"\b[A-Z][\w\s,\.'&-]{2,60},\s*M\.?\s?H\.?\s?C\.?(?![A-Za-z])"),
)

#: Corroborators for the weak pattern. Present-tense majority-ownership language;
#: the weak pattern only passes Check A when one of these also fires.
#:
#: EVERY ownership corroborator here is MHC-ANCHORED -- the MHC token must sit in
#: the same sentence, on either side of the ownership verb. VERIFIED FIX: the
#: unanchored form ``\bowns? ... \d+% of ... outstanding\b`` fired on MGYR's
#: FY2025 10-K, whose opening sentence reads
#:   "Magyar Bancorp, Inc. ... is a Delaware-chartered corporation which owns 100%
#:    of the outstanding shares of common stock of Magyar Bank"
#: -- the *mid-tier* owning its *bank*, which every bank holding company says and
#: which has nothing to do with an MHC tier. Combined with the weak "<Name>, MHC"
#: token surviving in MGYR's residual liquidation-account boilerplate, that made a
#: company which completed its second step in 2021 pass Check A (design.md 11).
#: The anchor is bidirectional because filers write it both ways: "the MHC owns
#: 54.1% of ..." and "54.1% of ... is held by Greene County Bancorp, MHC".
PRESENT_TENSE_MAJORITY_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (
        # GCBC/OFED: "Greene County Bancorp, MHC ... owns a majority of the
        # Company's outstanding common stock"
        "mhc_owns_majority",
        _c(
            r"(?:M\.?\s?H\.?\s?C\.?(?![A-Za-z])|mutual\s+holding\s+company)[^.]{0,160}?"
            r"\bowns?\s+(?:approximately\s+)?(?:a\s+|the\s+)?majority\s+of\b"
            r"|\bowns?\s+(?:approximately\s+)?(?:a\s+|the\s+)?majority\s+of\b[^.]{0,160}?"
            r"(?:M\.?\s?H\.?\s?C\.?(?![A-Za-z])|mutual\s+holding\s+company)"
        ),
    ),
    (
        # GCBC: "Greene County Bancorp, MHC owns 54.1% of the issued and
        # outstanding common stock of Greene County Bancorp, Inc."
        "mhc_owns_percentage_of_outstanding",
        _c(
            r"(?:M\.?\s?H\.?\s?C\.?(?![A-Za-z])|mutual\s+holding\s+company)[^.]{0,160}?"
            r"\bowns?\s+(?:approximately\s+)?\d{1,3}(?:\.\d+)?\s*%\s+of\b"
            r"[^.]{0,60}\b(?:outstanding|issued|common\s+stock)\b"
            r"|\bowns?\s+(?:approximately\s+)?\d{1,3}(?:\.\d+)?\s*%\s+of\b[^.]{0,60}"
            r"\b(?:outstanding|issued|common\s+stock)\b[^.]{0,120}?"
            r"(?:M\.?\s?H\.?\s?C\.?(?![A-Za-z])|mutual\s+holding\s+company)"
        ),
    ),
    (
        # TFSL FY2025 10-K: "Third Federal Savings, MHC, our mutual holding
        # company parent, held and continues to hold, the remainder of our
        # outstanding common stock". Anchored for the same reason as above -- a
        # bare "continues to hold" appears in unrelated lending disclosure.
        "mhc_continues_to_hold",
        _c(
            r"(?:M\.?\s?H\.?\s?C\.?(?![A-Za-z])|mutual\s+holding\s+company)[^.]{0,160}?"
            r"\bcontinues?\s+to\s+(?:hold|own)\b"
            r"|\bcontinues?\s+to\s+(?:hold|own)\b[^.]{0,160}?"
            r"(?:M\.?\s?H\.?\s?C\.?(?![A-Za-z])|mutual\s+holding\s+company)"
        ),
    ),
    (
        # design.md 13: "Some MHCs waive dividends with Federal Reserve
        # non-objection (Greene County does this annually). The waiver 8-K is an
        # excellent secondary confirmation that the MHC still exists."
        # TFSL: "to enable Third Federal Savings, MHC to waive its right to
        # receive dividends on the Company's common stock"
        "mhc_dividend_waiver",
        _c(
            r"(?:M\.?\s?H\.?\s?C\.?(?![A-Za-z])|mutual\s+holding\s+company)"
            r"[^.]{0,80}?\bwaive[sd]?\b[^.]{0,60}?dividend"
        ),
    ),
    (
        # Present-tense minority-stockholder framing used in every live MHC 10-K.
        "public_minority_stockholders",
        _c(r"\bminority\s+(?:public\s+)?stockholders?\b|\bpublic\s+stockholders?\s+own\b"),
    ),
]


@dataclass
class CheckAResult:
    """Outcome of the 10-K boilerplate check."""

    passed: bool
    strong_matches: list[str] = field(default_factory=list)
    weak_matched: bool = False
    corroborators: list[str] = field(default_factory=list)
    mhc_name: str = ""
    first_step_year: int | None = None
    notes: str = ""


def check_tenk_boilerplate(tenk_text: str | None) -> CheckAResult:
    """Check A (design.md 6): MHC boilerplate in the latest 10-K.

    Passes on **any one strong pattern**, or on the weak ``"<Name>, MHC"``
    pattern **only when** present-tense majority-ownership language accompanies
    it. Every match is run through the conditional guard first, so hypothetical
    risk-factor language ("a second-step conversion of X, MHC, even if ...")
    does not count.

    Also opportunistically extracts ``mhc_name`` and ``first_step_year``; those
    are extraction, not classification, and never affect ``passed``.
    """
    text = normalize_text(tenk_text)
    if not text:
        return CheckAResult(passed=False, notes="A: no 10-K text supplied")

    strong: list[str] = []
    for name, rx in STRONG_MHC_PATTERNS:
        matches = _unguarded_matches(rx, text)
        if name == "two_tier_structure":
            matches = [m for m in matches if not _TWO_TIER_AWAY_FROM_RE.search(text[max(0, m.start() - 60) : m.start()])]
        if matches:
            strong.append(name)

    weak_name, weak_rx = WEAK_MHC_NAME_PATTERN
    weak_hit = bool(_unguarded_matches(weak_rx, text))

    corroborators = [name for name, rx in PRESENT_TENSE_MAJORITY_PATTERNS if _unguarded_matches(rx, text)]

    passed = bool(strong) or (weak_hit and bool(corroborators))

    bits: list[str] = []
    if strong:
        bits.append("strong=" + "|".join(strong))
    if weak_hit:
        bits.append(f"weak={weak_name}")
    if corroborators:
        bits.append("corroborated_by=" + "|".join(corroborators))
    if not passed:
        bits.append("no qualifying pattern")

    result = CheckAResult(
        passed=passed,
        strong_matches=strong,
        weak_matched=weak_hit,
        corroborators=corroborators,
        mhc_name=extract_mhc_name(text),
        first_step_year=extract_first_step_year(text),
        notes="A: " + "; ".join(bits),
    )
    logger.debug("check A -> %s", result.notes)
    return result


# --------------------------------------------------------------------------- #
# mhc_name extraction
# --------------------------------------------------------------------------- #


def extract_mhc_name(text: str | None) -> str:
    """Pull ``"<Entity>, MHC"`` out of filing text.

    Walks backwards from each ``", MHC"`` suffix over capitalized tokens (and
    lower-case connectives such as "of"/"and"), which is far cleaner than a
    greedy character-class regex -- design.md 6's ``[\\w\\s,\\.]{2,60}`` happily
    swallows "by " and half the preceding sentence.

    Returns the most frequently occurring name, or ``""``. Extraction only; this
    never influences ``is_mhc``.
    """
    text = normalize_text(text)
    if not text:
        return ""

    names: Counter[str] = Counter()
    for m in _MHC_SUFFIX_RE.finditer(text):
        head = text[: m.start()]
        tokens = head.split(" ")
        collected: list[str] = []
        for token in reversed(tokens[-10:]):
            stripped = token.strip("(),;:\"'")
            if not stripped:
                break
            if stripped.endswith(".") and not _is_name_internal_abbreviation(stripped):
                # Sentence-ending period ("...Federal Reserve Board. Greene
                # County Bancorp, MHC"): the name does not reach back across it.
                break
            if stripped[0].isupper() or stripped[0].isdigit():
                collected.append(stripped)
            elif stripped.lower() in _NAME_CONNECTIVES and collected:
                collected.append(stripped)
            else:
                break
            if len(collected) >= 8:
                break
        # Drop leading connectives left dangling by the walk ("of Cleveland" ->
        # only keep "of" when a capitalized token precedes it).
        while collected and collected[-1].lower() in _NAME_CONNECTIVES:
            collected.pop()
        if not collected:
            continue
        name = " ".join(reversed(collected))
        if len(name) < 3:
            continue
        names[f"{name}, MHC"] += 1

    if not names:
        return ""
    best, _count = names.most_common(1)[0]
    return best


# --------------------------------------------------------------------------- #
# first_step_year extraction
# --------------------------------------------------------------------------- #

_YEAR_FLOOR = 1975  # MHC reorganizations became legally possible in the 1980s.

#: Tier 1 -- the minority STOCK OFFERING year. This is what design.md 10.1 means
#: by ``first_step_year``: the year the mid-tier sold a minority stake.
#:   TFSL: "We completed our initial public stock offering in 2007"
#:   TFSL: "at the time of our initial public offering of stock in 2007"
#:   GCBC: "In conjunction with the reorganization and the offering completed in
#:          December 1998"
FIRST_STEP_YEAR_PATTERNS_TIER1: list[Pattern[str]] = [
    _c(
        r"complet\w*\s+(?:our|its|the|their)\s+"
        r"(?:initial\s+public\s+|minority\s+|first[-\s]step\s+)*(?:stock\s+)?offering"
        r"(?:\s+of\s+stock)?\s+in\s+(?:\w+\s+)?((?:19|20)\d{2})"
    ),
    _c(
        r"(?:initial\s+public\s+offering|initial\s+public\s+stock\s+offering|"
        r"minority\s+stock\s+offering|first[-\s]step\s+(?:stock\s+)?offering)"
        r"(?:\s+of\s+stock)?[^.]{0,40}?\bin\s+(?:\w+\s+)?((?:19|20)\d{2})"
    ),
    _c(r"\boffering\s+(?:was\s+)?completed\s+(?:in|on)\s+(?:\w+\s+)?(?:\d{1,2},?\s*)?((?:19|20)\d{2})"),
    _c(r"\bstock\s+offering\s+(?:was\s+)?(?:completed|closed|consummated)\s+(?:in|on)\s+[^.]{0,25}?((?:19|20)\d{2})"),
]

#: Tier 2 -- the MHC REORGANIZATION year. Used only when tier 1 yields nothing.
#: For some filers (TFSL) these differ: reorganized into MHC form in 1997, sold
#: minority stock in 2007. Tier 1 wins when both are present.
#:   TFSL: "In 1997, the Association reorganized into its current two-tier
#:          mutual holding company structure"
#:   GCBC: "Greene County Bancorp, MHC was formed in December 1998 as part of
#:          the Bank of Greene County's mutual holding company reorganization"
FIRST_STEP_YEAR_PATTERNS_TIER2: list[Pattern[str]] = [
    _c(
        r"complet\w*\s+(?:our|its|the|their)\s+reorganization\s+into[^.]{0,60}?"
        r"mutual\s+holding\s+company[^.]{0,40}?\bin\s+(?:\w+\s+)?((?:19|20)\d{2})"
    ),
    _c(r"reorganiz\w+\s+into[^.]{0,80}?mutual\s+holding\s+company[^.]{0,40}?\bin\s+(?:\w+\s+)?((?:19|20)\d{2})"),
    _c(r"\bin\s+(?:\w+\s+)?((?:19|20)\d{2}),\s+[^.]{0,120}?reorganiz\w+\s+into[^.]{0,80}?mutual\s+holding\s+company"),
    _c(
        r"M\.?\s?H\.?\s?C\.?(?![A-Za-z])\s+was\s+(?:formed|organized|established|created)\s+"
        r"in\s+(?:\w+\s+)?((?:19|20)\d{2})"
    ),
    _c(r"mutual\s+holding\s+company\s+reorganization[^.]{0,40}?\bin\s+(?:\w+\s+)?((?:19|20)\d{2})"),
]


def _years_from(patterns: Iterable[Pattern[str]], text: str) -> Counter[int]:
    found: Counter[int] = Counter()
    this_year = date.today().year
    for rx in patterns:
        for m in rx.finditer(text):
            for group in m.groups():
                if not group:
                    continue
                try:
                    year = int(group)
                except ValueError:  # pragma: no cover - group is \d{4}
                    continue
                if _YEAR_FLOOR <= year <= this_year:
                    found[year] += 1
    return found


def extract_first_step_year(text: str | None) -> int | None:
    """Year of the first-step (minority stock) conversion, or ``None``.

    design.md 10.1 wants this "where extractable". Returns ``None`` rather than
    guessing: if the highest-priority tier that produced any years produced two
    equally-common candidates, the answer is ambiguous and a wrong year on the
    output sheet is worse than a blank one.
    """
    text = normalize_text(text)
    if not text:
        return None

    for tier, patterns in (
        ("stock_offering", FIRST_STEP_YEAR_PATTERNS_TIER1),
        ("mhc_reorganization", FIRST_STEP_YEAR_PATTERNS_TIER2),
    ):
        years = _years_from(patterns, text)
        if not years:
            continue
        ranked = years.most_common()
        if len(ranked) > 1 and ranked[0][1] == ranked[1][1]:
            logger.debug("first_step_year ambiguous in tier %s: %s", tier, dict(years))
            return None
        return ranked[0][0]
    return None


# --------------------------------------------------------------------------- #
# CHECK B -- DEF 14A beneficial ownership table (design.md 6)
#
# Produces mhc_ownership_pct, "the single most useful output column".
# --------------------------------------------------------------------------- #

#: Rows that aggregate the MHC together with insiders. GCBC's FY2025 DEF 14A has
#: BOTH "Greene County Bancorp, MHC | 9,218,528 | 54.1%" and "Greene County
#: Bancorp, MHC (2) and all Directors and Executive Officers as a group (12
#: persons) | 10,088,628 | 59.2%". The headline number is 54.1%, so group rows
#: are excluded before taking the maximum.
GROUP_ROW_RE = _c(
    r"\bas\s+a\s+group\b|\ball\s+(?:current\s+)?(?:directors|executive\s+officers)\b"
    r"|\bdirectors\s+and\s+(?:executive\s+)?officers\b"
    r"|\b(?:executive\s+)?officers\s+and\s+directors\b"
)

#: Footnote markers attached to a name or a percentage: "(1)", "(1)(2)", "[3]",
#: a trailing asterisk or dagger.
_FOOTNOTE_RE = re.compile(r"(?:\(\s*\d{1,2}\s*\)|\[\s*\d{1,2}\s*\]|[*†‡§])+")

#: A cell that is nothing but a percentage: "63.4%", "63.4 %", "~63.4%",
#: "80.93%", "(63.4)%" is not expected but tolerated.
_PERCENT_CELL_RE = re.compile(r"^[~<>≈≤≥]?\s*(\d{1,3}(?:\.\d+)?)\s*%$")

#: A cell that is a bare number: "63.4", "9,218,528". Used for the split-cell
#: case ("63.4" in one <td>, "%" in the next) and as a last-resort fallback.
_NUMBER_CELL_RE = re.compile(r"^[~<>≈]?\s*(\d{1,3}(?:,\d{3})*(?:\.\d+)?)$")

#: Longest a cell may be and still be read as a standalone percentage. Keeps the
#: scraper out of footnote prose like "... or 5.1% of the outstanding shares."
MAX_PERCENT_CELL_CHARS = 25

#: Longest a cell may be and still be read as a holder NAME. GCBC's name cell
#: carries a mailing address (~70 chars); TFSL's is ~95. Footnote paragraphs run
#: to 300+.
MAX_NAME_CELL_CHARS = 240

#: design.md 6: an MHC holder row only counts as a passing Check B "with a
#: percentage > 50".
MHC_MAJORITY_THRESHOLD_PCT = 50.0

#: Prose fallback used only when no table row matches. Deliberately narrow: the
#: holder name and the percentage must sit in the same clause.
#:   "Lake Shore, MHC ... owns approximately 63.4% of Lake Shore Federal
#:    Bancorp's common stock"
_PROSE_OWNERSHIP_RE = _c(
    r"M\.?\s?H\.?\s?C\.?(?![A-Za-z])[^.]{0,90}?\bowns?\b[^.]{0,40}?"
    r"(\d{1,3}(?:\.\d+)?)\s*%[^.]{0,60}?(?:outstanding|issued|common\s+stock)"
)


@dataclass
class CheckBResult:
    """Outcome of the DEF 14A ownership-table check.

    ``mhc_ownership_pct`` is a FRACTION (design.md 10.3) and is populated even
    when ``passed`` is False, because main.py still wants the number for the
    audit sheet.
    """

    passed: bool
    mhc_ownership_pct: float | None = None
    raw_percent: float | None = None
    holder_name: str = ""
    source: str = ""
    notes: str = ""


def _cell_texts(row) -> list[str]:
    cells = row.find_all(["td", "th"])
    return [normalize_text(c.get_text(" ")) for c in cells]


def _strip_footnotes(cell: str) -> str:
    return _FOOTNOTE_RE.sub(" ", cell).strip()


def _row_percentage(cells: list[str], name_index: int) -> float | None:
    """Best percentage in ``cells`` to the right of the holder name.

    Handles, in order: an explicit ``"63.4%"`` cell; a ``"63.4"`` cell followed
    by a bare ``"%"`` cell; and -- only when the row already carries a share
    count -- a trailing bare number in ``(0, 100]``.
    """
    tail = cells[name_index + 1 :]
    cleaned = [_strip_footnotes(c) for c in tail]

    explicit: list[float] = []
    for i, cell in enumerate(cleaned):
        if len(cell) > MAX_PERCENT_CELL_CHARS:
            continue
        m = _PERCENT_CELL_RE.match(cell)
        if m:
            explicit.append(float(m.group(1)))
            continue
        # Split across cells: "63.4" | "%"
        if cell == "%" and i > 0:
            prev = _NUMBER_CELL_RE.match(cleaned[i - 1])
            if prev:
                try:
                    explicit.append(float(prev.group(1).replace(",", "")))
                except ValueError:  # pragma: no cover
                    pass
    if explicit:
        # Rightmost percentage column is conventionally "Percent of Class".
        return explicit[-1]

    numbers: list[float] = []
    for cell in cleaned:
        if not cell or len(cell) > MAX_PERCENT_CELL_CHARS:
            continue
        m = _NUMBER_CELL_RE.match(cell)
        if m:
            try:
                numbers.append(float(m.group(1).replace(",", "")))
            except ValueError:  # pragma: no cover
                continue
    # Need at least a share count AND a percent-looking value; a lone number is
    # a share count, not an ownership percentage.
    if len(numbers) >= 2 and 0 < numbers[-1] <= 100:
        return numbers[-1]
    return None


def extract_mhc_ownership_from_def14a(def14a_html: str | None) -> CheckBResult:
    """Check B (design.md 6): the MHC's stake from the DEF 14A ownership table.

    Parses the raw HTML with bs4/lxml -- the table structure is what makes the
    percentage findable, so this deliberately takes HTML rather than text.

    Passing requires a holder row matching :data:`MHC_HOLDER_NAME_RE` with a
    percentage strictly greater than :data:`MHC_MAJORITY_THRESHOLD_PCT`. The
    percentage is returned either way; a 45% MHC stake is still worth showing on
    the audit sheet.
    """
    if not def14a_html or not def14a_html.strip():
        return CheckBResult(passed=False, notes="B: no DEF 14A HTML supplied")

    try:
        from bs4 import BeautifulSoup
    except ImportError:  # pragma: no cover - bs4 is a hard requirement
        logger.error("beautifulsoup4 is not installed; Check B cannot run")
        return CheckBResult(passed=False, notes="B: bs4 unavailable")

    try:
        soup = BeautifulSoup(def14a_html, "lxml")
    except Exception:  # pragma: no cover - defensive; lxml is very tolerant
        logger.exception("Check B: could not parse DEF 14A HTML")
        return CheckBResult(passed=False, notes="B: unparseable HTML")

    best: tuple[float, str] | None = None
    skipped_group_rows = 0

    for table in soup.find_all("table"):
        for tr in table.find_all("tr"):
            cells = _cell_texts(tr)
            if len(cells) < 2:
                continue
            name_index = None
            for i, cell in enumerate(cells):
                if not cell or len(cell) > MAX_NAME_CELL_CHARS:
                    continue
                if MHC_HOLDER_NAME_RE.search(cell):
                    name_index = i
                    break
            if name_index is None:
                continue
            holder = _strip_footnotes(cells[name_index])
            if GROUP_ROW_RE.search(holder):
                skipped_group_rows += 1
                logger.debug("Check B: skipping aggregate row %r", holder[:80])
                continue
            pct = _row_percentage(cells, name_index)
            if pct is None:
                continue
            if best is None or pct > best[0]:
                best = (pct, holder)

    if best is not None:
        raw, holder = best
        fraction = to_fraction(raw)
        passed = raw > MHC_MAJORITY_THRESHOLD_PCT
        note = f"B: table row {holder[:70]!r} -> {raw}%"
        if skipped_group_rows:
            note += f" (skipped {skipped_group_rows} aggregate row(s))"
        if not passed:
            note += f"; NOT counted, <= {MHC_MAJORITY_THRESHOLD_PCT:g}% threshold"
        result = CheckBResult(
            passed=passed,
            mhc_ownership_pct=fraction,
            raw_percent=raw,
            holder_name=_clean_holder_name(holder),
            source="table",
            notes=note,
        )
        logger.debug("check B -> %s", result.notes)
        return result

    # Fallback: some proxies state the stake in prose above the table.
    text = normalize_text(soup.get_text(" "))
    m = _PROSE_OWNERSHIP_RE.search(text)
    if m:
        raw = float(m.group(1))
        holder = extract_mhc_name(text[max(0, m.start() - 120) : m.end()])
        passed = raw > MHC_MAJORITY_THRESHOLD_PCT
        note = f"B: no table row matched; prose fallback -> {raw}%"
        if not passed:
            note += f"; NOT counted, <= {MHC_MAJORITY_THRESHOLD_PCT:g}% threshold"
        return CheckBResult(
            passed=passed,
            mhc_ownership_pct=to_fraction(raw),
            raw_percent=raw,
            holder_name=_clean_holder_name(holder),
            source="prose",
            notes=note,
        )

    note = "B: no MHC holder row found in DEF 14A"
    if skipped_group_rows:
        note += f" (skipped {skipped_group_rows} aggregate row(s))"
    return CheckBResult(passed=False, notes=note)


#: Comma-OPTIONAL MHC suffix, used only to trim a DEF 14A holder cell.
#: VERIFIED FIX: :data:`_MHC_SUFFIX_RE` requires the comma of a formal legal name
#: ("Greene County Bancorp, MHC"), but Columbia Financial's FY2025 DEF 14A names
#: the holder "Columbia Bank MHC" with no comma, so the trim never fired and
#: ``mhc_name`` came out as
#:   "Columbia Bank MHC 19-01 Route 208 North Fair Lawn, New Jersey 07410"
#: -- the entity name with its whole mailing address glued on. This regex is
#: deliberately NOT used for classification, only for cleaning the output column.
_MHC_SUFFIX_LOOSE_RE = _c(r",?\s*\bM\.?\s?H\.?\s?C\.?(?![A-Za-z])")


def _clean_holder_name(raw: str) -> str:
    """Trim a DEF 14A holder cell down to the entity name.

    The cell usually carries a mailing address after the name; cut just after the
    MHC token, which is always the last element of the legal name. The comma is
    optional -- see :data:`_MHC_SUFFIX_LOOSE_RE`.
    """
    raw = normalize_text(raw)
    if not raw:
        return ""
    m = None
    for m in _MHC_SUFFIX_LOOSE_RE.finditer(raw):
        pass
    if m is None:
        return raw[:120]
    return raw[: m.end()].strip(" ,")


# --------------------------------------------------------------------------- #
# CHECK C -- Forms 3/4 (design.md 6)
# --------------------------------------------------------------------------- #


@dataclass
class CheckCResult:
    """Outcome of the ownership-filings check."""

    passed: bool
    matched_owner: str = ""
    source_url: str = ""
    notes: str = ""


def check_ownership_filings(ownership_filings: list[dict] | None) -> CheckCResult:
    """Check C (design.md 6): the MHC files Forms 3/4 as a 10%+ beneficial owner.

    ``ownership_filings`` is metadata only -- ``[{"reporting_owner_name": ...,
    "form": ..., "url": ..., "date": ...}]`` -- so this is the cheapest of the
    three checks. It is a tiebreaker: on its own it can never reach the
    two-check bar for ``is_mhc``.
    """
    if not ownership_filings:
        return CheckCResult(passed=False, notes="C: no Form 3/4 metadata supplied")

    considered = 0
    for filing in ownership_filings:
        if not isinstance(filing, dict):
            continue
        form = str(filing.get("form") or "").upper().strip()
        if form and not form.startswith(("3", "4", "5")):
            continue
        considered += 1
        owner = filing.get("reporting_owner_name")
        names = owner if isinstance(owner, (list, tuple)) else [owner]
        for name in names:
            name = normalize_text(str(name or ""))
            if not name:
                continue
            if MHC_HOLDER_NAME_RE.search(name):
                url = str(filing.get("url") or "")
                return CheckCResult(
                    passed=True,
                    matched_owner=name,
                    source_url=url,
                    notes=f"C: Form {form or '3/4'} reporting owner {name!r}",
                )
    return CheckCResult(passed=False, notes=f"C: no MHC-pattern reporting owner in {considered} Form 3/4/5 filing(s)")


# --------------------------------------------------------------------------- #
# NEGATIVE FILTER 1 -- completed second step (design.md 6, 11)
#
# THIS FUNCTION IS THE REGRESSION GATE for BCOW, FSEA, LSBK and MGYR
# (design.md 11: "Ship nothing that fails BCOW, FSEA, or LSBK").
#
# main.py applies it; it is deliberately NOT baked into classify(), because the
# same text can legitimately pass Check A (a converted filer's 10-K still talks
# about its former MHC at length) while being an exclusion.
# --------------------------------------------------------------------------- #

#: Decisive completion language. Every one of these is past tense; the
#: conditional guard is still applied on top, because a live MHC's risk factors
#: describe the same events in the subjunctive.
COMPLETED_SECOND_STEP_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (
        # "the Company completed its second-step conversion", "completed its
        # mutual-to-stock conversion", and -- per the coordinator's follow-up
        # -- "completed its second-step conversion and related stock
        # offering" (or any other trailing conjunct, or none at all).
        #
        # The qualifier ("second-step" / "mutual-to-stock") is MANDATORY here
        # -- REGRESSION FIX: an earlier version of this pattern made it
        # optional (``(?:second-step |mutual-to-stock |stock )*conversion``,
        # a Kleene star that also accepts zero occurrences) and dropped the
        # trailing anchor entirely, so a bare "completed its conversion..."
        # fired unconditionally. That is dangerous in exactly the class of
        # bug 1: "completed its conversion and reorganization into the mutual
        # holding company form of organization" is FIRST-STEP language
        # appearing in nearly every live MHC's 10-K, "completed its
        # conversion to the stock holding company structure" describes the
        # MHC's OWN reorganization (not a second step of the subsidiary), and
        # design.md 13 explicitly warns that a charter change alone
        # ("completed its conversion to a New York-chartered commercial
        # bank") is not evidence of a second step. Requiring the qualifier
        # keeps this pattern from ever firing on any of those shapes while
        # still catching a trailing clause other than a date. See
        # ``completed_its_conversion_dated`` below for the date-anchored
        # sibling that does not require the qualifier.
        "completed_second_step_conversion",
        _c(
            r"\bcompleted\s+(?:its|the|our|their)\s+"
            r"(?:second[-\s]step|mutual[-\s]to[-\s]stock)\s+conversion\b"
            r"(?:\s+and\s+(?:the\s+)?reorganization\b)?"
        ),
    ),
    (
        # Date-anchored form, with NO qualifier requirement -- this is the
        # pattern this project shipped with (unchanged) before the entry
        # above was added, and it is safe without the qualifier precisely
        # because the trailing on/in/from anchor must follow "conversion"
        # (optionally "and reorganization") IMMEDIATELY: "completed its
        # conversion and reorganization on July 18, 2025" matches, but
        # "completed its conversion and reorganization into the mutual
        # holding company form" does not ("into" is not "on/in/from" as a
        # whole word), nor does "completed its conversion to the stock
        # holding company structure in 2005" (the anchor cannot reach past
        # the intervening "to the stock holding company structure"). Also
        # covers the nominalized "completion of" form for the same reason
        # BCOW's genuine completion needs it ("Upon completion of the
        # conversion, which occurred on July 14, 2021, ...").
        "completed_its_conversion_dated",
        _c(
            r"\bcomplet(?:ed|ion\s+of)\s+(?:its|the|our|their)\s+"
            r"(?:second[-\s]step\s+|mutual[-\s]to[-\s]stock\s+|stock\s+)*"
            r"conversion\s+(?:and\s+reorganization\s+)?(?:on|in|from)\b"
        ),
    ),
    (
        # "the Company closed its second-step stock offering on July 18,
        # 2025." design.md 11's MGYR case is the motivating filer for this:
        # MGYR's CIK did NOT change across its second step, so design.md 7's
        # new-CIK structural detector (in status.py) cannot catch it -- the
        # completed-second-step language in the 10-K/10-Q is the only signal.
        # Requires the literal "second-step" qualifier so a FIRST-step
        # offering closing ("closed its stock offering on ...", which every
        # live MHC's 10-K also describes for its original minority offering)
        # can never match.
        "closed_its_second_step_offering",
        _c(
            r"\bclosed\s+(?:its|the|our|their)\s+second[-\s]step\s+"
            r"(?:stock\s+)?offering\b"
        ),
    ),
    (
        # "the second-step conversion was completed on July 18, 2025"
        "second_step_conversion_completed",
        _c(
            r"(?:second[-\s]step|mutual[-\s]to[-\s]stock)\s+conversion\s+"
            r"(?:and\s+(?:stock\s+)?offering\s+)?(?:was|were|has\s+been|have\s+been)\s+"
            r"(?:completed|consummated|closed)"
        ),
    ),
    (
        # BCOW FY2023 10-K: "The conversion and offering were completed on July
        # 14, 2021, and the Company was organized as a fully public stock
        # holding company"
        "conversion_and_offering_completed_on",
        _c(
            r"\bconversion\s+(?:and\s+(?:stock\s+)?offering\s+)?"
            r"(?:were|was|has\s+been|have\s+been)\s+completed\s+(?:on|in)\b"
        ),
    ),
    (
        # design.md 7 completion trigger, as it appears in the successor's 8-K.
        # LSBK 8-K 2025-07-18: "announce the closing of the conversion of Lake
        # Shore, MHC from mutual to stock form"
        "closing_of_the_conversion",
        _c(r"\b(?:the\s+)?(?:closing|completion)\s+of\s+the\s+conversion\s+of\s+[^.]{0,60}?M\.?\s?H\.?\s?C\.?(?![A-Za-z])"),
    ),
    (
        # BCOW: "1895 Bancorp of Wisconsin, MHC and Old 1895 Bancorp ceased to
        # exist". Past tense only -- "will cease to exist" is the announcement
        # language (RBKB 8-K) and must NOT match.
        "mhc_ceased_to_exist",
        _c(r"\bceased\s+to\s+exist\b|\bwas\s+dissolved\b|\bwere\s+dissolved\b|\bhas\s+been\s+dissolved\b"),
    ),
    (
        # "the MHC was merged with and into ... and ceased to exist" variant that
        # states the dissolution directly.
        "mhc_dissolved",
        _c(r"\b(?:the\s+)?M\.?\s?H\.?\s?C\.?(?![A-Za-z])\s+(?:was|has\s+been)\s+dissolved\b"),
    ),
    (
        # design.md 7 wording. "no longer in mutual holding company form",
        # "no longer a mutual holding company structure"
        "no_longer_mhc_form",
        _c(r"\bno\s+longer\s+(?:in\s+)?(?:a\s+|the\s+)?mutual\s+holding\s+company\s+(?:structure|form|organization)"),
    ),
    (
        # BCOW: "the Company was organized as a fully public stock holding
        # company, with 100% of the common stock being held by the public"
        "became_fully_public",
        _c(
            r"\b(?:became|was\s+organized\s+as|is\s+now|has\s+become)\s+(?:a\s+)?"
            r"fully[-\s](?:public|converted)\s+(?:stock\s+)?(?:holding\s+)?compan\w*"
        ),
    ),
    (
        # "converted to the fully converted stock holding company form"
        "fully_converted_stock_form",
        _c(r"\bfully\s+converted\s+stock\s+(?:holding\s+company\s+)?form\b"),
    ),
    (
        # BCOW: "the Company became the successor corporation to Old 1895
        # Bancorp" -- successor-registrant language, per the task spec, requires
        # the conversion to be named nearby (handled by the corroborated set for
        # the looser variants).
        "successor_pursuant_to_conversion",
        _c(
            r"\b(?:became|is)\s+the\s+successor\s+(?:corporation|registrant|issuer|company)\s+to\b"
            r"|\bsuccessor\s+to\s+[^.]{0,80}?pursuant\s+to\s+the\s+(?:second[-\s]step\s+)?conversion"
        ),
    ),
    (
        # BCOW: "The shares of Old 1895 Bancorp common stock owned by the MHC
        # were canceled at that time."
        "mhc_shares_cancelled",
        _c(
            r"\bshares\s+of\s+[\w\s,\.'&-]{0,60}?\s+owned\s+by\s+[\w\s,\.'&-]{0,60}?"
            r"M\.?\s?H\.?\s?C\.?(?![A-Za-z])[^.]{0,40}?\bwere\s+cancel\w+"
        ),
    ),
    # ------------------------------------------------------------------ #
    # ADDED after verification against FSEA's FY2025 10-K, which the
    # pattern set above missed entirely -- a §11 "ship nothing that fails"
    # case. Its ONLY statement of the completed second step is a single
    # Item 1 sentence that uses none of the wording above:
    #
    #   "The Company is the successor to First Seacoast Bancorp (a federal
    #    corporation). Effective January 19, 2023, the Company succeeded
    #    First Seacoast Bancorp (a federal corporation) as the holding
    #    company for First Seacoast Bank in connection with the conversion
    #    of First Seacoast Bancorp, MHC, the former federal mutual holding
    #    company for First Seacoast Bank, from mutual to stock form."
    #
    # Note "from mutual to stock form", not "from the mutual holding company
    # ... to the stock holding company form" -- design.md 7's phrasing is the
    # S-1's, not every 10-K's. Each of the three patterns below was measured
    # against all six §11 positives (TFSL, GCBC, OFED, BSBK, PBFS, WSBK) and
    # fires on NONE of them.
    # ------------------------------------------------------------------ #
    (
        # "the former federal mutual holding company for First Seacoast Bank"
        # (FSEA); "Lake Shore, MHC, the former mutual holding company" (LSBK).
        # Calling the MHC "former" is unambiguously past tense and is the
        # single cleanest completed-second-step token there is. Zero hits in
        # every live-MHC 10-K tested.
        "former_mutual_holding_company",
        _c(r"\bformer\s+(?:[A-Za-z-]+\s+){0,3}?mutual\s+holding\s+compan\w+"),
    ),
    (
        # FSEA: "the conversion of First Seacoast Bancorp, MHC, ... from mutual
        # to stock form". Same wording as the LSBK completion 8-K ("the closing
        # of the conversion of Lake Shore, MHC from mutual to stock form"), so
        # this also serves status.py's CONVERTED trigger.
        "conversion_of_mhc_from_mutual_to_stock_form",
        _c(
            r"\bconversion\s+of\s+[\w\s,\.'&-]{0,70}?M\.?\s?H\.?\s?C\.?(?![A-Za-z])"
            r"[^.]{0,90}?\bfrom\s+(?:the\s+)?mutual\s+(?:holding\s+company\s+)?"
            r"to\s+(?:the\s+)?(?:fully\s+)?stock\s+(?:holding\s+company\s+)?form"
        ),
    ),
    (
        # FSEA: "the Company succeeded First Seacoast Bancorp (a federal
        # corporation) as the holding company for First Seacoast Bank".
        # Succession language only a post-conversion successor registrant uses.
        "succeeded_as_holding_company",
        _c(
            r"\bsucceeded\s+[\w\s,\.'&()-]{0,80}?\s+as\s+the\s+"
            r"(?:savings\s+and\s+loan\s+|bank\s+|stock\s+)?holding\s+company\s+(?:for|of)\b"
        ),
    ),
]

#: Weaker patterns: real completion signals that also appear in forward-looking
#: prospectus text, so they only count when a past-tense completion cue sits
#: within :data:`CORROBORATION_WINDOW_CHARS` of the match.
#:
#: The motivating case is MGYR's FY2025 10-K, whose ONLY surviving trace of the
#: 2021 second step is residual liquidation-account boilerplate:
#:   "In connection with the mutual-to-stock conversion of Magyar Bancorp, MHC,
#:    'eligible account holders' ... received an interest in liquidation
#:    accounts maintained by the Company and Magyar Bank ..."
#: The same phrase appears in TFSL's 10-K as a hypothetical ("... may prevent
#: ... a second-step conversion of Third Federal Savings, MHC, even if such a
#: transaction were favored ..."), where the conditional guard kills it.
CORROBORATED_SECOND_STEP_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (
        "conversion_of_the_mhc",
        _c(
            r"\b(?:mutual[-\s]to[-\s]stock|second[-\s]step)\s+conversion\s+"
            r"(?:and\s+reorganization\s+)?of\s+[\w\s,\.'&-]{0,60}?M\.?\s?H\.?\s?C\.?(?![A-Za-z])"
        ),
    ),
    (
        # design.md 7's S-1 phrase, seen in the past tense in a post-conversion
        # 10-K: "the conversion of X, MHC from the mutual holding company to the
        # stock holding company form of organization"
        "conversion_from_mhc_to_stock_form",
        _c(
            r"\bconversion\s+(?:of\s+[\w\s,\.'&-]{0,60}?)?from\s+the\s+mutual\s+holding\s+company\s+"
            r"(?:corporate\s+)?(?:structure\s+|form\s+)?to\s+(?:the\s+|a\s+)?"
            r"(?:fully[-\s]public\s+|full\s+)?stock\s+holding\s+company"
        ),
    ),
]

#: How far either side of a corroborated pattern to look for the past-tense cue.
CORROBORATION_WINDOW_CHARS = 400

#: Past-tense cues that turn a corroborated pattern into a completion finding.
SECOND_STEP_COMPLETION_CUE_RE = _c(
    r"\b(?:was|were|has\s+been|have\s+been)\s+(?:completed|consummated|closed|cancel\w+|dissolved|effective)\b"
    r"|\breceived\s+an\s+interest\s+in\s+(?:the\s+)?liquidation\s+account"
    r"|\bconsummation\s+of\s+the\s+conversion\b"
    r"|\bceased\s+to\s+exist\b"
    r"|\bafter\s+the\s+conversion\b"
    r"|\bwhich\s+occurred\s+on\b"
    r"|\bupon\s+completion\s+of\s+the\s+conversion,\s+which\b"
)


class SecondStepFinding(NamedTuple):
    """Return type of :func:`describes_completed_second_step`.

    A 2-tuple ``(matched, phrase)`` so the historical
    ``matched, phrase = describes_completed_second_step(text)`` unpacking works,
    **plus** a ``__bool__`` that reports ``matched``.

    That ``__bool__`` is not cosmetic. A plain ``tuple`` return makes
    ``if describes_completed_second_step(text):`` always true -- ``(False, "")``
    is a non-empty tuple -- which would silently disable design.md 11's
    regression gate and drop every real universe member from the primary sheet.
    Callers may use either form safely.
    """

    matched: bool
    phrase: str

    def __bool__(self) -> bool:
        return bool(self.matched)


def describes_completed_second_step(text: str) -> SecondStepFinding:
    """Does this 10-K/10-Q describe an *already completed* second step?

    design.md 6 negative filter, design.md 11 regression gate: BCOW, FSEA, LSBK
    and MGYR must all return ``True`` here and land on the audit sheet with an
    exclusion reason.

    Returns a :class:`SecondStepFinding` -- truthy exactly when a completed
    second step was found, and unpackable as ``(matched, matched_phrase)``.
    ``matched_phrase`` is the literal text that fired, prefixed with the pattern
    name, so the audit sheet can quote the evidence.

    Precision mechanism (this is the whole point of the function)
    ------------------------------------------------------------
    A live MHC-form company's 10-K talks about second-step conversions constantly
    -- in risk factors, in the dividend-waiver discussion, in the description of
    the MHC's powers. All of that language is conditional or future tense. Every
    candidate match is therefore run through :func:`_is_conditional`, which:

    1. takes the ``GUARD_WINDOW_CHARS`` characters immediately preceding the
       match and trims back to the last sentence boundary, so only the current
       clause is considered;
    2. rejects the match if :data:`CONDITIONAL_GUARD_RE` finds a subjunctive or
       future marker there ("if", "may", "would", "could", "in the event",
       "will", "intends to", "proposed", "contemplated", ...);
    3. **unless** :data:`PAST_COMPLETION_OVERRIDE_RE` also fires in that window
       -- genuine completion sentences frequently open with a temporal clause
       that reads as conditional ("Upon completion of the conversion, which
       occurred on July 14, 2021, ...").

    A second, independent guard sits alongside the tense guard:
    :func:`_describes_entry_into_mhc_form` rejects a match whose sentence
    describes the conversion as being INTO mutual holding company form --
    that is always a FIRST step (a second step is defined by the MHC ceasing
    to exist), so no amount of past-tense/dated language changes the
    direction. "The Company completed its conversion in 2005 into the mutual
    holding company structure" is a real, dated completion sentence, but of
    the wrong conversion.

    Two-tier pattern set on top of that: :data:`COMPLETED_SECOND_STEP_PATTERNS`
    are decisive on their own, while :data:`CORROBORATED_SECOND_STEP_PATTERNS`
    additionally require a past-tense cue from
    :data:`SECOND_STEP_COMPLETION_CUE_RE` within
    :data:`CORROBORATION_WINDOW_CHARS`.
    """
    normalized = normalize_text(text)
    if not normalized:
        return SecondStepFinding(False, "")

    for name, rx in COMPLETED_SECOND_STEP_PATTERNS:
        for m in rx.finditer(normalized):
            if _is_conditional(normalized, m.start(), m.end()):
                logger.debug("second-step pattern %s suppressed by conditional guard", name)
                continue
            if _describes_entry_into_mhc_form(normalized, m.start(), m.end()):
                logger.debug("second-step pattern %s suppressed: describes entry INTO mhc form", name)
                continue
            phrase = normalized[m.start() : m.end()][:200]
            logger.debug("completed second step via %s: %r", name, phrase)
            return SecondStepFinding(True, f"{name}: {phrase}")

    for name, rx in CORROBORATED_SECOND_STEP_PATTERNS:
        for m in rx.finditer(normalized):
            if _is_conditional(normalized, m.start(), m.end()):
                logger.debug("second-step pattern %s suppressed by conditional guard", name)
                continue
            if _describes_entry_into_mhc_form(normalized, m.start(), m.end()):
                logger.debug("second-step pattern %s suppressed: describes entry INTO mhc form", name)
                continue
            lo = max(0, m.start() - CORROBORATION_WINDOW_CHARS)
            hi = min(len(normalized), m.end() + CORROBORATION_WINDOW_CHARS)
            cue = SECOND_STEP_COMPLETION_CUE_RE.search(normalized[lo:hi])
            if not cue:
                logger.debug("second-step pattern %s lacked a past-tense cue", name)
                continue
            phrase = normalized[m.start() : m.end()][:200]
            logger.debug("completed second step via %s (+cue %r)", name, cue.group(0))
            return SecondStepFinding(True, f"{name}: {phrase} [cue: {cue.group(0)}]")

    return SecondStepFinding(False, "")


# --------------------------------------------------------------------------- #
# NEGATIVE FILTER 2 -- standard conversion (design.md 6, 11)
# --------------------------------------------------------------------------- #

#: design.md 11: NSTS, CLST, TCBS and PBBK are standard conversions -- the mutual
#: sold 100% of its stock at once and no MHC tier ever existed. Their 10-Ks read
#: like a first-step 10-K to a naive matcher because they also describe a
#: "mutual-to-stock conversion".
STANDARD_CONVERSION_PATTERNS: list[tuple[str, Pattern[str]]] = [
    (
        # "the Bank converted from the mutual to the stock form of organization",
        # and CLST's "the conversion of St. Landry Homestead from the mutual to
        # the stock form of organization" -- an entity name interposed between
        # "conversion of" and "from the mutual". The interposed name is bounded
        # (<= 60 chars, non-greedy) so this cannot bridge a sentence break and
        # start matching across unrelated text the way an unbounded ``.*`` would
        # -- the exact false-positive shape bug 1 (forward-looking second-step
        # language) guards against.
        "converted_mutual_to_stock_form",
        _c(
            # NOTE: "convert" is not a string-prefix of "conversion" (convers-ion
            # vs convert), so the verb and the noun must be separate alternatives
            # rather than convert(?:ed|ing|sion)? -- that form silently never
            # matched "conversion" at all.
            r"\b(?:convert(?:ed|ing)?|conversion)\s+(?:of\s+[\w\s,\.'&-]{0,60}?\s+)?"
            r"from\s+(?:the\s+|a\s+)?mutual\s+"
            r"(?:savings\s+bank\s+|holding\s+company\s+)?to\s+(?:the\s+|a\s+)?"
            r"(?:fully\s+)?stock\s+form"
        ),
    ),
    (
        # "completed its mutual-to-stock conversion and related stock offering"
        # (with no MHC anywhere in the document)
        "mutual_to_stock_conversion",
        _c(r"\bmutual[-\s]to[-\s]stock\s+conversion\b|\bstandard\s+(?:full\s+)?conversion\b"),
    ),
    (
        # "sold 100% of the Bank's common stock to the public in the offering"
        "sold_100_percent",
        _c(r"\b(?:sold|issued|offered)\s+100\s*%\s+of\b[^.]{0,80}?\b(?:common\s+stock|shares)\b"),
    ),
]


def looks_like_standard_conversion(text: str) -> bool:
    """True when the filing describes a standard (one-step) conversion.

    design.md 11 lists NSTS, CLST, TCBS and PBBK as must-not-appear entities:
    they went straight from mutual to 100% public, so no MHC tier ever existed.
    Used by main.py to write a meaningful ``exclusion_reason`` on the audit sheet
    rather than a bare "failed classification".

    Requires BOTH conversion-from-mutual language AND the absence of any MHC
    tier: no ``"<Name>, MHC"`` entity token and no present-tense MHC ownership
    sentence. A second-step filer would satisfy the first condition too, which is
    why the second is not optional.
    """
    normalized = normalize_text(text)
    if not normalized:
        return False

    hit = next((name for name, rx in STANDARD_CONVERSION_PATTERNS if rx.search(normalized)), None)
    if hit is None:
        return False

    if _MHC_SUFFIX_RE.search(normalized):
        logger.debug("standard-conversion candidate rejected: '<Name>, MHC' token present")
        return False
    for name, rx in STRONG_MHC_PATTERNS:
        if name == "mhc_is_non_stock_company":
            continue  # generic regulatory boilerplate, not an MHC tier
        if _unguarded_matches(rx, normalized):
            logger.debug("standard-conversion candidate rejected: strong MHC pattern %s present", name)
            return False

    logger.debug("standard conversion detected via %s", hit)
    return True


# --------------------------------------------------------------------------- #
# Stage 4 entry point
# --------------------------------------------------------------------------- #


def classify(
    *,
    tenk_text: str | None,
    tenk_url: str = "",
    def14a_html: str | None,
    def14a_url: str = "",
    ownership_filings: list[dict] | None,
    company_name: str = "",
    bank_name: str = "",
) -> ClassifyResult:
    """Stage 4 (design.md 6). Run all three checks; two must agree.

    Parameters are all pre-fetched payloads -- no network access happens here.

    ``company_name`` and ``bank_name`` are accepted for logging and note context
    only. design.md 6: "Do not classify on entity name alone. That is the single
    largest source of false positives." Neither value is consulted by any of the
    three checks.

    ``mhc_ownership_pct`` on the result is a FRACTION (``0.634``), normalized via
    :func:`models.to_fraction`, and is populated whenever Check B found a number
    -- even when that number failed the >50% bar.
    """
    label = company_name or bank_name or "<unnamed>"

    a = check_tenk_boilerplate(tenk_text)
    b = extract_mhc_ownership_from_def14a(def14a_html)
    c = check_ownership_filings(ownership_filings)

    checks: list[str] = []
    evidence_urls: dict[str, str] = {}
    if a.passed:
        checks.append("A")
        if tenk_url:
            evidence_urls["A"] = tenk_url
    if b.passed:
        checks.append("B")
        if def14a_url:
            evidence_urls["B"] = def14a_url
    if c.passed:
        checks.append("C")
        if c.source_url:
            evidence_urls["C"] = c.source_url

    n = len(checks)
    confidence = Confidence.HIGH if n >= 3 else Confidence.MEDIUM if n == 2 else Confidence.LOW
    is_mhc = n >= 2

    # Check B's holder name comes straight out of the ownership table and is the
    # cleanest source; Check A's is a fallback scraped from running prose.
    mhc_name = b.holder_name or a.mhc_name or ""

    notes = "; ".join(
        [
            a.notes,
            b.notes,
            c.notes,
            f"checks_passed={','.join(checks) or 'none'} -> is_mhc={is_mhc} ({confidence.value})",
        ]
    )

    logger.info(
        "classify %s: checks=%s is_mhc=%s pct=%s mhc_name=%r",
        label,
        ",".join(checks) or "none",
        is_mhc,
        b.mhc_ownership_pct,
        mhc_name,
    )

    return ClassifyResult(
        is_mhc=is_mhc,
        checks_passed=",".join(checks),
        confidence=confidence,
        mhc_ownership_pct=b.mhc_ownership_pct,
        mhc_name=mhc_name,
        first_step_year=a.first_step_year,
        evidence_urls=evidence_urls,
        notes=notes,
    )
