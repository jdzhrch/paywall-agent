"""Find the web archive's copy of a cited document nearest to publication day.

A dated snapshot never changes, so the package records its address and the
fingerprint of its bytes instead of storing the copy; anyone can refetch it and
compare. The service looks up snapshots at request time.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from typing import Any

from . import USER_AGENT, logs
MAX_BYTES = 15_000_000
READ_TIMEOUT = 20
DOWNLOAD_DEADLINE = 40.0
_SAFE = ":/?#[]@!$&'()*+,;=%~"
LOCATED_NOTE = "The web archive lists this copy. The verifier can download it and take a fingerprint."
# Only answers that will not change are cached; a timeout is retried on the next package.
_cache: dict[tuple[str, str, bool], dict[str, Any]] = {}
_cache_lock = threading.Lock()


class _CopyTooLarge(ValueError):
    pass


def _quote(url: str) -> str:
    return urllib.parse.quote(url, safe=_SAFE)


def _get_small(url: str) -> bytes:
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(request, timeout=READ_TIMEOUT) as response:
        return response.read(1_000_000)


def _log_failure(step: str, url: str, exc: Exception) -> None:
    host = urllib.parse.urlparse(url).hostname or "?"
    logs.step(f"web archive {step} failed for {host}: {type(exc).__name__}: {str(exc)[:160]}", event="copy_failed")


def _parse_stamp(stamp: str) -> datetime:
    return datetime.strptime(stamp[:14].ljust(14, "0"), "%Y%m%d%H%M%S").replace(tzinfo=UTC)


def _closest_stamp(url: str, target: str) -> tuple[str | None, bool]:
    """(timestamp, definitive). definitive is False when the lookups themselves failed."""
    failures = 0
    query = urllib.parse.urlencode({"url": url, "timestamp": target})
    try:
        closest = json.loads(_get_small(f"https://archive.org/wayback/available?{query}")).get(
            "archived_snapshots", {}).get("closest") or {}
        if closest.get("available") and str(closest.get("status")) == "200":
            return closest["timestamp"], True
    except Exception as exc:
        failures += 1
        _log_failure("availability lookup", url, exc)
    # The availability endpoint sometimes answers empty for URLs it holds; ask the index.
    query = urllib.parse.urlencode(
        {"url": url, "closest": target, "sort": "closest", "limit": "1",
         "filter": "statuscode:200", "fl": "timestamp", "output": "json"}
    )
    try:
        rows = json.loads(_get_small(f"https://web.archive.org/cdx/search/cdx?{query}") or b"[]")
        if len(rows) > 1:
            return rows[1][0], True
    except Exception as exc:
        failures += 1
        _log_failure("index lookup", url, exc)
    return None, failures == 0


def _fingerprint(archive_url: str) -> tuple[str, int, str]:
    """Stream the snapshot, hashing as it arrives, within a size cap and an overall deadline."""
    request = urllib.request.Request(archive_url, headers={"User-Agent": USER_AGENT})
    digest, size, started = hashlib.sha256(), 0, time.monotonic()
    with urllib.request.urlopen(request, timeout=READ_TIMEOUT) as response:
        content_type = response.headers.get("Content-Type", "").split(";")[0].strip()
        while chunk := response.read(256_000):
            size += len(chunk)
            if size > MAX_BYTES:
                raise _CopyTooLarge("larger than 15 MB")
            if time.monotonic() - started > DOWNLOAD_DEADLINE:
                raise TimeoutError("download took too long")
            digest.update(chunk)
    return digest.hexdigest(), size, content_type


def archived_copy(url: str, published: str, *, fingerprint: bool) -> dict[str, Any]:
    """Locate and fingerprint the snapshot of `url` nearest to `published` (ISO date)."""
    when = datetime.fromisoformat(published.replace("Z", "+00:00"))
    if when.tzinfo is None:
        when = when.replace(tzinfo=UTC)
    target = when.strftime("%Y%m%d%H%M%S")
    key = (url, target, fingerprint)
    with _cache_lock:
        if key in _cache:
            return _cache[key]
    definitive = True
    try:
        stamp, definitive = _closest_stamp(url, target)
        if stamp is None:
            result: dict[str, Any] = {"status": "no_archived_copy" if definitive else "copy_unavailable"}
        else:
            archive_url = f"https://web.archive.org/web/{stamp}id_/{_quote(url)}"
            captured = _parse_stamp(stamp)
            result = {
                "status": "located",
                "archive_url": archive_url,
                "captured_at": captured.isoformat().replace("+00:00", "Z"),
                "days_from_publication": (captured.date() - when.astimezone(UTC).date()).days,
            }
            if fingerprint:
                try:
                    sha256, size, content_type = _fingerprint(archive_url)
                    result.update(status="archived", sha256=sha256, bytes=size, content_type=content_type)
                except _CopyTooLarge as exc:
                    _log_failure("download", url, exc)
                    result["note"] = "The web archive lists this copy, but it exceeds the service’s size limit."
                    definitive = True
                except (OSError, ValueError) as exc:
                    _log_failure("download", url, exc)
                    result["note"] = LOCATED_NOTE
                    definitive = False
            else:
                result["note"] = LOCATED_NOTE
    except Exception as exc:  # one bad link must not sink the package
        _log_failure("download", url, exc)
        definitive = False
        result = {"status": "copy_unavailable", "reason": type(exc).__name__}
    if definitive:
        with _cache_lock:
            _cache[key] = result
    return result


def archived_copies(urls: list[str], published: str, *, fingerprint: bool) -> dict[str, dict[str, Any]]:
    unique = list(dict.fromkeys(urls))
    if not unique:
        return {}
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(lambda u: archived_copy(u, published, fingerprint=fingerprint), unique))
    return dict(zip(unique, results))
