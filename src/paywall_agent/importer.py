"""Rebuild or update the local archive from the WordPress REST API."""

from __future__ import annotations

import base64
import fcntl
import html
import json
import os
import sqlite3
import threading
import time
from collections.abc import Callable
from contextlib import closing, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from http.client import HTTPException
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlencode, urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from . import USER_AGENT, logs
from .archive import (
    SCHEMA, SCHEMA_VERSION, Archive, archive_lock, link_key, require_current_schema, require_sqlite,
)
from .config import Config, WordPress, base_url, site_domain
from .sentences import extract_body, normalize_quotation, strip_html_classes

_FIELDS = (
    "id,link,title,date_gmt,modified_gmt,content,coauthors,"
    "yoast_head_json.schema,yoast_head_json.author,_links,_embedded"
)
_RETRIES = 3


class ImportError(RuntimeError):
    pass


class IncrementalUnsupported(ImportError):
    pass


@dataclass(frozen=True)
class ImportResult:
    fetched: int
    changed: int
    story_count: int
    requests: int
    seconds: float
    truncated_posts: int = 0


def _iso(value: str | None) -> str | None:
    if not value or value.startswith("0000-"):
        return None
    dt = datetime.fromisoformat(value)
    return dt.replace(tzinfo=dt.tzinfo or UTC).astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _retry_after(value: str | None, fallback: float) -> float:
    if value:
        try:
            if value.isdecimal():
                return min(300, float(value))
            seconds = (parsedate_to_datetime(value) - datetime.now(UTC)).total_seconds()
            return max(0, min(300, seconds))
        except (ValueError, TypeError, OverflowError):
            pass
    return fallback


def _origin(url: str) -> tuple:
    parsed = urlsplit(url)
    return parsed.scheme, parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)


class _Redirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if urlsplit(req.full_url).scheme == "https" and urlsplit(newurl).scheme != "https":
            raise ImportError("WordPress redirected from HTTPS to an insecure address.")
        if req.has_header("Authorization") and _origin(req.full_url) != _origin(newurl):
            raise ImportError("WordPress redirected an authenticated request to another origin. Set wordpress.api_base to the final address.")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class WordPressClient:
    def __init__(self, settings: WordPress, auth: tuple[str, str] | None = None, *,
                 progress: Callable[[str], None] | None = None) -> None:
        self.settings = settings
        self.progress = progress
        self.requests = 0
        self._last_request: float | None = None
        self._headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
        if auth:
            try:
                base_url(settings.api_base)
            except ValueError as exc:
                raise ImportError("wordpress.api_base must use HTTPS with a WordPress application password.") from exc
            credential = base64.b64encode(":".join(auth).encode()).decode()
            self._headers["Authorization"] = f"Basic {credential}"
        self._opener = build_opener(_Redirect())

    def _page(self, url: str, *, incremental: bool) -> tuple[list[dict], int | None, int | None]:
        for attempt in range(_RETRIES + 1):
            if self._last_request is not None:
                time.sleep(max(0, self.settings.request_delay_seconds - (time.monotonic() - self._last_request)))
            self._last_request = time.monotonic()
            self.requests += 1
            try:
                try:
                    with self._opener.open(Request(url, headers=self._headers), timeout=30) as response:
                        records = json.load(response)
                        if not isinstance(records, list):
                            raise ImportError("WordPress posts endpoint did not return a list of posts.")
                        pages = response.headers.get("X-WP-TotalPages")
                        total = response.headers.get("X-WP-Total")
                        return records, int(pages) if pages else None, int(total) if total and total.isdecimal() else None
                except HTTPError as exc:
                    status = exc.code
                    with exc:
                        if incremental and status in (400, 501):
                            body = exc.read(65_536).decode("utf-8", "replace")
                            if "modified_after" in body:
                                raise IncrementalUnsupported(
                                    "WordPress rejected modified_after. Incremental pulls require WordPress 5.7 or later."
                                ) from None
                        if (status == 429 or 500 <= status <= 599) and attempt < _RETRIES:
                            time.sleep(_retry_after(exc.headers.get("Retry-After"), 2**attempt))
                            continue
                    if status in (401, 403, 404):
                        raise ImportError(
                            f"WordPress posts endpoint returned HTTP {status}. Check wordpress.api_base, "
                            "application-password access, and endpoint restrictions."
                        ) from None
                    raise ImportError(f"WordPress posts endpoint returned HTTP {status}.") from None
            except (URLError, TimeoutError, HTTPException) as exc:
                if attempt < _RETRIES:
                    time.sleep(2**attempt)
                    continue
                raise ImportError(f"WordPress posts endpoint could not be reached: {exc}") from None
            except ValueError as exc:
                raise ImportError("WordPress posts endpoint returned invalid JSON or pagination headers.") from exc
        raise AssertionError("request retry loop did not return")

    def posts(self, *, max_posts: int | None = None, modified_after: str | None = None, after: str | None = None):
        params = {"status": "publish", "per_page": 100, "orderby": "id",
                  "order": "desc" if max_posts is not None else "asc",
                  "_embed": "author", "_fields": _FIELDS}
        oldest_expected = None
        progress_scope = ""
        if modified_after is not None:
            params.update(modified_after=modified_after, orderby="modified", order="asc")
            progress_scope = " by modification time"
            # WordPress compares this filter in local time. Allow for the fall-back hour.
            oldest_expected = _iso((datetime.fromisoformat(modified_after) - timedelta(hours=1)).isoformat())
        elif after is not None:
            params.update(after=after, orderby="date", order="asc")
            progress_scope = " by publication time"
        limited = []
        for post_type in self.settings.post_types:
            page, count, fetched = 1, 0, 0
            if max_posts is not None:
                params["per_page"] = min(100, max_posts)
            while True:
                query = urlencode({**params, "page": page})
                records, pages, total = self._page(f"{self.settings.api_base}/wp/v2/{post_type}?{query}",
                                                   incremental=modified_after is not None)
                fetched += len(records)
                if self.progress is not None:
                    total_text = f" of about {total:,}" if total is not None else ""
                    page_text = f" of {pages:,}" if pages else ""
                    size = total if total is not None else fetched
                    noun = "post" if post_type == "posts" and size == 1 else post_type
                    self.progress(f"Fetched {fetched:,}{total_text} {noun}{progress_scope} (page {page:,}{page_text})")
                if page == 1 and oldest_expected is not None and any(
                    (modified := _iso(post.get("modified_gmt"))) is not None and modified < oldest_expected
                    for post in records
                ):
                    raise IncrementalUnsupported(
                        "WordPress ignored modified_after. Incremental pulls require WordPress 5.7 or later."
                    )
                if max_posts is None:
                    yield from records
                else:
                    remaining = max_posts - count
                    limited.extend(records[:remaining])
                    count += min(len(records), remaining)
                if page >= (pages or 1) or (max_posts is not None and count >= max_posts):
                    break
                page += 1
        if max_posts is not None:
            yield from sorted(limited, key=lambda post: post["id"], reverse=True)[:max_posts]


def _name(value: object) -> str:
    return html.unescape(value).strip() if isinstance(value, str) else ""


def _items(value: object) -> list:
    return value if isinstance(value, list) else [value]


def _coauthor_name(entry: object) -> str:
    if isinstance(entry, dict):
        return _name(entry.get("display_name")) or _name(entry.get("name"))
    return _name(entry)


def _yoast_schema_authors(yoast: dict) -> list[str]:
    schema = yoast.get("schema")
    graph = schema.get("@graph") if isinstance(schema, dict) else None
    nodes = [(node, _items(node.get("@type"))) for node in _items(graph) if isinstance(node, dict)]
    people = {
        node["@id"]: name for node, types in nodes
        if "Person" in types and isinstance(node.get("@id"), str) and (name := _name(node.get("name")))
    }
    for node, types in nodes:
        if "Article" not in types and "NewsArticle" not in types:
            continue
        names = []
        for author in _items(node.get("author")):
            if not isinstance(author, dict):
                continue
            name = _name(author.get("name"))
            person_id = author.get("@id")
            if not name and isinstance(person_id, str):
                name = people.get(person_id, "")
            if name:
                names.append(name)
        if names:
            return list(dict.fromkeys(names))
    return []


def _authors(post: dict) -> list[str]:
    coauthors = post.get("coauthors")
    entries = _items(coauthors)
    if isinstance(coauthors, dict) and not {"display_name", "name"} & coauthors.keys():
        entries = [entry for entry in coauthors.values() if isinstance(entry, dict)]
    if names := list(dict.fromkeys(name for entry in entries if (name := _coauthor_name(entry)))):
        return names

    yoast = post.get("yoast_head_json")
    if isinstance(yoast, dict):
        if names := _yoast_schema_authors(yoast):
            return names
        if name := _name(yoast.get("author")):
            return [name]

    embedded = post.get("_embedded")
    if not isinstance(embedded, dict):
        return []
    return list(dict.fromkeys(
        name for entry in _items(embedded.get("author"))
        if isinstance(entry, dict) and "code" not in entry and (name := _name(entry.get("name")))
    ))


def _update_post(db: sqlite3.Connection, post: dict, domain: str, strip_classes: set[str]) -> tuple[bool, bool]:
    post_id = post["id"]
    url = post["link"]
    title = html.unescape(post["title"]["rendered"])
    published = _iso(post["date_gmt"])
    if published is None:
        raise ImportError(f"WordPress post {post_id} has no publication date.")
    modified = _iso(post.get("modified_gmt"))
    raw = post["content"]["rendered"]
    if not isinstance(raw, str):
        raise ImportError(f"WordPress post {post_id} has invalid rendered content.")
    body_html, truncated = strip_html_classes(raw, strip_classes)
    if truncated:
        logs.step(f"Dropped trailing HTML from WordPress post {post_id} after an unclosed stripped element.",
                  event="body_truncated", post_id=post_id)
    values = (url, title, published, modified, json.dumps(_authors(post), ensure_ascii=False), body_html)
    cursor = db.execute("SELECT url, title, published_at, modified_at, authors, body_html FROM stories WHERE id = ?", (post_id,))
    if cursor.fetchone() == values:
        return False, truncated
    text, links = extract_body(body_html)
    removed = db.execute("SELECT id FROM stories WHERE url = ? AND id != ?", (url, post_id)).fetchone()
    if removed is not None:
        db.execute("DELETE FROM stories WHERE id = ?", removed)
        db.execute("DELETE FROM links WHERE from_id = ?", removed)
        db.execute("UPDATE links SET to_id = NULL WHERE to_id = ?", removed)
    db.execute(
        """INSERT INTO stories VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(id) DO UPDATE SET url=excluded.url, title=excluded.title,
             published_at=excluded.published_at, modified_at=excluded.modified_at,
             authors=excluded.authors, body_html=excluded.body_html, body_text=excluded.body_text,
             body_normalized=excluded.body_normalized""",
        (post_id, *values, text, normalize_quotation(text)),
    )
    db.execute("DELETE FROM links WHERE from_id = ?", (post_id,))
    for link in links:
        try:
            absolute = urljoin(url, link.url)
            parsed = urlsplit(absolute)
            if parsed.scheme not in ("https", "http") or site_domain(absolute) != domain:
                continue
        except ValueError:
            continue
        without_fragment = parsed._replace(fragment="").geturl()
        if link_key(without_fragment) != link_key(url):
            db.execute("INSERT INTO links VALUES (?, NULL, ?, ?)", (post_id, without_fragment, link.anchor))
    return True, truncated


def _resolve_links(db: sqlite3.Connection, changed: list[int]) -> None:
    urls = db.execute("SELECT id, url FROM stories").fetchall()
    by_url = {link_key(url): post_id for post_id, url in urls}
    hosts = {post_id: site_domain(url) for post_id, url in urls}
    db.executemany("UPDATE links SET to_id = NULL WHERE to_id = ?", ((post_id,) for post_id in changed))
    updates = []
    for row_id, url in db.execute("SELECT rowid, to_url FROM links WHERE to_id IS NULL"):
        key = link_key(url)
        to_id = by_url.get(key)
        if to_id is None:
            query = parse_qs(urlsplit(key).query, keep_blank_values=True)
            target = (query.get("p") or query.get("page_id") or [""])[0] if len(query) == 1 else ""
            if target.isascii() and target.isdecimal() and len(target) <= 19:
                post_id = int(target)
                if hosts.get(post_id) == site_domain(url):
                    to_id = post_id
        if to_id is not None:
            updates.append((to_id, row_id))
    db.executemany("UPDATE links SET to_id = ? WHERE rowid = ?", updates)


def _write_posts(db: sqlite3.Connection, config: Config, posts, *, full_rebuild: bool = False) -> tuple[int, int, int, int]:
    domain = site_domain(config.outlet.site_url)
    strip_classes = set(config.wordpress.strip_classes)
    fetched = 0
    outside_domain = 0
    changed = []
    truncated_posts: set[int] = set()
    owners: dict[str, int] = {}
    with db:
        for post in posts:
            fetched += 1
            url, post_id = post["link"], post["id"]
            if full_rebuild:
                outside_domain += site_domain(url) != domain
            if url in owners and owners[url] > post_id:
                continue
            owners[url] = post_id
            updated, truncated = _update_post(db, post, domain, strip_classes)
            if updated:
                changed.append(post_id)
            if truncated:
                truncated_posts.add(post_id)
        if full_rebuild and outside_domain * 2 > fetched:
            raise ImportError(f"Most imported story URLs do not match outlet.site_url ({domain}).")
        if changed:
            _resolve_links(db, changed)
        count, published, modified = db.execute(
            "SELECT count(*), max(published_at), max(coalesce(modified_at, published_at)) FROM stories"
        ).fetchone()
        imported_at = _iso(datetime.now(UTC).isoformat())
        meta = {"site_url": config.outlet.site_url, "imported_at": imported_at,
                "covers_through": published, "story_count": str(count), "schema_version": SCHEMA_VERSION,
                "high_water_modified": modified}
        if full_rebuild:
            meta["full_rebuilt_at"] = imported_at
        db.executemany(
            "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            meta.items(),
        )
    return fetched, len(changed), count, len(truncated_posts)


def _overlap_start(db: sqlite3.Connection, key: str, overlap: timedelta) -> str | None:
    row = db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    if row and row[0]:
        return _iso((datetime.fromisoformat(row[0]) - overlap).isoformat())
    return None


def _incremental_posts(db: sqlite3.Connection, client: WordPressClient):
    modified = _overlap_start(db, "high_water_modified", timedelta(minutes=5))
    published = _overlap_start(db, "covers_through", timedelta(hours=6))
    if modified is None:
        return client.posts()
    posts = {post["id"]: post for post in client.posts(modified_after=modified)}
    if published is not None:
        posts.update((post["id"], post) for post in client.posts(after=published))
    return posts.values()


@contextmanager
def import_lock(data_dir: Path):
    data_dir.mkdir(parents=True, exist_ok=True)
    with (data_dir / "import.lock").open("a+b") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ImportError("Another import already holds the archive import lock.") from None
        yield


def _credentials() -> tuple[str, str] | None:
    user, password = os.environ.get("WP_USER"), os.environ.get("WP_APP_PASSWORD")
    if bool(user) != bool(password):
        raise ImportError("Set both WP_USER and WP_APP_PASSWORD for WordPress application-password access.")
    return (user, password) if user and password else None


def _checkpoint(db: sqlite3.Connection) -> None:
    busy, _, _ = db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
    if busy:
        raise ImportError("The existing archive is busy. The full rebuild did not replace it.")


def _rebuild(config: Config, path: Path, posts, *, force: bool) -> tuple[int, int, int, int]:
    scratch = path.with_suffix(".db.tmp")
    temporary_files = [scratch, Path(f"{scratch}-wal"), Path(f"{scratch}-shm")]
    for file in temporary_files:
        file.unlink(missing_ok=True)
    try:
        with closing(sqlite3.connect(scratch)) as db:
            if db.execute("PRAGMA journal_mode=WAL").fetchone()[0] != "wal":
                raise ImportError("SQLite WAL mode is required for the archive.")
            db.executescript(SCHEMA)
            result = _write_posts(db, config, posts, full_rebuild=True)
            _checkpoint(db)
        with archive_lock(path, exclusive=True):
            if path.exists():
                try:
                    with closing(sqlite3.connect(path)) as db:
                        if not force:
                            previous = db.execute("SELECT count(*) FROM stories").fetchone()[0]
                            if result[2] == 0 or result[2] * 10 <= previous * 9:
                                raise ImportError(f"Archive kept: the rebuild had {result[2]} stories, down from {previous}. Use --force to replace it.")
                        _checkpoint(db)
                except sqlite3.DatabaseError as exc:
                    primary = getattr(exc, "sqlite_errorcode", 0) & 0xff
                    if not force or primary not in (sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB):
                        raise
                    # Corrupt archives cannot checkpoint. Discard their sidecars before the swap.
                    for suffix in ("-wal", "-shm"):
                        Path(f"{path}{suffix}").unlink(missing_ok=True)
            elif not force and result[2] == 0:
                raise ImportError("WordPress returned no stories. Use --force to accept an empty archive.")
            scratch.replace(path)
        return result
    finally:
        for file in temporary_files:
            file.unlink(missing_ok=True)


def run(config: Config, *, incremental: bool = False, max_posts: int | None = None,
        force: bool = False, progress: Callable[[str], None] | None = None) -> ImportResult:
    require_sqlite()
    if max_posts is not None and (max_posts < 1 or incremental):
        raise ImportError("--max-posts requires a positive count and a full import.")
    path = config.server.data_dir / "archive.db"
    started = time.monotonic()
    client = WordPressClient(config.wordpress, _credentials(), progress=progress)
    with import_lock(path.parent):
        if incremental and path.exists():
            with closing(sqlite3.connect(path)) as db:
                row = db.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
                require_current_schema(row[0] if row else None)
                result = _write_posts(db, config, _incremental_posts(db, client))
        else:
            result = _rebuild(config, path, client.posts(max_posts=max_posts), force=force)
    fetched, changed, count, truncated = result
    return ImportResult(fetched, changed, count, client.requests, time.monotonic() - started, truncated)


def describe(result: ImportResult) -> str:
    return (f"Fetched {result.fetched} posts, wrote {result.changed}, archive has {result.story_count} stories. "
            f"{result.requests} requests in {result.seconds:.1f} seconds. "
            f"HTML filtering dropped trailing content from {result.truncated_posts} of the fetched posts.")


def _full_rebuild_delay(config: Config, interval: int) -> float:
    with closing(Archive(config.server.data_dir / "archive.db")) as archive:
        last = archive.meta("full_rebuilt_at")
    if last is None:
        return 0
    age = (datetime.now(UTC) - datetime.fromisoformat(last)).total_seconds()
    return max(0, min(interval, interval - age))


def schedule(config: Config, stop: threading.Event) -> None:
    intervals = {True: config.wordpress.incremental_minutes * 60,
                 False: config.wordpress.full_rebuild_hours * 3600}
    due = {mode: time.monotonic() + delay for mode, delay in intervals.items() if delay}
    if False in due:
        try:
            due[False] = time.monotonic() + _full_rebuild_delay(config, intervals[False])
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            logs.step(f"Could not read the last full rebuild time: {exc}", event="import_failed")
            due[False] = time.monotonic()
    while due:
        mode = min(due, key=due.__getitem__)
        if stop.wait(max(0, due[mode] - time.monotonic())):
            break
        try:
            logs.step(describe(run(config, incremental=mode)), event="import")
        except IncrementalUnsupported as exc:
            logs.step(str(exc), event="incremental_disabled")
            due.pop(mode)
        except Exception as exc:
            logs.step(f"Archive import failed: {exc}", event="import_failed")
        if mode in due:
            due[mode] = time.monotonic() + intervals[mode]
