"""Store individual subscriber credentials as hashes and enforce hourly caps."""

from __future__ import annotations

import fcntl
import hashlib
import json
import secrets
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from .files import write_private


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass(frozen=True)
class Subscriber:
    subscriber_id: str
    status: str

    @property
    def active(self) -> bool:
        return self.status == "active"


class Subscribers:
    def __init__(self, path: Path) -> None:
        self.path = path

    def _records(self) -> list[dict[str, str]]:
        try:
            return json.loads(self.path.read_text(encoding="utf-8"))["subscribers"]
        except FileNotFoundError:
            return []

    @contextmanager
    def _edit(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.with_suffix(".lock").open("a+b") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            records = self._records()
            yield records
            write_private(self.path, json.dumps({"subscribers": records}, indent=2) + "\n")

    def add(self, subscriber_id: str) -> str:
        if not subscriber_id.strip():
            raise ValueError("A subscriber ID is required.")
        token = secrets.token_urlsafe(32)
        with self._edit() as records:
            if any(r["subscriber_id"] == subscriber_id and r["status"] == "active" for r in records):
                raise ValueError(f"{subscriber_id} already has an active token.")
            records.append({"subscriber_id": subscriber_id, "status": "active", "token_sha256": _digest(token)})
        return token

    def revoke(self, subscriber_id: str) -> None:
        with self._edit() as records:
            for record in records:
                if record["subscriber_id"] == subscriber_id and record["status"] == "active":
                    record["status"] = "revoked"
                    return
            raise ValueError(f"No active token for {subscriber_id}.")

    def list(self) -> list[Subscriber]:
        # Prefer the newest token's status if the outlet reissued a revoked credential.
        return [Subscriber(subscriber_id, status) for subscriber_id, status in
                sorted({r["subscriber_id"]: r["status"] for r in self._records()}.items())]

    def lookup(self, token: str | None) -> Subscriber | None:
        if not token:
            return None
        digest = _digest(token)
        for record in self._records():
            if secrets.compare_digest(record["token_sha256"], digest):
                return Subscriber(record["subscriber_id"], record["status"])
        return None


class RateLimiter:
    """Track hourly usage overall and, when enabled, per credential holder."""

    def __init__(self, per_caller: int | None, overall: int, window: float = 3600.0) -> None:
        self.per_caller = per_caller
        self.overall = overall
        self.window = window
        self._calls: defaultdict[str, deque[float]] = defaultdict(deque)
        self._all: deque[tuple[float, str]] = deque()
        self._lock = threading.Lock()

    def allow(self, caller: str) -> bool:
        with self._lock:
            now = time.monotonic()
            while self._all and now - self._all[0][0] >= self.window:
                _, expired = self._all.popleft()
                if self.per_caller is not None:
                    calls = self._calls[expired]
                    calls.popleft()
                    if not calls:
                        del self._calls[expired]
            if len(self._all) >= self.overall:
                return False
            if self.per_caller is not None:
                calls = self._calls[caller]
                if len(calls) >= self.per_caller:
                    return False
                calls.append(now)
            self._all.append((now, caller))
            return True
