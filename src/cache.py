"""Content-addressed, filesystem-backed HTTP cache (design.md 8).

Layout::

    cache/
      edgar/{sha256(url)}.bin  + {sha256(url)}.meta.json
      nic/{sha256(url)}.bin    + ...
      nyfed/...  fdic/...            # `kind` selects the subdirectory
      parsed/{key}.json               # extracted fields only, not raw documents

Meta payload: ``{url, fetched_at, etag, last_modified, status, content_type}``.

Design rules implemented here:

* 8: honor ETag / Last-Modified; a 304 refreshes the meta timestamp without
  re-downloading (:meth:`Cache.touch`).
* 8: TTL comes from config and is passed in per call -- nothing is hardcoded,
  because filing documents get the config TTL (default 7 days) while the NIC bulk
  data and the NY Fed PDF get 30 days.
* 8: cache the parsed extraction separately from the raw document, so changing a
  regex does not re-download 400 filings (:meth:`get_parsed` / :meth:`put_parsed`).
* 8: ``--full-rebuild`` bypasses reads but still writes.

Windows safety: parent directories are created on demand, writes are atomic
(temp file + :func:`os.replace`), and a corrupt or half-written meta file is
treated as a cache miss rather than an exception.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
import os
import re
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping

logger = logging.getLogger(__name__)

__all__ = ["Cache", "CachedEntry", "CACHE_MODES"]

#: Valid ``mode`` values, matching the startup interview's cache question (design.md 3).
CACHE_MODES = ("fresh", "refresh_edgar", "full_rebuild")

_SAFE_KEY_RE = re.compile(r"[^A-Za-z0-9._-]+")


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def _as_aware(dt: datetime) -> datetime:
    """Treat naive timestamps as UTC so TTL math never raises."""
    return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)


@dataclass
class CachedEntry:
    """A cache hit: the stored body plus the metadata needed to revalidate it."""

    body: bytes
    headers: dict
    status: int
    fetched_at: datetime
    url: str
    path: Path
    meta: dict = field(default_factory=dict)

    def text(self, encoding: str = "utf-8") -> str:
        """Decode the body, replacing undecodable bytes (EDGAR HTML is dirty)."""
        return self.body.decode(encoding, errors="replace")


class Cache:
    """Filesystem cache rooted at ``root`` (normally ``<project>/cache``).

    Mode semantics (design.md 3 question 2 / 8):

    ``fresh``
        Normal TTL behavior.
    ``refresh_edgar``
        :meth:`get` returns ``None`` for ``kind == "edgar"``; other kinds behave
        normally. Parsed entries are also bypassed, since they are derived from
        EDGAR documents.
    ``full_rebuild``
        :meth:`get` and :meth:`get_parsed` always return ``None``, but
        :meth:`put` / :meth:`put_parsed` still write.
    """

    def __init__(self, root: Path, mode: str = "fresh") -> None:
        if mode not in CACHE_MODES:
            raise ValueError(f"cache mode must be one of {CACHE_MODES}, got {mode!r}")
        self.root = Path(root)
        self.mode = mode
        logger.debug("cache root=%s mode=%s", self.root, self.mode)

    # ------------------------------------------------------------------ #
    # Paths
    # ------------------------------------------------------------------ #

    @staticmethod
    def url_hash(url: str) -> str:
        """sha256 of the URL -- the content-addressed cache key (design.md 8)."""
        return hashlib.sha256(url.encode("utf-8")).hexdigest()

    def path_for(self, url: str, kind: str = "edgar") -> Path:
        """Absolute path of the body file for ``url`` under ``kind``."""
        return self.root / kind / f"{self.url_hash(url)}.bin"

    def meta_path_for(self, url: str, kind: str = "edgar") -> Path:
        """Absolute path of the ``.meta.json`` sidecar for ``url``."""
        return self.root / kind / f"{self.url_hash(url)}.meta.json"

    def parsed_path_for(self, key: str) -> Path:
        """Absolute path of a parsed-extraction record, ``cache/parsed/{key}.json``."""
        safe = _SAFE_KEY_RE.sub("_", key).strip("_") or "unnamed"
        if len(safe) > 120:  # keep well under Windows MAX_PATH
            safe = f"{safe[:100]}_{hashlib.sha256(key.encode()).hexdigest()[:16]}"
        return self.root / "parsed" / f"{safe}.json"

    # ------------------------------------------------------------------ #
    # Raw document cache
    # ------------------------------------------------------------------ #

    def get(self, url: str, ttl_days: float, kind: str = "edgar") -> CachedEntry | None:
        """Return the cached entry for ``url`` if it exists and is within TTL.

        A hit requires ``now - fetched_at <= ttl_days``. The caller supplies the
        TTL (design.md 8: 7 days for filings, 30 for NIC/NY Fed).

        Returns ``None`` on a miss, on an expired entry, on a corrupt meta file,
        or when the cache mode bypasses reads for this ``kind``.
        """
        if self._reads_bypassed(kind):
            logger.debug("cache bypass (mode=%s kind=%s): %s", self.mode, kind, url)
            return None

        meta = self._read_meta(url, kind)
        if meta is None:
            return None

        body_path = self.path_for(url, kind)
        fetched_at = self._parse_ts(meta.get("fetched_at"))
        if fetched_at is None:
            logger.debug("cache meta missing fetched_at, treating as miss: %s", url)
            return None

        # math.inf means "any age is acceptable" -- used by http_client when a 304
        # tells us the stored body is still current (design.md 8).
        if not math.isinf(float(ttl_days)):
            age = _utcnow() - fetched_at
            if age > timedelta(days=float(ttl_days)):
                logger.debug("cache stale (age %s > %.1fd): %s", age, ttl_days, url)
                return None

        try:
            body = body_path.read_bytes()
        except OSError as exc:
            logger.debug("cache body unreadable (%s), treating as miss: %s", exc, url)
            return None

        return CachedEntry(
            body=body,
            headers=dict(meta.get("headers") or {}),
            status=int(meta.get("status") or 200),
            fetched_at=fetched_at,
            url=meta.get("url") or url,
            path=body_path,
            meta=meta,
        )

    def put(
        self,
        url: str,
        body: bytes,
        headers: Mapping[str, str],
        status: int,
        kind: str = "edgar",
    ) -> None:
        """Store a fetched document plus its meta sidecar.

        Always writes, including under ``full_rebuild`` (design.md 8: full rebuild
        "bypasses reads but still writes").
        """
        lower = {str(k).lower(): v for k, v in dict(headers or {}).items()}
        meta = {
            "url": url,
            "fetched_at": _utcnow().isoformat(),
            "etag": lower.get("etag"),
            "last_modified": lower.get("last-modified"),
            "status": int(status),
            "content_type": lower.get("content-type"),
            "headers": dict(headers or {}),
        }
        body_path = self.path_for(url, kind)
        self._atomic_write_bytes(body_path, bytes(body))
        self._atomic_write_json(self.meta_path_for(url, kind), meta)
        logger.debug("cached %s bytes for %s (%s)", len(body), url, kind)

    def touch(self, url: str, kind: str = "edgar") -> None:
        """Refresh ``fetched_at`` in the meta sidecar without re-downloading.

        design.md 8: a 304 refreshes the meta timestamp without re-downloading.
        No-op if there is no (readable) meta file.
        """
        meta = self._read_meta(url, kind)
        if meta is None:
            logger.debug("touch: nothing cached for %s", url)
            return
        meta["fetched_at"] = _utcnow().isoformat()
        self._atomic_write_json(self.meta_path_for(url, kind), meta)
        logger.debug("touched cache meta (304) for %s", url)

    def conditional_headers(self, url: str, kind: str = "edgar") -> dict:
        """Build ``If-None-Match`` / ``If-Modified-Since`` from stored meta.

        design.md 8: honor ETag / Last-Modified on EDGAR requests. Returns an
        empty dict when nothing is cached, when the meta is corrupt, or when the
        current mode bypasses reads (revalidating would defeat a full rebuild).
        """
        if self._reads_bypassed(kind):
            return {}
        meta = self._read_meta(url, kind)
        if not meta:
            return {}
        headers: dict[str, str] = {}
        etag = meta.get("etag")
        last_modified = meta.get("last_modified")
        if etag:
            headers["If-None-Match"] = str(etag)
        if last_modified:
            headers["If-Modified-Since"] = str(last_modified)
        return headers

    # ------------------------------------------------------------------ #
    # Parsed-extraction cache
    # ------------------------------------------------------------------ #

    def get_parsed(self, key: str) -> dict | None:
        """Return a previously stored extraction, or ``None``.

        design.md 8 keys these as ``{cik}_{form}_{accession}``. Bypassed under
        ``full_rebuild`` and ``refresh_edgar`` (parsed records are derived from
        EDGAR documents, so a forced EDGAR refresh must re-parse too).
        """
        if self.mode in ("full_rebuild", "refresh_edgar"):
            return None
        path = self.parsed_path_for(key)
        try:
            with path.open("r", encoding="utf-8") as fh:
                obj = json.load(fh)
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            logger.debug("parsed cache unreadable for %s (%s); treating as miss", key, exc)
            return None
        return obj if isinstance(obj, dict) else None

    def put_parsed(self, key: str, obj: dict) -> None:
        """Store an extraction. Always writes, including under ``full_rebuild``."""
        self._atomic_write_json(self.parsed_path_for(key), obj)

    # ------------------------------------------------------------------ #
    # Internals
    # ------------------------------------------------------------------ #

    def _reads_bypassed(self, kind: str) -> bool:
        if self.mode == "full_rebuild":
            return True
        if self.mode == "refresh_edgar" and kind == "edgar":
            return True
        return False

    def _read_meta(self, url: str, kind: str) -> dict | None:
        path = self.meta_path_for(url, kind)
        try:
            with path.open("r", encoding="utf-8") as fh:
                meta = json.load(fh)
        except FileNotFoundError:
            return None
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            # A partial write from an interrupted run must never crash the pipeline.
            logger.debug("corrupt cache meta %s (%s); treating as miss", path, exc)
            return None
        return meta if isinstance(meta, dict) else None

    @staticmethod
    def _parse_ts(value: Any) -> datetime | None:
        if not value:
            return None
        try:
            return _as_aware(datetime.fromisoformat(str(value)))
        except ValueError:
            return None

    @staticmethod
    def _atomic_write_bytes(path: Path, data: bytes) -> None:
        """Write via a temp file in the same directory, then :func:`os.replace`.

        ``os.replace`` is atomic on Windows as well as POSIX, so a crashed run
        can never leave a truncated body behind a valid-looking meta file.
        """
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=".tmp-", suffix=".part")
        try:
            with os.fdopen(fd, "wb") as fh:
                fh.write(data)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, path)
        except BaseException:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    @classmethod
    def _atomic_write_json(cls, path: Path, obj: Any) -> None:
        payload = json.dumps(obj, indent=2, sort_keys=True, default=str).encode("utf-8")
        cls._atomic_write_bytes(path, payload)
