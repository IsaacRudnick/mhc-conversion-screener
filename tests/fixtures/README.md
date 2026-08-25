# Test fixtures

Every fixture here is a **trimmed excerpt of a real document**, retrieved
**2026-07-27** with `User-Agent: MHC Screener euen@phosphites.com`. Real
excerpts are deliberate: design.md §6's whole premise is that the boilerplate is
stable across filers because the same few law firms (Luse Gorman, Kilpatrick
Townsend) draft it, so invented text would test the wrong thing.

All text files are UTF-8. Windows note: the console is cp1252, so anything that
reads or prints these must pass `encoding="utf-8"` explicitly.

Trimming rules applied to every excerpt:

* HTML was flattened to text with BeautifulSoup/lxml and whitespace-collapsed;
* only the passage under test (plus enough surrounding sentences for the
  conditional/forward-looking guards to have something to chew on) was kept;
* cp1252 control-range artifacts (`\x91`-`\x97`) left by EDGAR's encoding were
  folded to their real Unicode punctuation. Nothing else was altered -- the
  wording, the curly quotes and the numbers are the filer's.

| File | Size | Source | What was kept |
| --- | --- | --- | --- |
| `tenk_gcbc_mhc_excerpt.txt` | 4.6 KB | Greene County Bancorp FY2025 10-K, filed 2025-09-05, acc. 0001140361-25-034176 ([link](https://www.sec.gov/Archives/edgar/data/1070524/000114036125034176/ef20050516_10k.htm)) | Four passages from a 436 KB text extraction: the Item 1 "Greene County Bancorp, MHC owns 54.1% of the issued and outstanding common stock" paragraph; the "reorganization and the offering completed in December 1998" sentence (first-step year); the Corporate Dividends-Received Deduction paragraph; and the Minority Stockholders / Conversion Transaction paragraph. **Live-MHC positive case.** |
| `tenk_mgyr_second_step_completed_excerpt.txt` | 2.3 KB | Magyar Bancorp FY2025 10-K, filed 2025-12-19, acc. 0002077096-25-000193 ([link](https://www.sec.gov/Archives/edgar/data/1337068/000207709625000193/ea0267256-10k_magyar.htm)) | Two passages from a 300 KB extraction: the Item 1 "General" opener containing **"which owns 100% of the outstanding shares of common stock of Magyar Bank"** (the false-positive trap), and the residual liquidation-account paragraph naming "Magyar Bancorp, MHC" (the weak-token trap). **§11 must-not-appear case.** |
| `tenk_nsts_standard_conversion_excerpt.txt` | 2.3 KB | NSTS Bancorp FY2025 10-K, filed 2026-03-27, acc. 0001437749-26-010098 ([link](https://www.sec.gov/Archives/edgar/data/1881592/000143774926010098/nsts20251231_10k.htm)) | The Item 1 sentence describing "the conversion of North Shore Trust and Savings, NSTS Financial Corporation and North Shore MHC, from the mutual to the stock form of organization, which was completed on January 18, 2022", plus the ESOP note's "mutual to stock conversion in January 2022". **§11 standard conversion.** |
| `tenk_clst_standard_conversion_excerpt.txt` | 1.5 KB | Catalyst Bancorp FY2025 10-K, filed 2026-03-31, acc. 0001104659-26-037676 ([link](https://www.sec.gov/Archives/edgar/data/1849867/000110465926037676/clst-20251231x10k.htm)) | The opening of "BUSINESS OF CATALYST BANCORP, INC.". The **whole** 10-K contains the string "MHC" zero times, which makes this the cleanest possible standard-conversion negative. **§11 standard conversion.** |
| `tenq_clbk_successor_shell_excerpt.txt` | 1.1 KB | Columbia Financial, Inc./MD/ (CIK **2115119**) 10-Q, filed 2026-06-09, acc. 0002115119-26-000004 ([link](https://www.sec.gov/Archives/edgar/data/2115119/000211511926000004/clbk-20260331.htm)) | The EXPLANATORY NOTE, verbatim, including *"As of March 31, 2026, the conversion had not been completed, and, as of that date, the Company had no assets or liabilities and had not conducted any business other than that of an organizational nature."* This is the **live-confirmed defect in design.md §7** -- a successor's first 10-Q does NOT mean CONVERTED. |
| `eightk_lsbk_completion_2025-07-18.txt` | 0.9 KB | Lake Shore Bancorp (CIK 1341318) 8-K, filed 2025-07-18, acc. 0000950170-25-096985 ([link](https://www.sec.gov/Archives/edgar/data/1341318/000095017025096985/lsbk-20250718.htm)) | Item 8.01 in full: "announce the **closing of the conversion** of Lake Shore, MHC from mutual to stock form". The canonical completion 8-K. |
| `eightk_lsbk_expected_to_close_2025-07-08.txt` | 0.9 KB | Lake Shore Bancorp 8-K, filed 2025-07-08, acc. 0000950170-25-094574 ([link](https://www.sec.gov/Archives/edgar/data/1341318/000095017025094574/lsbk-20250708.htm)) | Item 8.01 in full: the same conversion "**is expected to close** on July 18, 2025". Ten days earlier, same wording, opposite meaning -- the pair that proves the forward-looking guard discriminates rather than suppressing everything. |
| `eightk_rbkb_plan_of_conversion_2026-02-10.txt` | 1.9 KB | Rhinebeck Bancorp (CIK 1751783) 8-K, filed 2026-02-10, acc. 0001104659-26-012668 ([link](https://www.sec.gov/Archives/edgar/data/1751783/000110465926012668/tm265741d1_8k.htm)) | Item 8.01, first ~1,900 chars: the board of Rhinebeck Bancorp, MHC "adopted a **Plan of Conversion and Reorganization**", the MHC "currently owns approximately 57%" and "**will cease to exist**". The ANNOUNCED trigger *and* the future-tense text that must not read as completion. |
| `s1_lsbk_successor_cover_excerpt.txt` | 1.8 KB | Lake Shore Bancorp, Inc. /MD/ (CIK **2059653**) S-1, filed 2025-03-14, acc. 0001193125-25-054880 ([link](https://www.sec.gov/Archives/edgar/data/2059653/000119312525054880/d923476ds1.htm)) | Two passages from an 870 KB extraction: the prospectus cover sentence "in connection with the **conversion of Lake Shore, MHC from the mutual holding company to the stock holding company form of organization**", and "Lake Shore Bancorp is a **newly formed Maryland corporation**". The new-CIK-same-ticker successor case. |
| `def14a_gcbc_ownership_table.html` | 1.9 KB | Greene County Bancorp DEF 14A, filed 2025-09-19, acc. 0001140361-25-035495 ([link](https://www.sec.gov/Archives/edgar/data/1070524/000114036125035495/ef20055702_def14a.htm)) | The single `<table>` holding the principal-stockholder rows, extracted from a 1.9 MB document. All presentational attributes stripped (`style`, `class`, widths); `colspan`/`rowspan` kept. Retains the mailing address in the name cell, the `(2)` footnote marker, and **both** the headline row (54.1%) and the aggregate "as a group" row (59.2%). |
| `def14a_clbk_ownership_table.html` | 1.7 KB | Columbia Financial, Inc. (CIK 1723596) DEF 14A, filed 2025-04-25, acc. 0001104659-25-039386 ([link](https://www.sec.gov/Archives/edgar/data/1723596/000110465925039386/tm252446-2_def14a.htm)) | Same treatment. Holder cell reads `Columbia Bank MHC 19-01 Route 208 North Fair Lawn, New Jersey 07410` -- **no comma before "MHC"**, which is the holder-name-cleaner regression -- with the percentage split as `72.4 %` and zero-width-space filler cells preserved. |
| `nyfed_slhc_2026-03-31_pages1and3.pdf` | 186 KB | NY Fed Supervised S&LHC list, effective 2026-03-31 ([link](https://www.newyorkfed.org/medialibrary/media/aboutthefed/SLHCList.pdf)) | **Pages 1 and 3 of 5**, extracted with `pypdfium2`. The live PDF is 245 KB / 5 pages / 133 data rows / 48 with a ticker; this slice yields 51 rows / 23 with a ticker and keeps the effective date, the repeated per-page header, and **both stale legal names** (`1895 Bancorp of Wisconsin, MHC` on p1, `First Seacoast Bancorp, MHC` on p3). It is the largest fixture because the embedded font subset alone is ~176 KB and cannot be dropped without losing `extract_table`'s ruling-line path -- a single page is still 172 KB, so the second page is nearly free. |

## Synthesized fixtures

The three NIC CSVs are **not** verbatim FFIEC files -- the real
`CSV_RELATIONSHIPS.CSV` is ~47 MB unzipped. They reproduce the live column
headers (including the leading `#` on the first column) and, for the four real
chains, the real RSSDs and equity percentages quoted in
`src/sources/nic.py`'s docstring, which were measured against the live file.

| File | Size | Contents |
| --- | --- | --- |
| `nic_relationships_slice.csv` | 0.7 KB | Real chains: Third Federal `3828036 -> 3828045 @ 81% -> 915878`, Greene County `2728595 -> 2728607 @ 54% -> 214106`, Bogota `5423547 -> 5423510 @ 55% -> 927479`, Winchester `6006899 -> 6007421 @ 55% -> 899008`. Synthetic rows use RSSDs in the `7xxxxxx` range and cover: a wholly-owned (100%) chain, a chain whose edges closed on 2021-07-14, an unreported-0.00%-with-`CTRL_IND=1` chain, and a non-controlling 45% edge. |
| `nic_attributes_slice.csv` | 1.4 KB | Legal names / short names / state / city / entity type for every RSSD above. Names for the four real chains are the real NIC legal names. |
| `nic_transformations_slice.csv` | 0.3 KB | Synthetic (`7xxxxxx` / `79xxxxx` RSSDs) -- a predecessor appearing twice with different dates, a record with no successor, and a record with no date. Exercises `terminated_rssds`' "latest date wins" and its junk tolerance. |

## Refreshing a fixture

Re-download the source document, re-trim to the same passage, and update the
size column above. If a filer's wording changes, that is itself a finding worth
reporting -- design.md §6's stability claim is the load-bearing assumption in
`src/classify.py`.
