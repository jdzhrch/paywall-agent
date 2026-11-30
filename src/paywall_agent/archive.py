"""Read the local WordPress archive and its full-text index."""

from __future__ import annotations

import fcntl
import json
import re
import sqlite3
import threading
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .config import Corrections, site_domain
from .sentences import normalize_quotation, quotation_pattern

SCHEMA_VERSION = "2"
MIN_SQLITE_VERSION = (3, 24, 0)
_QUOTATION_BATCH_SIZE = 64
_FTS_TOKENIZER = "unicode61 remove_diacritics 2"
SCHEMA = f"""
CREATE TABLE stories (
    id INTEGER PRIMARY KEY,
    url TEXT NOT NULL UNIQUE,
    title TEXT NOT NULL,
    published_at TEXT NOT NULL,
    modified_at TEXT,
    authors TEXT NOT NULL,
    body_html TEXT NOT NULL,
    body_text TEXT NOT NULL,
    body_normalized TEXT NOT NULL
);
CREATE INDEX stories_by_publication ON stories(published_at DESC, id DESC);
CREATE VIRTUAL TABLE stories_fts USING fts5(
    title, body_text, content='stories', content_rowid='id',
    tokenize='{_FTS_TOKENIZER}'
);
CREATE TRIGGER stories_insert AFTER INSERT ON stories BEGIN
    INSERT INTO stories_fts(rowid, title, body_text) VALUES (new.id, new.title, new.body_text);
END;
CREATE TRIGGER stories_delete AFTER DELETE ON stories BEGIN
    INSERT INTO stories_fts(stories_fts, rowid, title, body_text)
    VALUES ('delete', old.id, old.title, old.body_text);
END;
CREATE TRIGGER stories_update AFTER UPDATE ON stories BEGIN
    INSERT INTO stories_fts(stories_fts, rowid, title, body_text)
    VALUES ('delete', old.id, old.title, old.body_text);
    INSERT INTO stories_fts(rowid, title, body_text) VALUES (new.id, new.title, new.body_text);
END;
CREATE TABLE links (from_id INTEGER NOT NULL, to_id INTEGER, to_url TEXT NOT NULL, anchor TEXT);
CREATE INDEX links_from ON links(from_id);
CREATE INDEX links_to ON links(to_id);
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
"""

_WORD = re.compile(r"[^\W_]+(?:['’][^\W_]+)*", re.UNICODE)
_STOP = set(
    "a an and are any about at been can could did do does for from had has have how i in is it "
    "me my of on or our please report reported reporting said say she so story stories tell "
    "that the their them there these they this to was we were what when where which who "
    "will with would you your near not".split()
)
_SUMMARY = "s.id AS post_id, s.title, s.url, s.published_at AS published"
_TRACKING_QUERY_KEYS = {"fbclid", "gclid", "mc_cid", "mc_eid", "_ga", "ref"}


@dataclass(frozen=True)
class Story:
    post_id: int
    title: str
    url: str
    published: str
    modified: str | None
    authors: list[str]
    raw_html: str
    body: str


def content_words(text: str, limit: int = 6) -> list[str]:
    words = (word.casefold() for word in _WORD.findall(text))
    return list(dict.fromkeys(word for word in words if word not in _STOP))[:limit]


def keyword_query(text: str) -> str:
    return " OR ".join(f'"{word}"' for word in content_words(text))


def correction(body: str, labels: Corrections) -> dict[str, str] | None:
    paragraphs = body.splitlines()
    for kind, labels_for_kind in (("correction", labels.correction_labels), ("editors_note", labels.editor_note_labels)):
        prefixes = tuple(label.strip().casefold() for label in labels_for_kind)
        for paragraph in reversed(paragraphs):
            text = paragraph.strip()
            if text.casefold().startswith(prefixes):
                return {"kind": kind, "note": text}
    return None


def link_key(url: str) -> str:
    parsed = urlsplit(url)
    query = urlencode([(key, value) for key, value in parse_qsl(parsed.query, keep_blank_values=True)
                       if not key.startswith("utm_") and key not in _TRACKING_QUERY_KEYS])
    return urlunsplit(("", site_domain(url), parsed.path.rstrip("/") or "/", query, ""))


def require_sqlite() -> None:
    if sqlite3.sqlite_version_info < MIN_SQLITE_VERSION:
        found = ".".join(map(str, sqlite3.sqlite_version_info))
        required = ".".join(map(str, MIN_SQLITE_VERSION))
        raise ValueError(f"SQLite {required} or later is required (found {found}).")
    with closing(sqlite3.connect(":memory:")) as db:
        try:
            db.execute(f"CREATE VIRTUAL TABLE fts_probe USING fts5(body, tokenize='{_FTS_TOKENIZER}')")
        except sqlite3.OperationalError as exc:
            raise ValueError(f"SQLite FTS5 with the configured unicode61 tokenizer is required: {exc}.") from exc


def require_current_schema(version: str | None) -> None:
    if version == SCHEMA_VERSION:
        return
    if version is None or (version.isdecimal() and int(version) < int(SCHEMA_VERSION)):
        raise ValueError("Archive schema is out of date. Run paywall-agent import for a full rebuild.")
    raise ValueError(f"Unsupported archive schema {version}. This release uses schema {SCHEMA_VERSION}.")


@contextmanager
def archive_lock(path: Path, *, exclusive: bool = False):
    """Keep readers out of the brief checkpoint and replacement window."""
    with path.with_name("archive.lock").open("a+b") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH)
        yield


class Archive:
    def __init__(self, path: Path) -> None:
        self.path = path.resolve()
        self._lock = threading.Lock()
        self._connection: sqlite3.Connection | None = None
        self._identity: tuple[int, int] | None = None

    def close(self) -> None:
        with self._lock:
            if self._connection is not None:
                self._connection.close()
                self._connection = None

    def _read(self, query: str, parameters: tuple = ()) -> list[sqlite3.Row]:
        with self._lock, archive_lock(self.path):
            stat = self.path.stat()
            identity = (stat.st_dev, stat.st_ino)
            if self._connection is None or identity != self._identity:
                connection = sqlite3.connect(self.path.as_uri() + "?mode=ro", uri=True,
                                             check_same_thread=False)
                connection.row_factory = sqlite3.Row
                if self._connection is not None:
                    self._connection.close()
                self._connection, self._identity = connection, identity
            return self._connection.execute(query, parameters).fetchall()

    @property
    def covers_through(self) -> str | None:
        return self.meta("covers_through")

    def meta(self, key: str) -> str | None:
        rows = self._read("SELECT value FROM meta WHERE key = ?", (key,))
        return rows[0][0] if rows else None

    def search(self, queries: list[str], limit: int = 8, cap: int = 14) -> list[dict[str, Any]]:
        query_sql = f"""SELECT {_SUMMARY}, snippet(stories_fts, 1, '<<', '>>', '…', 25) AS excerpt,
                          bm25(stories_fts) AS score
                        FROM stories_fts JOIN stories s ON s.id = stories_fts.rowid
                        WHERE stories_fts MATCH ? ORDER BY score, s.id LIMIT ?"""
        found = {}
        for query in queries:
            if not query.strip():
                continue
            try:
                rows = self._read(query_sql, (query, limit))
            except sqlite3.Error:
                fallback = keyword_query(query)
                rows = self._read(query_sql, (fallback, limit)) if fallback else []
            for row in rows:
                item = dict(row)
                previous = found.get(item["post_id"])
                if previous is None or item["score"] < previous["score"]:
                    found[item["post_id"]] = item
        ranked = sorted(found.values(), key=lambda item: (item["score"], item["post_id"]))
        return [{k: v for k, v in item.items() if k != "score"} for item in ranked[:cap]]

    def exact(self, needle: str, *, limit: int = 5) -> list[dict[str, Any]]:
        normalized = normalize_quotation(needle)
        if not normalized or limit == 0:
            return []
        pattern = quotation_pattern(normalized)
        matches = []
        cursor: tuple = ()
        while True:
            before = "AND (s.published_at, s.id) < (?, ?)" if cursor else ""
            rows = self._read(f"""
                SELECT {_SUMMARY}, substr(s.body_text, 1, 220) AS excerpt, s.body_normalized
                FROM stories s
                WHERE instr(s.body_normalized, ?) > 0 {before}
                ORDER BY s.published_at DESC, s.id DESC LIMIT ?
            """, (normalized, *cursor, _QUOTATION_BATCH_SIZE))
            for row in rows:
                if pattern.search(row["body_normalized"]):
                    hit = dict(row)
                    del hit["body_normalized"]
                    matches.append(hit)
                    if len(matches) == limit:
                        return matches
            if len(rows) < _QUOTATION_BATCH_SIZE:
                return matches
            cursor = (rows[-1]["published"], rows[-1]["post_id"])

    def resolved_links(self, post_id: int) -> set[str]:
        return {row[0] for row in self._read(
            "SELECT l.to_url FROM links l JOIN stories s ON s.id = l.to_id WHERE l.from_id = ?", (post_id,)
        )}

    def related(self, post_id: int, *, limit: int = 8) -> list[dict[str, Any]]:
        sql = f"""SELECT {_SUMMARY} FROM stories s
                  WHERE s.id != ? AND s.id IN (
                      SELECT to_id FROM links WHERE from_id = ?
                      UNION SELECT from_id FROM links WHERE to_id = ?
                  ) ORDER BY s.published_at DESC, s.id DESC LIMIT ?"""
        return [dict(row) for row in self._read(sql, (post_id, post_id, post_id, limit))]

    def story(self, post_id: int) -> Story | None:
        rows = self._read("SELECT * FROM stories WHERE id = ?", (post_id,))
        if not rows:
            return None
        row = rows[0]
        return Story(row["id"], row["title"], row["url"], row["published_at"],
                     row["modified_at"], json.loads(row["authors"]), row["body_html"], row["body_text"])
