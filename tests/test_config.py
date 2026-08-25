"""config.py -- the startup interview and config.yaml (design.md 3).

Includes the EOF regression: ``run_interview()`` used to spin forever when stdin
is at EOF. ``_ask`` swallowed ``EOFError`` and returned ``""``, and question 1
(the SEC User-Agent) had NO default, so the validation loop re-prompted forever.
The User-Agent is hardcoded now (``DEFAULT_SEC_USER_AGENT``) and not asked
about, but EOF must still raise rather than silently accepting every default.

Those tests carry their own loop guards so a regression FAILS the suite instead
of hanging CI. There is no pytest-timeout plugin in this venv, so the guard is
built two ways: a hard cap on the number of prompts answered, and a wall-clock
budget. Neither can hang.
"""

from __future__ import annotations

import builtins
import time
from pathlib import Path

import pytest

import config as config_mod
from config import (
    CACHE_MODE_BY_CHOICE,
    CACHE_MODES,
    DEFAULT_SEC_USER_AGENT,
    Config,
    config_from_env,
    from_dict,
    load_config,
    run_interview,
    save_config,
    to_dict,
    validate_user_agent,
)

GOOD_UA = "Euen Gunn euen@example.com"

#: How many prompts a correct interview could ever need. Anything past this is a
#: loop, not a slow user.
LOOP_GUARD_CALLS = 50

#: Wall-clock budget for a single interview call. Generous by three orders of
#: magnitude; it exists only so a spin cannot become a hung CI job.
LOOP_GUARD_SECONDS = 5.0


class InterviewLooped(Exception):
    """Raised by the scripted-stdin double once the prompt count is implausible."""


class _ScriptedInput:
    """A ``builtins.input`` replacement that answers from a list, then EOFs.

    Every call is counted; once the count passes :data:`LOOP_GUARD_CALLS` it
    raises :class:`InterviewLooped` instead of looping forever. That makes the
    "does it spin?" question deterministic and un-hangable.
    """

    def __init__(self, answers=(), then_eof=True) -> None:
        self.answers = list(answers)
        self.then_eof = then_eof
        self.calls = 0
        self.prompts: list[str] = []

    def __call__(self, prompt=""):
        self.calls += 1
        self.prompts.append(str(prompt))
        if self.calls > LOOP_GUARD_CALLS:
            raise InterviewLooped(
                f"run_interview asked {self.calls} questions; it is looping "
                f"(prompt: {prompt!r})"
            )
        if self.answers:
            return self.answers.pop(0)
        if self.then_eof:
            raise EOFError
        return ""


class _FakeTtyStdin:
    """Stdin that claims to be a terminal, so ``run_interview`` gets past its
    is-a-tty precheck and the EOF path inside the question loop is exercised."""

    closed = False

    def isatty(self) -> bool:
        return True


# --------------------------------------------------------------------------- #
# validate_user_agent (design.md 3 q1 / 4.3)
# --------------------------------------------------------------------------- #


def test_validate_user_agent_accepts_the_documented_example():
    assert validate_user_agent(GOOD_UA) == GOOD_UA


def test_validate_user_agent_normalizes_whitespace():
    assert validate_user_agent("  Euen   Gunn\teuen@example.com \n") == GOOD_UA


@pytest.mark.parametrize("ua", [None, "", "   ", "\t\n"])
def test_validate_user_agent_rejects_empty(ua):
    with pytest.raises(ValueError):
        validate_user_agent(ua)


@pytest.mark.parametrize(
    "ua",
    [
        "Euen Gunn",
        "MHC Screener",
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64)",
        "python-requests/2.34.2",
        "euen at example dot com",
    ],
)
def test_validate_user_agent_rejects_a_ua_with_no_contact_email(ua):
    """design.md 4.3: SEC requires a descriptive UA carrying a contact email or
    it 403s / rate-limits aggressively."""
    with pytest.raises(ValueError, match="contact email"):
        validate_user_agent(ua)


@pytest.mark.parametrize(
    "ua",
    [
        "Name your.email@example.com",
        "MHC Screener email@example.com",
        "Screener yourname@example.com",
        "Bot changeme@example.com",
        "Tool user@example.com",
        "Tool xxx@example.com",
    ],
)
def test_validate_user_agent_rejects_obvious_placeholders(ua):
    """design.md 3 forbids silently proceeding with a fake UA."""
    with pytest.raises(ValueError, match="placeholder"):
        validate_user_agent(ua)


def test_validate_user_agent_rejects_a_string_with_no_letters():
    with pytest.raises(ValueError, match="no letters"):
        validate_user_agent("12345 67890@111.222")


def test_validate_user_agent_accepts_a_real_looking_address():
    for ua in (
        "MHC Screener euen@phosphites.com",
        "Jane Doe jane.doe+sec@somebank.co.uk",
    ):
        assert validate_user_agent(ua) == ua


def test_a_suspicious_domain_is_warned_about_not_rejected(caplog):
    """design.md's own prompt example uses example.com, so rejecting it would
    reject the documented answer."""
    with caplog.at_level("WARNING"):
        assert validate_user_agent(GOOD_UA) == GOOD_UA
    assert any("placeholder-looking domain" in r.message for r in caplog.records)


# --------------------------------------------------------------------------- #
# Config / to_dict / from_dict
# --------------------------------------------------------------------------- #


def test_to_dict_from_dict_round_trip():
    cfg = Config(
        sec_user_agent=GOOD_UA,
        cache_mode="full_rebuild",
        cache_ttl_days=14,
        include_announced=False,
        include_otc=True,
        output_dir="./out2",
    )
    restored = from_dict(to_dict(cfg))
    assert restored == cfg
    assert to_dict(restored) == to_dict(cfg)


def test_to_dict_covers_the_six_interview_answers():
    """design.md 3's six questions must all survive the dict round-trip.

    Asserted as a subset rather than an exact set: Config has grown at least one
    field beyond the six (``otc_recency_years``), which is a legitimate
    extension, and pinning the exact key set would turn every such addition into
    a test failure for no safety benefit. The round-trip test above is what
    actually guards the extra fields.
    """
    keys = set(to_dict(Config(sec_user_agent=GOOD_UA)))
    assert {
        "sec_user_agent", "cache_mode", "cache_ttl_days",
        "include_announced", "include_otc", "output_dir",
    } <= keys


def test_the_default_user_agent_is_hardcoded_and_valid():
    """It is no longer asked for, so nothing else validates it at runtime."""
    assert DEFAULT_SEC_USER_AGENT == "Euen Gunn euen@phosphites.com"
    assert validate_user_agent(DEFAULT_SEC_USER_AGENT) == DEFAULT_SEC_USER_AGENT
    assert Config().sec_user_agent == DEFAULT_SEC_USER_AGENT


def test_config_defaults_match_design_3():
    cfg = Config(sec_user_agent=GOOD_UA)
    assert cfg.cache_mode == "fresh"
    assert cfg.cache_ttl_days == 7
    assert cfg.include_announced is True
    assert cfg.include_otc is False
    assert cfg.output_dir == "./output"


def test_from_dict_ignores_unknown_keys():
    cfg = from_dict({"sec_user_agent": GOOD_UA, "someday_flag": True})
    assert cfg is not None and cfg.sec_user_agent == GOOD_UA


@pytest.mark.parametrize("bad", [None, {}, [], "text", 0])
def test_from_dict_returns_none_for_a_falsy_or_non_mapping(bad):
    assert from_dict(bad) is None


def test_from_dict_uses_the_default_when_the_user_agent_key_is_missing():
    """The UA is hardcoded, so an absent key is not an error -- it is the same
    value the tool would have used anyway."""
    cfg = from_dict({"cache_mode": "fresh"})
    assert cfg is not None and cfg.sec_user_agent == DEFAULT_SEC_USER_AGENT


def test_from_dict_still_rejects_a_present_but_unusable_user_agent():
    with pytest.raises(ValueError):
        from_dict({"sec_user_agent": "no email here"})


def test_config_rejects_an_invalid_cache_mode():
    with pytest.raises(ValueError):
        Config(sec_user_agent=GOOD_UA, cache_mode="turbo")


def test_config_rejects_a_negative_ttl():
    with pytest.raises(ValueError):
        Config(sec_user_agent=GOOD_UA, cache_ttl_days=-1)


def test_config_validates_the_user_agent_on_construction():
    with pytest.raises(ValueError):
        Config(sec_user_agent="no email here")


def test_cache_mode_choices_match_the_prompt_order():
    assert CACHE_MODE_BY_CHOICE == {"1": "fresh", "2": "refresh_edgar", "3": "full_rebuild"}
    assert CACHE_MODES == ("fresh", "refresh_edgar", "full_rebuild")


# --------------------------------------------------------------------------- #
# load_config / save_config
# --------------------------------------------------------------------------- #


def test_load_config_on_a_missing_path_returns_none(tmp_path):
    assert load_config(tmp_path / "nope.yaml") is None


def test_load_config_on_an_empty_file_returns_none(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("", encoding="utf-8")
    assert load_config(path) is None


def test_load_config_on_invalid_yaml_returns_none(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("sec_user_agent: [unclosed\n", encoding="utf-8")
    assert load_config(path) is None


def test_load_config_on_a_directory_returns_none(tmp_path):
    (tmp_path / "config.yaml").mkdir()
    assert load_config(tmp_path / "config.yaml") is None


def test_save_config_then_load_config_round_trips_in_a_tmp_dir(tmp_path):
    cfg = Config(
        sec_user_agent="MHC Screener euen@phosphites.com",
        cache_mode="refresh_edgar",
        cache_ttl_days=3,
        include_announced=False,
        include_otc=True,
        output_dir=str(tmp_path / "out"),
    )
    path = tmp_path / "nested" / "config.yaml"
    save_config(cfg, path)

    assert path.is_file()
    assert load_config(path) == cfg
    text = path.read_text(encoding="utf-8")
    assert text.startswith("# MHC screener configuration")
    assert "--reconfigure" in text


def test_a_config_yaml_with_the_user_agent_removed_uses_the_default(tmp_path):
    path = tmp_path / "config.yaml"
    path.write_text("cache_mode: fresh\ncache_ttl_days: 7\n", encoding="utf-8")
    cfg = load_config(path)
    assert cfg is not None and cfg.sec_user_agent == DEFAULT_SEC_USER_AGENT


def test_a_config_yaml_with_a_junk_user_agent_still_raises(tmp_path):
    """An override that cannot work must be loud, not silently replaced."""
    path = tmp_path / "config.yaml"
    path.write_text("sec_user_agent: python-requests/2.34.2\n", encoding="utf-8")
    with pytest.raises(ValueError):
        load_config(path)


# --------------------------------------------------------------------------- #
# config_from_env (design.md 3, --non-interactive)
# --------------------------------------------------------------------------- #


def test_config_from_env_is_none_on_a_clean_environment():
    """The conftest autouse fixture already stripped the env vars, so this is
    also the "clean machine" assertion the locked testing decision requires.

    ``None`` means "the environment has nothing to say", which lets main.py fall
    back to config.yaml before the defaults.
    """
    assert config_from_env() is None


def test_config_from_env_is_none_when_the_ua_is_blank(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", "   ")
    assert config_from_env() is None


def test_config_from_env_uses_the_default_ua_when_only_other_vars_are_set(monkeypatch):
    monkeypatch.setenv("MHC_OUTPUT_DIR", "./elsewhere")
    cfg = config_from_env()
    assert cfg is not None
    assert cfg.sec_user_agent == DEFAULT_SEC_USER_AGENT
    assert cfg.output_dir == "./elsewhere"


def test_config_from_env_lets_sec_user_agent_override_the_default(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", GOOD_UA)
    assert config_from_env().sec_user_agent == GOOD_UA


def test_config_from_env_reads_every_documented_variable(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", GOOD_UA)
    monkeypatch.setenv("MHC_CACHE_MODE", "3")
    monkeypatch.setenv("MHC_CACHE_TTL_DAYS", "21")
    monkeypatch.setenv("MHC_INCLUDE_ANNOUNCED", "no")
    monkeypatch.setenv("MHC_INCLUDE_OTC", "yes")
    monkeypatch.setenv("MHC_OUTPUT_DIR", "./elsewhere")

    cfg = config_from_env()
    assert cfg.cache_mode == "full_rebuild"
    assert cfg.cache_ttl_days == 21
    assert cfg.include_announced is False
    assert cfg.include_otc is True
    assert cfg.output_dir == "./elsewhere"


def test_config_from_env_falls_back_on_junk_overrides(monkeypatch):
    monkeypatch.setenv("SEC_USER_AGENT", GOOD_UA)
    monkeypatch.setenv("MHC_CACHE_MODE", "turbo")
    monkeypatch.setenv("MHC_CACHE_TTL_DAYS", "seven")
    cfg = config_from_env()
    assert cfg.cache_mode == "fresh"
    assert cfg.cache_ttl_days == 7


# --------------------------------------------------------------------------- #
# THE EOF REGRESSION (design.md 3 q1 used to have no default)
# --------------------------------------------------------------------------- #


def _run_guarded(monkeypatch, scripted):
    """Run ``run_interview`` with a scripted stdin and a wall-clock budget."""
    monkeypatch.setattr(config_mod.sys, "stdin", _FakeTtyStdin(), raising=False)
    monkeypatch.setattr(builtins, "input", scripted)
    started = time.monotonic()
    try:
        return run_interview(), None
    except BaseException as exc:  # noqa: BLE001 - the test inspects the type
        return None, exc
    finally:
        elapsed = time.monotonic() - started
        assert elapsed < LOOP_GUARD_SECONDS, (
            f"run_interview took {elapsed:.1f}s -- it is spinning, not waiting"
        )


def test_run_interview_raises_promptly_at_eof_instead_of_looping(monkeypatch):
    """REGRESSION.

    ``_ask`` used to swallow ``EOFError`` and return ``""``. Question 1 had no
    default, so ``validate_user_agent("")`` raised, the loop set a complaint and
    re-prompted -- forever. ``run.bat --reconfigure < NUL`` hung.

    The correct behavior is to raise promptly. The scripted stdin below raises
    :class:`InterviewLooped` after 50 prompts, so a regression FAILS here rather
    than hanging the suite.
    """
    scripted = _ScriptedInput(answers=[], then_eof=True)
    result, exc = _run_guarded(monkeypatch, scripted)

    assert result is None, "run_interview returned a Config from an unanswerable stdin"
    assert not isinstance(exc, InterviewLooped), (
        f"run_interview looped: it asked {scripted.calls} questions at EOF instead "
        "of raising"
    )
    assert exc is not None
    assert isinstance(exc, Exception)
    # It must give up on the very first unanswerable prompt, not grind.
    assert scripted.calls <= 2, f"asked {scripted.calls} prompts before giving up"


def test_run_interview_raises_when_stdin_is_not_a_tty(monkeypatch):
    """A non-interactive stdin cannot answer anything, so the interview must say
    so rather than printing prompts nobody will read and then writing a
    config.yaml of defaults. pytest's captured stdin is exactly this shape, so
    no monkeypatching is needed."""
    monkeypatch.setattr(builtins, "input", _ScriptedInput(answers=[], then_eof=True))
    started = time.monotonic()
    with pytest.raises(Exception):
        run_interview()
    assert time.monotonic() - started < LOOP_GUARD_SECONDS


def test_run_interview_eof_after_a_valid_answer_also_raises(monkeypatch):
    """EOF partway through must not silently accept defaults for the rest."""
    scripted = _ScriptedInput(answers=["2"], then_eof=True)
    result, exc = _run_guarded(monkeypatch, scripted)
    assert result is None
    assert not isinstance(exc, InterviewLooped)
    assert exc is not None


def test_run_interview_never_asks_for_the_user_agent(monkeypatch):
    """It is hardcoded now. Five Enters must complete the whole interview and
    produce the default UA -- no prompt may mention one."""
    scripted = _ScriptedInput(answers=["", "", "", "", ""], then_eof=True)
    result, exc = _run_guarded(monkeypatch, scripted)
    assert exc is None, f"interview raised {exc!r}"
    assert result.sec_user_agent == DEFAULT_SEC_USER_AGENT
    assert result.cache_mode == "fresh"
    assert result.cache_ttl_days == 7
    assert result.include_announced is True
    assert result.include_otc is False
    assert result.output_dir == "./output"
    assert scripted.calls == 5, f"asked {scripted.calls} questions, expected 5"
    assert not any("User-Agent" in p for p in scripted.prompts)


def test_run_interview_asks_the_five_remaining_questions_in_order(monkeypatch):
    scripted = _ScriptedInput(answers=["2", "14", "n", "y", "./custom"], then_eof=True)
    result, exc = _run_guarded(monkeypatch, scripted)
    assert exc is None, f"interview raised {exc!r}"
    assert result.cache_mode == "refresh_edgar"
    assert result.cache_ttl_days == 14
    assert result.include_announced is False
    assert result.include_otc is True
    assert result.output_dir == "./custom"

    numbered = [p for p in scripted.prompts if p[:2] in {"1)", "2)", "5)"}]
    assert [p[0] for p in numbered] == ["1", "2", "5"]


def test_reconfigure_carries_the_existing_user_agent_through(monkeypatch):
    """An operator who overrode the UA in config.yaml must not lose it to the
    hardcoded default just by re-running the interview."""
    existing = Config(sec_user_agent=GOOD_UA, cache_ttl_days=30, include_otc=True)
    scripted = _ScriptedInput(answers=["", "", "", "", ""], then_eof=True)
    monkeypatch.setattr(config_mod.sys, "stdin", _FakeTtyStdin(), raising=False)
    monkeypatch.setattr(builtins, "input", scripted)
    result = run_interview(existing)
    assert result.sec_user_agent == GOOD_UA
    assert result.cache_ttl_days == 30
    assert result.include_otc is True
