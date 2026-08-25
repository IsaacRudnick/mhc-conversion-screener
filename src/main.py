"""Orchestrator: startup interview, CLI, pipeline stages 1-8 (design.md 3, 5, 12).

This is the only module that wires the others together. It owns *sequencing and
policy* and nothing else:

* no HTTP of its own -- every byte comes through the single
  :class:`~http_client.Fetcher` constructed in :meth:`Screener.__init__`
  (design.md 12.7: one User-Agent, one token bucket, under 10 req/s);
* no classification regexes -- design.md 6 lives in ``classify.py`` and
  design.md 7 lives in ``status.py``. What lives here is which of their verdicts
  becomes an ``MHC Universe`` row and which becomes an ``Audit`` row, and the
  ``exclusion_reason`` string that explains the difference.

Pipeline (design.md 5)::

    STAGE 1  seed        NY Fed SLHC PDF + NIC + data/known_mhc_seed.yaml
    STAGE 2  broaden     EDGAR FTS sweep for MHC boilerplate
    STAGE 3  map         candidates -> CIKs (ticker, normalized name, FDIC bridge)
    STAGE 4  classify    latest 10-K + DEF 14A + Forms 3/4 -> classify()
    STAGE 5  status      8-K / S-1 / 424B3 -> determine_status()
    STAGE 6  enrich      FDIC assets/state/cert, EDGAR exchange
    STAGE 7  audit       diff vs the newest EX-99.3 appraisal roster (cross-check only)
    STAGE 8  output      CSV + XLSX, then --diff-against

Everything upstream of Stage 4 is a *candidate generator*. Seed entries included:
a name in ``data/known_mhc_seed.yaml`` still has to pass design.md 6 against live
filings, and a seed entry that fails lands on the Audit sheet with an explicit
``exclusion_reason``. It is never promoted into the primary sheet unclassified.
"""

from __future__ import annotations

import argparse
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Sequence

# run.bat executes ``python src\main.py``, which already puts ``src/`` on
# sys.path; this keeps ``import main`` working from anywhere else too.
_SRC_DIR = Path(__file__).resolve().parent
if str(_SRC_DIR) not in sys.path:  # pragma: no cover - trivial bootstrap
    sys.path.insert(0, str(_SRC_DIR))

import config as config_mod  # noqa: E402
from cache import Cache  # noqa: E402
from classify import (  # noqa: E402
    classify,
    describes_completed_second_step,
    looks_like_standard_conversion,
)
from config import (  # noqa: E402
    Config,
    InterviewInputError,
    config_from_env,
    load_config,
    run_interview,
    save_config,
)
from http_client import FetchError, Fetcher  # noqa: E402
from models import (  # noqa: E402
    AuditRow,
    Candidate,
    Confidence,
    ROW_COLUMNS,
    Row,
    RunMetadata,
    Status,
    row_sort_key,
    utcnow,
)
from sources import edgar, fdic, nic, nyfed  # noqa: E402
from status import (  # noqa: E402
    ANNOUNCEMENT_ITEMS,
    COMPLETION_ITEMS,
    SUCCESSOR_CIK_FLOOR,
    SUCCESSOR_CIK_MIN_GAP,
    determine_status,
    normalize_name,
    successor_name_patterns,
)

logger = logging.getLogger("main")

PROJECT_ROOT = _SRC_DIR.parent
DEFAULT_CONFIG_PATH = PROJECT_ROOT / config_mod.DEFAULT_CONFIG_FILENAME
CACHE_ROOT = PROJECT_ROOT / "cache"

#: design.md 5 stage 1: an optional hand-maintained seed list. Absent is normal.
SEED_PATH = PROJECT_ROOT / "data" / "known_mhc_seed.yaml"

# Exit codes (run.bat keys off these).
EXIT_OK = 0
EXIT_FATAL = 1
EXIT_USAGE = 2

#: Sentinel for the optional-valued ``--diff-against``: bare flag means "find the
#: newest previous CSV in the output directory yourself".
DIFF_LATEST = "<latest>"

#: A concrete, copy-pasteable value for the error messages that mention
#: ``SEC_USER_AGENT``. The User-Agent itself is hardcoded
#: (``config.DEFAULT_SEC_USER_AGENT``); this is only the shape of an override.
UA_EXAMPLE = "Jane Doe jane@example.com"

# --------------------------------------------------------------------------- #
# TTLs (design.md 8). Filing documents use config.cache_ttl_days; these are the
# quarterly/slow sources, which get 30 days.
# --------------------------------------------------------------------------- #
NYFED_TTL_DAYS = 30.0
NIC_TTL_DAYS = 30.0
FDIC_TTL_DAYS = 30.0
APPRAISAL_TTL_DAYS = 30.0
SUBMISSIONS_TTL_DAYS = 1.0

# --------------------------------------------------------------------------- #
# Per-target fetch budgets. design.md 13: "The universe is genuinely small...
# This is a correctness problem, not a scale problem" -- but acceptance criterion
# 12.2 still wants a warm second run in ~30s, so nothing is fetched twice and
# nothing is fetched that will not be read.
# --------------------------------------------------------------------------- #

#: How far back 8-K bodies are read for the design.md 7 state machine.
EIGHTK_LOOKBACK_DAYS = 1100
#: Cap on 8-K bodies per registrant. A plan-of-conversion 8-K is always recent.
EIGHTK_MAX = 12
#: Cap on S-1 / 424B3 bodies per registrant.
S1_MAX = 4
#: Cap on Form 15/25 deregistration filings fed to determine_status per registrant
#: (incumbent or successor). These are one-page forms status.py keys on the form
#: type and CIK relationship for, not prose -- so no body is fetched for them.
DEREGISTRATION_MAX = 3
#: Cap on Forms 3/4/5 probed for design.md 6 check C. Check C is a tiebreaker --
#: on its own it can never reach the two-check bar -- so a miss costs confidence,
#: never a classification.
OWNERSHIP_PROBE_MAX = 8
#: Cap on newly formed successor registrants probed per incumbent (design.md 7).
SUCCESSOR_PROBE_MAX = 2
#: FDIC name-match floor for accepting an enrichment record (design.md 4.4).
FDIC_MIN_SCORE = 0.55
#: Cap on Stage 3 full-text lookups for tickered rows absent from EDGAR's ticker
#: file (one request each). See :meth:`Screener._resolve_via_fts`.
FTS_RESOLVE_MAX = 60

# --------------------------------------------------------------------------- #
# THE EXCHANGE FILTER RULING (design.md 6 negative filter 5)
#
# design.md 6 says literally: "If include_otc is false, drop rows whose exchange
# is not Nasdaq/NYSE/NYSE American." Applied literally that drops OFED, which
# design.md 11 requires in the DEFAULT (include_otc=false) output. design.md 13
# anticipates the conflict: "A few mid-tiers delist from Nasdaq to OTC to cut
# reporting costs while staying SEC-registered. They keep filing 10-Ks, so
# EDGAR-based classification survives the move; exchange-based filters do not."
#
# Resolved against live SEC data:
#   * OFED (Oconee Federal Financial, CIK 1501078) has exchanges:['OTC']. It
#     voluntarily left Nasdaq for OTCQX on 2023-07-31 and deregistered (Form 25 +
#     Form 15-12G); last 10-Q 2023-05-12, last 10-K 2022-09-20. Its MHC was at the
#     same time ACQUIRING another mutual with shares issued TO the MHC -- the
#     structure is intact and there is no second step.
#   * The design.md 11 "OTC-only, include_otc required" names are far darker:
#     ABBB (CIK 1428802) last filed 2012, GVFF (1330365) 2010, MFDB (1344802)
#     2010, all with exchanges:[].
#   * design.md 3 question 5's own prompt names ABBB, GVFF and MFDB as the OTC
#     cases and does NOT mention OFED.
#
# So the line the spec is really drawing is FILING RECENCY, not venue:
#
#   keep if exchange is Nasdaq / NYSE / NYSE American / NYSE MKT / AMEX;
#   otherwise (OTC, OTCQX, blank, unknown):
#       include_otc            -> keep
#       else                   -> keep only if a 10-K or 10-Q was filed within
#                                 config.otc_recency_years of the run date,
#                                 else Audit.
#
# That keeps OFED (~3.2 years), drops ABBB/GVFF/MFDB (14+ years), is a general
# rule rather than a ticker allowlist, and follows design.md 13. Rows kept by the
# recency branch whose newest 10-K is over STALE_TENK_YEARS old raise a Run
# Metadata warning so nobody mistakes stale evidence for current evidence.
# --------------------------------------------------------------------------- #

#: Default for :attr:`config.Config.otc_recency_years`, restated here because the
#: rule is a main.py policy; config.py only persists the number.
OTC_RECENCY_YEARS = 5

#: Warn when a kept row's newest 10-K is older than this (years).
STALE_TENK_YEARS = 2

#: Substrings that make an EDGAR ``exchanges`` value a real listing venue.
#: "NYSE American" and "NYSE MKT" both contain "nyse"; "OTC"/"OTCQX" match none.
LISTED_EXCHANGE_TOKENS = ("nasdaq", "nyse", "amex")

#: Forms whose filing date proves the registrant is still reporting.
PERIODIC_FORMS = ("10-K", "10-Q")

#: Deregistration / delisting forms, read from submissions metadata only (free).
#: Reported in warnings; never used to include or exclude a row by itself.
DEREGISTRATION_FORMS = ("15-12G", "15-12B", "15F-12G", "25-NSE", "25")


# --------------------------------------------------------------------------- #
# Exclusion reasons (design.md 6 negative filters + 10.3's Audit sheet)
# --------------------------------------------------------------------------- #

REASON_NO_TICKER = (
    "no traded ticker in EDGAR (absent from company_tickers.json and from the "
    "filer's submissions 'tickers'); non-stock MHC or not publicly traded "
    "(design.md 6 negative filter 1)"
)
REASON_SECOND_STEP_FMT = (
    "latest {form} (filed {filed}) describes a COMPLETED second step -- "
    "{evidence} (design.md 6 negative filter 2)"
)
REASON_CONVERTED_FMT = (
    "status CONVERTED: {why} (design.md 7 -- dropped from the primary sheet)"
)
REASON_BANK_INACTIVE_FMT = (
    "bank subsidiary {bank!r} (FDIC CERT {cert}) is not active per FDIC BankFind "
    "(design.md 6 negative filter 3)"
)
REASON_STANDARD_CONVERSION = (
    "standard (one-step) conversion -- the mutual sold 100% at once and no MHC "
    "tier ever existed (design.md 6 negative filter 4, design.md 11)"
)
REASON_OTC_STALE_FMT = (
    "not exchange-listed and no periodic report since {date} (include_otc=false)"
)
REASON_ANNOUNCED_FMT = (
    "status {status} excluded from the primary sheet by include_announced=false "
    "(design.md 3 question 4)"
)
REASON_LOW_CONFIDENCE_FMT = (
    "confidence LOW: only check {checks} fired; design.md 6 requires two of the "
    "three to agree (audit only per design.md 10.3)"
)
REASON_NO_EVIDENCE = (
    "no MHC evidence: none of design.md 6's three checks fired on the latest "
    "10-K / DEF 14A / Forms 3-4"
)
REASON_NO_SUBMISSIONS_FMT = (
    "EDGAR submissions unavailable for CIK {cik} ({error}); candidate could not "
    "be classified"
)
REASON_UNMATCHED_FMT = (
    "{source} row not matched to an EDGAR filer (design.md 5 stage 3: RSSD<->CIK "
    "has no official crosswalk; tried ticker, normalized name and the FDIC CERT "
    "bridge){detail}"
)


# --------------------------------------------------------------------------- #
# Logging
# --------------------------------------------------------------------------- #


def setup_logging(verbosity: int) -> None:
    """Console logging. ``-v`` turns on DEBUG for this project's modules."""
    level = logging.DEBUG if verbosity else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)-7s %(name)-14s %(message)s",
        datefmt="%H:%M:%S",
        stream=sys.stderr,
    )
    # Third-party chatter is never useful here.
    for noisy in ("urllib3", "requests", "pdfminer", "pdfplumber", "PIL"):
        logging.getLogger(noisy).setLevel(logging.WARNING)


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def build_parser() -> argparse.ArgumentParser:
    """The CLI surface (design.md 3, 8, 9, 13)."""
    parser = argparse.ArgumentParser(
        prog="mhc-screener",
        description=(
            "MHC first-step / second-step conversion screener. Produces "
            "output/mhc_universe_YYYY-MM-DD.{csv,xlsx} (see design.md)."
        ),
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    parser.add_argument(
        "--reconfigure",
        action="store_true",
        help="re-run the startup interview and rewrite config.yaml (design.md 3)",
    )
    parser.add_argument(
        "--full-rebuild",
        action="store_true",
        help="cache mode full_rebuild for this run only: bypass cache reads, still write",
    )
    parser.add_argument(
        "--refresh-edgar",
        action="store_true",
        help="cache mode refresh_edgar for this run only: re-fetch EDGAR, keep other caches",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="never prompt; take configuration from the environment, then config.yaml, "
        "then the defaults (design.md 3)",
    )
    parser.add_argument(
        "--skip-nic",
        action="store_true",
        help="skip the FFIEC/NIC bulk pull (it 403s under throttling); seed from NY Fed + EDGAR",
    )
    parser.add_argument(
        "--diff-against",
        nargs="?",
        const=DIFF_LATEST,
        default=None,
        metavar="PATH",
        help=(
            "diff this run against a previous CSV (design.md 13). Bare flag uses "
            "the newest previous CSV in the output directory."
        ),
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        metavar="DIR",
        help="override the configured output directory for this run",
    )
    parser.add_argument(
        "--config",
        default=None,
        metavar="PATH",
        help=f"path to config.yaml (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "-v",
        "--verbose",
        action="count",
        default=0,
        help="debug logging",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        metavar="N",
        help="debug: process at most N candidates through stages 4-6",
    )
    return parser


class ConfigurationError(Exception):
    """A configuration problem that must end the run with a clear message."""


def resolve_config(args: argparse.Namespace) -> tuple[Config, Path]:
    """Load / build the :class:`~config.Config` for this run (design.md 3).

    Raises:
        ConfigurationError: when no usable configuration exists. The message is
            the user-facing one; main() prints it and exits non-zero.
    """
    config_path = Path(args.config).expanduser() if args.config else DEFAULT_CONFIG_PATH

    try:
        existing = load_config(config_path)
    except ValueError as exc:
        raise ConfigurationError(
            f"{config_path} exists but is not usable: {exc}\n"
            f"Fix it, delete it, or re-run with --reconfigure."
        ) from exc

    if args.non_interactive:
        # design.md 3 required a hard failure here when no User-Agent was
        # available. The UA is hardcoded now (config.DEFAULT_SEC_USER_AGENT), so
        # there is always a usable configuration; precedence is environment,
        # then config.yaml, then the defaults.
        cfg = config_from_env()
        if cfg is None:
            cfg = existing
        if cfg is None:
            cfg = Config()
            logger.info(
                "--non-interactive with no config.yaml at %s and no environment "
                "overrides; using defaults (User-Agent %r)",
                config_path,
                cfg.sec_user_agent,
            )
        return cfg, config_path

    if args.reconfigure or existing is None:
        why = "--reconfigure" if args.reconfigure else f"no configuration at {config_path}"
        logger.info("running the startup interview (%s)", why)
        print(f"MHC screener startup interview ({why}).", file=sys.stderr)
        print("Press Enter to accept a default.\n", file=sys.stderr)
        try:
            cfg = run_interview(existing)
        except InterviewInputError as exc:
            raise ConfigurationError(
                f"cannot run the startup interview: {exc}.\n"
                "\n"
                "The interview needs a terminal, and answering it from an unattended "
                "stdin would\n"
                "write a config.yaml nobody chose. Either:\n"
                "  * run it from a real console (double-click run.bat, or run it in a "
                "terminal), or\n"
                "  * pass --non-interactive, which uses the defaults and any of these "
                "if set:\n"
                f"      {', '.join(config_mod.ENV_KEYS.values())}\n"
                f'    e.g. set {config_mod.ENV_KEYS["sec_user_agent"]}="{UA_EXAMPLE}"'
            ) from exc
        except KeyboardInterrupt:
            raise ConfigurationError("interview cancelled; nothing was written.") from None
        save_config(cfg, config_path)
        print(f"\nWrote {config_path}\n", file=sys.stderr)
        return cfg, config_path

    return existing, config_path


def apply_cli_overrides(cfg: Config, args: argparse.Namespace) -> dict:
    """Apply run-only CLI overrides to ``cfg``; returns what was overridden.

    These are deliberately applied AFTER ``save_config`` so ``--full-rebuild``
    never becomes a persisted preference (design.md 8: it is a per-run flag).
    """
    overrides: dict[str, Any] = {}
    if args.full_rebuild:
        cfg.cache_mode = "full_rebuild"
        overrides["cache_mode"] = "full_rebuild (--full-rebuild)"
    elif args.refresh_edgar:
        cfg.cache_mode = "refresh_edgar"
        overrides["cache_mode"] = "refresh_edgar (--refresh-edgar)"
    if args.output_dir:
        cfg.output_dir = args.output_dir
        overrides["output_dir"] = f"{args.output_dir} (--output-dir)"
    if args.skip_nic:
        overrides["skip_nic"] = True
    if args.limit is not None:
        overrides["limit"] = args.limit
    return overrides


# --------------------------------------------------------------------------- #
# Seed file (design.md 5 stage 1)
# --------------------------------------------------------------------------- #


def load_seed(path: Path, meta: RunMetadata) -> list[Candidate]:
    """Load ``data/known_mhc_seed.yaml`` if it exists.

    Schema::

        version: 1
        candidates:
          - ticker: TFSL
            name: TFS Financial Corporation
            cik: "1381668"     # optional
            state: OH          # optional
            note: "design.md 11 golden"

    Seed entries are CANDIDATES ONLY. They still have to pass design.md 6
    against live filings; one that fails goes to the Audit sheet with an
    explicit ``exclusion_reason``. Absence of the file is normal and silent.
    """
    if not path.exists():
        logger.info("no seed file at %s (optional)", path)
        return []

    try:
        import yaml

        data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except Exception as exc:  # yaml errors, encoding errors, unreadable file
        meta.add_warning(f"seed file {path} could not be read ({exc!r}); ignoring it")
        return []

    if not isinstance(data, dict):
        meta.add_warning(f"seed file {path} is not a mapping; ignoring it")
        return []

    entries = data.get("candidates") or []
    if not isinstance(entries, list):
        meta.add_warning(f"seed file {path}: 'candidates' is not a list; ignoring it")
        return []

    out: list[Candidate] = []
    for entry in entries:
        if not isinstance(entry, dict):
            meta.add_warning(f"seed file {path}: ignoring non-mapping entry {entry!r}")
            continue
        ticker = str(entry.get("ticker") or "").strip().upper() or None
        name = str(entry.get("name") or "").strip() or (ticker or "")
        if not name:
            meta.add_warning(f"seed file {path}: ignoring entry with no name or ticker: {entry!r}")
            continue
        cik = edgar.pad_cik(entry.get("cik")) if entry.get("cik") else None
        out.append(
            Candidate(
                source="seed",
                name=name,
                ticker=ticker,
                cik=cik or None,
                state=(str(entry.get("state") or "").strip().upper() or None),
                raw={"seed_file": str(path), **{k: v for k, v in entry.items()}},
            )
        )
    logger.info("seed file %s: %d candidate(s)", path, len(out))
    return out


# --------------------------------------------------------------------------- #
# Small helpers
# --------------------------------------------------------------------------- #


def _years_ago(years: float) -> date:
    """``years`` before today, day-accurate enough for a recency window."""
    return date.today() - timedelta(days=int(round(365.25 * years)))


def _is_exchange_listed(exchange: str | None) -> bool:
    """True for Nasdaq / NYSE / NYSE American / NYSE MKT / AMEX (see the ruling)."""
    value = (exchange or "").strip().lower()
    if not value:
        return False
    return any(token in value for token in LISTED_EXCHANGE_TOKENS)


def _normalized_key(name: str | None) -> str:
    """Comparison key for entity names: EDGAR/NY Fed/NIC/FDIC spellings differ.

    Uses ``status.normalize_name`` (drops punctuation and corporate noise words)
    and additionally drops a trailing ", MHC", because the NY Fed lists the
    top-tier ("Greene County Bancorp, MHC") where EDGAR lists the mid-tier
    ("Greene County Bancorp Inc"). This is name PLUMBING for entity resolution,
    never classification -- design.md 4.1 is explicit that an "MHC" in a name
    proves nothing.
    """
    key = normalize_name(name)
    while key.endswith(" mhc"):
        key = key[: -len(" mhc")].strip()
    return key


def _cik_int(value: Any) -> int:
    digits = re.sub(r"\D", "", str(value or ""))
    return int(digits) if digits else 0


#: Trims a holding-company name down to a searchable brand phrase. The NY Fed
#: prints the TOP-TIER's full legal name ("Greenville Federal Mutual Holding
#: Company, parent of Greenville Federal Financial Corp."); EDGAR indexes the
#: mid-tier. Cutting at the first comma and at "Mutual Holding Company" leaves
#: the brand phrase both spellings share.
_MHC_LEGAL_TAIL_RE = re.compile(
    r"\s*(?:,|\bmutual\s+holding\s+compan|\bm\.?\s?h\.?\s?c\.?\b|\bparent\s+of\b).*$",
    re.IGNORECASE,
)


def _search_phrase(name: str | None) -> str:
    """A quoted-phrase-worthy brand fragment of ``name``, or ``""``."""
    text = _MHC_LEGAL_TAIL_RE.sub("", str(name or "")).strip(" .,*")
    words = text.split()
    # A single distinctive token ("FFBW", "Malaga") is still a usable phrase; a
    # 3-character fragment is not.
    if not words or len(text) < 4:
        return ""
    return " ".join(words[:5])


def _filing_dict(filing: edgar.Filing, text: str | None = None) -> dict:
    """The dict shape ``status.determine_status`` documents for its filings."""
    return {
        "accession": filing.accession,
        "cik": filing.cik,
        "form": filing.form,
        "date": filing.filing_date,
        "items": filing.items,
        "url": filing.url,
        # design.md 7 keys ANNOUNCED on an exhibit title. EDGAR's free metadata
        # carries only the primary document's description, so that is what is
        # offered here; status.py also scans the 8-K body, which is what actually
        # fires for the verified RBKB / CLBK announcements.
        "exhibit_titles": [filing.primary_doc_description] if filing.primary_doc_description else [],
        "text": text,
    }


def _audit_from_row(row: Row, reason: str) -> AuditRow:
    """Copy a fully-built :class:`~models.Row` onto the Audit sheet."""
    values = {name: getattr(row, name) for name in ROW_COLUMNS}
    return AuditRow(**values, exclusion_reason=reason)


def _audit_from_candidate(candidate: Candidate, reason: str) -> AuditRow:
    """Audit row for a candidate that never became a :class:`~models.Row`."""
    return AuditRow(
        ticker=candidate.ticker or "",
        company_name=candidate.name or "",
        bank_name=str(candidate.raw.get("bank_name") or ""),
        state=candidate.state or "",
        cik=candidate.cik or "",
        rssd=candidate.rssd or "",
        fdic_cert=candidate.fdic_cert or "",
        last_verified=utcnow(),
        exclusion_reason=reason,
    )


# --------------------------------------------------------------------------- #
# Target: one registrant the pipeline will actually classify
# --------------------------------------------------------------------------- #


@dataclass
class Target:
    """A CIK that stages 4-6 will process, plus every candidate that pointed at it."""

    cik: str
    name: str = ""
    ticker: str | None = None
    rssd: str = ""
    state: str = ""
    bank_name: str = ""
    sources: set[str] = field(default_factory=set)
    candidates: list[Candidate] = field(default_factory=list)
    sweep_queries: int = 0

    def absorb(self, candidate: Candidate) -> None:
        self.candidates.append(candidate)
        self.sources.add(candidate.source)
        if not self.name:
            self.name = candidate.name
        if not self.ticker and candidate.ticker:
            self.ticker = candidate.ticker
        if not self.rssd and candidate.rssd:
            self.rssd = candidate.rssd
        if not self.state and candidate.state:
            self.state = candidate.state
        bank = str(candidate.raw.get("bank_name") or "")
        if not self.bank_name and bank:
            self.bank_name = bank
        if candidate.source == "edgar_fts":
            self.sweep_queries = max(self.sweep_queries, len(candidate.raw.get("queries") or []))

    @property
    def priority(self) -> tuple:
        """Ordering for ``--limit``: seeds first, then the strongest sweep hits."""
        return (
            0 if "seed" in self.sources else 1,
            -self.sweep_queries,
            -len(self.sources),
            (self.name or "").upper(),
        )


@dataclass
class TargetOutcome:
    """What stages 4-6 decided about one target."""

    row: Row | None = None
    audit: AuditRow | None = None


# --------------------------------------------------------------------------- #
# The pipeline
# --------------------------------------------------------------------------- #


class Screener:
    """Stages 1-7. One :class:`~cache.Cache`, one :class:`~http_client.Fetcher`."""

    def __init__(self, cfg: Config, args: argparse.Namespace, meta: RunMetadata) -> None:
        self.cfg = cfg
        self.args = args
        self.meta = meta

        # design.md 8 / 12.7: exactly one cache and one fetcher for the process.
        self.cache = Cache(CACHE_ROOT, mode=cfg.cache_mode)
        self.fetcher = Fetcher(cfg.sec_user_agent, self.cache)
        self.doc_ttl = float(cfg.cache_ttl_days)

        self.ticker_map: edgar.TickerMap | None = None
        #: (cik_int, normalized title, raw title) for every ticker-mapped filer.
        self._edgar_names: list[tuple[int, str, str]] = []
        #: normalized title -> [padded CIK]; only unique keys are trusted.
        self._name_index: dict[str, list[str]] = {}

        self.targets: dict[str, Target] = {}
        self.unresolved: list[Candidate] = []
        self.sweep_candidates: list[Candidate] = []
        self._fts_resolutions = 0

        self.rows: list[Row] = []
        self.audit_rows: list[AuditRow] = []
        #: RSSDs and normalized names claimed by a processed target, so unmatched
        #: seed/list rows can be reconciled at the end (design.md 5 stage 3).
        self._claimed_rssd: set[str] = set()
        self._claimed_names: set[str] = set()
        self._claimed_tickers: set[str] = set()

    # ------------------------------------------------------------------ #
    # Stage 1: seed
    # ------------------------------------------------------------------ #

    def stage1_seed(self) -> list[Candidate]:
        """NY Fed SLHC PDF + FFIEC/NIC + the optional local seed file."""
        logger.info("STAGE 1  seed: NY Fed SLHC list + FFIEC/NIC + seed file")
        candidates: list[Candidate] = []

        # --- NY Fed (design.md 4.1) --------------------------------------
        ny = nyfed.fetch_slhc_list(self.fetcher, ttl_days=NYFED_TTL_DAYS)
        self.meta.nyfed_effective_date = ny.effective_date
        if ny.available:
            logger.info(
                "NY Fed S&LHC list: %d row(s), effective %s", len(ny), ny.effective_date
            )
            candidates.extend(ny.candidates)
            if ny.notes:
                logger.debug("NY Fed notes: %s", ny.notes)
        else:
            # Expected failure mode, never fatal: NIC and the EDGAR sweep seed the rest.
            self.meta.add_warning(f"NY Fed S&LHC list unavailable: {ny.notes}")

        # --- NIC (design.md 4.2) -----------------------------------------
        nic_result = nic.fetch_nic(
            self.fetcher, ttl_days=NIC_TTL_DAYS, skip=bool(self.args.skip_nic)
        )
        self.meta.nic_vintage = nic_result.vintage
        for url in nic_result.url_map.values():
            # Recorded even on failure so the Run Metadata sheet shows WHICH
            # upstream file was missing (design.md 12.6). record_fetch_log
            # overwrites this with a real timestamp for anything actually fetched.
            self.meta.source_urls.setdefault(url, "not fetched this run")
        if nic_result.available:
            logger.info(
                "NIC: %d candidate mid-tier(s), vintage %s, files=%s",
                len(nic_result),
                nic_result.vintage,
                nic_result.file_available,
            )
            candidates.extend(nic_result.candidates)
        else:
            # FFIEC throttles hard and answers 403; design.md 4.2 expects this.
            self.meta.add_warning(
                f"FFIEC/NIC unavailable ({nic_result.file_available or 'no files'}): "
                f"{nic_result.notes or 'no detail'}"
            )
        if nic_result.notes and nic_result.available:
            logger.debug("NIC notes: %s", nic_result.notes)

        # --- local seed file ---------------------------------------------
        seed = load_seed(SEED_PATH, self.meta)
        if seed:
            self.meta.source_urls.setdefault(str(SEED_PATH), utcnow().isoformat())
        candidates.extend(seed)

        logger.info("STAGE 1  -> %d seed candidate(s)", len(candidates))
        return candidates

    # ------------------------------------------------------------------ #
    # Stage 2: broaden
    # ------------------------------------------------------------------ #

    def stage2_sweep(self) -> list[Candidate]:
        """EDGAR full-text sweep for MHC boilerplate (design.md 5 stage 2)."""
        logger.info("STAGE 2  broaden: EDGAR full-text search sweep")
        try:
            candidates = edgar.sweep_mhc_candidates(self.fetcher)
        except FetchError as exc:  # fts_search already swallows most failures
            self.meta.add_warning(f"EDGAR FTS sweep failed ({exc}); relying on seeds only")
            candidates = []
        self.sweep_candidates = candidates
        logger.info("STAGE 2  -> %d candidate CIK(s)", len(candidates))
        return candidates

    # ------------------------------------------------------------------ #
    # Stage 3: map
    # ------------------------------------------------------------------ #

    def _load_ticker_map(self) -> edgar.TickerMap:
        if self.ticker_map is None:
            self.ticker_map = edgar.load_ticker_map(self.fetcher)
            for cik10, record in self.ticker_map.by_cik.items():
                title = str(record.get("title") or "")
                key = _normalized_key(title)
                if key:
                    self._name_index.setdefault(key, []).append(cik10)
                self._edgar_names.append((_cik_int(cik10), key, title))
        return self.ticker_map

    def _resolve_cik(self, candidate: Candidate) -> tuple[str | None, str]:
        """Candidate -> padded CIK plus how it was resolved (design.md 5 stage 3)."""
        if candidate.cik:
            cik10 = edgar.pad_cik(candidate.cik)
            if cik10:
                return cik10, "explicit CIK"

        tmap = self._load_ticker_map()
        if candidate.ticker:
            # NOTE (design.md 7): a ticker can resolve to the SUCCESSOR shell
            # rather than the incumbent -- company_tickers.json already remaps
            # CLBK to CIK 2115119. That is handled downstream: the successor's
            # own filings are what determine_status reads.
            cik10 = edgar.cik_for_ticker(tmap, candidate.ticker)
            if cik10:
                return cik10, f"ticker {candidate.ticker}"

        # Normalized-name match against EDGAR's own company titles. Only a
        # unique hit is trusted; "First Financial" style collisions are dropped
        # to the FDIC bridge / audit path rather than guessed at.
        key = _normalized_key(candidate.name)
        if key:
            hits = self._name_index.get(key) or []
            if len(hits) == 1:
                return hits[0], f"normalized name {key!r}"
            if len(hits) > 1:
                logger.debug("name %r is ambiguous across CIKs %s", key, hits)
        # The bank subsidiary's name is often the one EDGAR knows.
        bank_key = _normalized_key(candidate.raw.get("bank_name"))
        if bank_key and bank_key != key:
            hits = self._name_index.get(bank_key) or []
            if len(hits) == 1:
                return hits[0], f"normalized bank name {bank_key!r}"

        return self._resolve_via_fts(candidate)

    def _resolve_via_fts(self, candidate: Candidate) -> tuple[str | None, str]:
        """Last resort for a TICKERED row EDGAR's ticker file does not carry.

        design.md 13 / verified: ``company_tickers.json`` is not a census of SEC
        registrants. OFED is absent from it yet lives at CIK 1501078 with
        ``tickers:['OFED']`` in its submissions, and the design.md 11 OTC names
        (ABBB, GVFF, MFDB, FSGB) are absent too. Treating a ticker-map miss as
        proof of nonexistence would silently delete them from the universe --
        including one row design.md 11 requires in the DEFAULT output.

        One full-text query per candidate, only for rows that carry a ticker (a
        ticker is what makes a row worth a request at all -- design.md 6 drops
        the rest anyway), capped at :data:`FTS_RESOLVE_MAX` per run. A hit is
        accepted only when EDGAR's own display name carries the same ticker, or
        when the hit's company name normalizes to the phrase searched for.
        """
        if not candidate.ticker:
            return None, ""
        if self._fts_resolutions >= FTS_RESOLVE_MAX:
            return None, ""
        phrase = _search_phrase(candidate.name) or _search_phrase(candidate.raw.get("bank_name"))
        if not phrase:
            return None, ""

        self._fts_resolutions += 1
        wanted = candidate.ticker.strip().upper()
        hits = edgar.fts_search(self.fetcher, f'"{phrase}"', limit=25)
        for hit in hits:
            if hit.ticker and hit.ticker.strip().upper() == wanted and hit.cik:
                logger.info(
                    "FTS resolved %s -> CIK %s (%s); absent from company_tickers.json",
                    wanted,
                    hit.cik,
                    hit.company_name,
                )
                return edgar.pad_cik(hit.cik), f"EDGAR full-text search on {phrase!r} (ticker {wanted})"
        phrase_key = _normalized_key(phrase)
        named = {
            edgar.pad_cik(h.cik)
            for h in hits
            if h.cik and _normalized_key(h.company_name) == phrase_key
        }
        if len(named) == 1:
            cik10 = next(iter(named))
            return cik10, f"EDGAR full-text search on {phrase!r} (unique name match)"
        return None, ""

    def stage3_map(self, candidates: Sequence[Candidate]) -> list[Target]:
        """Merge and dedupe candidates, resolve each to a CIK."""
        logger.info("STAGE 3  map: %d candidate(s) -> CIKs", len(candidates))
        for candidate in candidates:
            cik10, how = self._resolve_cik(candidate)
            if not cik10:
                self.unresolved.append(candidate)
                continue
            candidate.raw["_resolved_by"] = how
            target = self.targets.get(cik10)
            if target is None:
                target = Target(cik=cik10)
                self.targets[cik10] = target
            target.absorb(candidate)

        ordered = sorted(self.targets.values(), key=lambda t: t.priority)
        logger.info(
            "STAGE 3  -> %d target CIK(s), %d unresolved candidate(s)",
            len(ordered),
            len(self.unresolved),
        )
        return ordered

    # ------------------------------------------------------------------ #
    # Stages 4-6, per target
    # ------------------------------------------------------------------ #

    def _ownership_filings(self, subs: dict, target: Target) -> list[dict]:
        """design.md 6 check C input: recent Forms 3/4/5 with a reporting owner.

        ``fetcher`` is deliberately NOT passed to ``filings_of_form``: a filer
        with no ownership form in the recent block would otherwise pull every
        spilled submissions page for a check that is only a tiebreaker.
        """
        filings = edgar.filings_of_form(subs, ["3", "4", "5"])[:OWNERSHIP_PROBE_MAX]
        out: list[dict] = []
        for filing in filings:
            text = edgar.filing_text(self.fetcher, filing, self.doc_ttl)
            owner = _reporting_owner_names(text)
            if not owner:
                continue
            out.append(
                {
                    "form": filing.form,
                    "url": filing.url,
                    "date": filing.filing_date,
                    "reporting_owner_name": owner,
                }
            )
        return out

    def _successor_candidates(
        self, target: Target, company_name: str, bank_name: str, mhc_name: str
    ) -> list[dict]:
        """Newly formed registrants that could be a second-step successor.

        design.md 7: "a brand-new Maryland corporation is formed as successor and
        gets its own CIK, while frequently keeping the same ticker". The shortlist
        is built locally from EDGAR's ticker file and the Stage 2 sweep -- no
        network -- and only the top few are probed for their filing history.
        ``status.find_successor`` makes the actual call.
        """
        patterns = successor_name_patterns(company_name, bank_name, mhc_name)
        if not patterns:
            return []
        incumbent = _cik_int(target.cik)
        shortlist: dict[int, str] = {}

        def _consider(cik_int: int, normalized: str, raw_name: str) -> None:
            if cik_int < SUCCESSOR_CIK_FLOOR or cik_int - incumbent < SUCCESSOR_CIK_MIN_GAP:
                return
            if not any(p and p in normalized for p in patterns):
                return
            shortlist.setdefault(cik_int, raw_name)

        for cik_int, normalized, raw_name in self._edgar_names:
            _consider(cik_int, normalized, raw_name)
        for candidate in self.sweep_candidates:
            _consider(_cik_int(candidate.cik), normalize_name(candidate.name), candidate.name)

        out: list[dict] = []
        for cik_int in sorted(shortlist, reverse=True)[:SUCCESSOR_PROBE_MAX]:
            cik10 = edgar.pad_cik(cik_int)
            try:
                subs = edgar.submissions(self.fetcher, cik10, ttl_days=SUBMISSIONS_TTL_DAYS)
            except FetchError as exc:
                logger.debug("successor probe: submissions for %s failed: %s", cik10, exc)
                continue
            recent = ((subs.get("filings") or {}).get("recent") or {}).get("form") or []
            forms = sorted({str(f).strip().upper() for f in recent if str(f or "").strip()})
            s1 = edgar.latest_filing(subs, "S-1") or edgar.latest_filing(subs, "424B3")
            s1_text = edgar.filing_text(self.fetcher, s1, self.doc_ttl) if s1 else None
            out.append(
                {
                    "cik": cik10,
                    "company_name": edgar.company_name_of(subs) or shortlist[cik_int],
                    "forms": forms,
                    "s1_text": s1_text,
                    "_submissions": subs,
                }
            )
            logger.info(
                "successor probe for %s: CIK %s %r forms=%s",
                target.cik,
                cik10,
                out[-1]["company_name"],
                forms[:8],
            )
        return out

    @staticmethod
    def _confirm_fdic(institution, tenk_text: str, edgar_names: Sequence[str]) -> str:
        """design.md 5 stage 3's confirmation test; ``""`` means unconfirmed.

        Verbatim from the spec: "confirm via the FDIC CERT appearing in the
        filer's 10-K, or via the bank subsidiary name appearing in EDGAR's
        submissions companyName/former names". Name matching is EXACT on the
        normalized form, not on the brand core: "Pioneer Bank" (Albany, NY,
        active) and "Pioneer Savings Bank, FSB" (closed) share a core, and
        treating that as a match is what makes FDIC's ``ACTIVE`` flag dangerous.
        """
        cert = str(institution.cert or "").strip()
        if cert and tenk_text and re.search(rf"\b{re.escape(cert)}\b", tenk_text):
            return f"FDIC CERT {cert} appears in the latest 10-K"
        key = _normalized_key(institution.name)
        if key and any(key == _normalized_key(name) for name in edgar_names if name):
            return f"FDIC name {institution.name!r} matches an EDGAR company/former name"
        return ""

    def _fdic_record(
        self,
        target: Target,
        company_name: str,
        bank_name: str,
        state: str,
        tenk_text: str,
        edgar_names: Sequence[str],
    ) -> tuple[Any, str]:
        """Stage 6 enrichment + the Stage 3 CERT/RSSD bridge (design.md 4.4, 5).

        Returns ``(institution | None, confirmation)``. An UNCONFIRMED record is
        still returned for enrichment -- FDIC's name for a bank rarely matches
        EDGAR's exactly -- but design.md 6's "bank subsidiary inactive -> drop"
        is only allowed to fire on a confirmed one.
        """
        queries = [q for q in (bank_name, company_name, target.name) if q]
        hits: list = []
        seen: set[str] = set()
        for query in queries:
            if _normalized_key(query) in seen:
                continue
            seen.add(_normalized_key(query))
            hits = fdic.search_by_name(
                self.fetcher, query, state or None, ttl_days=FDIC_TTL_DAYS, limit=5
            )
            if hits:
                break
        if not hits:
            return None, ""

        # design.md 5's own confirmation test outranks FDIC's fuzzy ranking.
        for institution in hits:
            confirmation = self._confirm_fdic(institution, tenk_text, edgar_names)
            if confirmation:
                logger.info(
                    "FDIC match for %s confirmed: %s (CERT %s, active=%s) -- %s",
                    company_name or target.name,
                    institution.name,
                    institution.cert,
                    institution.active,
                    confirmation,
                )
                return institution, confirmation

        best = hits[0]
        if best.match_score < FDIC_MIN_SCORE:
            logger.debug(
                "FDIC best match for %r is %r (%.2f) -- below the %.2f floor",
                queries[0] if queries else "",
                best.name,
                best.match_score,
                FDIC_MIN_SCORE,
            )
            return None, ""
        logger.debug(
            "FDIC match for %s is UNCONFIRMED: %r (CERT %s, %.2f)",
            company_name or target.name,
            best.name,
            best.cert,
            best.match_score,
        )
        return best, ""

    def process_target(self, target: Target) -> TargetOutcome:
        """Stages 4-6 for one registrant, plus the design.md 6 negative filters."""
        seed_prefix = ""
        if "seed" in target.sources:
            note = next(
                (
                    str(c.raw.get("note") or "")
                    for c in target.candidates
                    if c.source == "seed" and c.raw.get("note")
                ),
                "",
            )
            seed_prefix = f"seed entry {target.ticker or target.name}" + (
                f" ({note}): " if note else ": "
            )

        def reason(text: str) -> str:
            return f"{seed_prefix}{text}"

        # --- submissions (1 request; everything else hangs off it) --------
        try:
            subs = edgar.submissions(self.fetcher, target.cik, ttl_days=SUBMISSIONS_TTL_DAYS)
        except FetchError as exc:
            return TargetOutcome(
                audit=_audit_from_candidate(
                    target.candidates[0] if target.candidates else Candidate("?", target.name),
                    reason(REASON_NO_SUBMISSIONS_FMT.format(cik=target.cik, error=exc)),
                )
            )

        company_name = edgar.company_name_of(subs) or target.name
        tmap = self._load_ticker_map()

        # design.md 6 negative filter 1: no traded ticker -> drop.
        # Checked here, before any document is fetched, because it is the filter
        # that removes the most candidates (every non-stock MHC) for one request.
        # BOTH sources are consulted: OFED is absent from company_tickers.json
        # yet its submissions carry tickers:['OFED'] at CIK 1501078, so a
        # ticker-map miss is not proof of nonexistence (design.md 13).
        ticker = (
            edgar.ticker_for_cik(tmap, target.cik)
            or next(iter(edgar.tickers_of(subs)), None)
            or target.ticker
            or ""
        )
        row = Row(
            ticker=ticker or "",
            company_name=company_name,
            bank_name=target.bank_name,
            state=target.state,
            cik=target.cik,
            rssd=target.rssd,
            last_verified=utcnow(),
        )
        if not ticker:
            return TargetOutcome(audit=_audit_from_row(row, reason(REASON_NO_TICKER)))

        row.exchange = edgar.exchange_of(subs, ticker)

        # --- Stage 4: classify (design.md 6) ------------------------------
        tenk = edgar.latest_filing(subs, "10-K", fetcher=self.fetcher, ttl_days=SUBMISSIONS_TTL_DAYS)
        tenk_text = edgar.filing_text(self.fetcher, tenk, self.doc_ttl) if tenk else ""
        if tenk:
            row.latest_10k_url = tenk.url

        def14a = edgar.latest_filing(subs, "DEF 14A", fetcher=self.fetcher, ttl_days=SUBMISSIONS_TTL_DAYS)
        def14a_html = ""
        if def14a is not None:
            # Check B parses the ownership TABLE, so it needs markup, not the
            # tag-stripped text that filing_text returns.
            try:
                def14a_html = self.fetcher.get(
                    def14a.url, kind="edgar", ttl_days=self.doc_ttl
                ).text
            except FetchError as exc:
                logger.warning("DEF 14A unavailable for %s (%s): %s", company_name, def14a.url, exc)

        ownership = self._ownership_filings(subs, target)

        result = classify(
            tenk_text=tenk_text,
            tenk_url=tenk.url if tenk else "",
            def14a_html=def14a_html,
            def14a_url=def14a.url if def14a else "",
            ownership_filings=ownership,
            company_name=company_name,
            bank_name=target.bank_name,
        )
        row.mhc_name = result.mhc_name
        # classify() already normalized this to a FRACTION (0.634 == 63.4%).
        # Never scale it here.
        row.mhc_ownership_pct = result.mhc_ownership_pct
        row.first_step_year = result.first_step_year
        row.checks_passed = result.checks_passed
        row.confidence = result.confidence

        # --- Stage 5: status (design.md 7) --------------------------------
        successors = self._successor_candidates(
            target, company_name, target.bank_name, result.mhc_name
        )
        eightks = self._collect_8ks(subs)
        eightks.extend(self._collect_deregistrations(subs))
        s1s = self._collect_s1s(subs)
        for successor in successors:
            sub = successor.get("_submissions") or {}
            # design.md 7 / verified: the successor's Form 8-K12B is the strongest
            # completion signal available, and it is the successor -- not the
            # incumbent -- that files it. The Form 15 family is the same signal
            # for a stock-form second step, and it is likewise the successor
            # (the surviving/renamed registrant) that files it, not the incumbent.
            eightks.extend(self._collect_8ks(sub, limit=5))
            eightks.extend(self._collect_deregistrations(sub))
            s1s.extend(self._collect_s1s(sub, limit=2))

        status_result = determine_status(
            eightk_filings=eightks,
            s1_filings=s1s,
            company_cik=target.cik,
            company_name=company_name,
            bank_name=target.bank_name,
            mhc_name=result.mhc_name,
            successor_candidates=[
                {k: v for k, v in s.items() if k != "_submissions"} for s in successors
            ],
            tenk_text=tenk_text,
        )
        row.status = status_result.status
        row.status_date = status_result.status_date
        row.status_source_url = status_result.status_source_url
        row.successor_cik = status_result.successor_cik

        # --- Stage 6: enrich (design.md 4.4) ------------------------------
        edgar_names = [company_name, *edgar.former_names(subs)]
        institution, confirmation = self._fdic_record(
            target, company_name, target.bank_name, target.state, tenk_text, edgar_names
        )
        if institution is not None:
            row.fdic_cert = institution.cert
            row.total_assets_usd = institution.total_assets_usd
            row.state = institution.state or row.state
            if not row.bank_name:
                row.bank_name = institution.name
            if not row.rssd and institution.rssd:
                # FDIC's FED_RSSD is the BANK's RSSD; the NY Fed/NIC number is the
                # holding company's. Prefer the latter, fall back to this, and say
                # which in the notes-free world of a flat CSV by never overwriting.
                row.rssd = str(institution.rssd)
            if institution.rssd:
                self._claimed_rssd.add(str(institution.rssd))
            if not confirmation:
                # Unconfirmed matches are still fine for enrichment -- FDIC's name
                # for a bank rarely matches EDGAR's exactly -- but design.md 6's
                # "bank subsidiary inactive -> drop" must never fire on one of
                # these (a defunct namesake would otherwise delete a live row).
                self.meta.add_warning(
                    f"{company_name}: FDIC match {institution.name!r} (CERT {institution.cert}) "
                    "is UNCONFIRMED; used for enrichment only, not for the inactive-bank filter"
                )
            # design.md 6 negative filter 3, but only on a CONFIRMED match.
            if confirmation and not institution.active:
                return TargetOutcome(
                    audit=_audit_from_row(
                        row,
                        reason(
                            REASON_BANK_INACTIVE_FMT.format(
                                bank=institution.name, cert=institution.cert
                            )
                        ),
                    )
                )
        if not row.bank_name:
            row.bank_name = target.bank_name

        for candidate in target.candidates:
            if candidate.rssd:
                self._claimed_rssd.add(str(candidate.rssd))
        for name in [company_name, row.bank_name, *(c.name for c in target.candidates)]:
            key = _normalized_key(name)
            if key:
                self._claimed_names.add(key)
        for symbol in [ticker, *(c.ticker for c in target.candidates)]:
            if symbol:
                self._claimed_tickers.add(str(symbol).strip().upper())

        # --- design.md 6 negative filters, in spec order ------------------

        # 2. A completed second step. determine_status already reads the 10-K
        #    through the same function; the 10-Q is the case it cannot see --
        #    the incumbent's last quarterly report after a mid-quarter closing.
        if row.status is Status.CONVERTED:
            why = status_result.notes.split("; ")[-1] if status_result.notes else "see status.py"
            if status_result.status_source_url:
                why = f"{why} [{status_result.status_source_url}]"
            return TargetOutcome(audit=_audit_from_row(row, reason(REASON_CONVERTED_FMT.format(why=why))))

        finding = describes_completed_second_step(tenk_text) if tenk_text else None
        if finding:
            return TargetOutcome(
                audit=_audit_from_row(
                    row,
                    reason(
                        REASON_SECOND_STEP_FMT.format(
                            form="10-K",
                            filed=tenk.filing_date if tenk else "?",
                            evidence=finding.phrase[:180],
                        )
                    ),
                )
            )
        tenq = edgar.latest_filing(subs, "10-Q", fetcher=self.fetcher, ttl_days=SUBMISSIONS_TTL_DAYS)
        tenq_text = ""
        if tenq is not None and (
            tenk is None
            or tenk.filing_date is None
            or (tenq.filing_date or date.min) > tenk.filing_date
        ):
            tenq_text = edgar.filing_text(self.fetcher, tenq, self.doc_ttl)
            finding = describes_completed_second_step(tenq_text) if tenq_text else None
            if finding:
                return TargetOutcome(
                    audit=_audit_from_row(
                        row,
                        reason(
                            REASON_SECOND_STEP_FMT.format(
                                form="10-Q",
                                filed=tenq.filing_date,
                                evidence=finding.phrase[:180],
                            )
                        ),
                    )
                )

        # 4. Standard conversion: never had an MHC at all (design.md 11's NSTS,
        #    CLST, TCBS, PBBK). Checked before the confidence gate so those get a
        #    meaningful exclusion_reason instead of a bare "failed classification".
        if tenk_text and looks_like_standard_conversion(tenk_text):
            return TargetOutcome(audit=_audit_from_row(row, reason(REASON_STANDARD_CONVERSION)))

        # design.md 6: two of three checks must agree. One check -> LOW ->
        # audit only (design.md 10.3); zero -> not an MHC at all.
        if not result.is_mhc:
            if result.checks_passed:
                text = REASON_LOW_CONFIDENCE_FMT.format(checks=result.checks_passed)
            else:
                text = REASON_NO_EVIDENCE
            return TargetOutcome(audit=_audit_from_row(row, reason(text)))
        if row.confidence is Confidence.LOW:  # defensive; is_mhc implies >= 2 checks
            return TargetOutcome(
                audit=_audit_from_row(
                    row, reason(REASON_LOW_CONFIDENCE_FMT.format(checks=result.checks_passed))
                )
            )

        # 5. Exchange / recency (see THE EXCHANGE FILTER RULING above).
        if not _is_exchange_listed(row.exchange) and not self.cfg.include_otc:
            cutoff = _years_ago(self.cfg.otc_recency_years)
            latest_periodic = max(
                (f.filing_date for f in (tenk, tenq) if f is not None and f.filing_date),
                default=None,
            )
            if latest_periodic is None or latest_periodic < cutoff:
                return TargetOutcome(
                    audit=_audit_from_row(
                        row, reason(REASON_OTC_STALE_FMT.format(date=cutoff.isoformat()))
                    )
                )
            self._warn_if_stale(row, tenk, latest_periodic, subs)

        # 6. include_announced=False -> ANNOUNCED / IN_OFFERING to audit only.
        if not self.cfg.include_announced and row.status in (
            Status.ANNOUNCED,
            Status.IN_OFFERING,
        ):
            return TargetOutcome(
                audit=_audit_from_row(
                    row, reason(REASON_ANNOUNCED_FMT.format(status=row.status.value))
                )
            )

        return TargetOutcome(row=row)

    def _warn_if_stale(
        self, row: Row, tenk: edgar.Filing | None, latest_periodic: date, subs: dict
    ) -> None:
        """Flag a row kept by the recency branch whose evidence is old.

        Users must not mistake stale evidence for current evidence: OFED is
        classified from a 10-K filed 2022-09-20 and has not filed since 2023.
        """
        tenk_date = tenk.filing_date if tenk else None
        if tenk_date is not None and tenk_date >= _years_ago(STALE_TENK_YEARS):
            return
        parts = [
            f"{row.ticker or row.company_name}: classified from a 10-K filed "
            f"{tenk_date or 'never'}"
        ]
        # Free metadata: a Form 15 / Form 25 says the registrant deregistered.
        dereg = edgar.filings_of_form(subs, DEREGISTRATION_FORMS)
        if dereg:
            parts.append(
                f"registrant filed {dereg[0].form} on {dereg[0].filing_date} (deregistration)"
            )
        parts.append(
            f"newest periodic report {latest_periodic}; evidence is stale but the row was "
            f"kept by the include_otc recency rule (otc_recency_years="
            f"{self.cfg.otc_recency_years})"
        )
        self.meta.add_warning("; ".join(parts))

    def _collect_8ks(self, subs: dict, limit: int = EIGHTK_MAX) -> list[dict]:
        """8-K bodies for design.md 7, newest first and bounded.

        Bodies are fetched only for 8-Ks whose EDGAR item list intersects
        status.py's OWN ``ANNOUNCEMENT_ITEMS`` / ``COMPLETION_ITEMS`` sets (or
        that record no items at all -- e.g. 8-K12B). That is a prefetch filter
        built from the state machine's constants, not a second copy of it: an
        Item 2.02 earnings release can never move the machine, and skipping it
        is what keeps a cold run from downloading every 8-K a bank ever filed.
        """
        since = date.today() - timedelta(days=EIGHTK_LOOKBACK_DAYS)
        wanted_items = ANNOUNCEMENT_ITEMS | COMPLETION_ITEMS
        filings = edgar.filings_of_form(subs, ["8-K", "8-K12B"], since, fetcher=None)
        selected: list[edgar.Filing] = []
        for filing in filings:
            items = {part.strip() for part in str(filing.items or "").split(",") if part.strip()}
            if items and not (items & wanted_items):
                continue
            selected.append(filing)
            if len(selected) >= limit:
                break
        out: list[dict] = []
        for filing in selected:
            text = edgar.filing_text(self.fetcher, filing, self.doc_ttl)
            out.append(_filing_dict(filing, text))
        return out

    def _collect_deregistrations(self, subs: dict, limit: int = DEREGISTRATION_MAX) -> list[dict]:
        """Form 15/25 deregistration filings for the design.md 7 state machine.

        status.py now treats the Form 15 family (alongside 8-K12B, which
        ``_collect_8ks`` already supplies) as second-step completion evidence.
        These are one-page forms -- status.py keys on the form type and CIK
        relationship, not on prose -- so no body is fetched here; that keeps a
        cold run from burning fetches on filings whose text is never read.
        """
        filings = edgar.filings_of_form(subs, DEREGISTRATION_FORMS, fetcher=None)[:limit]
        return [_filing_dict(filing, None) for filing in filings]

    def _collect_s1s(self, subs: dict, limit: int = S1_MAX) -> list[dict]:
        """S-1 / 424B3 bodies for design.md 7, newest first and bounded."""
        filings = edgar.filings_of_form(
            subs, ["S-1", "S-1/A", "424B3", "424B4"], fetcher=None, include_amendments=True
        )[:limit]
        out: list[dict] = []
        for filing in filings:
            text = edgar.filing_text(self.fetcher, filing, self.doc_ttl)
            out.append(_filing_dict(filing, text))
        return out

    # ------------------------------------------------------------------ #
    # Unmatched seed / list rows (design.md 5: never dropped silently)
    # ------------------------------------------------------------------ #

    def reconcile_unmatched(self) -> None:
        """Every unresolved seed / NY Fed / NIC row becomes an Audit row.

        Rows whose RSSD or normalized name was claimed by a target that the
        pipeline actually processed are NOT audited -- they were matched, just
        by a different identifier than the one they arrived with (this is the
        FDIC CERT bridge closing the loop, design.md 5 stage 3).
        """
        source_labels = {
            "nyfed": "NY Fed S&LHC list",
            "nic": "FFIEC/NIC relationship chain",
            "seed": "seed file entry",
            "edgar_fts": "EDGAR full-text sweep hit",
        }
        for candidate in self.unresolved:
            if candidate.rssd and str(candidate.rssd) in self._claimed_rssd:
                logger.debug("unmatched %s row reconciled by RSSD %s", candidate.source, candidate.rssd)
                continue
            if candidate.ticker and candidate.ticker.strip().upper() in self._claimed_tickers:
                logger.debug("unmatched %s row reconciled by ticker %s", candidate.source, candidate.ticker)
                continue
            key = _normalized_key(candidate.name)
            bank_key = _normalized_key(candidate.raw.get("bank_name"))
            claimed = self._claimed_names
            if (key and key in claimed) or (bank_key and bank_key in claimed):
                logger.debug("unmatched %s row reconciled by name %r", candidate.source, key)
                continue
            # The NY Fed prints the top-tier ("Oconee Federal, MHC") where EDGAR
            # carries the mid-tier ("Oconee Federal Financial Corp"); one name
            # contains the other once both are normalized.
            if key and len(key) >= 8 and any(key in c or c in key for c in claimed):
                logger.debug("unmatched %s row reconciled by name containment %r", candidate.source, key)
                continue
            detail_bits = []
            if candidate.rssd:
                detail_bits.append(f"RSSD {candidate.rssd}")
            if candidate.ticker:
                detail_bits.append(f"ticker {candidate.ticker}")
            if candidate.state:
                detail_bits.append(f"state {candidate.state}")
            bank = str(candidate.raw.get("bank_name") or "")
            if bank:
                detail_bits.append(f"institution {bank!r}")
            detail = f": {', '.join(detail_bits)}" if detail_bits else ""
            self.audit_rows.append(
                _audit_from_candidate(
                    candidate,
                    REASON_UNMATCHED_FMT.format(
                        source=source_labels.get(candidate.source, candidate.source),
                        detail=detail,
                    ),
                )
            )

    # ------------------------------------------------------------------ #
    # Stage 7: appraisal cross-check
    # ------------------------------------------------------------------ #

    def stage7_audit_diff(self) -> None:
        """Diff the universe against the newest EX-99.3 roster (design.md 4.5).

        Cross-check ONLY. The roster never adds or removes a row; a mismatch is
        recorded in both directions as a Run Metadata warning so a classifier
        drift is visible without changing the output.
        """
        logger.info("STAGE 7  audit: EX-99.3 appraisal roster cross-check")
        try:
            appraisal = edgar.latest_appraisal(self.fetcher, ttl_days=APPRAISAL_TTL_DAYS)
        except FetchError as exc:
            self.meta.add_warning(f"appraisal roster unavailable ({exc}); no Stage 7 cross-check")
            return
        if appraisal is None:
            self.meta.add_warning(
                "no EX-99.3 appraisal could be located via EDGAR full-text search; "
                "no Stage 7 cross-check was possible (design.md 4.5)"
            )
            return

        self.meta.appraisal_url = appraisal.url
        self.meta.appraisal_date = appraisal.filing_date
        self.meta.appraisal_names = list(appraisal.names)

        if not appraisal.names:
            self.meta.add_warning(
                f"appraisal {appraisal.url} located ({appraisal.company_name}, "
                f"{appraisal.filing_date}) but its roster table could not be parsed: "
                f"{appraisal.notes or 'no detail'}"
            )
            return

        ours_by_key = {_normalized_key(r.company_name): r for r in self.rows if r.company_name}
        our_tickers = {(r.ticker or "").upper() for r in self.rows if r.ticker}
        roster_tickers = {t.upper() for t in appraisal.tickers}

        missing = [
            name
            for name in appraisal.names
            if _normalized_key(name) not in ours_by_key
        ]
        extra = [
            f"{r.ticker or r.company_name}"
            for r in self.rows
            if _normalized_key(r.company_name)
            not in {_normalized_key(n) for n in appraisal.names}
            and (r.ticker or "").upper() not in roster_tickers
        ]

        logger.info(
            "appraisal %s (%s): %d roster name(s) vs %d of ours",
            appraisal.url,
            appraisal.filing_date,
            len(appraisal.names),
            len(self.rows),
        )
        if missing:
            self.meta.add_warning(
                f"appraisal cross-check: {len(missing)} roster name(s) absent from our universe "
                f"({appraisal.filing_date} EX-99.3): {', '.join(missing)}"
            )
        if extra:
            self.meta.add_warning(
                f"appraisal cross-check: {len(extra)} of our rows are not on the "
                f"{appraisal.filing_date} EX-99.3 roster: {', '.join(extra)}"
            )
        if not missing and not extra:
            logger.info("appraisal cross-check: exact agreement")
        # design.md 4.5's own sanity band.
        if len(self.rows) > 3 * max(1, len(appraisal.names)):
            self.meta.add_warning(
                f"universe size {len(self.rows)} is far above the appraisal roster's "
                f"{len(appraisal.names)}; design.md 4.5 says that means a bug"
            )

    # ------------------------------------------------------------------ #
    # Driver
    # ------------------------------------------------------------------ #

    def run(self) -> tuple[list[Row], list[AuditRow]]:
        seeds = self.stage1_seed()
        sweep = self.stage2_sweep()
        targets = self.stage3_map(list(seeds) + list(sweep))

        if self.args.limit is not None:
            if self.args.limit < 0:
                raise ConfigurationError("--limit must be >= 0")
            if self.args.limit < len(targets):
                self.meta.add_warning(
                    f"--limit {self.args.limit}: only {self.args.limit} of {len(targets)} "
                    f"candidates were processed; this run is NOT a complete universe"
                )
                targets = targets[: self.args.limit]

        logger.info("STAGES 4-6  processing %d target(s)", len(targets))
        for index, target in enumerate(targets, start=1):
            label = target.ticker or target.name or target.cik
            logger.info("[%d/%d] %s (CIK %s)", index, len(targets), label, target.cik)
            try:
                outcome = self.process_target(target)
            except FetchError as exc:
                self.audit_rows.append(
                    _audit_from_candidate(
                        target.candidates[0] if target.candidates else Candidate("?", target.name),
                        f"processing failed after retries: {exc}",
                    )
                )
                continue
            except Exception as exc:  # one bad filer must never kill a run
                logger.exception("unhandled error processing CIK %s", target.cik)
                self.meta.add_warning(f"CIK {target.cik} ({label}) failed to process: {exc!r}")
                self.audit_rows.append(
                    _audit_from_candidate(
                        target.candidates[0] if target.candidates else Candidate("?", target.name),
                        f"processing error: {exc!r}",
                    )
                )
                continue
            if outcome.row is not None:
                self.rows.append(outcome.row)
            if outcome.audit is not None:
                self.audit_rows.append(outcome.audit)

        self.reconcile_unmatched()
        self.stage7_audit_diff()

        self.rows.sort(key=row_sort_key)
        self.audit_rows.sort(key=row_sort_key)
        return self.rows, self.audit_rows


# --------------------------------------------------------------------------- #
# EDGAR ownership-document plumbing
#
# NOT a design.md 6 classification regex: the MHC-name pattern that decides
# check C lives in classify.py (``MHC_HOLDER_NAME_RE``). This only lifts the
# reporting owner's NAME out of an EDGAR Form 3/4 document so classify.py has
# the ``reporting_owner_name`` field its documented input shape asks for.
# --------------------------------------------------------------------------- #

#: Ownership forms are filed as XML (``<rptOwnerName>...</rptOwnerName>``); the
#: XSL-rendered HTML variant labels the same value instead.
_RPT_OWNER_XML_RE = re.compile(r"rptOwnerName\s*>\s*([^<>]{2,160}?)\s*<", re.IGNORECASE)
_RPT_OWNER_HTML_RE = re.compile(
    r"Name\s+and\s+Address\s+of\s+Reporting\s+Person\s*\*?\s*[:\-]?\s*([^0-9<]{3,120})",
    re.IGNORECASE,
)


def _reporting_owner_names(text: str) -> list[str]:
    """Reporting owner name(s) from a Form 3/4/5 document's text."""
    if not text:
        return []
    names = [m.group(1).strip() for m in _RPT_OWNER_XML_RE.finditer(text)]
    if not names:
        names = [m.group(1).strip() for m in _RPT_OWNER_HTML_RE.finditer(text)]
    out: list[str] = []
    for name in names:
        if name and name not in out:
            out.append(name)
    return out[:5]


# --------------------------------------------------------------------------- #
# Stage 8: output
# --------------------------------------------------------------------------- #


def _import_output():
    """Import ``output`` lazily.

    Deferred so that ``import main`` (and ``--help``, and the configuration
    error paths) work while output.py is being written in parallel, exactly as
    config.py defers ``yaml``. A missing writer is reported, never stubbed.
    """
    import output  # noqa: PLC0415 - deliberate lazy import

    return output


def stage8_output(
    cfg: Config, rows: list[Row], audit_rows: list[AuditRow], meta: RunMetadata, args
) -> tuple[Path, Path]:
    """Write the CSV + XLSX and, when asked, the diff report (design.md 10, 13)."""
    logger.info("STAGE 8  output: %d row(s), %d audit row(s)", len(rows), len(audit_rows))
    output = _import_output()

    output_dir = Path(cfg.output_dir).expanduser()
    csv_path, xlsx_path = output.output_paths(output_dir)

    previous: Path | None = None
    if args.diff_against is not None:
        if args.diff_against == DIFF_LATEST:
            previous = output.latest_previous_csv(output_dir, exclude=csv_path)
            if previous is None:
                meta.add_warning(
                    f"--diff-against: no previous CSV found in {output_dir}; nothing to diff"
                )
        else:
            previous = Path(args.diff_against).expanduser()
            if not previous.exists():
                raise ConfigurationError(f"--diff-against: no such file: {previous}")

    output.write_csv(rows, csv_path)
    output.write_xlsx(rows, audit_rows, meta, xlsx_path)

    if previous is not None:
        try:
            diff = output.diff_against(rows, previous)
        except Exception as exc:  # a broken previous file must not fail the run
            meta.add_warning(f"--diff-against {previous} failed: {exc!r}")
        else:
            print(f"\nDiff against {diff.previous_path}:")
            for line in diff.summary_lines():
                print(f"  {line}")

    return csv_path, xlsx_path


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def _summarize(rows: list[Row], audit_rows: list[AuditRow], meta: RunMetadata) -> None:
    """Console summary + the design.md 12.5 sanity band."""
    counts: dict[str, int] = {}
    for row in rows:
        counts[row.status.value] = counts.get(row.status.value, 0) + 1
    counts["_primary_rows"] = len(rows)
    counts["_audit_rows"] = len(audit_rows)
    meta.counts_by_status = counts

    print()
    print(f"MHC Universe: {len(rows)} row(s)")
    for status in (Status.ANNOUNCED, Status.IN_OFFERING, Status.MHC_ACTIVE):
        if counts.get(status.value):
            print(f"  {status.value:<12} {counts[status.value]}")
    for row in rows:
        pct = f"{row.mhc_ownership_pct:.1%}" if row.mhc_ownership_pct is not None else "  n/a"
        print(f"  {row.ticker:<6} {row.status.value:<12} {pct:>6}  {row.company_name}")
    print(f"Audit sheet:  {len(audit_rows)} row(s)")

    # design.md 12.5: "high single digits to low teens" on the default setting.
    if rows and not 5 <= len(rows) <= 20:
        meta.add_warning(
            f"universe size {len(rows)} is outside design.md 12.5's expected "
            f"high-single-digits-to-low-teens band; investigate before shipping"
        )


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)  # argparse exits 2 on bad usage
    setup_logging(args.verbose)

    started = time.monotonic()
    meta = RunMetadata()

    try:
        cfg, config_path = resolve_config(args)
        overrides = apply_cli_overrides(cfg, args)
    except ConfigurationError as exc:
        print(f"\nERROR: {exc}\n", file=sys.stderr)
        return EXIT_FATAL

    meta.config_used = {
        **config_mod.to_dict(cfg),
        "config_path": str(config_path),
        "cli_overrides": overrides or "none",
        "otc_recency_years_note": (
            "design.md 6's exchange filter is implemented as a filing-recency rule; "
            "see main.OTC_RECENCY_YEARS"
        ),
    }
    logger.info(
        "config: cache_mode=%s ttl=%sd announced=%s otc=%s otc_recency=%sy out=%s",
        cfg.cache_mode,
        cfg.cache_ttl_days,
        cfg.include_announced,
        cfg.include_otc,
        cfg.otc_recency_years,
        cfg.output_dir,
    )

    try:
        screener = Screener(cfg, args, meta)
    except ValueError as exc:  # a bad User-Agent reaches Fetcher's validation
        print(f"\nERROR: {exc}\n", file=sys.stderr)
        return EXIT_FATAL

    try:
        rows, audit_rows = screener.run()
        _summarize(rows, audit_rows, meta)

        meta.run_finished_at = utcnow()
        # design.md 12.6: every upstream source with its fetch date.
        meta.record_fetch_log(screener.fetcher.log)

        csv_path, xlsx_path = stage8_output(cfg, rows, audit_rows, meta, args)
    except ConfigurationError as exc:
        print(f"\nERROR: {exc}\n", file=sys.stderr)
        return EXIT_FATAL
    except ModuleNotFoundError as exc:
        print(
            f"\nERROR: a required module is missing ({exc}). "
            "Run run.bat so dependencies are installed, or check src/output.py exists.\n",
            file=sys.stderr,
        )
        return EXIT_FATAL
    except KeyboardInterrupt:
        print("\nInterrupted; nothing was written.", file=sys.stderr)
        return EXIT_FATAL
    except Exception as exc:
        logger.exception("run failed")
        print(f"\nERROR: {exc!r}\n", file=sys.stderr)
        return EXIT_FATAL

    if meta.warnings:
        print(f"\n{len(meta.warnings)} warning(s) recorded on the Run Metadata sheet:")
        for warning in meta.warnings[:20]:
            print(f"  ! {warning}")
        if len(meta.warnings) > 20:
            print(f"  ... and {len(meta.warnings) - 20} more")

    elapsed = time.monotonic() - started
    print()
    print(f"CSV : {csv_path}")
    print(f"XLSX: {xlsx_path}")
    print(f"Done in {elapsed:.1f}s.")
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
