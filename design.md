# Build Spec: MHC First-Step / Second-Step Conversion Screener

**Audience:** a coding agent building this from scratch.
**Goal:** produce a maintained list of U.S. banks/thrifts that have completed a **first-step**
(minority stock) conversion into a mutual holding company structure but have **not** completed a
**second-step** (full) conversion.

Read this whole document before writing code. Section 11 lists known false positives that a naive
implementation will produce; treat them as the acceptance test.

---

## 1. Definitions (get these right or the output is meaningless)

| Term                       | Meaning                                                                                                                                                                                                                                            |
| -------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| **Mutual**                 | Depositor-owned savings bank/thrift. No stock. Not in scope.                                                                                                                                                                                       |
| **Standard conversion**    | Mutual sells 100% of stock at once. No MHC ever exists. **Out of scope** (e.g. NSTS, CLST, TCBS, ECBK).                                                                                                                                            |
| **First-step conversion**  | Mutual reorganizes into a two-tier MHC structure: a top-tier non-stock MHC, a mid-tier stock holding company, and the bank. The mid-tier sells a _minority_ (typically 40-49%) to the public; the MHC keeps 51%+. **This is the entry condition.** |
| **Second-step conversion** | The MHC dissolves; its shares are cancelled and re-sold to the public. Company becomes fully public. **This is the exit condition.**                                                                                                               |
| **Target universe**        | Entities that are past step 1 and before step 2 completion.                                                                                                                                                                                        |

**Critical nuance:** a company that has _announced_ a second step is still in the universe until the
conversion **closes**. Model this as a status field, not a boolean. Investors care most about the
announced-but-not-closed bucket.

**Second critical nuance:** many MHCs exist with **no public stock at all** (e.g. Hometown Financial
Group MHC, Dollar Mutual Bancorp, First Mutual Holding Co). Those never did a first step in the
stock-issuance sense. **Exclude anything without a traded ticker.**

---

## 2. Deliverables

```
mhc-screener/
├── run.bat                  # Windows entry point (spec in §9)
├── requirements.txt
├── config.yaml              # generated on first run from the startup interview
├── src/
│   ├── main.py              # orchestrator + startup interview
│   ├── sources/
│   │   ├── nyfed.py         # NY Fed SLHC PDF
│   │   ├── nic.py           # FFIEC NPW/NIC bulk data
│   │   ├── edgar.py         # SEC EDGAR (FTS, submissions, filings)
│   │   └── fdic.py          # FDIC BankFind enrichment
│   ├── classify.py          # MHC / not-MHC determination
│   ├── status.py            # second-step state machine
│   ├── cache.py             # see §8
│   └── output.py            # CSV + XLSX writers
├── cache/                   # gitignored
└── output/
    ├── mhc_universe_YYYY-MM-DD.csv
    └── mhc_universe_YYYY-MM-DD.xlsx
```

---

## 3. Startup interview

`main.py` must run an interactive prompt on first launch (and whenever `config.yaml` is absent or
`--reconfigure` is passed). Write answers to `config.yaml`; on subsequent runs, load silently unless
`--reconfigure`. Every prompt needs a sensible default selectable with Enter.

Ask exactly these:

1. **SEC EDGAR User-Agent string.** SEC requires a descriptive UA with a contact email or it will
   403/rate-limit aggressively. Prompt: `Name Email (e.g. "Euen Gunn euen@phosphites.com")`.
   **No default. This is mandatory.** Persist it.
2. **Cache mode.** `[1] Use cache where fresh (default)  [2] Refresh EDGAR only  [3] Full rebuild`.
3. **Cache TTL in days** for filing documents. Default 7.
4. **Include announced-but-not-closed second steps?** `[Y/n]`, default Y. If N, drop status
   `ANNOUNCED` and `IN_OFFERING` rows from the primary sheet (still keep them on the audit sheet).
5. **Include OTC / non-exchange-listed filers?** `[y/N]`, default N. Several MHC mid-tiers trade OTC
   only (e.g. ABBB, GVFF, MFDB). Defaulting off keeps the list to Nasdaq/NYSE names; turning it on
   roughly doubles the count and adds names with unreliable pricing.
6. **Output directory.** Default `./output`.

If `--non-interactive` is passed and `config.yaml` is missing, fail with a clear message naming the
required env vars (`SEC_USER_AGENT` at minimum). Do not silently proceed with a fake UA.

---

## 4. Data sources

### 4.1 NY Fed supervised S&LHC list (seed, cheap)

```
https://www.newyorkfed.org/medialibrary/media/aboutthefed/SLHCList.pdf
```

Quarterly PDF. Columns: _Name of Holding Company or Mid-Tier Stock Holding Company_ | _Name of
Institution_ | _Ticker Symbol_ | _RSSD_. Parse with `pdfplumber`; rows wrap across lines, so join
continuation lines before splitting on whitespace-runs. The header repeats on every page.

**Two limitations you must design around:**

- **Coverage gap.** Only savings & loan holding companies. State-chartered savings banks in MHC form
  are regulated as **bank** holding companies and do **not** appear. This omits Bogota (NJ),
  Rhinebeck (NY), Pioneer (NY), and Winchester (MA), among others. The NY Fed list alone will miss
  roughly a third of the universe.
- **Stale legal names.** Entity names persist after the MHC dissolves. The Dec 31 2025 edition still
  lists "1895 Bancorp of Wisconsin, MHC" and "First Seacoast Bancorp, MHC" despite both having
  completed second steps years earlier. **Never classify on the name containing "MHC".**

Good seed. Unusable as ground truth.

### 4.2 FFIEC NPW / NIC (structural truth, closes the coverage gap)

Profiles: `https://www.ffiec.gov/npw/Institution/Profile/{RSSD}`
Bulk download page: `https://www.ffiec.gov/npw/FinancialReport/DataDownload`

Pull the bulk ZIP and use:

- `CSV_ATTRIBUTES_ACTIVE.CSV` — entity names, RSSD, entity type, charter type, state.
- `CSV_RELATIONSHIPS.CSV` — parent/child chains with `PCT_EQUITY`, `CTRL_IND`, and effective dates.
  **This is the key file.** Walk it to find `top-tier holder -> mid-tier holding co -> bank` chains.
- `CSV_TRANSFORMATIONS.CSV` — mergers, dissolutions, charter changes. When an MHC's RSSD terminates,
  that is a structural second-step signal.

Covers BHC and SLHC alike, so it fixes the NY Fed gap. Note the bulk file is large (hundreds of MB
unzipped); cache the parsed subset, not the raw ZIP.

### 4.3 SEC EDGAR (ground truth, where the determination is made)

**Required header on every request:** `User-Agent: <from startup interview>`. Rate limit: 10 req/sec.
Back off on 403/429.

- **Ticker/CIK map:** `https://www.sec.gov/files/company_tickers.json`
- **Submissions per filer:** `https://data.sec.gov/submissions/CIK##########.json` (zero-padded to 10)
- **Full-text search:** `https://efts.sec.gov/LATEST/search-index?q=<phrase>&forms=10-K&startdt=&enddt=&from=`
  JSON, no auth, no captcha. `from` paginates up to 10,000 hits. Phrases go in URL-encoded double
  quotes. This is the fastest way to sweep for MHC boilerplate across all filers at once.
- **Filing documents:** `https://www.sec.gov/Archives/edgar/data/{cik}/{accession_no_dashes}/{file}`

### 4.4 FDIC BankFind (enrichment only)

```
https://banks.data.fdic.gov/api/institutions?filters=...&fields=CERT,NAME,CITY,STALP,ASSET,CHARTER,ACTIVE
```

Has no MHC flag. Use it for assets, state, charter class, and to sanity-check that the bank is still
active. Do not classify from it.

### 4.5 Appraisal exhibits (free periodic ground truth, use as audit)

Every thrift conversion S-1 carries an RP Financial or Feldman Financial appraisal as **EX-99.3**.
Chapter IV contains an explicit table of every publicly-traded MHC on a fully-converted basis (RP's
Tables 4.5 / 4.6, titled along the lines of _"MHC Institutions Implied Pricing Ratios, Full
Conversion Basis"_). These are human-audited rosters, refreshed with every new thrift IPO.

Find the newest one via EDGAR FTS: `q="publicly-traded MHCs"&forms=S-1`. Parse the name column and
diff it against your pipeline output. A mismatch means your classifier drifted.

Reference point: the Winchester Bancorp appraisal (Nov 6, 2024) states there were **nine**
publicly-traded MHCs in total at that date. If your pipeline returns 40, you have a bug. If it
returns 2, you have a coverage gap.

### 4.6 Paid shortcut (mention in README, do not depend on it)

S&P Global Market Intelligence maintains this exact screen natively. If the user has institutional
access, it is a one-query answer worth using as a validation set.

---

## 5. Pipeline

```
STAGE 1  seed        NY Fed PDF + NIC relationships  ->  candidate RSSDs
STAGE 2  broaden     EDGAR FTS sweep for MHC boilerplate  ->  candidate CIKs
STAGE 3  map         RSSD <-> CIK <-> ticker (name fuzzy-match + FDIC CERT bridge)
STAGE 4  classify    latest 10-K + latest DEF 14A  ->  IS_MHC true/false  (§6)
STAGE 5  status      8-K / S-1 / 424B3 scan  ->  status enum  (§7)
STAGE 6  enrich      FDIC assets, exchange, price/shares if available
STAGE 7  audit       diff vs newest EX-99.3 appraisal roster
STAGE 8  output      CSV + XLSX  (§10)
```

Stage 3 is the hard one. RSSD-to-CIK has no official crosswalk. Match on normalized institution
name plus state, then confirm via the FDIC CERT appearing in the filer's 10-K, or via the bank
subsidiary name appearing in EDGAR's `submissions` `companyName`/former names. Log every unmatched
seed row to the audit sheet rather than dropping it silently.

---

## 6. Classification logic (Stage 4)

Run all three checks. Require **at least two** to agree before marking `IS_MHC = True`, and record
which fired.

**Check A: 10-K boilerplate.** The language is remarkably stable across filers because the same few
law firms (Luse Gorman, Kilpatrick Townsend) draft these. Case-insensitive regex on the latest 10-K:

```
r"will,\s*for\s*as\s*long\s*as\s*it\s*is\s*in\s*existence,\s*own\s*a\s*majority\s*of\s*the\s*outstanding\s*shares"
r"\b[A-Z][\w\s,\.]{2,60},\s*MHC\b"
r"two[-\s]tier\s+mutual\s+holding\s+company\s+(structure|form)"
r"as\s+a\s+mutual\s+holding\s+company,\s*[\w\s,\.]+\s*will\s*be\s*a\s*non-stock\s*company"
```

**Check B: DEF 14A beneficial ownership table.** Parse the security-ownership table; look for a
holder whose name matches `(MHC|M\.H\.C\.|Mutual Holding Company)` with a percentage `> 50`.
Capture that percentage as `mhc_ownership_pct`. This is the single most useful output column.

**Check C: Forms 3/4.** The MHC files as a 10%+ beneficial owner. Pull the filer's ownership
filings from `submissions` and check for a reporting owner with an MHC-pattern name. Structured,
cheap, and a good tiebreaker.

**Negative filters (apply before output):**

- No traded ticker -> drop (removes non-stock MHCs like Dollar Mutual Bancorp).
- Latest 10-K/10-Q describes a _completed_ second step -> drop, record on audit sheet.
- Bank subsidiary inactive per FDIC -> drop.
- If `include_otc` is false, drop rows whose exchange is not Nasdaq/NYSE/NYSE American.

**Do not** classify on entity name alone. That is the single largest source of false positives.

---

## 7. Second-step status state machine (Stage 5)

```
MHC_ACTIVE
   -> ANNOUNCED        8-K Item 8.01 with an exhibit titled
                       "Plan of Conversion and Reorganization"
   -> IN_OFFERING      S-1 filed by a NEWLY FORMED entity (new CIK) with
                       the same bank name; or 424B3 for that entity
   -> CONVERTED        completion 8-K / first 10-Q under the new registrant
                       -> drop from primary output
```

**The new-CIK pattern is your cleanest detector, and also the thing that breaks naive ticker
tracking.** In a second step, a brand-new Maryland corporation is formed as successor and gets its
own CIK, while frequently **keeping the same ticker**. Examples: Lake Shore Bancorp's successor
filed under CIK 2059653 while still trading as LSBK; Columbia Financial's successor is likewise a
newly formed Maryland corporation still trading as CLBK. If you key on ticker alone, a converted
company looks unchanged.

Detect by searching EDGAR company names for `<bank name> Bancorp` / `<bank name> Financial` with a
CIK numerically much higher than the incumbent's, filing an S-1 whose prospectus body contains
`"conversion of <X>, MHC from the mutual holding company to the stock holding company form"`.

Populate `status_date` and `status_source_url` for every non-`MHC_ACTIVE` row.

---

## 8. Caching

Content-addressed, filesystem-backed, keyed by URL hash:

```
cache/
├── edgar/{sha256(url)}.json|.html   + .meta.json  {url, fetched_at, etag, status}
├── nic/{yyyy-mm-dd}/*.csv
├── nyfed/{yyyy-mm-dd}.pdf
└── parsed/{cik}_{form}_{accession}.json     # extracted fields only
```

Rules:

- Honor `ETag` / `If-None-Match` and `Last-Modified` on EDGAR requests; a 304 refreshes the meta
  timestamp without re-downloading.
- TTL from config (default 7 days) applies to filing documents. NIC bulk and the NY Fed PDF get a
  30-day TTL since they update quarterly.
- Cache the **parsed** extraction separately from the raw document. Re-running with a changed regex
  should not re-download 400 filings.
- `--full-rebuild` bypasses reads but still writes.

---

## 9. `run.bat` specification

Windows batch. Idempotent. Must work from a double-click in Explorer and from a terminal.

```bat
@echo off
setlocal

cd /d "%~dp0"

REM 1. Locate Python 3.10+; prefer the py launcher, fall back to python on PATH.
REM    If neither is found, print a link to python.org and exit 1.

REM 2. Create .venv if missing:  py -3 -m venv .venv

REM 3. Activate:  call .venv\Scripts\activate.bat

REM 4. Install deps only when requirements.txt is newer than .venv\.deps-stamp
REM    python -m pip install --upgrade pip
REM    python -m pip install -r requirements.txt
REM    then touch .venv\.deps-stamp

REM 5. Run:  python src\main.py %*

REM 6. On non-zero exit, print the error and PAUSE so a double-click user can read it.
REM    On success, echo the output paths and PAUSE.

endlocal
```

Requirements:

- Pass through any CLI args (`%*`) so `run.bat --reconfigure` and `run.bat --full-rebuild` work.
- Never `pip install` on every run; gate it on the stamp file. Cold start should be the only slow one.
- Handle paths containing spaces (quote everything).
- Do not require admin rights.

`requirements.txt`: `requests`, `pdfplumber`, `pandas`, `openpyxl`, `lxml`, `beautifulsoup4`,
`pyyaml`, `python-dateutil`, `tenacity` (retry/backoff). Pin minor versions.

---

## 10. Output

Write **both** files, same data, timestamped filenames, to the configured output dir.

### 10.1 Column schema (identical in CSV and XLSX)

| Column              | Type     | Notes                                                    |
| ------------------- | -------- | -------------------------------------------------------- |
| `ticker`            | str      |                                                          |
| `company_name`      | str      | Mid-tier stock holding company                           |
| `bank_name`         | str      | Operating subsidiary                                     |
| `mhc_name`          | str      | Top-tier mutual holding company                          |
| `status`            | enum     | `MHC_ACTIVE` / `ANNOUNCED` / `IN_OFFERING`               |
| `status_date`       | date     | Date of the triggering filing                            |
| `mhc_ownership_pct` | float    | From DEF 14A; the headline number                        |
| `state`             | str      |                                                          |
| `exchange`          | str      |                                                          |
| `total_assets_usd`  | int      | FDIC                                                     |
| `first_step_year`   | int      | From 10-K reorganization language where extractable      |
| `cik`               | str      | Mid-tier                                                 |
| `successor_cik`     | str      | Populated once a second step is in flight                |
| `rssd`              | str      |                                                          |
| `fdic_cert`         | str      |                                                          |
| `checks_passed`     | str      | e.g. `A,B` (see §6)                                      |
| `confidence`        | enum     | `HIGH` (3 checks) / `MEDIUM` (2) / `LOW` (1, audit only) |
| `latest_10k_url`    | url      |                                                          |
| `status_source_url` | url      |                                                          |
| `last_verified`     | datetime |                                                          |

Sort by `status` (ANNOUNCED and IN_OFFERING first, since those are the actionable ones), then by
`mhc_ownership_pct` descending.

### 10.2 CSV

UTF-8 with BOM (so Excel opens it cleanly on Windows), `\r\n`, quote-all-strings.

### 10.3 XLSX (openpyxl)

Three sheets:

1. **`MHC Universe`** — the schema above, filtered per config.
2. **`Audit`** — rows that were excluded and why: `LOW` confidence, unmatched seed rows, entities
   dropped for a completed second step, non-stock MHCs. One `exclusion_reason` column. This sheet is
   how you debug the classifier without re-running it.
3. **`Run Metadata`** — run timestamp, source URLs with their fetch dates, NY Fed PDF effective
   date, NIC bulk vintage, the EX-99.3 appraisal used for the audit diff and its date, counts by
   status, and the config used.

Formatting:

- **Arial 10** throughout, bold header row.
- Freeze panes at `A2`; autofilter on the header row.
- Column widths sized to content (cap at ~45 chars).
- `mhc_ownership_pct` stored as a **fraction** with format `0.0%` (store `0.634`, not `63.4`).
- `total_assets_usd` format `$#,##0`.
- Dates `yyyy-mm-dd`.
- Conditional fill: `ANNOUNCED` and `IN_OFFERING` rows get a light yellow fill, since those are the
  time-sensitive ones.
- URLs as real hyperlinks.
- No formulas anywhere. This is a data dump, so there is nothing to recalculate.

---

## 11. Golden test set (verified July 2026)

**Must appear, status `MHC_ACTIVE` or later:**

| Ticker | Company                  | MHC stake | Evidence                                                        |
| ------ | ------------------------ | --------- | --------------------------------------------------------------- |
| GCBC   | Greene County Bancorp    | ~54%      | FY2026 8-K: MHC waiving dividends through Q4 2026               |
| PBFS   | Pioneer Bancorp          | ~58%      | FY2026 10-K still describes Pioneer Bancorp, MHC                |
| BSBK   | Bogota Financial         | majority  | NJ-chartered MHC; **not on the NY Fed list**                    |
| TFSL   | TFS Financial            | ~81%      | Third Federal S&L of Cleveland, MHC                             |
| OFED   | Oconee Federal Financial | majority  | Oconee Federal, MHC                                             |
| WSBK   | Winchester Bancorp       | 55%       | 2025 first-step IPO; **not on the NY Fed list** (MA state bank) |

**Must appear with status `ANNOUNCED` or `IN_OFFERING`:**

| Ticker | Company            | Detail                                                                                                                                          |
| ------ | ------------------ | ----------------------------------------------------------------------------------------------------------------------------------------------- |
| RBKB   | Rhinebeck Bancorp  | Plan adopted 2/10/2026; MHC held ~57%; **not on the NY Fed list**                                                                               |
| CLBK   | Columbia Financial | Second step closing mid-2026; ~$1.1B subscription orders; firm-commitment offering began week of 7/6/2026. May flip to `CONVERTED` at any time. |

**OTC-only, should appear only when `include_otc` is true:**
ABBB (Auburn Bancorp), GVFF (Greenville Federal Financial), MFDB (Mutual Federal Bancorp),
FSGB (First Carolina Bancshares, M.H.C.).

**Must NOT appear (regression tests):**

| Ticker                                                                       | Why a naive scraper includes it                                                                                                                          |
| ---------------------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------- |
| BCOW                                                                         | 1895 Bancorp of Wisconsin completed its second step in **2021**, yet the Dec 31 2025 NY Fed list still names the entity "1895 Bancorp of Wisconsin, MHC" |
| FSEA                                                                         | First Seacoast announced its second step in Aug 2022 and completed it; same stale-name problem on the NY Fed list                                        |
| LSBK                                                                         | Second step **completed 7/18/2025**. Same ticker, new CIK (2059653). Ticker-keyed tracking misses this.                                                  |
| MGYR                                                                         | Magyar Bancorp completed its second step in 2021                                                                                                         |
| NSTS, CLST, TCBS, PBBK                                                       | Standard conversions. Never had an MHC.                                                                                                                  |
| Dollar Mutual Bancorp, First Mutual Holding Co, Hometown Financial Group MHC | Real MHCs with **no public stock**. The ticker filter must catch these.                                                                                  |

Ship nothing that fails BCOW, FSEA, or LSBK.

---

## 12. Acceptance criteria

1. `run.bat` on a clean Windows machine with no venv produces both output files without manual steps
   beyond answering the startup prompts.
2. Second invocation skips `pip install` and reuses the cache; wall time under ~30s.
3. Every row in `MHC Universe` carries a working `latest_10k_url`.
4. All §11 positive cases present; all §11 negative cases absent from `MHC Universe` (BCOW, FSEA,
   LSBK must be visible on `Audit` with an `exclusion_reason`).
5. Total count on the default (exchange-listed only) setting lands in the high single digits to low
   teens. Anything outside that range is a bug worth investigating before shipping.
6. `Run Metadata` records the vintage of every upstream source, so a stale result is diagnosable.
7. EDGAR requests carry the configured User-Agent and stay under 10 req/sec.

---

## 13. Notes and gotchas

- The universe is genuinely small (single digits to low teens), and it turns over slowly. This is a
  correctness problem, not a scale problem. Optimize for auditability over throughput.
- Second steps cluster. When thrift valuations recover, several announce within a few quarters, so
  the `ANNOUNCED` bucket is bursty rather than steady.
- A few mid-tiers delist from Nasdaq to OTC to cut reporting costs while staying SEC-registered.
  They keep filing 10-Ks, so EDGAR-based classification survives the move; exchange-based filters do
  not.
- Some MHCs waive dividends with Federal Reserve non-objection (Greene County does this annually).
  The waiver 8-K is an excellent secondary confirmation that the MHC still exists, and it is easy to
  full-text search for.
- Charter conversions ride along with second steps. Lake Shore converted from a federal savings bank
  to a New York commercial bank as part of its second step, which changes its regulator, its NIC
  entity type, and its FDIC charter class all at once. Do not treat a charter-class change as
  evidence of anything by itself.
- Consider a `--diff-against <previous.csv>` flag. Given how rarely this list changes, the delta is
  the actual signal, and it is trivial to implement once both files share a schema.
