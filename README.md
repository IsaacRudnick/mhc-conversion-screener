# MHC First-Step / Second-Step Conversion Screener

A maintained list of U.S. banks and thrifts that have done a **first-step** (minority stock)
conversion into a mutual holding company structure but have **not yet completed a second step**.

You double-click one file, answer a few questions the first time, and get a spreadsheet. Everything
in it is sourced from public SEC and regulatory filings, and every row carries links back to the
filings it was built from, so any line in the output can be checked in about thirty seconds.

The first half of this document covers what you get and how to read it. The
[Technical reference](#technical-reference) at the end is for whoever maintains the tool; you do not
need it to use the output. The full build specification lives in [`design.md`](design.md), and
section references below (§) point into it.

---

## What this list is

A mutual savings bank is owned by its depositors and has no stock. There are two routes out of that:

- **Standard conversion.** The bank sells 100% of its stock at once. No mutual holding company (MHC)
  ever exists. These are **out of scope** — they are already fully public.
- **First step.** The bank reorganizes into three tiers: a top-tier non-stock **MHC**, a mid-tier
  **stock holding company**, and the bank itself. The mid-tier sells a _minority_ stake — typically
  40–49% — to the public. The MHC keeps 51%+ and, because it has no stock of its own, **cannot be
  bought**. That minority stake is what trades under the ticker.
- **Second step.** The MHC dissolves. Its shares are cancelled and re-sold to the public, and the
  company becomes fully public. This is the exit.

**This tool tracks everything past step one and before step two closes.** That is the whole universe,
and it is small — usually high single digits to low teens.

A company that has merely _announced_ a second step is still in the universe until the conversion
actually closes. That is why the output carries a `status` rather than a yes/no flag:

```
MHC_ACTIVE  ->  ANNOUNCED  ->  IN_OFFERING  ->  CONVERTED (leaves the list)
```

The announced-but-not-closed bucket — `ANNOUNCED` and `IN_OFFERING` — is the one most people are
actually looking for. Those rows sort to the top of the sheet and are highlighted in yellow.

---

## Running it

Double-click **`run.bat`**. That is the whole install procedure. No admin rights are needed. The
first run is the slow one; later runs reuse cached filings.

The first time (and any time you run `run.bat --reconfigure`) it asks five questions. Every one has a
default you can accept by pressing Enter:

1. **Cache mode** — `[1]` use cached filings where they are fresh (default), `[2]` refresh SEC data
   only, `[3]` rebuild everything from scratch.
2. **How many days before cached filings are re-fetched.** Default 7.
3. **Include announced-but-not-closed second steps?** Default **yes**. Answering no drops
   `ANNOUNCED` and `IN_OFFERING` rows from the main sheet — they still appear on `Audit`.
4. **Include OTC / non-exchange-listed companies?** Default **no**. Turning this on roughly doubles
   the row count and adds names with unreliable pricing (ABBB, GVFF, MFDB, FSGB).
5. **Where to save the output.** Default `./output`.

Your answers are saved to `config.yaml` and reused silently from then on.

The window stays open when the run finishes, successfully or not, so you can read the result. If it
fails, the messages above the error banner are the actual problem.

---

## What you get

Two files per run, containing the same data, written to your chosen output folder:

```
output\mhc_universe_YYYY-MM-DD.csv      opens clean in Excel
output\mhc_universe_YYYY-MM-DD.xlsx     three sheets
```

The spreadsheet has three sheets:

1. **`MHC Universe`** — the answer: every company currently between step one and step two, filtered
   the way you asked in the interview. Sorted by `status` (`ANNOUNCED` and `IN_OFFERING` first,
   since those are the time-sensitive ones), then by the MHC's ownership stake, largest first.
2. **`Audit`** — everything that was **excluded**, each with a plain-language `exclusion_reason`.
   **If a company you expected is missing from `MHC Universe`, it is on this sheet with the reason.**
   See [`exclusion_reason`](#exclusion_reason--audit-sheet-only) below.
3. **`Run Metadata`** — when the run happened, every source it read and when, the vintage of each
   upstream dataset, counts by status, and the settings used. If you ever suspect a result is stale,
   this sheet tells you.

Both data sheets carry the same twenty columns in the same order, documented next. Formatting is
handled for you: percentages display as percentages, assets as dollars, dates as `yyyy-mm-dd`, and
the two link columns are real clickable hyperlinks. There are no formulas anywhere — nothing to
recalculate, nothing to break.

**One thing to know before you open it.** `mhc_ownership_pct` is stored as a **fraction**. The cell
contains `0.634` and displays as `63.4%`. Excel handles this for you; if you read the file with a
script, do not multiply by 100 twice. The CSV carries the same fraction.

---

## Column reference

Twenty columns, identical and in this order in the CSV and on both data sheets. The `Audit` sheet
adds a twenty-first, `exclusion_reason`, as its last column.

**How to read a blank cell.** An empty cell always means *not available* — never zero, never false,
never "no". Each column below says what its blank actually implies, because for several of them a
blank is routine, and for one (`successor_cik`) it is meaningful.

**Where the values come from.** The ticker, company name, exchange, both links, and everything
classification-derived come from **SEC filings**. The bank name, state, total assets and FDIC
certificate are **FDIC** enrichment. The RSSD is a **Federal Reserve** identifier. Nothing in the
output is decided from a company's name, from FDIC data, or from a regulator's published list — only
from the content of filings.

### Identity

| Column         | Type | What it means                                                                                                                                                                                                                                                                                                       |
| -------------- | ---- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `ticker`       | text | Trading symbol of the minority stock the mid-tier sold in the first step. It is the human handle for the row, **but not its identity** — a second step routinely keeps the same ticker and changes the underlying registrant. Never match two runs on ticker; match on `cik`.                                        |
| `company_name` | text | The **mid-tier stock holding company** — the SEC registrant, and the entity the ticker belongs to. Spelled the way the SEC has it, which is sometimes upper-case or abbreviated (`TFS Financial CORP`). Deliberately not tidied up: this is the string you can paste into EDGAR search and find the company with.     |
| `bank_name`    | text | The operating bank or thrift underneath the mid-tier. This is FDIC's legal name, so it can differ in capitalisation and abbreviation from the name on the branch (`Oconee Federal S&L Assoc.`). Blank means no FDIC match was found, not that there is no bank.                                                       |
| `mhc_name`     | text | The top-tier **mutual holding company** — the non-stock entity holding the majority stake, the one that cannot be bought. Read out of the company's own filings, e.g. `Rhinebeck Bancorp, MHC`. The word "MHC" appearing here is a *result*, never the reason the row was included; see [How the list is built](#how-the-list-is-built). |
| `cik`          | text | **The primary key.** The SEC's ten-digit Central Index Key for the mid-tier registrant, e.g. `0001751783`. It survives ticker changes, name changes and charter changes, which is why the whole pipeline is keyed on it. Stored as text so Excel keeps the leading zeros.                                             |
| `rssd`         | text | The Federal Reserve's identifier for the institution. Blank when the Fed's bulk data was skipped or unavailable for that run (check `Run Metadata`), or when no confident match was made — there is **no official crosswalk** between Fed and SEC identifiers, so this is matched heuristically. A blank here says nothing about whether the row is correct. |
| `fdic_cert`    | text | The bank's FDIC certificate number — the key to look it up in FDIC BankFind if you want to pull financials. Blank when no FDIC match was made.                                                                                                                                                                       |

### Status — where the company is in the second step

| Column              | Type | What it means                                                                                                                                                                                                                                                                                                     |
| ------------------- | ---- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `status`            | text (fixed set) | Where the company sits in the second-step sequence. Four possible values, explained below. This is the column the sheet is sorted by, and `ANNOUNCED` / `IN_OFFERING` rows get a light yellow fill.                                                                                                    |
| `status_date`       | date | The date of the filing that put the row into its current status — the 8-K, the successor's S-1, the prospectus. **Blank for `MHC_ACTIVE`**, which is the steady state and has no triggering event.                                                                                                                 |
| `successor_cik`     | text | The SEC identifier of the **newly formed successor company** — usually a brand-new Maryland corporation — once a second step is genuinely under way. Blank for `MHC_ACTIVE`. A value here is the strongest available confirmation that a second step is real rather than talked about: it means the successor exists at the SEC and is filing. |
| `status_source_url` | link | Direct link to the filing that set the status. Blank for `MHC_ACTIVE`; **present on every row that is not `MHC_ACTIVE`**. If you doubt a status, open this first.                                                                                                                                                  |

The four `status` values, in the order they sort:

| Value         | What triggers it                                                                                    | What it means for you                                                                                                                        |
| ------------- | --------------------------------------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------- |
| `ANNOUNCED`   | An 8-K carrying a *Plan of Conversion and Reorganization*                                           | The board has adopted a plan. Nothing has been filed as an offering yet. This is the earliest public signal there is.                         |
| `IN_OFFERING` | A registration statement filed by a **newly formed company** for the same bank, or its prospectus   | The offering is live and `successor_cik` is populated. This row can become `CONVERTED` between two runs — compare runs, don't rely on memory. |
| `MHC_ACTIVE`  | No second-step evidence found                                                                       | The steady state, and most of the list. Still a first-step MHC.                                                                              |
| `CONVERTED`   | A completion 8-K, the successor registering its shares, or the old registrant deregistering         | The second step has closed. **Removed from `MHC Universe` and shown on `Audit`** — the status exists so the Audit sheet can say *why* a name left the list. |

### The finding itself

| Column              | Type             | What it means                                                                                                                                                                                                                                                                                                                                       |
| ------------------- | ---------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `mhc_ownership_pct` | percentage       | **The headline number.** How much of the mid-tier the MHC owns, taken from the beneficial-ownership table in the company's proxy statement. Displays as `63.4%`; stored as the fraction `0.634` in both files. For a live MHC it is above 50% by definition — the closer it sits to 51%, the less room the MHC has to sell into a second step. Blank when the proxy check did not fire, in which case the row rests on the other two checks and is still valid. |
| `checks_passed`     | text             | Which of the three independent tests found MHC evidence, e.g. `A,B`. **A** = the structural language in the annual report. **B** = a majority MHC holder in the proxy ownership table. **C** = the MHC filing insider forms as a 10%+ owner. **At least two must agree** before a row reaches the main sheet. This column is the audit trail: it tells you exactly what a given row stands on. |
| `confidence`        | text (fixed set) | `HIGH` = all three tests fired. `MEDIUM` = two. `LOW` = one, which never reaches the main sheet and appears on `Audit` instead. **`MEDIUM` is the normal, expected value** — most companies fire A and B, and C only fires when the MHC has filed insider forms recently. Do not read `MEDIUM` as doubtful.                                          |
| `latest_10k_url`    | link             | Direct link to the annual report the finding was actually read from. **Check its date before trusting a row** — for a company that has deregistered from SEC reporting this can be years old (see [Before you trust a row](#before-you-trust-a-row)).                                                                                                |
| `first_step_year`   | number           | The year the first step completed, taken from the annual report **only where it is stated explicitly**. Blank is common and means "the filing doesn't say", not "recent" and not "unknown vintage". Check how many rows are populated before using this column for anything quantitative.                                                            |

### Background detail

These columns are enrichment. None of them is ever used to decide whether a company belongs on the
list.

| Column             | Type      | What it means                                                                                                                                                                                                                                                                                                        |
| ------------------ | --------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `state`            | text      | Two-letter state of the bank, from FDIC; falls back to the state given by whichever source first surfaced the company.                                                                                                                                                                                               |
| `exchange`         | text      | The listing venue the SEC records for this ticker: `Nasdaq`, `NYSE`, `NYSE American`, `OTC`. **Blank means the SEC records none — read that as unknown, not as "not listed"**, which is normal for a company that moved to OTC while still filing annual reports. This column drives the OTC filter, which is why that filter is approximate at the margin. |
| `total_assets_usd` | number    | The **bank's** total assets in whole dollars, from FDIC as of its most recent reported quarter — so it lags, and it is not the holding company's balance sheet. Displays as `$1,284,609,000`. Blank when no FDIC match was made.                                                                                       |
| `last_verified`    | timestamp | When this row was built, in UTC. This is the **run** time, not the age of the evidence — for that, look at `status_date` and the date of the filing behind `latest_10k_url`.                                                                                                                                          |

### `exclusion_reason` — Audit sheet only

Free text, one per row, naming the rule that fired. Every company that was found but did not make it
onto the main sheet has one. The recurring values:

| The reason begins…                                  | What happened                                                                                                                                        |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `no traded ticker in EDGAR`                         | A genuine mutual holding company with no public stock at all (Dollar Mutual Bancorp, First Mutual Holding Co). Real MHC, but it never did a stock first step, so there is nothing to buy. |
| `latest <form> … describes a COMPLETED second step` | The company's own filings say the second step already closed — whatever the entity is still legally named.                                            |
| `status CONVERTED`                                  | Caught by the status logic: a successor company is filing, or the old registrant has deregistered.                                                    |
| `confidence LOW: only check <X> fired`              | One of the three tests, not two. Not enough to assert. **This is the bucket to read first if a name you expected is missing.**                        |
| `no MHC evidence`                                   | None of the three tests found anything in the latest annual report, proxy, or insider filings.                                                        |
| `standard (one-step) conversion`                    | The bank sold 100% at once and no MHC tier ever existed. Out of scope by definition.                                                                  |
| `not exchange-listed and no periodic report since…` | Dropped because you left the OTC question at its default. Re-run with OTC included to see these.                                                      |
| `status <X> excluded … include_announced=false`     | You answered "no" to the announced-second-steps question. The row is real and live; you asked not to see it.                                          |
| `bank subsidiary … is not active per FDIC`          | The underlying bank is no longer an active FDIC institution.                                                                                          |
| `<source> row not matched to an EDGAR filer`        | A name from a regulator's list that could not be tied to an SEC filer, so it was never classifiable. This is a **coverage** problem, not a judgment about the company. |
| `EDGAR submissions unavailable for CIK`             | A transient failure fetching from the SEC. Re-run; if it persists, see the technical reference.                                                       |

A name on **neither** sheet was never found in the first place. That is a coverage gap, and it is the
one failure the Audit sheet cannot show you — see the sanity checks below.

---

## Sanity-checking a run

**Expected size.** On the default settings (exchange-listed only), expect **high single digits to low
teens**. The universe really is that small and turns over slowly; a November 2024 RP Financial
appraisal counted nine publicly traded MHCs in total.

- **If you get around 50 rows, the tool is broken** — almost certainly it has started trusting
  company names again.
- **If you get 2 or 3, you have a coverage gap**, most likely a failed bulk download from the Fed
  combined with a stale seed list. Check the `Run Metadata` sheet for warnings.

Either way, read `Audit` and `Run Metadata` before acting on the output.

**Comparing runs.** Because this list changes so rarely, the *change* is the signal. Run
`run.bat --diff-against` and it will compare against your previous file and report only what moved —
status changes, ownership changes, arrivals and departures. That is far more reliable than eyeballing
two spreadsheets, and it is the right way to catch a row going from `IN_OFFERING` to `CONVERTED`.

---

## Before you trust a row

- **One company's evidence is permanently stale, by design.** Oconee Federal Financial (OFED)
  voluntarily left Nasdaq for OTCQX and deregistered from SEC reporting in 2023. Its last annual
  report is dated September 2022. It is still a live MHC, but it is classified from a four-year-old
  filing and **that evidence will never refresh**. Treat its row as "last known good", not as current.
- **The OTC filter is approximate at the margin.** A few companies drop from Nasdaq to OTC to cut
  costs while continuing to file with the SEC. Rather than filter on the exchange field — which would
  silently delete those companies the moment they delist, and which the SEC updates late anyway — the
  tool filters on whether the company is still actively filing. That survives a delisting; a literal
  exchange match does not. The cost is that "exclude OTC" is a good approximation rather than a
  precise rule.
- **Announced second steps are timing-sensitive.** A row can go from `IN_OFFERING` to `CONVERTED`
  between two runs. Use the diff, not your memory.
- **A charter change on its own proves nothing.** Charter conversions often ride along with second
  steps — Lake Shore went from a federal savings bank to a New York commercial bank as part of its
  second step, changing regulator, entity type and FDIC charter class all at once — but a charter
  change by itself is not evidence that a conversion happened.
- **Columbia Financial (CLBK) converted on 2026-07-20 and is now on `Audit` as `CONVERTED`.** Its
  successor registered on 2026-07-21 and the old registrant deregistered the same day. Its absence
  from the main sheet is correct, not a bug. It is deliberately kept in the seed list as a live test
  that successor detection still works.
- **There is a paid shortcut.** S&P Global Market Intelligence maintains this exact screen natively.
  If you have institutional access it is a one-query answer and makes an excellent check on this
  tool's output. This tool does not use it and never calls it.

---

## How the list is built

You do not need this section to use the output, but it is the reason to trust it.

### Why the two obvious approaches don't work

**Classifying on the company's name doesn't work.** Legal names outlive the structure. The New York
Fed's supervised-companies list as of 31 December 2025 still names "1895 Bancorp of Wisconsin, MHC"
(BCOW) and "First Seacoast Bancorp, MHC" (FSEA) — both completed their second steps years ago.
Anything keying on the string "MHC" in a name reports them as live. Every decision here is made from
filing content, never from a name.

**Keying on the ticker doesn't work either.** In a second step, a brand-new corporation is formed as
the successor and receives its own SEC identifier, while frequently **keeping the same ticker**. Lake
Shore Bancorp (LSBK) completed its second step on 2025-07-18 and now files under a new registrant;
the ticker never changed. Anything tracking tickers sees no event at all. That new-registrant pattern
is the cleanest completion detector available, and it is why identity here is keyed on the SEC
identifier.

Symmetrically, several genuine mutual holding companies have **no public stock whatsoever** — Dollar
Mutual Bancorp, First Mutual Holding Co, Hometown Financial Group MHC. They never did a first step in
the stock-issuance sense, so the "must have a traded ticker" filter removes them.

### The three tests (§6)

All three run on every candidate, and **at least two must agree** before a company reaches the main
sheet. `checks_passed` records which fired.

| Test  | What it looks at                | What it looks for                                                                                                                          |
| ----- | ------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------- |
| **A** | The latest annual report (10-K) | The standard two-tier MHC structure language. It is remarkably consistent across companies because the same few law firms draft these documents. |
| **B** | The latest proxy statement      | A holder in the beneficial-ownership table whose name matches an MHC pattern, holding more than 50%. The percentage becomes `mhc_ownership_pct`. |
| **C** | Insider filings (Forms 3 and 4) | The MHC itself filing as a 10%+ beneficial owner. Structured, cheap, and a good tiebreaker.                                                 |

Four negative filters then apply: no traded ticker, filings describing a *completed* second step, an
inactive bank subsidiary, and — if you left the OTC question at its default — companies that are not
exchange-listed. Everything a filter removes lands on `Audit` with the reason.

### Where the data comes from

| Source                                    | Role                                                                     |
| ----------------------------------------- | ------------------------------------------------------------------------ |
| **SEC EDGAR**                             | Where the determination is actually made — annual reports, proxies, insider filings, 8-Ks, registration statements. |
| **FFIEC / Federal Reserve bulk data**     | Structural ownership chains. Closes the coverage gap left by the NY Fed list.                                       |
| **NY Fed supervised companies list**      | A cheap starting list of candidates. Never treated as ground truth.                                                 |
| **FDIC BankFind**                         | Enrichment only: assets, state, charter class, and whether the bank is still active. It has no MHC flag.            |
| **Thrift IPO appraisal exhibits**         | A free, human-audited roster (RP Financial, Feldman) used as an independent cross-check on the audit sheet.         |

Every source, the URL it was read from, and when it was read are recorded on the `Run Metadata`
sheet of every run.

---
---

## Technical reference

Everything below is for maintaining the tool rather than reading its output.

### Command-line flags

`run.bat` passes every argument straight through, so `run.bat --reconfigure` is exactly
`python src\main.py --reconfigure`. Quote anything containing a space.

| Flag                    | Effect                                                                                                                                                         |
| ----------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `--reconfigure`         | Re-run the five-question interview and rewrite `config.yaml`.                                                                                                  |
| `--full-rebuild`        | Ignore all cached reads; still writes fresh cache entries. Slow, authoritative.                                                                                |
| `--refresh-edgar`       | Re-fetch EDGAR only; keep the NIC and NY Fed caches.                                                                                                           |
| `--non-interactive`     | Never prompt. Uses the environment, then `config.yaml`, then the defaults.                                                                                     |
| `--skip-nic`            | Skip the FFIEC NIC bulk download entirely (see the caveat below).                                                                                              |
| `--diff-against [PATH]` | Diff this run against a previous CSV. With no PATH, picks the most recent CSV in the output dir. Given how rarely this list changes, the delta _is_ the signal. |
| `--output-dir DIR`      | Override the configured output directory for this run.                                                                                                         |
| `--config PATH`         | Use a config file other than `./config.yaml`.                                                                                                                  |
| `--limit N`             | Classify at most N candidates. Debugging aid; the result is incomplete by construction.                                                                        |
| `-v` / `-vv`            | Verbose / debug logging.                                                                                                                                       |

```bat
run.bat
run.bat --reconfigure
run.bat --full-rebuild -v
run.bat --skip-nic --diff-against "output\mhc_universe_2026-07-01.csv"
```

### What `run.bat` actually does

It locates Python 3.10+ (preferring the `py` launcher), creates `.venv` if it is missing, activates
it, installs `requirements.txt` **only when requirements.txt has changed since the last successful
install**, then runs `src\main.py`. It pauses on both success and failure so a double-click user can
read the result. No admin rights are needed; cold start is the only slow run.

### SEC User-Agent

design.md §3 made the **SEC EDGAR User-Agent** question 1, mandatory and with no default. It is now
hardcoded to `Euen Gunn euen@phosphites.com` (`config.DEFAULT_SEC_USER_AGENT`) and is not asked
about. SEC requires a descriptive User-Agent carrying a real contact email — without one it will 403
and rate-limit aggressively — so the value is still validated: override it by setting
`SEC_USER_AGENT` or by editing `sec_user_agent` in `config.yaml`, and an override that is not a real
`Name email@domain.tld` is rejected loudly rather than silently replaced.

### Unattended runs

Pass `--non-interactive`. Configuration is taken from the environment (`SEC_USER_AGENT`,
`MHC_CACHE_MODE`, `MHC_CACHE_TTL_DAYS`, `MHC_INCLUDE_ANNOUNCED`, `MHC_INCLUDE_OTC`,
`MHC_OUTPUT_DIR`), then `config.yaml`, then the defaults — so it runs with no config file and no
environment at all.

### Data source caveats

| Source                                                      | Caveats                                                                                                                                                                                                                                                                                        |
| ----------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| NY Fed supervised S&LHC list (PDF, quarterly)               | Savings & loan holding companies only — state-chartered savings banks in MHC form are supervised as _bank_ holding companies and are absent (Bogota, Rhinebeck, Pioneer, Winchester). Misses roughly a third of the universe. Names are stale (BCOW, FSEA). Good seed, unusable as ground truth. |
| FFIEC NPW / NIC bulk CSVs                                   | **Throttles hard and returns 403 after a few requests.** See below. Hundreds of MB unzipped.                                                                                                                                                                                                    |
| SEC EDGAR (submissions, full-text search, filing documents) | Requires the configured User-Agent on every request; 10 req/sec ceiling with backoff on 403/429.                                                                                                                                                                                                |
| FDIC BankFind                                               | Has no MHC flag. Never classify from it.                                                                                                                                                                                                                                                       |
| S-1 EX-99.3 appraisal exhibits (RP Financial / Feldman)     | Refreshed only when a new thrift IPO prices.                                                                                                                                                                                                                                                   |

**FFIEC NIC throttling.** The NIC endpoints rate-limit aggressively and start returning 403 after a
handful of requests. The pipeline **degrades gracefully**: a NIC failure is recorded on the
`Run Metadata` sheet and the run continues on the NY Fed seed, the curated seed, and the EDGAR
full-text sweep. It does not abort. `--skip-nic` skips the source outright, which is the right
answer if you are iterating on the classifier and do not need the structural chain walk. Losing NIC
costs you coverage of entities that appear in neither the NY Fed list nor the seed file, so do not
skip it for a production run.

**Correction to §4.2 of the spec.** The NIC bulk-download URLs given in `design.md` are wrong. The
`https://www.ffiec.gov/npw/StaticData/DataDownload/*.zip` paths do not exist. The working endpoints,
and the ones `src/sources/nic.py` actually calls, are:

```
https://www.ffiec.gov/npw/FinancialReport/ReturnRelationshipsZipFileCSV
https://www.ffiec.gov/npw/FinancialReport/ReturnAttributesActiveZipFileCSV
https://www.ffiec.gov/npw/FinancialReport/ReturnTransformationZipFileCSV
```

**Curated seed.** `data/known_mhc_seed.yaml` lists the known first-step names that discovery alone
would miss (notably Bogota, Winchester and Rhinebeck, none of which are on the NY Fed list). Read
its header before editing it: it is a list of **candidates, not an allowlist**. Every seeded entry
must still pass §6 classification against live filings; one that fails lands on `Audit` with a
reason and is never promoted into the primary output unclassified.

### Caching

Content-addressed and filesystem-backed under `cache/`, keyed by URL hash (§8):

```
cache/
├── edgar/{sha256(url)}.json|.html  + .meta.json   {url, fetched_at, etag, status}
├── nic/{yyyy-mm-dd}/*.csv
├── nyfed/{yyyy-mm-dd}.pdf
└── parsed/{cik}_{form}_{accession}.json           extracted fields only
```

`cache/` is gitignored. EDGAR requests honor `ETag` / `If-None-Match` and `Last-Modified`; a 304
refreshes the timestamp without re-downloading. Filing documents use the configured TTL (default 7
days); the NIC bulk data and the NY Fed PDF use 30 days since they only update quarterly. Parsed
extractions are cached separately from raw documents, so changing a classification regex re-parses
without re-downloading hundreds of filings.

To bust it:

- `run.bat --refresh-edgar` — re-fetch EDGAR, keep NIC and NY Fed.
- `run.bat --full-rebuild` — bypass every cached read (writes still happen).
- Delete `cache/` — equivalent to a full rebuild plus a cold NIC download. Deleting only
  `cache/parsed/` forces re-extraction from documents you already have on disk, which is the cheap
  option when you have changed a regex.

### Output format details

CSV is UTF-8 **with BOM** (so Excel on Windows opens it cleanly by double-click), CRLF line endings,
and every string quoted; numbers are written unquoted so they stay numeric for Excel and pandas.

XLSX formatting (design.md §10.3): Arial 10 throughout with a bold header row, freeze panes at `A2`,
autofilter on the header, column widths sized to content and capped around 45 characters,
`mhc_ownership_pct` stored as a fraction under a `0.0%` format, `total_assets_usd` under `$#,##0`,
dates as `yyyy-mm-dd`, identifier columns (`cik`, `successor_cik`, `rssd`, `fdic_cert`) under a text
format so Excel keeps leading zeros and stops offering to convert them, a light yellow fill on
`ANNOUNCED` and `IN_OFFERING` rows, real hyperlinks on the two URL columns, and no formulas anywhere.

The column order in `src/models.py` **is** the column order in the output — `ROW_COLUMNS` is derived
from the `Row` dataclass, so `output.py` cannot drift from the spec. Reordering those fields
reorders the spreadsheet.

### `config.yaml`

Generated on first run and **gitignored**: it records the answers to the interview plus the
`sec_user_agent` in force, which is a contact email. Do not commit it; each user answers the
interview once on their own machine. Regenerate it at any time with `run.bat --reconfigure`.

### Rebuilding this document

`README.html` is generated from `README.md` by double-clicking **`build-readme.bat`**. The renderer
(`tools/md2html.py`) is standard-library-only on purpose, so the documentation can be rebuilt on a
machine that has never run the screener — no `.venv`, no pip, no network. The output is a single
self-contained file: styles inlined, no scripts, no external requests, with a print stylesheet and a
dark mode. Edit the Markdown, never the HTML.

```bat
build-readme.bat                    rebuilds README.html
build-readme.bat design.md          renders design.md too, and links the two together
```
