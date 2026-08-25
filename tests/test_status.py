"""status.py -- Stage 5, the second-step state machine (design.md 7).

    MHC_ACTIVE -> ANNOUNCED -> IN_OFFERING -> CONVERTED

Two of the tests here encode facts that contradict design.md 7 as written, and
both were confirmed against live filings:

* a successor's first 10-Q does NOT mean CONVERTED (Columbia, CIK 2115119);
* forward-looking completion language must not read as completion (Lake Shore's
  two 8-Ks, ten days apart).
"""

from __future__ import annotations

from datetime import date

import pytest

from models import Status
from status import (
    SUCCESSOR_CIK_FLOOR,
    SUCCESSOR_CIK_MIN_GAP,
    determine_status,
    find_successor,
    looks_like_shell_registrant,
    name_cores,
    normalize_name,
    successor_name_patterns,
)

from conftest import read_fixture

RBKB_PLAN_8K = read_fixture("eightk_rbkb_plan_of_conversion_2026-02-10.txt")
LSBK_COMPLETION_8K = read_fixture("eightk_lsbk_completion_2025-07-18.txt")
LSBK_EXPECTED_8K = read_fixture("eightk_lsbk_expected_to_close_2025-07-08.txt")
LSBK_SUCCESSOR_S1 = read_fixture("s1_lsbk_successor_cover_excerpt.txt")
CLBK_SHELL_10Q = read_fixture("tenq_clbk_successor_shell_excerpt.txt")
GCBC_10K = read_fixture("tenk_gcbc_mhc_excerpt.txt")
MGYR_10K = read_fixture("tenk_mgyr_second_step_completed_excerpt.txt")

#: The real explanatory-note sentence from Columbia Financial, Inc./MD/'s 10-Q
#: filed 2026-06-09 (CIK 2115119), quoted verbatim. design.md 7's naive "first
#: 10-Q under the new registrant means CONVERTED" rule is wrong, and this
#: sentence is the proof.
COLUMBIA_SHELL_SENTENCE = (
    "As of March 31, 2026, the conversion had not been completed, and, as of that "
    "date, the Company had no assets or liabilities and had not conducted any "
    "business other than that of an organizational nature."
)


def _rhinebeck(**overrides):
    kwargs = dict(
        eightk_filings=[],
        s1_filings=[],
        company_cik="1751783",
        company_name="Rhinebeck Bancorp, Inc.",
        bank_name="Rhinebeck Bank",
        mhc_name="Rhinebeck Bancorp, MHC",
        successor_candidates=None,
        tenk_text=None,
    )
    kwargs.update(overrides)
    return determine_status(**kwargs)


def _lake_shore(**overrides):
    kwargs = dict(
        eightk_filings=[],
        s1_filings=[],
        company_cik="1341318",
        company_name="Lake Shore Bancorp, Inc.",
        bank_name="Lake Shore Savings Bank",
        mhc_name="Lake Shore, MHC",
        successor_candidates=None,
        tenk_text=None,
    )
    kwargs.update(overrides)
    return determine_status(**kwargs)


# --------------------------------------------------------------------------- #
# The state machine, transition by transition
# --------------------------------------------------------------------------- #


def test_no_evidence_defaults_to_mhc_active():
    """The safe answer: a false CONVERTED silently deletes a real universe member."""
    result = _rhinebeck()
    assert result.status is Status.MHC_ACTIVE
    assert result.status_date is None
    assert result.status_source_url == ""


def test_routine_8ks_do_not_move_the_machine():
    result = _rhinebeck(
        eightk_filings=[
            {"date": "2026-01-29", "items": "2.02,9.01", "url": "u",
             "text": "The Company announced its unaudited results for the quarter."}
        ]
    )
    assert result.status is Status.MHC_ACTIVE


def test_mhc_active_to_announced_via_plan_of_conversion_in_the_8k_body():
    """design.md 7's ANNOUNCED trigger, on Rhinebeck's real 8-K of 2026-02-10.

    Note the item list is 8.01 here; the phrase is what fires, not the item.
    """
    result = _rhinebeck(
        eightk_filings=[
            {"date": "2026-02-10", "items": "8.01,9.01",
             "url": "https://example.invalid/rbkb-8k", "text": RBKB_PLAN_8K}
        ]
    )
    assert result.status is Status.ANNOUNCED
    assert result.status_date == date(2026, 2, 10)
    assert result.status_source_url == "https://example.invalid/rbkb-8k"


def test_announced_also_fires_from_an_exhibit_title_alone():
    """EDGAR's index sometimes records only "EXHIBIT 2.1" as the description, so
    the module must accept the human title when it is available."""
    result = _rhinebeck(
        eightk_filings=[
            {"date": "2026-02-10", "items": "8.01", "url": "u",
             "exhibit_titles": ["Plan of Conversion and Reorganization"], "text": None}
        ]
    )
    assert result.status is Status.ANNOUNCED


def test_announced_is_not_restricted_to_item_8_01():
    """design.md 7 keys ANNOUNCED on Item 8.01, but Columbia's plan-adoption 8-K
    of 2026-02-02 is Item 1.01/7.01. Requiring 8.01 would miss a design.md 11
    case outright."""
    result = determine_status(
        eightk_filings=[
            {"date": "2026-02-02", "items": "1.01,7.01,9.01", "url": "u",
             "text": "The Boards of Directors adopted a Plan of Conversion and "
                     "Reorganization (the 'Plan')."}
        ],
        s1_filings=[],
        company_cik="1723596",
        company_name="Columbia Financial, Inc.",
        bank_name="Columbia Bank",
        mhc_name="Columbia Bank MHC",
    )
    assert result.status is Status.ANNOUNCED


def test_announced_to_in_offering_via_a_second_step_prospectus():
    result = _lake_shore(
        s1_filings=[
            {"form": "S-1", "date": "2025-03-14", "cik": "2059653",
             "url": "https://example.invalid/lsbk-s1", "text": LSBK_SUCCESSOR_S1}
        ]
    )
    assert result.status is Status.IN_OFFERING
    assert result.status_date == date(2025, 3, 14)
    assert result.status_source_url == "https://example.invalid/lsbk-s1"


def test_in_offering_to_converted_via_the_completion_8k():
    result = _lake_shore(
        eightk_filings=[
            {"date": "2025-07-18", "items": "8.01,9.01",
             "url": "https://example.invalid/lsbk-close", "text": LSBK_COMPLETION_8K}
        ]
    )
    assert result.status is Status.CONVERTED
    assert result.status_date == date(2025, 7, 18)


def test_a_later_ranked_signal_wins_over_an_earlier_one():
    """The machine is monotonic: an incumbent keeps filing routine Item 8.01
    8-Ks while its offering is live, and those must not demote IN_OFFERING back
    to ANNOUNCED. Order the inputs adversarially -- announcement LAST."""
    completion = {"date": "2025-07-18", "items": "8.01", "url": "u_done",
                  "text": LSBK_COMPLETION_8K}
    announcement = {"date": "2026-01-05", "items": "8.01", "url": "u_ann",
                    "text": "The board adopted a Plan of Conversion and Reorganization."}
    result = _lake_shore(eightk_filings=[completion, announcement])
    assert result.status is Status.CONVERTED
    # design.md 10.1: status_date is the date of the *triggering* filing.
    assert result.status_date == date(2025, 7, 18)
    assert result.status_source_url == "u_done"


def test_announced_does_not_beat_in_offering_even_when_it_is_newer():
    s1 = {"form": "S-1", "date": "2026-03-13", "cik": "1751783", "url": "u_s1",
          "text": LSBK_SUCCESSOR_S1}
    later_announcement = {"date": "2026-06-01", "items": "8.01", "url": "u_ann",
                          "text": "Plan of Conversion and Reorganization was discussed."}
    result = _rhinebeck(eightk_filings=[later_announcement], s1_filings=[s1])
    assert result.status is Status.IN_OFFERING


def test_every_non_mhc_active_status_carries_a_date_and_a_url():
    """design.md 7: "Populate status_date and status_source_url for every
    non-MHC_ACTIVE row"."""
    for result in (
        _rhinebeck(eightk_filings=[{"date": "2026-02-10", "items": "8.01",
                                    "url": "u_ann", "text": RBKB_PLAN_8K}]),
        _lake_shore(s1_filings=[{"form": "S-1", "date": "2025-03-14", "cik": "2059653",
                                 "url": "u_s1", "text": LSBK_SUCCESSOR_S1}]),
        _lake_shore(eightk_filings=[{"date": "2025-07-18", "items": "8.01",
                                     "url": "u_done", "text": LSBK_COMPLETION_8K}]),
    ):
        assert result.status is not Status.MHC_ACTIVE
        assert result.status_date is not None
        assert result.status_source_url


def test_the_10k_negative_filter_reaches_converted():
    """design.md 11's regression gate, wired into Stage 5: MGYR's FY2025 10-K."""
    result = determine_status(
        eightk_filings=[], s1_filings=[], company_cik="1337068",
        company_name="Magyar Bancorp, Inc.", bank_name="Magyar Bank",
        mhc_name="Magyar Bancorp, MHC", tenk_text=MGYR_10K,
    )
    assert result.status is Status.CONVERTED


def test_a_live_mhc_10k_does_not_reach_converted():
    result = determine_status(
        eightk_filings=[], s1_filings=[], company_cik="1070524",
        company_name="Greene County Bancorp, Inc.", bank_name="The Bank of Greene County",
        mhc_name="Greene County Bancorp, MHC", tenk_text=GCBC_10K,
    )
    assert result.status is Status.MHC_ACTIVE


# --------------------------------------------------------------------------- #
# looks_like_shell_registrant -- the design.md 7 spec defect
# --------------------------------------------------------------------------- #


def test_shell_registrant_detected_on_the_real_columbia_sentence():
    """VERIFIED LIVE. Columbia Financial's successor (CIK 2115119) filed a 10-Q on
    2026-06-09 saying, verbatim, the sentence below. design.md 7's "first 10-Q
    under the new registrant means CONVERTED" rule is WRONG, and this text must
    veto CONVERTED. Nobody gets to re-introduce that rule."""
    matched, pattern = looks_like_shell_registrant(COLUMBIA_SHELL_SENTENCE)
    assert matched is True
    assert pattern == "conversion_not_completed"


def test_shell_registrant_detected_on_the_committed_10q_excerpt():
    matched, pattern = looks_like_shell_registrant(CLBK_SHELL_10Q)
    assert matched is True
    assert pattern


@pytest.mark.parametrize(
    "sentence, expected_pattern",
    [
        ("As of that date, the Company had no assets or liabilities.",
         "no_assets_or_liabilities"),
        ("The Company had not conducted any business other than that of an "
         "organizational nature.", "organizational_nature_only"),
        ("The Company has not yet commenced operations.", "no_financial_statements_yet"),
    ],
)
def test_each_shell_marker_fires_independently(sentence, expected_pattern):
    matched, pattern = looks_like_shell_registrant(sentence)
    assert matched is True
    assert pattern == expected_pattern


def test_shell_registrant_is_false_for_a_real_operating_report():
    """Lake Shore's successor filed a real operating 10-K after its conversion
    closed. Distinguishing that from Columbia's shell is the whole job."""
    operating = (
        "Lake Shore Bancorp, Inc. is a Maryland corporation and the holding company for "
        "Lake Shore Bank. At December 31, 2025, the Company had total assets of $749.7 "
        "million, total deposits of $605.3 million and stockholders' equity of $118.4 "
        "million."
    )
    assert looks_like_shell_registrant(operating) == (False, "")


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_shell_registrant_on_empty_text(empty):
    assert looks_like_shell_registrant(empty) == (False, "")


def test_a_shell_filing_yields_in_offering_and_never_converted():
    """End to end: a shell registrant proves an offering is in flight, not that
    it closed. If this ever returns CONVERTED, CLBK vanishes from the primary
    sheet while its offering is still open -- a design.md 11 failure."""
    result = determine_status(
        eightk_filings=[
            {"date": "2026-06-09", "items": "", "url": "https://example.invalid/clbk-10q",
             "cik": "2115119", "text": CLBK_SHELL_10Q}
        ],
        s1_filings=[], company_cik="1723596", company_name="Columbia Financial, Inc.",
        bank_name="Columbia Bank", mhc_name="Columbia Bank MHC",
    )
    assert result.status is Status.IN_OFFERING
    assert result.status is not Status.CONVERTED
    assert result.status_date == date(2026, 6, 9)


def test_completion_language_inside_a_shell_filing_is_vetoed():
    """The adversarial case: a shell 10-Q whose explanatory note ALSO contains
    genuine, decisive completion language (verified to fire on its own via
    classify.describes_completed_second_step -- see
    test_the_guard_discriminates_rather_than_suppressing_everything's sibling
    assertions for that pattern). The shell marker must still veto it."""
    text = (
        "Columbia Financial, Inc., a Maryland corporation, announced the closing of "
        "the conversion of Columbia Bank MHC from mutual to stock form. "
        + COLUMBIA_SHELL_SENTENCE
    )
    result = determine_status(
        eightk_filings=[{"date": "2026-06-09", "items": "8.01", "url": "u",
                         "cik": "2115119", "text": text}],
        s1_filings=[], company_cik="1723596", company_name="Columbia Financial, Inc.",
        bank_name="Columbia Bank", mhc_name="Columbia Bank MHC",
    )
    assert result.status is not Status.CONVERTED
    assert "shell registrant marker" in result.notes


# --------------------------------------------------------------------------- #
# The forward-looking guard
# --------------------------------------------------------------------------- #


def test_upon_completion_the_company_will_become_is_not_a_completion():
    """Announcement 8-Ks describe the completion in the future tense using almost
    the same words as the completion 8-K itself."""
    forward = (
        "Upon the completion of the Conversion, the Holding Company will succeed to the "
        "rights and obligations of the MHC and will become the stock holding company for "
        "Columbia Bank."
    )
    result = determine_status(
        eightk_filings=[{"date": "2026-02-02", "items": "8.01", "url": "u", "text": forward}],
        s1_filings=[], company_cik="1723596", company_name="Columbia Financial, Inc.",
        bank_name="Columbia Bank", mhc_name="Columbia Bank MHC",
    )
    assert result.status is not Status.CONVERTED


def test_the_guard_discriminates_rather_than_suppressing_everything():
    """The pair that proves the guard is a filter and not an off switch: Lake
    Shore's real 8-Ks of 2025-07-08 ("is expected to close on July 18, 2025")
    and 2025-07-18 ("announce the closing of the conversion")."""
    forward_only = _lake_shore(
        eightk_filings=[{"date": "2025-07-08", "items": "8.01", "url": "u_exp",
                         "text": LSBK_EXPECTED_8K}]
    )
    assert forward_only.status is not Status.CONVERTED

    past_tense = _lake_shore(
        eightk_filings=[{"date": "2025-07-18", "items": "8.01", "url": "u_done",
                         "text": LSBK_COMPLETION_8K}]
    )
    assert past_tense.status is Status.CONVERTED


def test_both_lake_shore_8ks_together_still_resolve_to_converted_on_the_right_date():
    result = _lake_shore(
        eightk_filings=[
            {"date": "2025-07-08", "items": "8.01", "url": "u_exp", "text": LSBK_EXPECTED_8K},
            {"date": "2025-07-18", "items": "8.01", "url": "u_done",
             "text": LSBK_COMPLETION_8K},
        ]
    )
    assert result.status is Status.CONVERTED
    assert result.status_date == date(2025, 7, 18)
    assert result.status_source_url == "u_done"


def test_a_past_tense_completion_with_a_temporal_opener_survives_the_guard():
    text = (
        "Upon completion of the conversion, which occurred on July 14, 2021, the "
        "conversion and offering were completed and 1895 Bancorp of Wisconsin, MHC "
        "ceased to exist."
    )
    result = determine_status(
        eightk_filings=[{"date": "2021-07-14", "items": "8.01", "url": "u", "text": text}],
        s1_filings=[], company_cik="1847360", company_name="1895 Bancorp of Wisconsin, Inc.",
        bank_name="PyraMax Bank, FSB", mhc_name="1895 Bancorp of Wisconsin, MHC",
    )
    assert result.status is Status.CONVERTED


def test_a_first_step_offering_8k_does_not_read_as_a_second_step():
    """WSBK's 8-K of 2025-03-20 announced a community offering in connection with
    a mutual holding company REORGANIZATION -- a first step. Winchester is a
    design.md 11 MHC_ACTIVE case, not an in-flight second step."""
    text = (
        "On March 20, 2025, Winchester Bancorp, Inc. issued a press release announcing "
        "that the Company has commenced a community offering in connection with the "
        "proposed mutual holding company reorganization of Winchester Savings Bank."
    )
    result = determine_status(
        eightk_filings=[{"date": "2025-03-20", "items": "8.01", "url": "u", "text": text}],
        s1_filings=[], company_cik="2047235", company_name="Winchester Bancorp, Inc.",
        bank_name="Winchester Savings Bank", mhc_name="Winchester Bancorp, MHC",
    )
    assert result.status is Status.MHC_ACTIVE
    assert "first-step offering?" in result.notes


# --------------------------------------------------------------------------- #
# find_successor -- the new-CIK pattern (design.md 7)
# --------------------------------------------------------------------------- #

LSBK_SUCCESSOR_CANDIDATE = {
    "cik": "2059653",
    "company_name": "Lake Shore Bancorp, Inc. /MD/",
    "forms": ["S-1", "424B3", "8-K"],
    "s1_text": LSBK_SUCCESSOR_S1,
}
UNRELATED_HIGH_CIK = {
    "cik": "2109988",
    "company_name": "Northpoint Capital Bancorp, Inc.",
    "forms": ["S-1"],
    "s1_text": "Northpoint Capital Bancorp is offering shares in its initial public "
               "offering. The Company has no mutual holding company parent.",
}


def test_find_successor_finds_the_lake_shore_new_cik_registrant():
    """LSBK is the canonical case: second step completed 2025-07-18, SAME ticker,
    brand-new CIK 2059653. Ticker-keyed tracking misses it entirely."""
    found = find_successor(
        "Lake Shore Bancorp, Inc.", "Lake Shore Savings Bank", "Lake Shore, MHC",
        "1341318", [LSBK_SUCCESSOR_CANDIDATE, UNRELATED_HIGH_CIK],
    )
    assert found is not None
    assert found["cik"] == "2059653"
    assert "conversion_from_mhc_to_stock_form" in found["matched_patterns"]
    assert "/MD/" in found["why"] or "MD" in found["why"]


def test_find_successor_rejects_an_unrelated_high_cik_company():
    found = find_successor(
        "Lake Shore Bancorp, Inc.", "Lake Shore Savings Bank", "Lake Shore, MHC",
        "1341318", [UNRELATED_HIGH_CIK],
    )
    assert found is None


def test_find_successor_rejects_a_same_named_company_below_the_cik_floor():
    """Guards against matching the incumbent itself, or a sibling registered at
    the same time as the mid-tier."""
    sibling = dict(LSBK_SUCCESSOR_CANDIDATE, cik="1341319")
    assert sibling["cik"] < str(SUCCESSOR_CIK_FLOOR)
    assert find_successor(
        "Lake Shore Bancorp, Inc.", "Lake Shore Savings Bank", "Lake Shore, MHC",
        "1341318", [sibling],
    ) is None


def test_find_successor_rejects_a_candidate_within_the_minimum_cik_gap():
    incumbent = str(SUCCESSOR_CIK_FLOOR + 10_000)
    too_close = dict(LSBK_SUCCESSOR_CANDIDATE,
                     cik=str(SUCCESSOR_CIK_FLOOR + 10_000 + SUCCESSOR_CIK_MIN_GAP - 1))
    assert find_successor(
        "Lake Shore Bancorp, Inc.", "Lake Shore Savings Bank", "Lake Shore, MHC",
        incumbent, [too_close],
    ) is None


def test_find_successor_rejects_a_first_step_registrant_with_no_conversion_sentence():
    """A first-step S-1 also discusses a second step, hypothetically. Winchester
    Bancorp, Inc./MD/ (CIK 2047235) is a 2025 FIRST-step registrant that carries
    the same /MD/ suffix, so the suffix alone can never decide this."""
    winchester = {
        "cik": "2047235",
        "company_name": "Winchester Bancorp, Inc./MD/",
        "forms": ["S-1"],
        "s1_text": (
            "Possible Conversion of Winchester Bancorp, MHC to Stock Form. In the future, "
            "Winchester Bancorp, MHC may convert from the mutual to stock form of "
            "ownership, in a transaction commonly referred to as a second-step conversion."
        ),
    }
    assert find_successor(
        "Winchester Bancorp, Inc.", "Winchester Savings Bank", "Winchester Bancorp, MHC",
        "2047235", [winchester],
    ) is None


def test_find_successor_returns_none_when_rhinebeck_runs_its_own_second_step():
    """RBKB filed its own second-step S-1 under its EXISTING CIK 1751783, because
    the mid-tier was already a Maryland corporation. ``None`` is correct here,
    not a miss -- IN_OFFERING is reached by the same-CIK route instead."""
    assert find_successor(
        "Rhinebeck Bancorp, Inc.", "Rhinebeck Bank", "Rhinebeck Bancorp, MHC",
        "1751783", [{"cik": "1751783", "company_name": "Rhinebeck Bancorp, Inc.",
                     "forms": ["S-1"], "s1_text": LSBK_SUCCESSOR_S1}],
    ) is None


def test_find_successor_on_empty_or_junk_candidates():
    for candidates in (None, [], ["not a dict"], [{}]):
        assert find_successor("A Bancorp, Inc.", "A Bank", "A, MHC", "1000000",
                              candidates) is None


def test_find_successor_accepts_a_filed_s1_when_no_body_text_was_supplied():
    """Documented fallback: name + CIK gap + an S-1 on file, with the weaker
    basis recorded in ``why``."""
    found = find_successor(
        "Lake Shore Bancorp, Inc.", "Lake Shore Savings Bank", "Lake Shore, MHC",
        "1341318", [dict(LSBK_SUCCESSOR_CANDIDATE, s1_text=None)],
    )
    assert found is not None
    assert "no S-1 text supplied" in found["why"]


def test_a_registered_successor_with_an_offering_on_file_reaches_in_offering():
    result = _lake_shore(successor_candidates=[LSBK_SUCCESSOR_CANDIDATE])
    assert result.status is Status.IN_OFFERING
    assert result.successor_cik == "2059653"


# --------------------------------------------------------------------------- #
# Name helpers (used only for successor matching, never to classify)
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Lake Shore Bancorp, Inc. /MD/", "lake shore bancorp"),
        ("Columbia Financial, Inc./MD/", "columbia financial"),
        ("The Bank of Greene County", "bank of greene county"),
        ("1895 Bancorp of Wisconsin, Inc. /MD/", "1895 bancorp of wisconsin"),
        (None, ""),
        ("", ""),
    ],
)
def test_normalize_name(raw, expected):
    assert normalize_name(raw) == expected


def test_name_cores_reduce_a_bank_and_its_holdco_to_the_same_brand():
    cores = name_cores("Lake Shore Savings Bank", "Lake Shore Bancorp, Inc.", "Lake Shore, MHC")
    assert "lake shore" in cores
    columbia = name_cores("Columbia Bank", "Columbia Financial, Inc.", "Columbia Bank MHC")
    assert "columbia" in columbia


def test_successor_name_patterns_cover_the_design_7_suffixes():
    patterns = successor_name_patterns(
        "Lake Shore Bancorp, Inc.", "Lake Shore Savings Bank", "Lake Shore, MHC"
    )
    assert "lake shore bancorp" in patterns
    assert "lake shore financial" in patterns
    assert all(p == p.lower() for p in patterns)


def test_successor_name_patterns_on_blank_names():
    assert successor_name_patterns("", "", "") == []


# --------------------------------------------------------------------------- #
# Input robustness
# --------------------------------------------------------------------------- #


def test_determine_status_tolerates_junk_filing_records():
    result = determine_status(
        eightk_filings=[None, "nope", {}, {"date": "not-a-date", "text": None}],
        s1_filings=[None, {"form": "S-8", "date": "2026-01-01", "text": LSBK_SUCCESSOR_S1}],
        company_cik="1751783", company_name="Rhinebeck Bancorp, Inc.",
        bank_name="Rhinebeck Bank", mhc_name="Rhinebeck Bancorp, MHC",
    )
    assert result.status is Status.MHC_ACTIVE



# --------------------------------------------------------------------------- #
# Structural completion signals: Form 8-K12B / Form 15 family / Form 25
# (2026-07-27 gap: status.py recognized neither. CLBK is the live case that
# proves it; OFED is the regression that protects against overcorrecting.)
# --------------------------------------------------------------------------- #

CLBK_INCUMBENT_CIK = "1723596"
CLBK_SUCCESSOR_CIK = "2115119"

#: The literal Columbia Form 15-12G signature-block text (paraphrased length,
#: verbatim substance), quoted in the task brief:
#:   "Approximate number of holders of record ...: None", signed "Columbia
#:   Financial, Inc., a Maryland corporation (as successor to Columbia
#:   Financial, Inc., a Delaware corporation)".
CLBK_FORM15_TEXT = (
    "Columbia Financial, Inc., a Maryland corporation (as successor to Columbia "
    "Financial, Inc., a Delaware corporation). Approximate number of holders of "
    "record of the class of securities to which this form relates: None."
)

#: A CLBK-shaped second-step conversion prospectus sentence, matching the
#: decisive SUCCESSOR_S1_PATTERNS entry so find_successor() accepts it.
CLBK_SUCCESSOR_S1_TEXT = (
    "In connection with the conversion of Columbia Bank MHC from the mutual "
    "holding company form of organization to the stock form of organization, "
    "Columbia Financial, Inc., a newly formed Maryland corporation, is offering "
    "shares of common stock to the public."
)


def test_8k12b_from_a_different_cik_is_converted_with_successor_cik_set():
    """The CLBK shape, rule 1: successor CIK 2115119 filed Form 8-K12B on
    2026-07-21, registering securities under Exchange Act 12(b) -- a shell
    registrant never does this. Text is None, proving the rule keys on form +
    CIK, not prose."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": CLBK_SUCCESSOR_CIK, "form": "8-K12B",
             "date": "2026-07-21", "items": "", "url": "https://example.invalid/clbk-8k12b",
             "exhibit_titles": [], "text": None}
        ],
        s1_filings=[], company_cik=CLBK_INCUMBENT_CIK,
        company_name="Columbia Financial, Inc.", bank_name="Columbia Bank",
        mhc_name="Columbia Bank MHC",
    )
    assert result.status is Status.CONVERTED
    assert result.successor_cik == CLBK_SUCCESSOR_CIK
    assert result.status_date == date(2026, 7, 21)
    assert result.status_source_url == "https://example.invalid/clbk-8k12b"


def test_8k12b_from_the_incumbent_itself_is_ignored():
    """An 8-K12B filed by the incumbent's OWN cik is not a successor signal."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": CLBK_INCUMBENT_CIK, "form": "8-K12B",
             "date": "2026-07-21", "items": "", "url": "u", "exhibit_titles": [], "text": None}
        ],
        s1_filings=[], company_cik=CLBK_INCUMBENT_CIK,
        company_name="Columbia Financial, Inc.", bank_name="Columbia Bank",
        mhc_name="Columbia Bank MHC",
    )
    assert result.status is Status.MHC_ACTIVE


def test_incumbent_form_15_12g_plus_successor_reaches_converted():
    """The CLBK shape, rule 2: the incumbent's Form 15-12G, WITH a successor
    identified via find_successor()'s normal name/CIK/S-1 route, reaches
    CONVERTED. The 'holders of record: None' and 'as successor to' language in
    the real filing is extra corroboration on top of that."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": CLBK_INCUMBENT_CIK, "form": "15-12G",
             "date": "2026-07-21", "items": "", "url": "https://example.invalid/clbk-form15",
             "exhibit_titles": [], "text": CLBK_FORM15_TEXT}
        ],
        s1_filings=[], company_cik=CLBK_INCUMBENT_CIK,
        company_name="Columbia Financial, Inc.", bank_name="Columbia Bank",
        mhc_name="Columbia Bank MHC",
        successor_candidates=[
            {"cik": CLBK_SUCCESSOR_CIK, "company_name": "Columbia Financial, Inc./MD/",
             "forms": ["S-1"], "s1_text": CLBK_SUCCESSOR_S1_TEXT}
        ],
    )
    assert result.status is Status.CONVERTED
    assert result.successor_cik == CLBK_SUCCESSOR_CIK
    assert result.status_date == date(2026, 7, 21)
    assert result.status_source_url == "https://example.invalid/clbk-form15"
    assert "holders of record" in result.notes


def test_form_15_and_8k12b_siblings_in_the_same_batch_both_key_off_form_and_cik():
    """The real CLBK shape end to end: BOTH filings land in ``eightk_filings``
    the same day, from two different CIKs, and NEITHER has usable text -- this
    proves the resolution keys on form type and the CIK relationship, not on
    prose, exactly as the task requires."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": CLBK_SUCCESSOR_CIK, "form": "8-K12B",
             "date": "2026-07-21", "items": "", "url": "https://example.invalid/clbk-8k12b",
             "exhibit_titles": [], "text": None},
            {"accession": "a2", "cik": CLBK_INCUMBENT_CIK, "form": "15-12G",
             "date": "2026-07-21", "items": "", "url": "https://example.invalid/clbk-form15",
             "exhibit_titles": [], "text": None},
        ],
        s1_filings=[], company_cik=CLBK_INCUMBENT_CIK,
        company_name="Columbia Financial, Inc.", bank_name="Columbia Bank",
        mhc_name="Columbia Bank MHC",
    )
    assert result.status is Status.CONVERTED
    assert result.successor_cik == CLBK_SUCCESSOR_CIK


def test_form_15_with_no_text_and_no_successor_does_not_convert():
    """A bare Form 15, text=None, no successor identified anywhere -- must NOT
    resolve CONVERTED. (If it did, a going-dark filer with no successor would
    always flip to CONVERTED the moment it filed a Form 15, which is exactly
    the OFED failure mode.)"""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": "1501078", "form": "15-12G",
             "date": "2023-08-10", "items": "", "url": "u", "exhibit_titles": [], "text": None}
        ],
        s1_filings=[], company_cik="1501078",
        company_name="Oconee Federal Financial Corp.", bank_name="Oconee Federal",
        mhc_name="Oconee Federal, MHC",
    )
    assert result.status is not Status.CONVERTED
    assert result.status is Status.MHC_ACTIVE


def test_ofed_shape_form_25_then_form_15_with_no_successor_stays_mhc_active():
    """THE regression that protects a golden-set row (design.md 11): OFED
    (Oconee Federal, CIK 1501078) filed a Form 25 on 2023-07-31 and a Form
    15-12G on 2023-08-10, has NO successor registrant, and is STILL a live MHC
    that must appear in the primary output. Going-dark prose (a real holder
    count, no 'as successor to') must not be mistaken for a second step."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": "1501078", "form": "25",
             "date": "2023-07-31", "items": "", "url": "https://example.invalid/ofed-25",
             "exhibit_titles": [],
             "text": "Oconee Federal Financial Corp. hereby notifies the Commission "
                     "of the withdrawal of its common stock from listing on the "
                     "Nasdaq Global Market."},
            {"accession": "a2", "cik": "1501078", "form": "15-12G",
             "date": "2023-08-10", "items": "", "url": "https://example.invalid/ofed-15",
             "exhibit_titles": [],
             "text": "Oconee Federal Financial Corp. Approximate number of holders "
                     "of record of the class of securities to which this form "
                     "relates: 350. The Company is filing this form to suspend its "
                     "duty to file reports under Section 15(d)."},
        ],
        s1_filings=[], company_cik="1501078",
        company_name="Oconee Federal Financial Corp.", bank_name="Oconee Federal",
        mhc_name="Oconee Federal, MHC",
        successor_candidates=None,
    )
    assert result.status is Status.MHC_ACTIVE
    assert result.status is not Status.CONVERTED
    assert result.successor_cik is None


def test_form_25_alone_is_never_converted_even_with_a_successor_present():
    """Rule 3: Form 25 is a delisting note, never CONVERTED evidence by
    itself -- even when a successor happens to already be known."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": CLBK_INCUMBENT_CIK, "form": "25-NSE",
             "date": "2026-07-01", "items": "", "url": "u", "exhibit_titles": [], "text": None}
        ],
        s1_filings=[], company_cik=CLBK_INCUMBENT_CIK,
        company_name="Columbia Financial, Inc.", bank_name="Columbia Bank",
        mhc_name="Columbia Bank MHC",
        successor_candidates=[
            {"cik": CLBK_SUCCESSOR_CIK, "company_name": "Columbia Financial, Inc./MD/",
             "forms": ["S-1"], "s1_text": CLBK_SUCCESSOR_S1_TEXT}
        ],
    )
    assert result.status is not Status.CONVERTED
    # find_successor() still resolves a successor_cik from the name/S-1 match;
    # the Form 25 itself just isn't what promotes the status.
    assert "delisting only" in result.notes


def test_8k12b_still_runs_the_shell_registrant_veto_when_text_is_present():
    """GUARD from the task brief: an 8-K12B is decisive, but where text IS
    available it still has to clear looks_like_shell_registrant()."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": CLBK_SUCCESSOR_CIK, "form": "8-K12B",
             "date": "2026-07-21", "items": "", "url": "u", "exhibit_titles": [],
             "text": "The Company had no assets or liabilities and had not "
                     "conducted any business other than that of an organizational "
                     "nature."}
        ],
        s1_filings=[], company_cik=CLBK_INCUMBENT_CIK,
        company_name="Columbia Financial, Inc.", bank_name="Columbia Bank",
        mhc_name="Columbia Bank MHC",
    )
    assert result.status is not Status.CONVERTED
    assert result.status is Status.IN_OFFERING


def test_form_15_family_covers_all_three_spellings():
    """15-12G, 15-12B and 15F-12G must all be recognized as the deregistration
    family, not just 15-12G."""
    for form in ("15-12G", "15-12B", "15F-12G"):
        result = determine_status(
            eightk_filings=[
                {"accession": "a1", "cik": CLBK_INCUMBENT_CIK, "form": form,
                 "date": "2026-07-21", "items": "", "url": "u", "exhibit_titles": [],
                 "text": CLBK_FORM15_TEXT}
            ],
            s1_filings=[], company_cik=CLBK_INCUMBENT_CIK,
            company_name="Columbia Financial, Inc.", bank_name="Columbia Bank",
            mhc_name="Columbia Bank MHC",
        )
        assert result.status is Status.CONVERTED, f"form {form} did not convert"


def test_structural_forms_do_not_leak_into_the_prose_passes():
    """A Form 15-12G's text says nothing that should ever fire
    PLAN_OF_CONVERSION_RE / OFFERING_COMMENCED_PATTERNS -- confirms the form is
    routed to the structural pass and skipped by the prose passes."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": "1501078", "form": "15-12G",
             "date": "2023-08-10", "items": "", "url": "u", "exhibit_titles": [],
             "text": "Approximate number of holders of record: 350."}
        ],
        s1_filings=[], company_cik="1501078",
        company_name="Oconee Federal Financial Corp.", bank_name="Oconee Federal",
        mhc_name="Oconee Federal, MHC",
    )
    assert result.status is Status.MHC_ACTIVE



# --------------------------------------------------------------------------- #
# PBFS regression: a CHARTER conversion is not a second-step conversion
# (2026-07-28 fix). status.py used to carry its OWN parallel copy of
# second-step completion prose (COMPLETION_PATTERNS), which drifted from
# classify.describes_completed_second_step() -- the latter was independently
# hardened against exactly this false-positive class, but status.py's copy
# never received that hardening and wrongly resolved PBFS to CONVERTED,
# deleting a required design.md 11 golden-set row (Pioneer Bancorp, ~57% MHC
# stake, live) from the primary output. The fix routes status.py's
# prose-based completion detection through classify.py's single, hardened
# implementation instead of maintaining a second one (see _prose_completion()
# and its section docstring in status.py).
# --------------------------------------------------------------------------- #

#: Verbatim from Pioneer Bancorp's real 8-K (CIK 1769663, filed 2024-04-01):
#: https://www.sec.gov/Archives/edgar/data/1769663/000094337424000119/form8k_040124.htm
PBFS_CHARTER_CONVERSION_8K = (
    "On April 1, 2024, Pioneer Bank (the “Bank”), the wholly owned subsidiary of "
    "Pioneer Bancorp, Inc., completed its conversion to a national bank following approval "
    "of the conversion by the Office of the Comptroller of the Currency (the “OCC”), "
    "the regulator of national banks."
)


def test_pbfs_charter_conversion_8k_does_not_trigger_converted():
    """A bank changing charter (state -> national, or federal savings bank ->
    NY commercial bank per design.md 13's LSBK example) is NOT a second-step
    conversion by itself. PBFS is a required design.md 11 MHC_ACTIVE row (~57%
    MHC stake) and must never be dropped to the Audit sheet over this 8-K."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": "1769663", "form": "8-K", "date": "2024-04-01",
             "items": "8.01", "url": "https://www.sec.gov/Archives/edgar/data/1769663/"
                                       "000094337424000119/form8k_040124.htm",
             "exhibit_titles": [], "text": PBFS_CHARTER_CONVERSION_8K}
        ],
        s1_filings=[], company_cik="1769663", company_name="Pioneer Bancorp, Inc.",
        bank_name="Pioneer Bank", mhc_name="Pioneer Bancorp, MHC",
    )
    assert result.status is not Status.CONVERTED
    assert result.status is Status.MHC_ACTIVE


def test_clbk_structural_8k12b_path_still_converts_with_text_none():
    """Regression guard for the fix above: routing prose completion detection
    through classify.py must not disturb the structural Form 8-K12B path
    (which never looks at prose at all). Every filing's text is None here."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": CLBK_SUCCESSOR_CIK, "form": "8-K12B",
             "date": "2026-07-21", "items": "", "url": "u", "exhibit_titles": [], "text": None}
        ],
        s1_filings=[], company_cik=CLBK_INCUMBENT_CIK,
        company_name="Columbia Financial, Inc.", bank_name="Columbia Bank",
        mhc_name="Columbia Bank MHC",
    )
    assert result.status is Status.CONVERTED
    assert result.successor_cik == CLBK_SUCCESSOR_CIK


def test_ofed_shape_still_survives_after_the_prose_routing_change():
    """Regression guard for the fix above: OFED's going-dark shape must still
    NOT resolve CONVERTED now that completion prose is routed through
    classify.py."""
    result = determine_status(
        eightk_filings=[
            {"accession": "a1", "cik": "1501078", "form": "25", "date": "2023-07-31",
             "items": "", "url": "u1", "exhibit_titles": [],
             "text": "Oconee Federal Financial Corp. hereby notifies the Commission of the "
                     "withdrawal of its common stock from listing on the Nasdaq Global Market."},
            {"accession": "a2", "cik": "1501078", "form": "15-12G", "date": "2023-08-10",
             "items": "", "url": "u2", "exhibit_titles": [],
             "text": "Approximate number of holders of record of the class of securities to "
                     "which this form relates: 350."},
        ],
        s1_filings=[], company_cik="1501078", company_name="Oconee Federal Financial Corp.",
        bank_name="Oconee Federal", mhc_name="Oconee Federal, MHC",
    )
    assert result.status is Status.MHC_ACTIVE
    assert result.status is not Status.CONVERTED


def test_s4_and_s8_are_never_offering_documents():
    """S-4 is a merger registration and S-8 is a benefit plan; neither is a
    conversion offering."""
    result = _rhinebeck(
        eightk_filings=[{"date": "2026-02-10", "items": "8.01", "url": "u",
                         "text": RBKB_PLAN_8K}],
        s1_filings=[{"form": "S-4", "date": "2026-03-06", "cik": "1751783",
                     "url": "u_s4", "text": "merger registration"}],
    )
    assert result.status is Status.ANNOUNCED
