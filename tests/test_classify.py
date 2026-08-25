"""classify.py -- Stage 4, the MHC / not-MHC determination (design.md 6).

The core of the project, so it is tested hardest. Every fixture under
``tests/fixtures/`` is a trimmed excerpt of a real EDGAR filing (see
``tests/fixtures/README.md``): design.md 6's whole premise is that the
boilerplate is stable across filers because the same few law firms draft it, so
invented text would test the wrong thing.

Sections, in order:

1. the two-of-three rule and the ``checks_passed`` string;
2. the ``SecondStepFinding.__bool__`` regression;
3. the MGYR "owns 100% of the outstanding shares" false-positive regression;
4. the "Columbia Bank MHC <address>" holder-name regression;
5. Check B against a real beneficial-ownership table;
6. standard-conversion detection;
7. "do not classify on entity name".
"""

from __future__ import annotations

import pytest

from classify import (
    CheckAResult,
    SecondStepFinding,
    check_ownership_filings,
    check_tenk_boilerplate,
    classify,
    describes_completed_second_step,
    extract_first_step_year,
    extract_mhc_name,
    extract_mhc_ownership_from_def14a,
    looks_like_standard_conversion,
    normalize_text,
)
from models import Confidence

from conftest import read_fixture

GCBC_10K = read_fixture("tenk_gcbc_mhc_excerpt.txt")
MGYR_10K = read_fixture("tenk_mgyr_second_step_completed_excerpt.txt")
NSTS_10K = read_fixture("tenk_nsts_standard_conversion_excerpt.txt")
CLST_10K = read_fixture("tenk_clst_standard_conversion_excerpt.txt")
GCBC_DEF14A = read_fixture("def14a_gcbc_ownership_table.html")
CLBK_DEF14A = read_fixture("def14a_clbk_ownership_table.html")
RBKB_8K = read_fixture("eightk_rbkb_plan_of_conversion_2026-02-10.txt")
LSBK_COMPLETION_8K = read_fixture("eightk_lsbk_completion_2025-07-18.txt")
LSBK_EXPECTED_8K = read_fixture("eightk_lsbk_expected_to_close_2025-07-08.txt")

MHC_FORM_3 = [
    {
        "form": "3",
        "reporting_owner_name": "Greene County Bancorp, MHC",
        "url": "https://www.sec.gov/Archives/edgar/data/1070524/form3.xml",
        "date": "2024-01-02",
    }
]
INSIDER_FORM_4 = [
    {"form": "4", "reporting_owner_name": "Smith John Q", "url": "u", "date": "2024-01-02"}
]


# --------------------------------------------------------------------------- #
# 1. Two of three must agree (design.md 6)
# --------------------------------------------------------------------------- #


def test_check_a_alone_is_not_enough_and_scores_low():
    """design.md 6: "Require at least two to agree before marking IS_MHC = True"."""
    result = classify(
        tenk_text=GCBC_10K,
        tenk_url="https://example.invalid/10k",
        def14a_html=None,
        def14a_url="",
        ownership_filings=None,
        company_name="Greene County Bancorp, Inc.",
        bank_name="The Bank of Greene County",
    )
    assert result.checks_passed == "A"
    assert result.is_mhc is False
    assert result.confidence is Confidence.LOW


def test_check_b_alone_is_not_enough():
    result = classify(
        tenk_text=None,
        def14a_html=GCBC_DEF14A,
        def14a_url="https://example.invalid/def14a",
        ownership_filings=None,
    )
    assert result.checks_passed == "B"
    assert result.is_mhc is False
    assert result.confidence is Confidence.LOW


def test_check_c_alone_is_not_enough():
    result = classify(tenk_text=None, def14a_html=None, ownership_filings=MHC_FORM_3)
    assert result.checks_passed == "C"
    assert result.is_mhc is False
    assert result.confidence is Confidence.LOW


def test_no_check_passing_yields_empty_checks_passed():
    result = classify(tenk_text="", def14a_html="", ownership_filings=[])
    assert result.checks_passed == ""
    assert result.is_mhc is False
    assert result.confidence is Confidence.LOW


def test_a_plus_b_is_mhc_medium_and_checks_passed_is_the_string_A_B():
    result = classify(
        tenk_text=GCBC_10K,
        tenk_url="https://example.invalid/10k",
        def14a_html=GCBC_DEF14A,
        def14a_url="https://example.invalid/def14a",
        ownership_filings=INSIDER_FORM_4,  # C must NOT fire on an insider name
    )
    assert result.is_mhc is True
    assert result.checks_passed == "A,B"
    assert result.confidence is Confidence.MEDIUM
    assert result.evidence_urls == {
        "A": "https://example.invalid/10k",
        "B": "https://example.invalid/def14a",
    }


def test_a_plus_c_is_mhc_medium():
    result = classify(tenk_text=GCBC_10K, def14a_html=None, ownership_filings=MHC_FORM_3)
    assert result.is_mhc is True
    assert result.checks_passed == "A,C"
    assert result.confidence is Confidence.MEDIUM


def test_b_plus_c_is_mhc_medium():
    result = classify(tenk_text=None, def14a_html=GCBC_DEF14A, ownership_filings=MHC_FORM_3)
    assert result.is_mhc is True
    assert result.checks_passed == "B,C"
    assert result.confidence is Confidence.MEDIUM


def test_all_three_checks_is_high_confidence():
    result = classify(
        tenk_text=GCBC_10K,
        tenk_url="https://example.invalid/10k",
        def14a_html=GCBC_DEF14A,
        def14a_url="https://example.invalid/def14a",
        ownership_filings=MHC_FORM_3,
        company_name="Greene County Bancorp, Inc.",
    )
    assert result.is_mhc is True
    assert result.checks_passed == "A,B,C"
    assert result.confidence is Confidence.HIGH
    assert set(result.evidence_urls) == {"A", "B", "C"}


def test_checks_passed_is_comma_joined_in_A_B_C_order_never_a_set():
    """The output column is a plain string ``"A,B"`` (design.md 10.1)."""
    result = classify(tenk_text=GCBC_10K, def14a_html=GCBC_DEF14A, ownership_filings=MHC_FORM_3)
    assert isinstance(result.checks_passed, str)
    assert result.checks_passed == "A,B,C"
    assert ", " not in result.checks_passed  # no spaces: it goes straight into a CSV cell


def test_classify_carries_the_ownership_fraction_and_the_mhc_name_through():
    result = classify(tenk_text=GCBC_10K, def14a_html=GCBC_DEF14A, ownership_filings=MHC_FORM_3)
    assert result.mhc_ownership_pct == pytest.approx(0.541)
    assert result.mhc_name == "Greene County Bancorp, MHC"
    assert result.first_step_year == 1998


# --------------------------------------------------------------------------- #
# 2. THE TRUTHINESS FOOTGUN (regression)
# --------------------------------------------------------------------------- #


def test_second_step_finding_is_falsy_when_nothing_matched():
    """REGRESSION. A previous version returned a plain tuple, and ``(False, "")``
    is a non-empty tuple -- therefore truthy. ``if describes_completed_second_step(text):``
    was then ALWAYS true, which silently disabled the entire design.md 11
    exclusion gate and would have dropped every real universe member from the
    primary sheet while admitting BCOW / FSEA / LSBK / MGYR.
    """
    finding = describes_completed_second_step(GCBC_10K)
    assert isinstance(finding, SecondStepFinding)
    assert finding.matched is False
    assert finding.phrase == ""
    assert bool(finding) is False
    assert not finding

    # Also on the trivial inputs, where the naive tuple bug is most visible.
    for empty in ("", "   ", "no conversion language whatsoever"):
        assert bool(describes_completed_second_step(empty)) is False


def test_second_step_finding_is_truthy_when_something_matched():
    finding = describes_completed_second_step(MGYR_10K)
    assert bool(finding) is True
    assert finding.matched is True
    assert finding.phrase


def test_second_step_finding_still_unpacks_as_a_two_tuple():
    """The historical calling convention must keep working."""
    matched, phrase = describes_completed_second_step(GCBC_10K)
    assert matched is False and phrase == ""
    matched, phrase = describes_completed_second_step(MGYR_10K)
    assert matched is True and phrase


def test_second_step_gate_used_in_an_if_statement_behaves():
    """The exact shape the caller uses. If ``__bool__`` regresses, this flips."""
    assert not describes_completed_second_step(GCBC_10K)
    assert describes_completed_second_step(LSBK_COMPLETION_8K)


# --------------------------------------------------------------------------- #
# 3. MGYR regression: "owns 100% of the outstanding shares" of the BANK
# --------------------------------------------------------------------------- #


def test_check_a_does_not_fire_on_a_holding_company_owning_its_own_bank():
    """REGRESSION (MGYR, design.md 11).

    Magyar Bancorp completed its second step in 2021, yet its FY2025 10-K opens
    with

        "Magyar Bancorp, Inc. (the "Company") is a Delaware-chartered
         corporation which owns 100% of the outstanding shares of common stock
         of Magyar Bank (the "Bank")."

    -- the *mid-tier* owning its *bank*, which EVERY bank holding company says
    and which has nothing to do with an MHC tier. Combined with the weak
    "<Name>, MHC" token surviving in the residual liquidation-account
    boilerplate, an unanchored ownership corroborator made Check A pass. All
    ownership corroborators must be MHC-anchored.
    """
    result = check_tenk_boilerplate(MGYR_10K)
    assert isinstance(result, CheckAResult)
    assert result.passed is False, result.notes
    # The weak name token IS present -- that is the whole trap.
    assert result.weak_matched is True
    # ...and nothing corroborates it, because no MHC-anchored ownership
    # sentence exists in the document.
    assert result.corroborators == [], result.notes
    assert result.strong_matches == [], result.notes


def test_mgyr_text_alone_never_reaches_is_mhc():
    result = classify(tenk_text=MGYR_10K, def14a_html=None, ownership_filings=None)
    assert result.is_mhc is False
    assert "A" not in result.checks_passed


def test_mgyr_is_caught_by_the_completed_second_step_gate():
    """design.md 11: MGYR must land on the audit sheet with an exclusion reason."""
    finding = describes_completed_second_step(MGYR_10K)
    assert bool(finding) is True
    assert "mhc" in finding.phrase.lower()


def test_the_bare_owns_100_percent_sentence_in_isolation_does_not_pass_check_a():
    """The minimal form of the trap, so the anchoring cannot be relaxed silently."""
    sentence = (
        "Magyar Bancorp, Inc. (the “Company”) is a Delaware-chartered corporation "
        "which owns 100% of the outstanding shares of common stock of Magyar Bank "
        "(the “Bank”). At September 30, 2025, Magyar Bancorp, Inc. had consolidated "
        "assets of $997.7 million."
    )
    assert check_tenk_boilerplate(sentence).passed is False


def test_a_live_mhc_ownership_sentence_still_passes_check_a():
    """The discriminating counterpart: the same verb, but MHC-anchored.

    GCBC FY2025 10-K. If the anchoring fix over-corrected, this would go dark
    and the whole universe would vanish from the output.
    """
    sentence = (
        "Greene County Bancorp, MHC owns 54.1% of the issued and outstanding common "
        "stock of Greene County Bancorp, Inc."
    )
    result = check_tenk_boilerplate(sentence)
    assert result.passed is True
    assert "mhc_owns_majority_present_tense" in result.strong_matches


# --------------------------------------------------------------------------- #
# 4. Holder-name cleaner regression: "Columbia Bank MHC" has no comma
# --------------------------------------------------------------------------- #


def test_holder_name_with_no_comma_before_mhc_is_not_glued_to_its_address():
    """REGRESSION (CLBK).

    Columbia Financial's FY2025 DEF 14A names the holder "Columbia Bank MHC"
    with NO comma, and the cell carries the mailing address. The comma-required
    trim never fired, so ``mhc_name`` came out as the garbage

        "Columbia Bank MHC 19-01 Route 208 North Fair Lawn, New Jersey 07410"

    -- the entity name with its whole mailing address glued on.
    """
    result = extract_mhc_ownership_from_def14a(CLBK_DEF14A)
    assert result.holder_name == "Columbia Bank MHC"
    assert "Route 208" not in result.holder_name
    assert "New Jersey" not in result.holder_name
    # The raw cell really does carry the address -- proving the fixture is the
    # hard case and not a pre-cleaned one.
    assert "19-01 Route 208" in result.notes


def test_holder_name_with_a_comma_before_mhc_is_also_trimmed():
    """The comma-bearing form (GCBC) must keep working."""
    result = extract_mhc_ownership_from_def14a(GCBC_DEF14A)
    assert result.holder_name == "Greene County Bancorp, MHC"
    assert "Catskill" not in result.holder_name


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("Columbia Bank MHC 19-01 Route 208 North Fair Lawn, New Jersey 07410", "Columbia Bank MHC"),
        ("Greene County Bancorp, MHC 302 Main Street Catskill, New York 12414",
         "Greene County Bancorp, MHC"),
        ("First Carolina Bancshares, M.H.C. 100 Main Street", "First Carolina Bancshares, M.H.C."),
    ],
)
def test_holder_name_cleaner_handles_both_spellings(raw, expected):
    from classify import _clean_holder_name  # private, but this is its regression

    assert _clean_holder_name(raw) == expected


# --------------------------------------------------------------------------- #
# 5. Check B -- the DEF 14A ownership table (design.md 6)
# --------------------------------------------------------------------------- #


def test_check_b_returns_a_fraction_from_a_real_ownership_table():
    """design.md 10.3: store 0.634, not 63.4. The cell reads "54.1%"."""
    result = extract_mhc_ownership_from_def14a(GCBC_DEF14A)
    assert result.passed is True
    assert result.mhc_ownership_pct == pytest.approx(0.541)
    assert result.raw_percent == pytest.approx(54.1)
    assert 0.0 <= result.mhc_ownership_pct <= 1.0
    assert result.source == "table"


def test_check_b_skips_the_aggregate_group_row_and_takes_the_headline_number():
    """GCBC's proxy carries BOTH

        "Greene County Bancorp, MHC | 9,218,528 | 54.1%"
        "Greene County Bancorp, MHC (2) and all Directors and Executive Officers
         as a group (12 persons) | 10,088,628 | 59.2%"

    The headline number is 54.1%. Taking the maximum blindly would report 59.2%.
    """
    result = extract_mhc_ownership_from_def14a(GCBC_DEF14A)
    assert result.raw_percent == pytest.approx(54.1)
    assert result.raw_percent != pytest.approx(59.2)
    assert "skipped 1 aggregate row" in result.notes


def test_check_b_handles_footnote_markers_and_a_split_percent_sign():
    """Columbia's cell is "72.4 %" -- number and sign separated by a space --
    and the table is riddled with zero-width-space filler cells."""
    result = extract_mhc_ownership_from_def14a(CLBK_DEF14A)
    assert result.passed is True
    assert result.mhc_ownership_pct == pytest.approx(0.724)
    assert result.raw_percent == pytest.approx(72.4)


def test_check_b_reports_a_sub_majority_stake_without_passing():
    """design.md 6 requires "> 50" to pass, but the number is still worth
    showing on the audit sheet."""
    html = """
    <table>
      <tr><th>Name and Address</th><th>Shares</th><th>Percent</th></tr>
      <tr><td>Example Bancorp, MHC 1 Main St</td><td>1,000,000</td><td>45.0%</td></tr>
    </table>
    """
    result = extract_mhc_ownership_from_def14a(html)
    assert result.passed is False
    assert result.mhc_ownership_pct == pytest.approx(0.45)
    assert "threshold" in result.notes


@pytest.mark.parametrize("empty", [None, "", "   "])
def test_check_b_on_missing_html_is_a_clean_miss(empty):
    result = extract_mhc_ownership_from_def14a(empty)
    assert result.passed is False
    assert result.mhc_ownership_pct is None


def test_check_b_ignores_a_table_with_no_mhc_holder():
    html = """
    <table>
      <tr><th>Name</th><th>Shares</th><th>Percent</th></tr>
      <tr><td>BlackRock, Inc.</td><td>900,000</td><td>8.1%</td></tr>
      <tr><td>All directors and executive officers as a group</td><td>1,000</td><td>0.1%</td></tr>
    </table>
    """
    result = extract_mhc_ownership_from_def14a(html)
    assert result.passed is False
    assert result.mhc_ownership_pct is None


# --------------------------------------------------------------------------- #
# 6. Check C -- Forms 3/4 (design.md 6)
# --------------------------------------------------------------------------- #


def test_check_c_matches_an_mhc_reporting_owner():
    result = check_ownership_filings(MHC_FORM_3)
    assert result.passed is True
    assert result.matched_owner == "Greene County Bancorp, MHC"
    assert result.source_url.endswith("form3.xml")


def test_check_c_does_not_match_a_human_insider():
    assert check_ownership_filings(INSIDER_FORM_4).passed is False


def test_check_c_tolerates_junk_metadata():
    for payload in (None, [], [None], ["not a dict"], [{}], [{"form": "10-K"}]):
        assert check_ownership_filings(payload).passed is False


def test_check_c_accepts_a_list_of_reporting_owners():
    filings = [{"form": "4", "reporting_owner_name": ["Doe Jane", "Oconee Federal, MHC"]}]
    assert check_ownership_filings(filings).passed is True


# --------------------------------------------------------------------------- #
# 7. Standard conversions (design.md 11: NSTS, CLST, TCBS, PBBK)
# --------------------------------------------------------------------------- #


def test_standard_conversion_detected_on_the_real_nsts_10k():
    """NSTS Bancorp FY2025 10-K Item 1 -- a design.md 11 must-not-appear name."""
    assert looks_like_standard_conversion(NSTS_10K) is True


def test_standard_conversion_is_false_for_a_live_mhc_filing():
    """GCBC is a design.md 11 must-appear name; calling it a standard conversion
    would put the wrong exclusion_reason on the audit sheet."""
    assert looks_like_standard_conversion(GCBC_10K) is False


def test_standard_conversion_is_false_for_an_mhc_announcement_8k():
    assert looks_like_standard_conversion(RBKB_8K) is False


@pytest.mark.parametrize("empty", ["", "   ", None])
def test_standard_conversion_on_empty_text(empty):
    assert looks_like_standard_conversion(empty or "") is False


def test_standard_conversion_detected_on_the_real_clst_10k():
    """FIXED: Catalyst Bancorp's real FY2025 10-K Item 1. CLST is a design.md 11
    must-not-appear standard conversion whose 10-K contains the word 'MHC' zero
    times. STANDARD_CONVERSION_PATTERNS[0] now allows a bounded entity name
    ('of St. Landry Homestead') between 'conversion' and 'from the mutual'."""
    assert looks_like_standard_conversion(CLST_10K) is True


def test_clst_10k_really_contains_no_mhc_tier():
    """Corroborates the xfail above: the miss is in the conversion pattern, not
    in the "no MHC tier" half of the test."""
    assert "MHC" not in CLST_10K
    assert "mutual holding" not in CLST_10K.lower()
    assert check_tenk_boilerplate(CLST_10K).passed is False


# --------------------------------------------------------------------------- #
# 8. "Do not classify on entity name" (design.md 6)
# --------------------------------------------------------------------------- #


def test_a_company_merely_named_mhc_does_not_classify_as_mhc():
    """design.md 6: "Do not classify on entity name alone. That is the single
    largest source of false positives."

    This is exactly the BCOW / FSEA trap: the NY Fed list still names those
    entities "..., MHC" years after the MHC dissolved (design.md 4.1). A name
    with no supporting filing language must not reach ``is_mhc``.
    """
    name_only = (
        "1895 Bancorp of Wisconsin, MHC is the name under which the registrant was "
        "previously listed. The Company files its Annual Report on Form 10-K with the "
        "Securities and Exchange Commission. Its principal executive offices are "
        "located in Greenfield, Wisconsin."
    )
    result = classify(
        tenk_text=name_only,
        def14a_html=None,
        ownership_filings=None,
        company_name="1895 Bancorp of Wisconsin, MHC",
        bank_name="PyraMax Bank, FSB",
    )
    assert result.is_mhc is False
    assert result.checks_passed == ""
    # Check A in isolation must also refuse it.
    a = check_tenk_boilerplate(name_only)
    assert a.passed is False
    assert a.weak_matched is True  # the name token matched...
    assert a.corroborators == []  # ...and nothing backed it up


def test_company_name_and_bank_name_are_never_consulted_by_the_checks():
    """classify() accepts them for logging only. Flipping them must not move a
    single field of the result."""
    kwargs = dict(tenk_text=GCBC_10K, def14a_html=GCBC_DEF14A, ownership_filings=MHC_FORM_3)
    neutral = classify(company_name="", bank_name="", **kwargs)
    suggestive = classify(
        company_name="Totally Fake Bancorp, MHC", bank_name="Fake Savings, MHC", **kwargs
    )
    for field in ("is_mhc", "checks_passed", "confidence", "mhc_ownership_pct",
                  "mhc_name", "first_step_year"):
        assert getattr(neutral, field) == getattr(suggestive, field)


def test_an_mhc_name_in_the_company_name_cannot_rescue_a_blank_filing():
    result = classify(
        tenk_text="",
        def14a_html="",
        ownership_filings=[],
        company_name="First Seacoast Bancorp, MHC",
        bank_name="First Seacoast Bank",
    )
    assert result.is_mhc is False
    assert result.confidence is Confidence.LOW


# --------------------------------------------------------------------------- #
# 9. The conditional guard (precision machinery)
# --------------------------------------------------------------------------- #


def test_forward_looking_conversion_language_is_not_a_completed_second_step():
    """RBKB's plan-adoption 8-K describes the whole second step in the future
    tense ("the MHC ... will cease to exist"). Reading that as completion would
    delete a design.md 11 ANNOUNCED case from the output."""
    assert bool(describes_completed_second_step(RBKB_8K)) is False


def test_the_lake_shore_closing_8k_is_a_completion():
    """The true-positive half of the canonical Lake Shore pair."""
    assert bool(describes_completed_second_step(LSBK_COMPLETION_8K)) is True


def test_expected_to_close_is_not_a_completed_second_step():
    """FIXED: Lake Shore's REAL 8-K of 2025-07-08 says the conversion 'is expected
    to close on July 18, 2025' -- ten days BEFORE it closed.
    COMPLETED_SECOND_STEP_PATTERNS['conversion_of_mhc_from_mutual_to_stock_form']
    matches 'conversion of Lake Shore, MHC from mutual to stock form'; the
    future-tense marker ('is expected to close') follows the match, in the same
    sentence. _is_conditional now scans both directions (bounded by the
    sentence), so the guard sees it. A false completion here would silently
    delete a real universe member from the primary sheet -- the exact failure
    design.md 7 warns about."""
    assert bool(describes_completed_second_step(LSBK_EXPECTED_8K)) is False


def test_a_hypothetical_second_step_risk_factor_is_not_a_completion():
    tfsl_style = (
        "The mutual holding company structure, and the ability of Third Federal Savings, "
        "MHC to prevent a second-step conversion of Third Federal Savings, MHC, may "
        "prevent the sale of control or merger of the Company, even if such a transaction "
        "were favored by a majority of our public stockholders."
    )
    assert bool(describes_completed_second_step(tfsl_style)) is False


def test_a_past_tense_completion_opening_with_a_temporal_clause_still_fires():
    """The override that keeps the guard from suppressing everything:

        BCOW FY2023 10-K: "Upon completion of the conversion, which occurred on
        July 14, 2021, the MHC and Old 1895 Bancorp ceased to exist."
    """
    bcow_style = (
        "Upon completion of the conversion, which occurred on July 14, 2021, 1895 Bancorp "
        "of Wisconsin, MHC and Old 1895 Bancorp ceased to exist, and the Company was "
        "organized as a fully public stock holding company."
    )
    assert bool(describes_completed_second_step(bcow_style)) is True


def test_completed_second_step_conversion_with_a_trailing_offering_clause():
    """FIXED (coordinator follow-up): 'completed_its_conversion' required the
    word 'conversion' to be followed immediately by on/in/from, so a trailing
    conjunct other than a date ('and related stock offering') defeated it --
    and a sentence that simply ended after 'conversion' did too. design.md 11's
    MGYR is the live case this protects: MGYR's registrant CIK did NOT change
    across its second step, so the new-CIK structural detector in status.py
    cannot catch it and this text-level gate is the only signal. 'completed' is
    a finite past-tense verb and is decisive regardless of what follows."""
    assert bool(
        describes_completed_second_step(
            "On July 20, 2026, the Company completed its second-step conversion "
            "and related stock offering."
        )
    ) is True


def test_expects_to_complete_the_second_step_conversion_is_not_a_completion():
    """Paired forward-looking counterpart of the test above: swap 'completed'
    for 'expects to complete' and the same trailing clause must NOT match."""
    assert bool(
        describes_completed_second_step(
            "The Company expects to complete its second-step conversion and "
            "related offering."
        )
    ) is False


def test_completion_of_the_conversion_with_no_dated_anchor_is_not_a_completion():
    """The nominalized 'completion of' form stays narrow on purpose: unlike
    finite 'completed', 'completion of the conversion' is genuinely ambiguous
    (BCOW's real completion sentence opens exactly this way -- see the
    temporal-clause-override test above) and this phrasing carries no
    past-tense anchor anywhere in the sentence, so it must not match."""
    assert bool(
        describes_completed_second_step(
            "Upon completion of the second-step conversion and related stock "
            "offering, the exchange ratio will be finalized."
        )
    ) is False


def test_closed_its_second_step_offering_is_a_completion():
    """FIXED (coordinator follow-up): no pattern covered the 'closed its ...
    offering' shape at all -- 'closing_of_the_conversion' requires 'closing of
    the conversion of <entity> MHC', a different construction. design.md 11's
    MGYR case again: the completed-second-step language in the 10-K/10-Q is
    the only signal for a same-CIK second step."""
    assert bool(
        describes_completed_second_step(
            "The Company closed its second-step stock offering on July 18, 2025."
        )
    ) is True


def test_expects_to_close_the_second_step_offering_is_not_a_completion():
    """Paired forward-looking counterpart: 'closed' -> 'expects to close'."""
    assert bool(
        describes_completed_second_step(
            "The Company expects to close its second-step stock offering in "
            "the third quarter."
        )
    ) is False


def test_a_conditional_offering_closing_is_not_a_completion():
    """'closed_its_second_step_offering' requires the literal word 'closed'
    immediately followed by 'its/the/our/their second-step offering'; a
    passive, hypothetical construction like this one matches no pattern at all
    (and would be guarded even if it did, on the leading 'if')."""
    assert bool(
        describes_completed_second_step(
            "If the offering is closed, the MHC will cease to exist."
        )
    ) is False


def test_a_live_mhcs_first_step_offering_is_never_read_as_a_second_step():
    """The single most important false-positive guard in this change: this
    phrasing ('completed its ... offering' in connection with the ORIGINAL
    minority-stock reorganization into MHC form) appears in the 10-K of
    essentially every live MHC in the universe. It must never be read as a
    completed SECOND step -- there is no 'conversion' or 'second-step' token
    anywhere near 'completed' in this sentence, so neither of the widened
    'completed'/'closed' patterns above can fire on it."""
    first_step_style = (
        "Greene County Bancorp, MHC owns 54% of the outstanding shares of the Company, "
        "which completed its minority stock offering in 1998 in connection with the "
        "reorganization of the Bank into the mutual holding company form of organization."
    )
    assert bool(describes_completed_second_step(first_step_style)) is False
    assert looks_like_standard_conversion(first_step_style) is False


def test_the_real_gcbc_10k_is_never_read_as_a_completed_second_step():
    """Same guard as above, verified against the real GCBC fixture rather than
    a synthetic sentence -- GCBC is a design.md 11 must-appear name whose
    FY2025 10-K describes a live, ongoing minority-stock (first-step) MHC
    structure at length."""
    assert bool(describes_completed_second_step(GCBC_10K)) is False
    assert looks_like_standard_conversion(GCBC_10K) is False


def test_second_step_conversion_was_completed_on_a_date_is_a_completion():
    """The plain 'X was completed on <date>' shape must keep working after the
    qualifier-mandatory rework of 'completed its ... conversion' below."""
    assert bool(
        describes_completed_second_step("The second-step conversion was completed on July 18, 2025.")
    ) is True


def test_completed_its_conversion_and_reorganization_on_a_date_is_a_completion():
    """The ORIGINAL date-anchored shape (no 'second-step' qualifier spelled
    out, but an explicit on/in/from anchor immediately after 'conversion [and
    reorganization]') must still fire -- this is 'completed_its_conversion_dated',
    kept as its own alternative alongside the qualifier-mandatory pattern
    rather than folded into (and weakened by) it."""
    assert bool(
        describes_completed_second_step("completed its conversion and reorganization on July 18, 2025")
    ) is True


# --------------------------------------------------------------------------- #
# 9b. REGRESSION: "completed its conversion" must require a second-step
# qualifier (coordinator adversarial review)
#
# An earlier version of "completed_its_conversion" made the second-step /
# mutual-to-stock qualifier OPTIONAL (a Kleene star) and dropped the trailing
# on/in/from anchor entirely, so a bare "completed its conversion ..." fired
# unconditionally -- the same class of defect as bug 1, reached from the
# other side: it deletes LIVE MHCs from the primary sheet instead of failing
# to exclude converted ones. Every case below is genuine FIRST-STEP or
# charter-change language (design.md 13: a charter change alone is never
# evidence of a second step) that must NEVER be read as a completed second
# step, regardless of how the "completed its ... conversion" patterns are
# phrased.
# --------------------------------------------------------------------------- #


def test_completed_conversion_into_mhc_form_is_first_step_not_second_step():
    """'...completed its conversion and reorganization into the mutual holding
    company form of organization' is the sentence describing a bank ENTERING
    the MHC structure this product tracks -- it appears in the 10-K of
    essentially every live MHC in the universe."""
    assert bool(
        describes_completed_second_step(
            "In 1998, the Company completed its conversion and reorganization into the "
            "mutual holding company form of organization."
        )
    ) is False


def test_completed_conversion_to_stock_holding_company_structure_is_not_a_completion():
    """'...conversion to the stock holding company structure' describes the
    MHC's own first-step reorganization, not a second-step conversion of the
    MHC-controlled subsidiary -- even though an MHC is mentioned nearby."""
    assert bool(
        describes_completed_second_step(
            "The Bank completed its conversion to the stock holding company structure in "
            "2005, in which the MHC retained a majority of the shares."
        )
    ) is False


def test_completed_conversion_to_a_new_charter_is_not_a_completion():
    """design.md 13: a charter change is NOT evidence of a second step. LSBK
    changed from a federal savings bank to a NY commercial bank in the SAME
    transaction as its real second step, so this phrasing must never fire on
    its own."""
    assert bool(
        describes_completed_second_step(
            "The Bank completed its conversion to a New York-chartered commercial bank in 2025."
        )
    ) is False


def test_completed_conversion_to_a_federal_savings_bank_charter_is_not_a_completion():
    """Same charter-change guard, the other direction (state -> federal)."""
    assert bool(
        describes_completed_second_step("The Company completed its conversion to a federal savings bank charter.")
    ) is False


def test_completed_reorganization_into_mhc_form_has_no_conversion_token_at_all():
    """No literal 'conversion' token is present here at all -- neither the
    qualifier-mandatory nor the date-anchored 'completed' pattern can match a
    text that never says the word."""
    assert bool(
        describes_completed_second_step("completed its reorganization into the mutual holding company form")
    ) is False


def test_completed_minority_stock_offering_is_not_a_completion():
    """The ORIGINAL minority (first-step) stock offering -- 'completed its
    minority stock offering in 1998' -- must never be read as a second-step
    completion. No 'conversion' or 'second-step' token is present, so neither
    'completed_second_step_conversion', 'completed_its_conversion_dated', nor
    'closed_its_second_step_offering' can fire."""
    assert bool(
        describes_completed_second_step("The Company completed its minority stock offering in 1998.")
    ) is False


def test_completed_conversion_dated_into_mhc_structure_is_not_a_completion():
    """RESIDUAL of the same defect class (coordinator follow-up, found after
    the qualifier-mandatory fix above): 'completed_its_conversion_dated'
    leaves the qualifier optional by design (it needs to catch "completed its
    conversion and reorganization on July 18, 2025" with no "second-step"
    spelled out), and is satisfied by a bare date anchor like "conversion in
    2005" -- but "into the mutual holding company structure" right after the
    date is what makes this a FIRST step. design.md 7: a second step is
    defined by the MHC ceasing to exist, so a conversion described as being
    INTO mutual holding company form can never be second-step evidence,
    however it is dated. See _describes_entry_into_mhc_form, which reuses the
    same bounded, sentence-scoped forward scan as the tense guard."""
    assert bool(
        describes_completed_second_step(
            "The Company completed its conversion in 2005 into the mutual holding company structure."
        )
    ) is False


def test_completed_conversion_dated_into_mhc_form_is_not_a_completion():
    """Same guard, 'form' instead of 'structure', anchor via 'on <date>'."""
    assert bool(
        describes_completed_second_step(
            "The Company completed its conversion on June 30, 1998 into the mutual holding company form."
        )
    ) is False


def test_completed_conversion_dated_to_mhc_form_of_organization_is_not_a_completion():
    """Same guard, 'to' instead of 'into', 'form of organization' phrasing."""
    assert bool(
        describes_completed_second_step(
            "The Bank completed its conversion in 2005 to the mutual holding company form of organization."
        )
    ) is False


# --------------------------------------------------------------------------- #
# 10. Extraction helpers (never classification)
# --------------------------------------------------------------------------- #


def test_extract_mhc_name_from_real_10k_prose():
    assert extract_mhc_name(GCBC_10K) == "Greene County Bancorp, MHC"


def test_extract_mhc_name_does_not_swallow_the_preceding_sentence():
    """FIXED: extract_mhc_name walks backwards over capitalized tokens; a
    preceding sentence ending in a capitalized word ('...the Federal Reserve
    Board.') used to be swallowed, yielding 'Federal Reserve Board. Greene
    County Bancorp, MHC'. The walk now stops at a sentence-ending period
    ('Board.' is not a recognized abbreviation) while still crossing genuine
    in-name abbreviations -- see
    test_extract_mhc_name_keeps_an_abbreviation_inside_the_name below."""
    text = (
        "The transaction was reviewed by the Federal Reserve Board. Greene County "
        "Bancorp, MHC owns a majority of the outstanding stock."
    )
    assert extract_mhc_name(text) == "Greene County Bancorp, MHC"


def test_extract_mhc_name_keeps_an_abbreviation_inside_the_name():
    """Proves the sentence-boundary fix above did not over-correct: a short
    title/geographic abbreviation ('St.') inside the name itself must survive
    the backwards walk, unlike a genuine sentence-ending period ('Board.')."""
    text = "St. Landry Homestead, MHC owns a majority of the outstanding stock."
    assert extract_mhc_name(text) == "St. Landry Homestead, MHC"


def test_extract_mhc_name_keeps_lower_case_connectives_inside_a_long_name():
    text = "Third Federal Savings and Loan Association of Cleveland, MHC owns the stock."
    assert extract_mhc_name(text) == (
        "Third Federal Savings and Loan Association of Cleveland, MHC"
    )


@pytest.mark.parametrize("empty", [None, "", "   ", "no entity here"])
def test_extract_mhc_name_returns_empty_string_when_absent(empty):
    assert extract_mhc_name(empty) == ""


def test_extract_first_step_year_prefers_the_stock_offering_year():
    """GCBC: "the reorganization and the offering completed in December 1998"."""
    assert extract_first_step_year(GCBC_10K) == 1998


def test_extract_first_step_year_returns_none_when_ambiguous_or_absent():
    assert extract_first_step_year("") is None
    assert extract_first_step_year("No dates of interest appear in this paragraph.") is None


def test_normalize_text_folds_smart_quotes_dashes_and_nbsp():
    raw = "non‑stock company—the “MHC”’s   shares"
    assert normalize_text(raw) == 'non-stock company-the "MHC"\'s shares'


@pytest.mark.parametrize("empty", [None, ""])
def test_normalize_text_on_empty(empty):
    assert normalize_text(empty) == ""
