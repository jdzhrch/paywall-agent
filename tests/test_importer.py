import base64
import json
import sqlite3
import threading
from contextlib import closing
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from http.client import BadStatusLine, IncompleteRead, LineTooLong

import pytest

from conftest import post
from paywall_agent import USER_AGENT, importer
from paywall_agent.archive import Archive, correction
from paywall_agent.sentences import sentences_for_quotation, story_sentences, strip_html_classes


@pytest.fixture
def source(settings, wordpress):
    return replace(settings, wordpress=replace(settings.wordpress, api_base=wordpress.origin + "/wp-json"))


def test_full_import_pages_and_resolves_links(source, wordpress, monkeypatch):
    wordpress.page_size = 1
    wordpress.posts = [
        post(1, title="Schools &amp; budgets", coauthors=[{"name": "Mina Park"}, "Ari Brooks"],
             raw='<p>This budget [and] the annex matter. <a href="https://www.news.example.org/story-2/#plan">Next</a>. '
                 '<a href="/?p=3">Third</a>. <a href="https://example.org/report.pdf">Report</a>.</p>'),
        post(2, raw="<p>Café budget.</p>"),
        post(3, raw="<p>Other news.</p>"),
    ]
    monkeypatch.setenv("WP_USER", "newsroom-reader")
    monkeypatch.setenv("WP_APP_PASSWORD", "fixture-password")

    result = importer.run(source)
    assert (result.fetched, result.changed, result.story_count, result.requests) == (3, 3, 3, 3)
    params, headers = wordpress.requests[0]
    assert params["orderby"] == "id" and params["order"] == "asc"
    assert params["status"] == "publish" and params["_embed"] == "author"
    assert {"yoast_head_json.schema", "yoast_head_json.author", "_links", "_embedded"} <= set(
        params["_fields"].split(",")
    )
    assert [params["page"] for params, _ in wordpress.requests] == ["1", "2", "3"]
    assert headers["User-Agent"] == USER_AGENT
    auth = base64.b64encode(b"newsroom-reader:fixture-password").decode()
    assert headers["Authorization"] == f"Basic {auth}"

    path = source.server.data_dir / "archive.db"
    archive = Archive(path)
    first = archive.story(1)
    assert first.title == "Schools & budgets"
    assert first.authors == ["Mina Park", "Ari Brooks"]
    assert "[and]" in first.body
    assert archive.story(2).authors == ["Jordan Reed"]
    assert archive.search(["cafe"])[0]["post_id"] == 2
    assert {s["post_id"] for s in archive.search(['"budget', "budget"])} == {1, 2}
    assert len(archive.search(["budget"], limit=2, cap=1)) == 1
    assert archive.exact("budget [and]")[0]["post_id"] == 1
    assert {s["post_id"] for s in archive.related(1)} == {2, 3}
    assert archive.related(3)[0]["post_id"] == 1
    assert archive.covers_through == "2026-03-01T12:00:00Z"
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute("SELECT count(*) FROM links").fetchone()[0] == 2
    archive.close()


@pytest.mark.parametrize("post_fields, names", [
    pytest.param(
        {"coauthors": [32, {"display_name": "Mina Park"}, "Ari Brooks", {"name": " Mina Park "}],
         "yoast_head_json": {"author": "Jordan Reed"}},
        ["Mina Park", "Ari Brooks"], id="named-coauthors-win",
    ),
    pytest.param(
        {"coauthors": [12, 34], "yoast_head_json": {
            "author": "Jordan Reed",
            "schema": {"@graph": [
                {"@type": "Article", "author": {"name": "Mina Park", "@id": "#mina"}},
            ]},
        }},
        ["Mina Park"], id="integer-coauthors-fall-through-to-schema",
    ),
    pytest.param(
        {"yoast_head_json": {"author": "Jordan Reed", "schema": {"@graph": [
            {"@type": ["CreativeWork", "NewsArticle"], "author": [
                {"@id": "#unknown"}, {"name": "Ari &amp; Lee"}, {"@id": "#mina"}, {"name": "Ari & Lee"},
            ]},
            {"@type": ["Person", "Thing"], "@id": "#mina", "name": "Mina Park"},
        ]}}},
        ["Ari & Lee", "Mina Park"], id="schema-list-with-person-reference",
    ),
    pytest.param(
        {"yoast_head_json": {"author": " Ari Brooks ", "schema": {"@graph": [
            {"@type": "Article", "author": {"@id": "#missing"}},
        ]}}},
        ["Ari Brooks"], id="plain-yoast-author",
    ),
    pytest.param(
        {"coauthors": {"id": 32, "slug": "staff-writer"}},
        ["Jordan Reed"], id="unnamed-coauthor-object-falls-through",
    ),
    pytest.param(
        {"_embedded": {"author": [
            {"code": "rest_forbidden", "name": "Wrong name", "data": {"status": 401}},
            {"name": "Jordan Reed"}, {"name": "Jordan Reed"}, {"name": " "},
        ]}},
        ["Jordan Reed"], id="embedded-skips-errors",
    ),
    pytest.param(
        {"coauthors": [42], "_embedded": {"author": [{"code": "rest_forbidden"}]}},
        [], id="no-source-has-names",
    ),
])
def test_author_sources(post_fields, names):
    assert importer._authors({**post(1), **post_fields}) == names


def test_import_strips_story_list_before_storage_indexing_and_sentence_split(source, wordpress):
    before = '<p>The council met &amp; voted.</p>'
    after = '<p class="wp-block-latest-posts-extra">The budget passed.</p>'
    nested = ('<div class="grid wp-block-newspack-blocks-homepage-articles">'
              '<article><img src="/thumbnail.png"><h2><a href="/story-2/">Unrelated headline</a></h2>'
              '<div><p>Unrelated excerpt.</p></div></article></div>')
    wordpress.posts = [post(1, raw=before + "\n" + nested + "\n" + after), post(2)]
    wordpress.posts[0]["yoast_head_json"] = {"author": "Mina Park"}
    importer.run(source)
    archive = Archive(source.server.data_dir / "archive.db")
    try:
        story = archive.story(1)
        assert story.raw_html == before + "\n\n" + after
        assert story.body == "The council met & voted.\nThe budget passed."
        assert story.authors == ["Mina Park"]
        assert [sentence.text for sentence in story_sentences(story.raw_html)] == story.body.splitlines()
        assert archive.search(["unrelated"]) == []
        assert archive.related(1) == []
    finally:
        archive.close()

    # A site can turn the filter off. A refresh reprocesses the fetched post even if its date is unchanged.
    source = replace(source, wordpress=replace(source.wordpress, strip_classes=[]))
    assert importer.run(source, incremental=True).changed == 1


@pytest.mark.parametrize("fragment, expected", [
    ('<div class="remove"><b>Noise</div><p>After.</p>', '<p>After.</p>'),
    ('<section><aside class="remove">Noise</section><p>After.</p>', '<section></section><p>After.</p>'),
    ('<ul><li class="remove">Noise<ul><li>Nested noise</ul><li>After.</ul>', '<ul><li>After.</ul>'),
    ('<p class="remove">Noise<em> More noise<p>After.</p>', '<p>After.</p>'),
    ('<img class="remove"><svg class="remove" /><p>After.</p>', '<p>After.</p>'),
    ('<div class="remove" />Noise</div><p>After.</p>', '<p>After.</p>'),
    ('<table><tr><td class="remove">Noise<td>After.</table>', '<table><tr><td>After.</table>'),
])
def test_strip_classes_keeps_text_after_malformed_or_empty_elements(fragment, expected):
    assert strip_html_classes("<p>Before.</p>" + fragment, {"remove"}) == ("<p>Before.</p>" + expected, False)


def test_strip_classes_preserves_boundary_between_bare_text():
    cleaned, truncated = strip_html_classes('Before.<div class="remove">Noise.</div>After.', {"remove"})
    assert not truncated
    assert [sentence.text for sentence in story_sentences(cleaned)] == ["Before.", "After."]


def test_backoff_uses_retry_after_then_exponential(source, wordpress, monkeypatch):
    wordpress.responses = [(429, {}, {"Retry-After": "2"}), (503, {}, {})]
    wordpress.posts = [post(1)]
    sleeps = []
    monkeypatch.setattr(importer.time, "sleep", sleeps.append)
    result = importer.run(source)
    assert result.requests == 3
    assert [delay for delay in sleeps if delay > 0] == [2, 2]


def test_import_limit_uses_newest_ids_across_post_types(source, wordpress):
    source = replace(source, wordpress=replace(source.wordpress, post_types=["posts", "briefs"]))
    wordpress.page_size = 1
    wordpress.posts = [post(1), post(3), post(7)]
    wordpress.post_types = {"briefs": [post(4), post(8)]}
    assert importer.run(source, max_posts=2).fetched == 2
    archive = Archive(source.server.data_dir / "archive.db")
    assert archive.story(7) and archive.story(8)
    assert archive.story(4) is None
    assert all(params["order"] == "desc" for params, _ in wordpress.requests)
    archive.close()


def test_full_import_refuses_sharp_drop_then_force_removes_unpublished(source, wordpress):
    wordpress.posts = [post(i) for i in range(1, 11)]
    importer.run(source)
    path = source.server.data_dir / "archive.db"
    old_inode = path.stat().st_ino
    wordpress.posts.pop()
    with pytest.raises(importer.ImportError, match="down from 10"):
        importer.run(source)
    assert path.stat().st_ino == old_inode
    assert importer.run(source, force=True).story_count == 9
    assert path.stat().st_ino != old_inode
    wordpress.posts = []
    with pytest.raises(importer.ImportError, match="rebuild had 0"):
        importer.run(source)


def test_incremental_updates_index_and_late_links_without_reopen(source, wordpress):
    one = post(1, raw='<p>Draft amount. <a href="/future/">Later story</a>.</p>')
    wordpress.posts = [one]
    importer.run(source)
    path = source.server.data_dir / "archive.db"
    archive = Archive(path)
    assert archive.search(["draft"]) and archive.related(1) == []
    conn, inode = archive._connection, path.stat().st_ino

    wordpress.posts = [
        post(1, raw='<p>Ratified budget. <a href="/future/">Later story</a>.</p>',
             modified="2026-03-01T12:00:02"),
        post(2, slug="future", raw="<p>Follow-up budget.</p>", modified="2026-03-01T12:00:03"),
        post(3, modified="2026-02-01T12:00:00", published="2026-02-01T12:00:00"),
    ]
    result = importer.run(source, incremental=True)
    assert (result.fetched, result.changed, result.story_count) == (2, 2, 2)
    assert wordpress.requests[-2][0]["modified_after"] == "2026-03-01T11:55:00Z"
    assert wordpress.requests[-2][0]["orderby"] == "modified"
    assert wordpress.requests[-1][0]["after"] == "2026-03-01T06:00:00Z"
    assert wordpress.requests[-1][0]["orderby"] == "date"
    assert archive.search(["draft"]) == []
    assert [s["post_id"] for s in archive.search(["ratified"])] == [1]
    assert archive._connection is conn and path.stat().st_ino == inode
    assert archive.related(1)[0]["post_id"] == 2
    assert archive.related(2)[0]["post_id"] == 1
    overlap = importer.run(source, incremental=True)
    assert (overlap.fetched, overlap.changed, overlap.requests) == (2, 0, 2)
    assert archive._connection is conn
    archive.close()


def test_full_rebuild_reopens_live_reader_and_reads_later_increment(source, wordpress):
    wordpress.posts = [post(1, raw="<p>First draft.</p>")]
    importer.run(source)
    path = source.server.data_dir / "archive.db"
    archive = Archive(path)
    other_reader = Archive(path)
    assert archive.story(1).body == "First draft."
    assert other_reader.story(1).body == "First draft."
    previous = archive._connection
    wordpress.posts = [post(1, raw="<p>Updated words.</p>")]
    importer.run(source, incremental=True)
    assert archive.search(["updated"])

    wordpress.posts = [post(2, raw="<p>Replacement archive.</p>")]
    importer.run(source)
    wordpress.posts.append(post(3, raw="<p>Repair to a bridge.</p>"))
    importer.run(source, incremental=True)
    assert archive.story(1) is None and archive.search(["replacement"])
    assert archive._connection is not previous
    assert other_reader.story(3).body == "Repair to a bridge."
    assert archive.story(3).body == "Repair to a bridge."
    archive.close()
    other_reader.close()


def test_failed_incremental_is_atomic(source, wordpress):
    wordpress.posts = [post(1, raw="<p>Old wording.</p>")]
    importer.run(source)
    wordpress.responses = [
        (200, [post(1, raw="<p>New wording.</p>")], {"X-WP-TotalPages": "2"}),
        (403, {}, {}),
    ]
    with pytest.raises(importer.ImportError, match="403"):
        importer.run(source, incremental=True)
    archive = Archive(source.server.data_dir / "archive.db")
    assert archive.story(1).body == "Old wording."
    assert archive.search(["new"]) == []
    archive.close()


def test_incremental_rejection_disables_incremental_schedule_only(source, wordpress, monkeypatch):
    wordpress.posts = [post(1)]
    importer.run(source)
    wordpress.reject_modified = True
    with pytest.raises(importer.IncrementalUnsupported, match="5.7"):
        importer.run(source, incremental=True)

    source = replace(source, wordpress=replace(source.wordpress, incremental_minutes=1, full_rebuild_hours=1))
    events, modes = [], []
    original = importer.run
    stop = threading.Event()

    def fast_wait(delay):
        return stop.is_set()

    def run(config, *, incremental):
        modes.append(incremental)
        if not incremental:
            stop.set()
        return original(config, incremental=incremental)

    monkeypatch.setattr(stop, "wait", fast_wait)
    monkeypatch.setattr(importer, "run", run)
    monkeypatch.setattr(importer.logs, "step", lambda message, event: events.append(event))
    importer.schedule(source, stop)
    assert modes == [True, False]
    assert events == ["incremental_disabled", "import"]


def test_import_lock_blocks_second_import(source, wordpress):
    with importer.import_lock(source.server.data_dir):
        with pytest.raises(importer.ImportError, match="Another import"):
            importer.run(source)
    assert not wordpress.requests


def test_configured_note_labels(settings):
    labels = replace(settings.corrections, correction_labels=["Update on accuracy:"],
                     editor_note_labels=["From the editor:"])
    assert correction("A Correction: mentioned in prose.", labels) is None
    assert correction("Correction: default label no longer applies.", labels) is None
    assert correction("Text.\nUPDATE ON ACCURACY: The vote was 7 to 2.", labels) == {
        "kind": "correction", "note": "UPDATE ON ACCURACY: The vote was 7 to 2."}
    note = correction("Text.\nFrom the editor: We added a response.", labels)
    assert note["kind"] == "editors_note"


@pytest.mark.parametrize("error", [IncompleteRead(b"["), BadStatusLine("fixture line"), LineTooLong("fixture header")])
def test_import_retries_http_protocol_errors(source, wordpress, monkeypatch, error):
    wordpress.posts = [post(1)]
    open_request = importer.WordPressClient(source.wordpress)._opener.open
    responses = iter([error, None])

    def open_page(*args, **kwargs):
        if failure := next(responses):
            raise failure
        return open_request(*args, **kwargs)

    from types import SimpleNamespace

    monkeypatch.setattr(importer, "build_opener", lambda *args: SimpleNamespace(open=open_page))
    delays = []
    monkeypatch.setattr(importer.time, "sleep", delays.append)
    result = importer.run(source)
    assert result.requests == 2 and result.story_count == 1
    assert 1 in delays


def test_scheduler_survives_unexpected_import_error(source, monkeypatch):
    source = replace(source, wordpress=replace(source.wordpress, incremental_minutes=1))
    stop = threading.Event()
    monkeypatch.setattr(stop, "wait", lambda delay: stop.is_set())
    events, attempts = [], []

    def run(config, *, incremental):
        attempts.append(incremental)
        if len(attempts) == 1:
            raise RuntimeError("fixture failure")
        stop.set()
        return importer.ImportResult(0, 0, 1, 2, 0)

    monkeypatch.setattr(importer, "run", run)
    monkeypatch.setattr(importer.logs, "step", lambda message, event: events.append(event))
    importer.schedule(source, stop)
    assert attempts == [True, True]
    assert events == ["import_failed", "import"]


def test_incremental_import_finds_late_scheduled_post(source, wordpress):
    wordpress.posts = [post(1)]
    importer.run(source)
    wordpress.posts.append(post(2, raw="<p>The pool opened.</p>", published="2026-03-01T07:00:00",
                                modified="2026-02-20T12:00:00"))
    result = importer.run(source, incremental=True)
    assert (result.fetched, result.changed, result.story_count, result.requests) == (2, 1, 2, 2)
    modified, published = [params for params, _ in wordpress.requests[-2:]]
    assert modified["modified_after"] == "2026-03-01T11:55:00Z"
    assert published["after"] == "2026-03-01T06:00:00Z"
    assert published["orderby"] == "date" and published["order"] == "asc"
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        assert archive.search(["pool"])[0]["post_id"] == 2
        assert archive.meta("high_water_modified") == "2026-03-01T12:00:00Z"


def test_correction_prefers_last_correction_over_editor_notes(settings):
    body = ("Editor’s note: First note.\nCorrection: First correction.\n"
            "Corrections: Final correction.\nEditor’s Note: Final note.")
    assert correction(body, settings.corrections) == {"kind": "correction", "note": "Corrections: Final correction."}
    notes = "\n".join(line for line in body.splitlines() if line.startswith("Editor"))
    assert correction(notes, settings.corrections) == {"kind": "editors_note", "note": "Editor’s Note: Final note."}


def test_incremental_replaces_post_that_reuses_url(source, wordpress, monkeypatch):
    linker = post(2, raw='<p>Read the <a href="/reused/#details">report</a> or <a href="/?p=1">old ID</a>.</p>')
    wordpress.posts = [
        post(1, slug="reused", raw='<p>Outdated estimate. <a href="/story-2/">Background</a>.</p>'),
        linker,
    ]
    importer.run(source)
    wordpress.posts = [
        linker, post(3, slug="reused", raw="<p>Revised budget.</p>", modified="2026-03-01T12:01:00")
    ]
    connect = sqlite3.connect
    statements = []

    def traced_connect(*args, **kwargs):
        db = connect(*args, **kwargs)
        db.set_trace_callback(statements.append)
        return db

    with monkeypatch.context() as patch:
        patch.setattr(importer.sqlite3, "connect", traced_connect)
        importer.run(source, incremental=True)
    assert any(statement.startswith("SELECT id FROM stories WHERE url") for statement in statements)
    assert any(statement.startswith("DELETE FROM stories WHERE id = 1") for statement in statements)
    assert all("RETURNING" not in statement for statement in statements)
    path = source.server.data_dir / "archive.db"
    with closing(Archive(path)) as archive:
        assert archive.story(1) is None
        assert archive.search(["outdated"]) == []
        assert archive.search(["revised"])[0]["post_id"] == 3
        assert [item["post_id"] for item in archive.related(2)] == [3]
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM links WHERE from_id = 1 OR to_id = 1").fetchone() == (0,)
        assert db.execute("SELECT to_id FROM links WHERE anchor = 'old ID'").fetchone() == (None,)


def test_incremental_disables_ignored_modified_filter(source, wordpress):
    wordpress.posts = [post(1)]
    importer.run(source)
    wordpress.posts.insert(0, post(2, modified="2026-02-01T12:00:00", published="2026-02-01T12:00:00"))
    wordpress.ignore_modified = True
    wordpress.page_size = 1
    wordpress.requests.clear()
    with pytest.raises(importer.IncrementalUnsupported, match="ignored modified_after"):
        importer.run(source, incremental=True)
    assert len(wordpress.requests) == 1
    assert wordpress.requests[0][0]["page"] == "1"
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        assert archive.story(2) is None


@pytest.mark.parametrize("header", [
    "86400",
    format_datetime(datetime.now(UTC) + timedelta(days=1), usegmt=True),
])
def test_retry_after_wait_is_capped(source, wordpress, monkeypatch, header):
    wordpress.responses = [(429, {}, {"Retry-After": header})]
    wordpress.posts = [post(1)]
    delays = []
    monkeypatch.setattr(importer.time, "sleep", delays.append)
    assert importer.run(source).requests == 2
    assert max(delays) == 300


def test_force_replaces_corrupt_archive(source, wordpress):
    path = source.server.data_dir / "archive.db"
    path.parent.mkdir()
    path.write_bytes(b"fixture archive is corrupt")
    wordpress.posts = [post(1)]
    with pytest.raises(sqlite3.DatabaseError):
        importer.run(source)
    assert path.read_bytes() == b"fixture archive is corrupt"
    assert importer.run(source, force=True).story_count == 1
    with closing(Archive(path)) as archive:
        assert archive.story(1) is not None


@pytest.mark.parametrize("age_hours, wait_seconds", [(23, 3600), (25, 0)])
def test_full_rebuild_schedule_uses_persisted_time(source, wordpress, monkeypatch, age_hours, wait_seconds):
    source = replace(source, wordpress=replace(source.wordpress, full_rebuild_hours=24))
    wordpress.posts = [post(1)]
    importer.run(source)
    path = source.server.data_dir / "archive.db"
    with closing(Archive(path)) as archive:
        assert archive.meta("full_rebuilt_at") == archive.meta("imported_at")
    last = (datetime.now(UTC) - timedelta(hours=age_hours)).isoformat()
    with closing(sqlite3.connect(path)) as db, db:
        db.execute("UPDATE meta SET value = ? WHERE key = 'full_rebuilt_at'", (last,))
    importer.run(source, incremental=True)
    with closing(Archive(path)) as archive:
        assert archive.meta("full_rebuilt_at") == last

    stop = threading.Event()
    waits, imports = [], []

    def wait(delay):
        waits.append(delay)
        return stop.is_set()

    def run(config, *, incremental):
        imports.append(incremental)
        stop.set()
        return importer.ImportResult(0, 0, 1, 1, 0)

    monkeypatch.setattr(stop, "wait", wait)
    monkeypatch.setattr(importer, "run", run)
    importer.schedule(source, stop)
    assert waits[0] == pytest.approx(wait_seconds, abs=2)
    assert imports == [False]


def test_host_check_applies_only_to_full_imports(source, wordpress):
    wordpress.posts = [post(1, host="https://www.news.example.org"), post(2, host="https://outside.example.org")]
    assert importer.run(source).story_count == 2
    wordpress.posts = [
        post(1, host="https://www.news.example.org", raw="<p>New version.</p>"),
        post(2, host="https://outside.example.org"),
        post(3, host="https://outside.example.org"),
    ]
    assert importer.run(source, incremental=True).story_count == 3
    with pytest.raises(importer.ImportError, match=r"outlet\.site_url"):
        importer.run(source, force=True)
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        assert archive.story(1).body == "New version."
        assert archive.story(3).url == "https://outside.example.org/story-3/"


@pytest.mark.parametrize("quotation", [
    "the mayor's budget",
    "budget -- The first version",
    "version... the board agreed",
    'THE MAYOR\'S BUDGET -- THE FIRST VERSION... THE BOARD AGREED',
])
def test_quotation_search_normalizes_typography(source, wordpress, quotation):
    wordpress.posts = [
        post(1, raw="<p>The mayor’s budget \u2014 the first version… the board agreed.</p>"),
        post(2, raw="<p>The mayor’s budget, the first version, the board agreed.</p>",
             published="2026-03-02T12:00:00"),
    ]
    importer.run(source)
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        hits = archive.exact(quotation)
        assert 1 in {item["post_id"] for item in hits}
        if "--" in quotation or "..." in quotation:
            assert [item["post_id"] for item in hits] == [1]
        assert archive.exact("the mayor's proposal") == []


def test_quotation_search_keeps_newest_hit_even_outside_fts_tokens(source, wordpress):
    wordpress.posts = [
        post(1, raw="<p>The pilot Straße closed.</p>", published="2026-03-02T12:00:00"),
        post(2, raw="<p>The pilot Strasse closed.</p>"),
    ]
    importer.run(source)
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        hits = archive.exact("STRASSE CLOSED", limit=1)
        assert [hit["post_id"] for hit in hits] == [1]


def test_reused_url_keeps_newer_id_in_descending_batch(source, wordpress):
    wordpress.posts = [post(1, slug="budget", raw="<p>Old version.</p>"),
                       post(2, slug="budget", raw="<p>New version.</p>")]
    assert importer.run(source, max_posts=2).story_count == 1
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        assert archive.story(1) is None
        assert archive.story(2).body == "New version."


@pytest.mark.parametrize("quote, invalid, valid", [
    ("legal to build there", "It is illegal to build there.", "It is legal to build there."),
    ("40 units", "The site has 140 units.", "The site has 40 units."),
    ("40", "The city approved 400.", "The city approved 40."),
    ("permit", "The board issued permits.", "The board issued a permit."),
])
def test_quotation_requires_word_boundaries(source, wordpress, quote, invalid, valid):
    wordpress.posts = [
        post(1, raw=f"<p>{valid}</p>"),
        post(2, raw=f"<p>{invalid}</p>", published="2026-03-02T12:00:00"),
    ]
    importer.run(source)
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        assert [r["post_id"] for r in archive.exact(quote, limit=1)] == [1]
    assert sentences_for_quotation(story_sentences(f"<p>{invalid}</p>"), quote) == []
    selected = sentences_for_quotation(story_sentences(f"<p>{invalid} {valid}</p>"), quote)
    assert [sentence.text for sentence in selected] == [valid]


def test_spaced_hyphen_matches_typographic_dash(source, wordpress):
    html = "<p>The board agreed \u2013 after the vote.</p>"
    wordpress.posts = [post(1, raw=html)]
    importer.run(source)
    quote = "agreed - after"
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        assert [r["post_id"] for r in archive.exact(quote)] == [1]
    selected = sentences_for_quotation(story_sentences(html), quote)
    assert [sentence.text for sentence in selected] == ["The board agreed \u2013 after the vote."]


def test_incremental_tolerates_one_hour_of_clock_shift(source, wordpress):
    wordpress.posts = [post(1)]
    importer.run(source)
    wordpress.posts.append(post(2, modified="2026-03-01T10:55:00"))
    wordpress.ignore_modified = True
    assert importer.run(source, incremental=True).changed == 1
    wordpress.posts.append(post(3, modified="2026-03-01T10:54:59"))
    with pytest.raises(importer.IncrementalUnsupported, match="ignored modified_after"):
        importer.run(source, incremental=True)
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        assert archive.story(2) is not None
        assert archive.story(3) is None


def test_internal_links_ignore_tracking_parameters(source, wordpress):
    wordpress.posts = [
        post(1, raw='<p><a href="/story-2/?utm_source=newsletter">Coverage</a> and '
                    '<a href="/?page_id=3&utm_campaign=mail">Background</a>.</p>'),
        post(2), post(3),
    ]
    importer.run(source)
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        assert {hit["post_id"] for hit in archive.related(1)} == {2, 3}
        assert archive.resolved_links(1) == {"https://news.example.org/story-2/?utm_source=newsletter",
                                             "https://news.example.org/?page_id=3&utm_campaign=mail"}


def test_quotation_checks_only_sql_candidates_with_stored_normalization(source, wordpress, monkeypatch):
    from paywall_agent import archive as archive_module

    wordpress.posts = [
        post(1, raw="<p>Build legally.</p>"),
        post(2, raw="<p>Build illegally.</p>"),
        post(3, raw="<p>Unrelated story.</p>"),
    ]
    importer.run(source)

    normalize = archive_module.normalize_quotation
    pattern = archive_module.quotation_pattern
    normalizations, candidates = [], []

    def track_normalization(text):
        normalizations.append(text)
        return normalize(text)

    class TrackPattern:
        def __init__(self, needle):
            self.pattern = pattern(needle)

        def search(self, body):
            candidates.append(body)
            return self.pattern.search(body)

    monkeypatch.setattr(archive_module, "normalize_quotation", track_normalization)
    monkeypatch.setattr(archive_module, "quotation_pattern", TrackPattern)
    monkeypatch.setattr(archive_module, "_QUOTATION_BATCH_SIZE", 1)
    path = source.server.data_dir / "archive.db"
    with closing(Archive(path)) as archive:
        assert [hit["post_id"] for hit in archive.exact("Legally", limit=1)] == [1]
        assert normalizations == ["Legally"]
        assert candidates == ["build illegally.", "build legally."]
        assert archive.meta("schema_version") == "2"

    wordpress.posts[0] = post(1, raw="<p>Open the pool.</p>")
    importer.run(source, incremental=True)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT body_normalized FROM stories WHERE id = 1").fetchone() == ("open the pool.",)


def test_import_logs_and_counts_unclosed_filtered_blocks(source, wordpress, capsys):
    wordpress.posts = [
        post(42, raw='<p>Original reporting.</p><div class="wp-block-latest-posts"><p>Other headlines.</p>'),
        post(43, raw='<div class="wp-block-latest-posts">Other headlines.</div><p>More reporting.</p>'),
    ]
    for incremental in (False, True):
        result = importer.run(source, incremental=incremental)
        assert result.truncated_posts == 1
        assert "dropped trailing content from 1 of the fetched posts" in importer.describe(result)
        output = capsys.readouterr().out
        assert "Dropped trailing HTML from WordPress post 42" in output
        assert "WordPress post 43" not in output
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        assert archive.story(42).body == "Original reporting."
        assert archive.search(["headlines"]) == []


@pytest.mark.parametrize("quote, invalid, valid", [
    ("abortion measure in 2024", "The anti-abortion measure in 2024 expired.", "The abortion measure in 2024 expired."),
    ("union workers were laid off", "The non-union workers were laid off.", "The union workers were laid off."),
    ("500 families", "They served 2,500 families.", "They served 500 families."),
    ("5 million", "The cost was $1.5 million.", "The cost was $5 million."),
    ("non", "The vote was non-binding.", "The label was non."),
    ("1", "The price was $1.5.", "The price was $1."),
    ("passed the budget", "They passed the budget-cut proposal.", "They passed the budget."),
    ("approved", "The board disapproved.", "The board approved,25 votes to six."),
])
def test_quotation_respects_joined_hyphens_and_digit_separators(source, wordpress, quote, invalid, valid):
    wordpress.posts = [post(1, raw=f"<p>{valid}</p>"),
                       post(2, raw=f"<p>{invalid}</p>", published="2026-03-02T12:00:00")]
    importer.run(source)
    with closing(Archive(source.server.data_dir / "archive.db")) as archive:
        assert [row["post_id"] for row in archive.exact(quote)] == [1]
    assert sentences_for_quotation(story_sentences(f"<p>{invalid}</p>"), quote) == []
    assert [s.text for s in sentences_for_quotation(story_sentences(f"<p>{valid}</p>"), quote)] == [valid]


def test_internal_links_keep_custom_permalink_parameters(source, wordpress):
    wordpress.posts = [
        post(1, raw='<p><a href="/?brief=budget&utm_source=newsletter&fbclid=abc&gclid=def'
                    '&mc_cid=one&mc_eid=two&_ga=three&ref=four">Budget brief</a>. '
                    '<a href="/?utm_medium=email">Homepage</a>. '
                    '<a href="/?brief=missing">Missing brief</a>. '
                    '<a href="/?p=2&format=document">Download</a>.</p>'),
        {**post(2), "link": "https://news.example.org/?brief=budget"},
        {**post(3), "link": "https://news.example.org/"},
    ]
    importer.run(source)
    with closing(sqlite3.connect(source.server.data_dir / "archive.db")) as db:
        links = dict(db.execute("SELECT anchor, to_id FROM links WHERE from_id = 1"))
    assert links == {"Budget brief": 2, "Homepage": 3, "Missing brief": None, "Download": None}
