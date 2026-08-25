"""Assert a produced run against design.md §11 and §12.

This is the acceptance gate, not a unit test. It reads a finished XLSX (both the
`MHC Universe` and `Audit` sheets) and checks the golden set. Run it after a real
pipeline run:

    .venv/Scripts/python.exe validate_golden.py output/mhc_universe_2026-07-27.xlsx

With no argument it picks the newest XLSX in ./output.

Exit code 0 = every assertion held. 1 = at least one failure. Failures print the
evidence needed to act on them, not just the name of the check.
"""

from __future__ import annotations

import io
import sys
from pathlib import Path

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace")

from openpyxl import load_workbook

# §11 "must appear", status MHC_ACTIVE or later.
MUST_APPEAR_ACTIVE = {"GCBC", "PBFS", "BSBK", "TFSL", "OFED", "WSBK"}

# §11 "must appear with ANNOUNCED or IN_OFFERING".
#
# CLBK is a deliberate exception. Its second step CLOSED 2026-07-20 (successor CIK
# 2115119 filed Form 8-K12B on 7/21; the incumbent filed Form 15-12G the same day).
# §11 anticipated this -- "May flip to CONVERTED at any time." So CLBK is satisfied
# by EITHER an in-flight status on the primary sheet OR a CONVERTED row on Audit.
# What is NOT acceptable is CLBK vanishing from both sheets: that would mean the
# successor-detection path silently dropped it.
MUST_APPEAR_INFLIGHT = {"RBKB"}
MUST_APPEAR_EITHER_SHEET = {"CLBK"}

# §11 regression set -- must be absent from the primary sheet AND present on Audit
# with a reason. These are the three the spec says to ship nothing without.
MUST_NOT_APPEAR = {
    "BCOW": "second step completed 2021; NY Fed list still carries the stale MHC name",
    "FSEA": "second step announced 2022 and completed; same stale-name trap",
    "LSBK": "second step completed 2025-07-18; same ticker, new CIK 2059653",
}
# Also must not appear, but Audit presence is not required (they may never have been
# picked up as candidates at all, which is equally correct).
MUST_NOT_APPEAR_SOFT = {
    "MGYR": "completed its second step in 2021",
    "NSTS": "standard conversion, never had an MHC",
    "CLST": "standard conversion, never had an MHC",
    "TCBS": "standard conversion, never had an MHC",
    "PBBK": "standard conversion, never had an MHC",
}

# §11 OTC-only: present only when include_otc is true.
OTC_ONLY = {"ABBB", "GVFF", "MFDB", "FSGB"}

IN_FLIGHT = {"ANNOUNCED", "IN_OFFERING"}

failures: list[str] = []
notes: list[str] = []


def fail(msg: str) -> None:
    failures.append(msg)


def note(msg: str) -> None:
    notes.append(msg)


def _where(aud: dict[str, list[dict]], ticker: str) -> str:
    """Describe every Audit row for a ticker, not just the first.

    A second step mints a NEW CIK while keeping the SAME ticker (the LSBK
    pattern, design.md §7), so one ticker legitimately produces two Audit rows --
    the incumbent and the successor shell. Reading only ``rows[0]`` was a bug in
    this validator: it reported CLBK's successor shell (IN_OFFERING, "no MHC
    evidence") and never saw the incumbent row that correctly said CONVERTED.
    """
    rows = aud.get(ticker) or []
    if not rows:
        return "nowhere"
    return "on Audit: " + " | ".join(
        f"cik={r.get('cik')} status={r.get('status')} reason={str(r.get('exclusion_reason') or '')[:80]}"
        for r in rows
    )


def read_sheet(wb, name: str) -> tuple[list[str], list[dict]]:
    ws = wb[name]
    header = [c.value for c in ws[1]]
    rows = []
    for r in ws.iter_rows(min_row=2, values_only=True):
        if all(v is None for v in r):
            continue
        rows.append(dict(zip(header, r)))
    return header, rows


def main(argv: list[str]) -> int:
    if len(argv) > 1:
        path = Path(argv[1])
    else:
        out = Path("output")
        cands = sorted(out.glob("mhc_universe_*.xlsx")) if out.is_dir() else []
        if not cands:
            print("no XLSX found in ./output -- run the pipeline first")
            return 1
        path = cands[-1]

    print(f"validating {path}")
    wb = load_workbook(path, data_only=True)

    expected_sheets = ["MHC Universe", "Audit", "Run Metadata"]
    if wb.sheetnames != expected_sheets:
        fail(f"sheet names/order: expected {expected_sheets}, got {wb.sheetnames}")
        return report()

    _, universe = read_sheet(wb, "MHC Universe")
    _, audit = read_sheet(wb, "Audit")

    uni_by_ticker = {r.get("ticker"): r for r in universe if r.get("ticker")}
    aud_by_ticker: dict[str, list[dict]] = {}
    for r in audit:
        if r.get("ticker"):
            aud_by_ticker.setdefault(r["ticker"], []).append(r)

    print(f"  MHC Universe: {len(universe)} rows -> {sorted(uni_by_ticker)}")
    print(f"  Audit:        {len(audit)} rows -> {sorted(aud_by_ticker)}")
    print()

    # --- §11 must appear, MHC_ACTIVE or later --------------------------------
    for t in sorted(MUST_APPEAR_ACTIVE):
        row = uni_by_ticker.get(t)
        if row is None:
            fail(f"§11 {t} missing from MHC Universe ({_where(aud_by_ticker, t)})")
            continue
        st = row.get("status")
        if st not in IN_FLIGHT | {"MHC_ACTIVE"}:
            fail(f"§11 {t} status is {st!r}, expected MHC_ACTIVE or an in-flight status")

    # --- §11 must appear, in flight ------------------------------------------
    for t in sorted(MUST_APPEAR_INFLIGHT):
        row = uni_by_ticker.get(t)
        if row is None:
            fail(f"§11 {t} missing from MHC Universe ({_where(aud_by_ticker, t)})")
        elif row.get("status") not in IN_FLIGHT:
            fail(f"§11 {t} status is {row.get('status')!r}, expected ANNOUNCED or IN_OFFERING")

    # --- CLBK: either sheet, but must be somewhere ---------------------------
    for t in sorted(MUST_APPEAR_EITHER_SHEET):
        if t in uni_by_ticker:
            st = uni_by_ticker[t].get("status")
            if st in IN_FLIGHT:
                note(f"{t} on MHC Universe as {st} -- second step not yet reflected")
            else:
                fail(f"§11 {t} on MHC Universe with status {st!r}; expected in-flight or a CONVERTED Audit row")
        elif t in aud_by_ticker:
            # ANY Audit row for this ticker may carry the CONVERTED verdict. The
            # successor shell also files under the same ticker and legitimately
            # reads as in-flight/no-evidence, so scan all rows before failing.
            hit = next((r for r in aud_by_ticker[t] if r.get("status") == "CONVERTED"), None)
            if hit is not None:
                note(f"{t} on Audit as CONVERTED (cik={hit.get('cik')}, "
                     f"successor_cik={hit.get('successor_cik')}) -- correct, second step "
                     f"closed 2026-07-20")
            else:
                fail(f"§11 {t} has {len(aud_by_ticker[t])} Audit row(s) but none CONVERTED "
                     f"({_where(aud_by_ticker, t)})")
        else:
            fail(f"§11 {t} absent from BOTH sheets -- successor detection dropped it silently")

    # --- §11 regressions: absent from primary, present on Audit with a reason -
    for t, why in MUST_NOT_APPEAR.items():
        if t in uni_by_ticker:
            fail(f"§11 REGRESSION: {t} must NOT appear on MHC Universe -- {why} "
                 f"(status={uni_by_ticker[t].get('status')!r}, "
                 f"checks={uni_by_ticker[t].get('checks_passed')!r})")
        elif t not in aud_by_ticker:
            fail(f"§11 {t} correctly absent from MHC Universe but also missing from Audit; "
                 f"§10.3 requires the exclusion be visible -- {why}")
        elif not any((r.get("exclusion_reason") or "").strip() for r in aud_by_ticker[t]):
            fail(f"§11 {t} on Audit with an empty exclusion_reason on every row")

    for t, why in MUST_NOT_APPEAR_SOFT.items():
        if t in uni_by_ticker:
            fail(f"§11 REGRESSION: {t} must NOT appear on MHC Universe -- {why}")

    # --- OTC-only names -------------------------------------------------------
    leaked = sorted(OTC_ONLY & set(uni_by_ticker))
    if leaked:
        note(f"OTC-only names on MHC Universe: {leaked} -- correct only if include_otc=true")

    # --- §12.5 count sanity ---------------------------------------------------
    n = len(universe)
    if not (5 <= n <= 20):
        fail(f"§12.5 count sanity: {n} rows on MHC Universe; expected high single digits "
             f"to low teens. Too many means the classifier is over-firing; too few means "
             f"discovery or the negative filters are over-aggressive.")

    # --- the fraction invariant ----------------------------------------------
    for r in universe + audit:
        pct = r.get("mhc_ownership_pct")
        if pct is None or pct == "":
            continue
        try:
            v = float(pct)
        except (TypeError, ValueError):
            fail(f"{r.get('ticker')}: mhc_ownership_pct is not numeric: {pct!r}")
            continue
        if v > 1.5:
            fail(f"{r.get('ticker')}: mhc_ownership_pct = {v} -- must be a FRACTION "
                 f"(0.634 means 63.4%). A value above 1.5 is the percent-vs-fraction bug.")
        elif v <= 0.5:
            note(f"{r.get('ticker')}: mhc_ownership_pct = {v} -- below 50%, which is odd "
                 f"for an MHC that must own a majority. Worth an eyeball.")

    # --- every row needs its evidence ----------------------------------------
    for t, r in sorted(uni_by_ticker.items()):
        if not (r.get("checks_passed") or "").strip():
            fail(f"{t}: empty checks_passed on a primary-sheet row")
        if r.get("confidence") == "LOW":
            fail(f"{t}: LOW confidence rows belong on Audit only (§10.3)")
        if not (r.get("latest_10k_url") or "").strip():
            note(f"{t}: no latest_10k_url")

    return report()


def report() -> int:
    if notes:
        print("NOTES")
        for m in notes:
            print(f"  - {m}")
        print()
    if failures:
        print(f"FAIL -- {len(failures)} problem(s)")
        for m in failures:
            print(f"  x {m}")
        return 1
    print("PASS -- §11 golden set and §12 sanity checks all hold")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
