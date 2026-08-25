"""Configuration and the startup interview (design.md 3).

``main.py`` owns the CLI flags (``--reconfigure``, ``--non-interactive``,
``--full-rebuild``); this module owns everything else about configuration:

* the interview questions, verbatim and in order, with their stated defaults;
* the ``config.yaml`` round-trip;
* ``SEC_USER_AGENT`` (and friends) from the environment;
* :func:`validate_user_agent`, the canonical rule for the SEC User-Agent.
  ``http_client`` imports it from here so configuration and the HTTP layer can
  never disagree about what counts as an acceptable SEC User-Agent.

design.md 3 made the SEC User-Agent question 1 of six, mandatory and with no
default. It is now hardcoded to :data:`DEFAULT_SEC_USER_AGENT` and is not asked
about: this tool ships for one operator, and the interview asked the same
question every time. It remains overridable by ``SEC_USER_AGENT`` or by a
``sec_user_agent`` key in ``config.yaml``; the validation rule is unchanged, so
an override still has to be a real ``Name email@domain.tld``.

``pyyaml`` is imported lazily inside :func:`load_config` / :func:`save_config` so
this module stays importable before dependencies are installed.
"""

from __future__ import annotations

import logging
import os
import re
import sys
from dataclasses import asdict, dataclass, fields
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "Config",
    "InterviewInputError",
    "DEFAULT_CONFIG_FILENAME",
    "DEFAULT_SEC_USER_AGENT",
    "CACHE_MODES",
    "CACHE_MODE_BY_CHOICE",
    "UA_PROMPT",
    "load_config",
    "save_config",
    "run_interview",
    "config_from_env",
    "to_dict",
    "from_dict",
    "validate_user_agent",
]

DEFAULT_CONFIG_FILENAME = "config.yaml"

#: design.md 3 question 2 answers, in prompt order.
CACHE_MODES = ("fresh", "refresh_edgar", "full_rebuild")
CACHE_MODE_BY_CHOICE = {"1": "fresh", "2": "refresh_edgar", "3": "full_rebuild"}
_CHOICE_BY_CACHE_MODE = {v: k for k, v in CACHE_MODE_BY_CHOICE.items()}

#: design.md 3 question 1, verbatim. No longer asked (see the module docstring);
#: kept because it is the canonical description of the expected shape and the
#: error messages in :func:`validate_user_agent` quote it.
UA_PROMPT = 'Name Email (e.g. "Euen Gunn euen@phosphites.com")'

#: The SEC User-Agent used unless ``SEC_USER_AGENT`` or ``config.yaml`` overrides
#: it. Hardcoded rather than asked -- see the module docstring.
DEFAULT_SEC_USER_AGENT = "Euen Gunn euen@phosphites.com"


# --------------------------------------------------------------------------- #
# User-Agent validation (design.md 3 question 1, 4.3)
# --------------------------------------------------------------------------- #

_EMAIL_RE = re.compile(r"[^@\s<>()\[\],;:]+@[^@\s<>()\[\],;:]+\.[A-Za-z]{2,}")
_LETTER_RE = re.compile(r"[A-Za-z]")

#: Local-parts that mean the user pasted the prompt back instead of an address.
_PLACEHOLDER_LOCALPARTS = frozenset(
    {
        "email",
        "youremail",
        "your-email",
        "your.email",
        "name",
        "yourname",
        "your.name",
        "user",
        "username",
        "changeme",
        "xxx",
        "xxxx",
    }
)
_SUSPICIOUS_DOMAINS = frozenset({"example.com", "example.org", "localhost", "domain.com"})


def validate_user_agent(user_agent: str | None) -> str:
    """Validate and normalize an SEC User-Agent string.

    design.md 4.3 requires a descriptive UA carrying a contact email or SEC will
    403 / rate-limit aggressively, and design.md 3 forbids silently proceeding
    with a fake one. Accepts anything shaped like ``Name email@domain.tld``.

    Raises:
        ValueError: when the string is empty/whitespace, has no letters, has no
            email-looking token, or the address is obvious placeholder text.

    A syntactically valid but suspicious domain (``example.com``) is warned
    about rather than rejected -- design.md's own prompt example uses one.

    Returns the whitespace-normalized User-Agent.
    """
    if user_agent is None:
        raise ValueError(f"SEC User-Agent is required (design.md 3). Expected: {UA_PROMPT}")
    ua = " ".join(str(user_agent).split())
    if not ua:
        raise ValueError(f"SEC User-Agent is required (design.md 3). Expected: {UA_PROMPT}")
    if not _LETTER_RE.search(ua):
        raise ValueError(f"SEC User-Agent {ua!r} contains no letters. Expected: {UA_PROMPT}")
    match = _EMAIL_RE.search(ua)
    if match is None:
        raise ValueError(
            f"SEC User-Agent {ua!r} has no contact email; SEC requires one "
            f"(design.md 4.3). Expected: {UA_PROMPT}"
        )
    localpart, _, domain = match.group(0).partition("@")
    if localpart.lower() in _PLACEHOLDER_LOCALPARTS:
        raise ValueError(
            f"SEC User-Agent {ua!r} looks like placeholder text; use a real contact address."
        )
    if domain.lower() in _SUSPICIOUS_DOMAINS:
        logger.warning(
            "SEC User-Agent uses a placeholder-looking domain (%s); SEC may throttle it", domain
        )
    return ua


# --------------------------------------------------------------------------- #
# Config
# --------------------------------------------------------------------------- #


@dataclass
class Config:
    """Answers to the design.md 3 startup interview, persisted to ``config.yaml``.

    Fields map 1:1 onto the six questions, in order. ``sec_user_agent`` (q1) is
    no longer asked and defaults to :data:`DEFAULT_SEC_USER_AGENT`; the other
    five are still interview questions.

    ``include_announced`` False drops ``ANNOUNCED`` / ``IN_OFFERING`` rows from
    the primary sheet but keeps them on the audit sheet (design.md 3 q4).
    ``include_otc`` False keeps the list to Nasdaq/NYSE/NYSE American names
    (design.md 3 q5, 6 negative filters).
    """

    sec_user_agent: str = DEFAULT_SEC_USER_AGENT
    cache_mode: str = "fresh"
    cache_ttl_days: int = 7
    include_announced: bool = True
    include_otc: bool = False
    output_dir: str = "./output"

    #: NOT an interview question -- design.md 3 says "ask exactly these" six.
    #:
    #: Recency window, in years, for the design.md 6 exchange filter as main.py
    #: actually implements it. design.md 6 says literally "if include_otc is
    #: false, drop rows whose exchange is not Nasdaq/NYSE/NYSE American", which
    #: would drop OFED -- a design.md 11 case required in the DEFAULT output.
    #: design.md 13 anticipates the conflict ("a few mid-tiers delist from Nasdaq
    #: to OTC to cut reporting costs while staying SEC-registered... exchange-based
    #: filters do not [survive]"), so the line main.py draws is filing recency,
    #: not venue. See ``main.OTC_RECENCY_YEARS`` for the full ruling.
    #:
    #: Defaulted so a config.yaml written before this field existed still loads.
    otc_recency_years: int = 5

    def __post_init__(self) -> None:
        # Blank/absent falls back to the hardcoded default; a non-blank value is
        # still held to the full rule, so an override cannot be junk.
        self.sec_user_agent = validate_user_agent(
            self.sec_user_agent if str(self.sec_user_agent or "").strip() else DEFAULT_SEC_USER_AGENT
        )
        if self.cache_mode not in CACHE_MODES:
            raise ValueError(f"cache_mode must be one of {CACHE_MODES}, got {self.cache_mode!r}")
        self.cache_ttl_days = int(self.cache_ttl_days)
        if self.cache_ttl_days < 0:
            raise ValueError("cache_ttl_days must be >= 0")
        self.include_announced = bool(self.include_announced)
        self.include_otc = bool(self.include_otc)
        self.output_dir = str(self.output_dir or "./output")
        self.otc_recency_years = int(self.otc_recency_years)
        if self.otc_recency_years < 0:
            raise ValueError("otc_recency_years must be >= 0")


def to_dict(cfg: Config) -> dict:
    """Plain-dict view of a :class:`Config`.

    Used for the YAML round-trip and for ``RunMetadata.config_used``
    (design.md 10.3, sheet 3: "the config used").
    """
    return asdict(cfg)


def from_dict(d: dict | None) -> Config | None:
    """Rebuild a :class:`Config` from a dict, ignoring unknown keys.

    Returns ``None`` for a falsy/invalid mapping. Raises ``ValueError`` (via
    :meth:`Config.__post_init__`) if the stored values are unusable, e.g. a
    ``config.yaml`` hand-edited to an unacceptable User-Agent.

    A missing ``sec_user_agent`` key is not an error: it takes
    :data:`DEFAULT_SEC_USER_AGENT`, the same value the tool would have used had
    the key never been written.
    """
    if not d or not isinstance(d, dict):
        return None
    known = {f.name for f in fields(Config)}
    unknown = set(d) - known
    if unknown:
        logger.debug("ignoring unknown config keys: %s", sorted(unknown))
    kwargs: dict[str, Any] = {k: v for k, v in d.items() if k in known}
    if not str(kwargs.get("sec_user_agent") or "").strip():
        kwargs["sec_user_agent"] = DEFAULT_SEC_USER_AGENT
        logger.debug("config has no sec_user_agent; using the default")
    return Config(**kwargs)


def load_config(path: Path) -> Config | None:
    """Load ``config.yaml``.

    Returns ``None`` when the file does not exist, is empty, or is unreadable /
    unparseable -- main.py treats that the same as "first run" and re-interviews
    (design.md 3: run the interview whenever ``config.yaml`` is absent).

    A file that parses but is invalid (unacceptable UA, bad cache_mode) raises
    ``ValueError`` rather than being silently ignored.
    """
    import yaml  # lazy: keeps this module importable before deps are installed

    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        logger.debug("no config at %s", path)
        return None
    except OSError as exc:
        logger.warning("could not read config %s: %s", path, exc)
        return None
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        logger.warning("config %s is not valid YAML (%s); treating as absent", path, exc)
        return None
    if not data:
        return None
    return from_dict(data)


def save_config(cfg: Config, path: Path) -> None:
    """Write ``config.yaml`` (UTF-8, block style, stable key order).

    Creates the parent directory if needed. Round-trips with :func:`load_config`;
    comments are not preserved and are not required.
    """
    import yaml  # lazy: see load_config

    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = yaml.safe_dump(to_dict(cfg), sort_keys=False, default_flow_style=False)
    header = (
        "# MHC screener configuration (design.md 3).\n"
        "# Regenerate interactively with: run.bat --reconfigure\n"
    )
    path.write_text(header + payload, encoding="utf-8")
    logger.info("wrote config to %s", path)


# --------------------------------------------------------------------------- #
# Environment (for --non-interactive, design.md 3)
# --------------------------------------------------------------------------- #

#: Environment variables recognized by :func:`config_from_env`.
ENV_KEYS = {
    "sec_user_agent": "SEC_USER_AGENT",
    "cache_mode": "MHC_CACHE_MODE",
    "cache_ttl_days": "MHC_CACHE_TTL_DAYS",
    "include_announced": "MHC_INCLUDE_ANNOUNCED",
    "include_otc": "MHC_INCLUDE_OTC",
    "output_dir": "MHC_OUTPUT_DIR",
}


def _env_bool(value: str | None, default: bool) -> bool:
    if value is None or not value.strip():
        return default
    return value.strip().lower() in {"1", "true", "t", "yes", "y", "on"}


def config_from_env() -> Config | None:
    """Build a :class:`Config` from environment variables, or ``None``.

    Returns ``None`` when none of :data:`ENV_KEYS` is set to a non-blank value,
    meaning "the environment has nothing to say" -- main.py then falls back to
    ``config.yaml``, and failing that to the defaults. Any single variable is
    enough to produce a Config; ``SEC_USER_AGENT`` is no longer the gate, since
    it now has a hardcoded default (:data:`DEFAULT_SEC_USER_AGENT`).

    Recognized: ``SEC_USER_AGENT``, ``MHC_CACHE_MODE`` (``fresh`` |
    ``refresh_edgar`` | ``full_rebuild``, or ``1``/``2``/``3``),
    ``MHC_CACHE_TTL_DAYS``, ``MHC_INCLUDE_ANNOUNCED``, ``MHC_INCLUDE_OTC``,
    ``MHC_OUTPUT_DIR``.
    """
    if not any((os.environ.get(name) or "").strip() for name in ENV_KEYS.values()):
        return None

    ua = os.environ.get(ENV_KEYS["sec_user_agent"], "").strip() or DEFAULT_SEC_USER_AGENT

    raw_mode = (os.environ.get(ENV_KEYS["cache_mode"], "") or "").strip().lower()
    cache_mode = CACHE_MODE_BY_CHOICE.get(raw_mode, raw_mode) or "fresh"
    if cache_mode not in CACHE_MODES:
        logger.warning("ignoring invalid %s=%r", ENV_KEYS["cache_mode"], raw_mode)
        cache_mode = "fresh"

    raw_ttl = (os.environ.get(ENV_KEYS["cache_ttl_days"], "") or "").strip()
    try:
        ttl = int(raw_ttl) if raw_ttl else 7
    except ValueError:
        logger.warning("ignoring invalid %s=%r", ENV_KEYS["cache_ttl_days"], raw_ttl)
        ttl = 7

    return Config(
        sec_user_agent=ua,
        cache_mode=cache_mode,
        cache_ttl_days=ttl,
        include_announced=_env_bool(os.environ.get(ENV_KEYS["include_announced"]), True),
        include_otc=_env_bool(os.environ.get(ENV_KEYS["include_otc"]), False),
        output_dir=(os.environ.get(ENV_KEYS["output_dir"], "") or "./output").strip() or "./output",
    )


# --------------------------------------------------------------------------- #
# The interview (design.md 3)
# --------------------------------------------------------------------------- #


class InterviewInputError(RuntimeError):
    """Raised when the startup interview cannot read an answer.

    The interview is for a human at a terminal. Returning ``""`` on EOF instead
    made ``run_interview`` spin forever against a closed or redirected stdin
    (``run.bat --reconfigure < NUL`` hung) back when question 1 had no default.
    The UA is hardcoded now, but silently accepting every default from an
    unanswerable stdin would still write a ``config.yaml`` nobody chose, so EOF
    raises. main.py catches this and points the user at ``--non-interactive``.
    """


def _ask(prompt: str) -> str:
    """Read one answer. ``input`` writes the prompt itself, so no ``print``.

    Raises:
        InterviewInputError: on EOF (closed / redirected / exhausted stdin).
    """
    try:
        return input(prompt).strip()
    except EOFError as exc:
        raise InterviewInputError(
            "the startup interview reached end-of-input on stdin with questions "
            "still unanswered"
        ) from exc


def _ask_yes_no(question: str, default: bool) -> bool:
    suffix = "[Y/n]" if default else "[y/N]"
    while True:
        answer = _ask(f"{question} {suffix}: ").lower()
        if not answer:
            return default
        if answer in {"y", "yes"}:
            return True
        if answer in {"n", "no"}:
            return False


def run_interview(existing: Config | None = None) -> Config:
    """Run the design.md 3 startup interview and return a :class:`Config`.

    design.md 3's questions 2-6 are asked verbatim, in order, renumbered 1-5.
    Question 1 (the SEC User-Agent) is not asked: it is hardcoded to
    :data:`DEFAULT_SEC_USER_AGENT`, overridable via ``SEC_USER_AGENT`` or
    ``config.yaml``. Every prompt has a default selectable with Enter.

    When ``existing`` is passed (a ``--reconfigure`` run), its values become the
    Enter-selectable defaults, and its User-Agent is carried through unchanged.

    Raises:
        InterviewInputError: when stdin is not interactive, or reaches EOF
            mid-interview; main.py catches this and points the user at
            ``--non-interactive``.
    """
    # An unattended stdin cannot answer anything, so say so before printing a
    # prompt nobody will ever read.
    stdin = getattr(sys, "stdin", None)
    if stdin is None or getattr(stdin, "closed", False):
        raise InterviewInputError("the startup interview needs stdin, which is closed")
    try:
        interactive = bool(stdin.isatty())
    except (AttributeError, ValueError):  # pragma: no cover - exotic stdin objects
        interactive = False
    if not interactive:
        raise InterviewInputError(
            "the startup interview needs an interactive terminal; stdin is not a tty"
        )

    # --- SEC EDGAR User-Agent (design.md 3 q1) ----------------------------
    # Not asked. Hardcoded, or kept from the config being reconfigured.
    ua = existing.sec_user_agent if existing else DEFAULT_SEC_USER_AGENT

    # --- 1. Cache mode (design.md 3 q2) -----------------------------------
    default_mode = existing.cache_mode if existing else "fresh"
    default_choice = _CHOICE_BY_CACHE_MODE[default_mode]
    cache_mode = default_mode
    while True:
        answer = _ask(
            "1) Cache mode: [1] Use cache where fresh (default)  "
            f"[2] Refresh EDGAR only  [3] Full rebuild [{default_choice}]: "
        )
        if not answer:
            break
        chosen = CACHE_MODE_BY_CHOICE.get(answer.strip())
        if chosen:
            cache_mode = chosen
            break

    # --- 2. Cache TTL (design.md 3 q3) ------------------------------------
    default_ttl = existing.cache_ttl_days if existing else 7
    ttl = default_ttl
    while True:
        answer = _ask(f"2) Cache TTL in days for filing documents [{default_ttl}]: ")
        if not answer:
            break
        try:
            candidate = int(answer)
        except ValueError:
            continue
        if candidate >= 0:
            ttl = candidate
            break

    # --- 3. Announced-but-not-closed second steps (design.md 3 q4) --------
    include_announced = _ask_yes_no(
        "3) Include announced-but-not-closed second steps?",
        existing.include_announced if existing else True,
    )

    # --- 4. OTC / non-exchange-listed filers (design.md 3 q5) -------------
    include_otc = _ask_yes_no(
        "4) Include OTC / non-exchange-listed filers?",
        existing.include_otc if existing else False,
    )

    # --- 5. Output directory (design.md 3 q6) -----------------------------
    default_out = existing.output_dir if existing else "./output"
    output_dir = _ask(f"5) Output directory [{default_out}]: ") or default_out

    cfg = Config(
        sec_user_agent=ua,
        cache_mode=cache_mode,
        cache_ttl_days=ttl,
        include_announced=include_announced,
        include_otc=include_otc,
        output_dir=output_dir,
    )
    logger.info(
        "interview complete: cache_mode=%s ttl=%sd announced=%s otc=%s out=%s",
        cfg.cache_mode,
        cfg.cache_ttl_days,
        cfg.include_announced,
        cfg.include_otc,
        cfg.output_dir,
    )
    return cfg
