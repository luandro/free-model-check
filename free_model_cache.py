"""Small on-disk HTTP cache for the free-model feeds. Stdlib only.

Two policies:

* "scores": served from cache while younger than `ttl`; when a fetch fails, a
  copy validated within the last 7 days is served marked stale, with the error.
* "prices": the source is always contacted. A stored body is returned only
  after a 304, because a price nobody re-checked is not evidence of free.

Offline mode returns whatever is stored, marked stale, for both policies; the
caller must not treat that as evidence that anything is free today.

Request headers and keys are never written. Cache write failures are ignored:
the cache is disposable and must not fail a fetch that succeeded.
"""

from __future__ import annotations

import email.utils
import gzip
import hashlib
import http.client
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

SCHEMA_VERSION = 1
MAX_STALE_SECONDS = 7 * 24 * 3600
RETRY_AFTER_CAP = 10.0
RETRY_DELAY = 1.0
TRANSIENT_STATUS = {408, 425, 429, 500, 502, 503, 504}
USER_AGENT = "free-model-check"


@dataclass
class Entry:
    body: bytes
    fetched_unix: int  # when these bytes were downloaded
    validated_unix: int  # when the source last confirmed them
    stale: bool = False
    error: str | None = None
    age: int = 0  # seconds since validated_unix


def default_dir() -> Path:
    base = os.environ.get("XDG_CACHE_HOME", "")
    # The XDG spec says to ignore relative values.
    root = Path(base) if os.path.isabs(base) else Path.home() / ".cache"
    return root / "free-model-check"


def _safe_url(url: str) -> str:
    """URL without userinfo, query or fragment, any of which can carry a key."""
    parts = urllib.parse.urlsplit(url)
    host = parts.netloc.rsplit("@", 1)[-1]
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", ""))


def _redact(message: str, url: str, headers: dict[str, str]) -> str:
    message = message.replace(url, _safe_url(url))
    for name, value in headers.items():
        if re.search(r"auth|key|token|cookie|secret", name, re.I):
            for part in (str(value).strip(), *str(value).split()[1:]):
                if len(part) >= 6:
                    message = message.replace(part, "***")
    return message


def _retry_after(value: str | None) -> float | None:
    """Seconds asked for by a Retry-After header, in either of its two forms."""
    if not value:
        return None
    try:
        return max(0.0, float(value.strip()))
    except ValueError:
        pass
    try:
        return max(0.0, email.utils.parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


class Cache:
    def __init__(
        self,
        dir: str | os.PathLike[str] | None = None,
        offline: bool = False,
        refresh: bool = False,
        *,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.dir = Path(dir) if dir is not None else default_dir()
        self.offline = offline
        self.refresh = refresh  # ignore stored entries and fetch unconditionally
        self._clock = clock
        self._sleep = sleep

    def has(self, name: str, url: str) -> bool:
        """Whether a usable stored copy of `url` exists."""
        stem, digest = self._key(name, url)
        return (self.offline or not self.refresh) and self._load(stem, digest) is not None

    @staticmethod
    def _key(name: str, url: str) -> tuple[str, str]:
        # The URL is part of the file name, so pages that differ only in their
        # query do not overwrite each other. Only its hash reaches the disk.
        digest = hashlib.sha256(url.encode("utf-8")).hexdigest()
        return f"{re.sub(r'[^A-Za-z0-9._-]', '_', name)}.{digest[:12]}", digest

    def get(
        self,
        name: str,
        url: str,
        policy: str,
        ttl: float = 0,
        headers: dict[str, str] | None = None,
        timeout: float = 30,
        opener: Callable[..., Any] | None = None,
        check: Callable[[bytes], Any] | None = None,
    ) -> Entry:
        """Return the body for `url`, or raise RuntimeError.

        `opener` is called like urllib.request.urlopen. `check`, when given,
        raises on an unusable body (an HTML error page served with status 200),
        which is then treated as a failed fetch and never stored.
        """
        if policy not in ("scores", "prices"):
            raise ValueError(f"unknown cache policy: {policy!r}")
        headers = dict(headers or {})
        stem, digest = self._key(name, url)
        stored = None if self.refresh and not self.offline else self._load(stem, digest)
        now = int(self._clock())

        if self.offline:
            if stored is None:
                raise RuntimeError(f"offline: no cached copy of {_safe_url(url)}")
            return self._entry(stored, now, stale=True, error="offline")

        if policy == "scores" and stored is not None and 0 <= now - stored[1]["validated_unix"] < ttl:
            return self._entry(stored, now)

        try:
            return self._fetch(stem, digest, url, headers, timeout, opener, stored, policy, check)
        except RuntimeError as exc:
            if policy == "scores" and stored is not None:
                now = int(self._clock())
                if now - stored[1]["validated_unix"] <= MAX_STALE_SECONDS:
                    return self._entry(stored, now, stale=True, error=str(exc))
            raise

    def _entry(
        self,
        stored: tuple[bytes, dict[str, Any]],
        now: int,
        stale: bool = False,
        error: str | None = None,
    ) -> Entry:
        body, meta = stored
        validated = int(meta["validated_unix"])
        return Entry(body, int(meta["fetched_unix"]), validated, stale, error, max(0, now - validated))

    def _fetch(
        self,
        stem: str,
        digest: str,
        url: str,
        headers: dict[str, str],
        timeout: float,
        opener: Callable[..., Any] | None,
        stored: tuple[bytes, dict[str, Any]] | None,
        policy: str,
        check: Callable[[bytes], Any] | None,
    ) -> Entry:
        request_headers = {"User-Agent": USER_AGENT, "Accept": "*/*", "Accept-Encoding": "gzip"}
        request_headers.update(headers)
        if policy == "prices":
            request_headers["Cache-Control"] = "no-cache"
        if stored is not None:
            if stored[1].get("etag"):
                request_headers["If-None-Match"] = stored[1]["etag"]
            if stored[1].get("last_modified"):
                request_headers["If-Modified-Since"] = stored[1]["last_modified"]

        opener = opener or urllib.request.urlopen
        for attempt in (1, 2):
            wait = None
            try:
                status, response_headers, body = self._request(url, request_headers, timeout, opener)
                if status != 304 and check is not None:
                    check(body)
                break
            except urllib.error.HTTPError as exc:
                transient = exc.code in TRANSIENT_STATUS
                wait = _retry_after(exc.headers.get("Retry-After") if exc.headers else None)
                try:
                    detail = exc.read().decode("utf-8", "replace")[:500]
                except Exception:
                    detail = ""
                message = f"HTTP {exc.code} fetching {url}: {detail}"
            except (OSError, EOFError, http.client.HTTPException) as exc:
                # URLError, timeouts, resets and truncated or corrupt bodies.
                transient = True
                message = f"Network error fetching {url}: {exc}"
            except Exception as exc:
                transient = False
                message = f"Unusable response from {url}: {exc}"
            # A wait longer than the cap is not cut short: retrying early would
            # ignore what the server asked for, so give up instead.
            if attempt == 2 or not transient or (wait is not None and wait > RETRY_AFTER_CAP):
                # "from None": the chained original may quote the URL or a key.
                raise RuntimeError(_redact(message, url, headers)) from None
            self._sleep(RETRY_DELAY if wait is None else wait)

        now = int(self._clock())
        if status == 304:
            if stored is None:
                raise RuntimeError(f"HTTP 304 without a cached copy fetching {_safe_url(url)}")
            body, meta = stored
            meta = dict(meta, validated_unix=now)
        else:
            meta = {"fetched_unix": now, "validated_unix": now}
        for field, header in (("etag", "ETag"), ("last_modified", "Last-Modified")):
            value = response_headers.get(header) if response_headers else None
            if value:
                meta[field] = value
        meta.update(
            schema=SCHEMA_VERSION,
            url=_safe_url(url),
            url_sha256=digest,
            sha256=hashlib.sha256(body).hexdigest(),
        )
        self._store(stem, None if status == 304 else body, meta)
        return self._entry((body, meta), now)

    @staticmethod
    def _request(
        url: str, headers: dict[str, str], timeout: float, opener: Callable[..., Any]
    ) -> tuple[int, Any, bytes]:
        request = urllib.request.Request(url, headers=headers)
        try:
            with opener(request, timeout=timeout) as response:
                status = getattr(response, "status", 200)
                response_headers = response.headers
                body = b"" if status == 304 else response.read()
        except urllib.error.HTTPError as exc:
            if exc.code != 304:  # urllib reports Not Modified as an error
                raise
            return 304, exc.headers, b""
        if body and (response_headers.get("Content-Encoding") or "").lower() == "gzip":
            body = gzip.decompress(body)
        return status, response_headers, body

    def _paths(self, stem: str) -> tuple[Path, Path]:
        http_dir = self.dir / "http"
        return http_dir / f"{stem}.body", http_dir / f"{stem}.json"

    def _load(self, stem: str, digest: str) -> tuple[bytes, dict[str, Any]] | None:
        body_path, meta_path = self._paths(stem)
        try:
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            body = body_path.read_bytes()
            if (
                meta["schema"] != SCHEMA_VERSION
                or meta["url_sha256"] != digest
                or meta["sha256"] != hashlib.sha256(body).hexdigest()
            ):
                return None
            int(meta["fetched_unix"]), int(meta["validated_unix"])
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return body, meta

    def _store(self, stem: str, body: bytes | None, meta: dict[str, Any]) -> None:
        body_path, meta_path = self._paths(stem)
        try:
            for directory in (self.dir, body_path.parent):
                directory.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(directory, 0o700)
            # Body first: a crash in between leaves a hash mismatch, not a lie.
            if body is not None:
                atomic_write(body_path, body)
            atomic_write(meta_path, json.dumps(meta, sort_keys=True).encode("utf-8"))
        except OSError:
            pass


def atomic_write(path: Path, data: bytes) -> None:
    """Replace `path` in one step; the new file is readable by the owner only."""
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.replace(temp, path)
    except BaseException:
        os.unlink(temp)
        raise
