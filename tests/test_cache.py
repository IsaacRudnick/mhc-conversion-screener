"""cache.py -- the content-addressed filing cache (design.md 8).

Everything here writes under ``tmp_path``. Nothing in this file may touch the
project's real ``cache/`` directory.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from cache import CACHE_MODES, Cache, CachedEntry

BODY = b"<html><body>Greene County Bancorp, MHC owns 54.1%</body></html>"
HEADERS = {
    "ETag": 'W/"abc123"',
    "Last-Modified": "Fri, 05 Sep 2025 12:00:00 GMT",
    "Content-Type": "text/html; charset=utf-8",
}
URL = "https://www.sec.gov/Archives/edgar/data/1070524/000114036125034176/ef20050516_10k.htm"


@pytest.fixture
def cache(tmp_path) -> Cache:
    return Cache(tmp_path / "cache")


# --------------------------------------------------------------------------- #
# Round-trip
# --------------------------------------------------------------------------- #


def test_put_then_get_round_trips_body_headers_and_status(cache):
    cache.put(URL, BODY, HEADERS, 200)
    entry = cache.get(URL, ttl_days=7)

    assert isinstance(entry, CachedEntry)
    assert entry.body == BODY
    assert entry.status == 200
    assert entry.headers == HEADERS
    assert entry.url == URL
    assert entry.fetched_at.tzinfo is not None
    assert "54.1%" in entry.text()


def test_get_on_an_empty_cache_is_a_miss(cache):
    assert cache.get(URL, ttl_days=7) is None


def test_the_cache_key_is_the_url_hash_and_kind_selects_the_subdirectory(cache):
    cache.put(URL, BODY, HEADERS, 200, kind="edgar")
    cache.put(URL, b"different", {}, 200, kind="nyfed")

    assert cache.get(URL, ttl_days=7, kind="edgar").body == BODY
    assert cache.get(URL, ttl_days=7, kind="nyfed").body == b"different"
    assert cache.path_for(URL, "edgar").parent.name == "edgar"
    assert cache.path_for(URL, "nyfed").parent.name == "nyfed"
    assert cache.url_hash(URL) == cache.url_hash(URL)
    assert cache.url_hash(URL) != cache.url_hash(URL + "?x=1")


def test_conditional_headers_come_from_the_stored_meta(cache):
    """design.md 8: honor ETag / If-None-Match and Last-Modified."""
    assert cache.conditional_headers(URL) == {}
    cache.put(URL, BODY, HEADERS, 200)
    assert cache.conditional_headers(URL) == {
        "If-None-Match": 'W/"abc123"',
        "If-Modified-Since": "Fri, 05 Sep 2025 12:00:00 GMT",
    }


def test_touch_refreshes_fetched_at_without_rewriting_the_body(cache):
    """design.md 8: a 304 refreshes the meta timestamp without re-downloading."""
    cache.put(URL, BODY, HEADERS, 200)
    _age_entry(cache, URL, days=30)
    assert cache.get(URL, ttl_days=7) is None  # stale

    cache.touch(URL)
    entry = cache.get(URL, ttl_days=7)
    assert entry is not None
    assert entry.body == BODY  # body untouched


def test_touch_on_an_absent_entry_is_a_no_op(cache):
    cache.touch(URL)  # must not raise
    assert cache.get(URL, ttl_days=7) is None


# --------------------------------------------------------------------------- #
# TTL
# --------------------------------------------------------------------------- #


def _age_entry(cache: Cache, url: str, days: float, kind: str = "edgar") -> None:
    """Rewrite the meta sidecar's ``fetched_at`` to ``days`` ago."""
    path = cache.meta_path_for(url, kind)
    meta = json.loads(path.read_text(encoding="utf-8"))
    meta["fetched_at"] = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    path.write_text(json.dumps(meta), encoding="utf-8")


def test_an_entry_older_than_ttl_days_is_a_miss(cache):
    cache.put(URL, BODY, HEADERS, 200)
    _age_entry(cache, URL, days=8)
    assert cache.get(URL, ttl_days=7) is None


def test_an_entry_inside_ttl_days_is_a_hit(cache):
    cache.put(URL, BODY, HEADERS, 200)
    _age_entry(cache, URL, days=6.9)
    assert cache.get(URL, ttl_days=7) is not None


def test_the_30_day_ttl_used_for_nyfed_and_nic_behaves(cache):
    """design.md 8: "NIC bulk and the NY Fed PDF get a 30-day TTL"."""
    cache.put(URL, BODY, HEADERS, 200, kind="nyfed")
    _age_entry(cache, URL, days=20, kind="nyfed")
    assert cache.get(URL, ttl_days=30, kind="nyfed") is not None
    assert cache.get(URL, ttl_days=7, kind="nyfed") is None


def test_infinite_ttl_accepts_any_age(cache):
    """``math.inf`` means "any age is acceptable" -- what http_client uses after
    a 304 tells it the stored body is still current."""
    cache.put(URL, BODY, HEADERS, 200)
    _age_entry(cache, URL, days=900)
    assert cache.get(URL, ttl_days=float("inf")) is not None


def test_zero_ttl_expires_immediately(cache):
    cache.put(URL, BODY, HEADERS, 200)
    _age_entry(cache, URL, days=0.001)
    assert cache.get(URL, ttl_days=0) is None


# --------------------------------------------------------------------------- #
# Modes (design.md 3 q2 / 8)
# --------------------------------------------------------------------------- #


def test_cache_modes_constant_matches_the_interview_answers():
    assert CACHE_MODES == ("fresh", "refresh_edgar", "full_rebuild")


def test_an_invalid_mode_is_rejected_at_construction(tmp_path):
    with pytest.raises(ValueError):
        Cache(tmp_path, mode="turbo")


def test_full_rebuild_bypasses_reads_but_still_writes(tmp_path):
    """design.md 8: "--full-rebuild bypasses reads but still writes"."""
    root = tmp_path / "cache"
    Cache(root).put(URL, BODY, HEADERS, 200)

    rebuild = Cache(root, mode="full_rebuild")
    assert rebuild.get(URL, ttl_days=7) is None  # reads bypassed
    assert rebuild.conditional_headers(URL) == {}  # and revalidation too

    rebuild.put(URL, b"fresh body", HEADERS, 200)  # ...but writes land
    assert Cache(root).get(URL, ttl_days=7).body == b"fresh body"


def test_full_rebuild_bypasses_every_kind(tmp_path):
    root = tmp_path / "cache"
    for kind in ("edgar", "nyfed", "nic", "fdic"):
        Cache(root).put(URL, BODY, HEADERS, 200, kind=kind)
    rebuild = Cache(root, mode="full_rebuild")
    for kind in ("edgar", "nyfed", "nic", "fdic"):
        assert rebuild.get(URL, ttl_days=7, kind=kind) is None


def test_refresh_edgar_bypasses_only_edgar(tmp_path):
    root = tmp_path / "cache"
    base = Cache(root)
    base.put(URL, BODY, HEADERS, 200, kind="edgar")
    base.put(URL, BODY, HEADERS, 200, kind="nyfed")

    refresh = Cache(root, mode="refresh_edgar")
    assert refresh.get(URL, ttl_days=7, kind="edgar") is None
    assert refresh.get(URL, ttl_days=7, kind="nyfed") is not None


# --------------------------------------------------------------------------- #
# Parsed-extraction cache (design.md 8)
# --------------------------------------------------------------------------- #


def test_get_parsed_and_put_parsed_round_trip(cache):
    """design.md 8: "cache the parsed extraction separately from the raw
    document. Re-running with a changed regex should not re-download 400
    filings"."""
    key = "1070524_10-K_0001140361-25-034176"
    payload = {
        "is_mhc": True,
        "checks_passed": "A,B",
        "mhc_ownership_pct": 0.541,
        "mhc_name": "Greene County Bancorp, MHC",
        "first_step_year": 1998,
    }
    assert cache.get_parsed(key) is None
    cache.put_parsed(key, payload)
    assert cache.get_parsed(key) == payload


def test_parsed_keys_with_filesystem_hostile_characters_are_sanitized(cache):
    key = "https://sec.gov/x?y=1&z=2 :: 10-K"
    cache.put_parsed(key, {"ok": True})
    assert cache.get_parsed(key) == {"ok": True}
    assert cache.parsed_path_for(key).name.endswith(".json")


def test_a_very_long_parsed_key_stays_within_windows_path_limits(cache):
    key = "x" * 500
    cache.put_parsed(key, {"ok": True})
    assert len(cache.parsed_path_for(key).name) < 160
    assert cache.get_parsed(key) == {"ok": True}


def test_parsed_reads_are_bypassed_under_full_rebuild_and_refresh_edgar(tmp_path):
    root = tmp_path / "cache"
    Cache(root).put_parsed("k", {"v": 1})
    assert Cache(root, mode="full_rebuild").get_parsed("k") is None
    assert Cache(root, mode="refresh_edgar").get_parsed("k") is None
    assert Cache(root, mode="fresh").get_parsed("k") == {"v": 1}


def test_parsed_writes_still_happen_under_full_rebuild(tmp_path):
    root = tmp_path / "cache"
    Cache(root, mode="full_rebuild").put_parsed("k", {"v": 2})
    assert Cache(root).get_parsed("k") == {"v": 2}


# --------------------------------------------------------------------------- #
# Corruption tolerance and atomic writes
# --------------------------------------------------------------------------- #


def test_a_corrupt_meta_file_is_a_miss_not_an_exception(cache):
    cache.put(URL, BODY, HEADERS, 200)
    cache.meta_path_for(URL).write_text("{ this is not json", encoding="utf-8")
    assert cache.get(URL, ttl_days=7) is None
    assert cache.conditional_headers(URL) == {}


def test_a_meta_file_with_no_fetched_at_is_a_miss(cache):
    cache.put(URL, BODY, HEADERS, 200)
    cache.meta_path_for(URL).write_text(json.dumps({"url": URL}), encoding="utf-8")
    assert cache.get(URL, ttl_days=7) is None


def test_a_missing_body_behind_a_valid_meta_is_a_miss(cache):
    cache.put(URL, BODY, HEADERS, 200)
    cache.path_for(URL).unlink()
    assert cache.get(URL, ttl_days=7) is None


def test_a_corrupt_parsed_record_is_a_miss(cache):
    cache.put_parsed("k", {"v": 1})
    cache.parsed_path_for("k").write_text("{{{", encoding="utf-8")
    assert cache.get_parsed("k") is None


def test_a_parsed_record_that_is_not_a_dict_is_a_miss(cache):
    cache.put_parsed("k", {"v": 1})
    cache.parsed_path_for("k").write_text("[1, 2, 3]", encoding="utf-8")
    assert cache.get_parsed("k") is None


def test_atomic_write_leaves_no_tmp_files_behind(cache, tmp_path):
    """The write is temp-file + ``os.replace``. A crashed run must never leave a
    truncated body behind a valid-looking meta file, and a clean run must leave
    no litter at all."""
    for i in range(5):
        cache.put(f"{URL}?p={i}", BODY, HEADERS, 200)
        cache.put_parsed(f"key{i}", {"i": i})

    leftovers = [
        p.name
        for p in (tmp_path / "cache").rglob("*")
        if p.is_file() and (p.name.startswith(".tmp") or p.suffix in {".part", ".tmp"})
    ]
    assert leftovers == []

    written = sorted(p.suffix for p in (tmp_path / "cache").rglob("*") if p.is_file())
    assert set(written) == {".bin", ".json"}


def test_overwriting_an_entry_replaces_it_cleanly(cache):
    cache.put(URL, BODY, HEADERS, 200)
    cache.put(URL, b"v2", {"ETag": "new"}, 200)
    entry = cache.get(URL, ttl_days=7)
    assert entry.body == b"v2"
    assert cache.conditional_headers(URL)["If-None-Match"] == "new"


def test_put_creates_missing_parent_directories(tmp_path):
    cache = Cache(tmp_path / "deep" / "nested" / "cache")
    cache.put(URL, BODY, HEADERS, 200)
    assert cache.get(URL, ttl_days=7) is not None


def test_cached_entry_text_replaces_undecodable_bytes(cache):
    """EDGAR HTML is dirty; decoding must never raise."""
    cache.put(URL, b"\xff\xfe not utf-8", {}, 200)
    assert isinstance(cache.get(URL, ttl_days=7).text(), str)
