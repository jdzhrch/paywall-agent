import base64
import os

import pytest

from paywall_agent.copies import _fingerprint as REAL_FINGERPRINT
from paywall_agent.sentences import split_sentences, story_sentences
from paywall_agent.signing import Signer, check_envelope, content_id, did_key, public_from_did

def _signer() -> Signer:
    return Signer.from_b64(base64.b64encode(os.urandom(32)).decode())


def test_split_keeps_abbreviations_together():
    text = "E.V. College cut classes. Dr. Lee said no. The union, which met on Oct. 3, objected."
    spans = [text[a:b] for a, b in split_sentences(text)]
    assert spans == ["E.V. College cut classes.", "Dr. Lee said no.", "The union, which met on Oct. 3, objected."]


def test_split_after_closing_quote():
    text = "“Honestly, I’m done,” she said. “I just can’t live like this anymore.” The cuts will matter."
    assert len(split_sentences(text)) == 3


def test_links_attach_to_their_sentence():
    raw = ('<p>The cuts will affect the <a href="https://a.example/facts">86 teachers</a>. '
           'But an <a href="https://b.example/deck.pdf">August presentation</a> said 125.</p>')
    first, second = story_sentences(raw)
    assert [l.url for l in first.links] == ["https://a.example/facts"]
    assert first.links[0].anchor == "86 teachers"
    assert first.text[first.links[0].start:first.links[0].end] == "86 teachers"
    assert [l.url for l in second.links] == ["https://b.example/deck.pdf"]


def test_signature_round_trip_and_tamper():
    signer = _signer()
    envelope = signer.envelope({"result": "match", "sentences": [{"n": 1, "text": "125 positions."}]})
    assert envelope["package_id"] == content_id(envelope["package"])
    assert check_envelope(envelope, signer.did) == (True, True)
    envelope["package"]["sentences"][0]["text"] = "126 positions."
    assert check_envelope(envelope, signer.did) == (False, False)


def test_signature_rejects_other_key():
    envelope = _signer().envelope({"result": "no_match"})
    assert check_envelope(envelope, _signer().did) == (True, False)


def test_did_key_round_trip():
    signer = _signer()
    assert did_key(public_from_did(signer.did)) == signer.did


def test_href_entities_decoded_once():
    raw = '<!-- wp:paragraph --><p>See <a href="https://x.example/?a=1&amp;amp;region=west">the data</a>.</p><!-- /wp:paragraph -->'
    (sentence,) = story_sentences(raw)
    assert sentence.links[0].url == "https://x.example/?a=1&amp;region=west"


def test_named_letter_ends_sentence():
    text = "Voters passed Proposition C. The board voted later. John F. Kennedy spoke."
    assert [text[a:b] for a, b in split_sentences(text)] == [
        "Voters passed Proposition C.", "The board voted later.", "John F. Kennedy spoke."]


def test_rendered_html_keeps_bracketed_words():
    raw = '<p>Read the <a href="/memo/">budget [and] the note</a>.</p><p>Next paragraph.</p>'
    first, second = story_sentences(raw)
    assert first.text == "Read the budget [and] the note."
    assert first.links[0].anchor == "budget [and] the note"
    assert second.text == "Next paragraph."


def test_no_match_package_signs_no_caller_text(settings):
    from paywall_agent.package import build_no_match

    question = "Did the board issue a permit?"
    package = build_no_match(config=settings, reason="no_quotation", request_turns=[{"role": "caller", "text": question}],
                             signer_key="did:key:zX",
                             covers_through=None)
    blob = repr(package)
    assert question not in blob and package["explanation"].startswith("No published")


def test_conversations_are_isolated_by_subscriber(settings):
    from paywall_agent.agent import SourceAgent

    agent = SourceAgent(archive=None, signer=_signer(), config=settings)  # type: ignore[arg-type]
    assert agent._conversation("S-1", "ctx") is not agent._conversation("S-2", "ctx")
    assert agent._conversation("S-1", "ctx") is agent._conversation("S-1", "ctx")


def test_headlines_for_strangers_use_no_model_and_rank_by_title(monkeypatch, settings):
    from paywall_agent import agent as agent_module
    from paywall_agent.agent import SourceAgent

    class Archive:
        def search(self, queries, *, limit, cap):
            return [
                {"title": "Meet the school board candidates", "published": "2026-10-08T00:00:00", "url": "u1"},
                {"title": "Valley School District faces budget cuts",
                 "published": "2023-09-29T00:00:00", "url": "u2"},
            ]

    def no_model(*args):
        raise AssertionError("a stranger must not reach the model")

    monkeypatch.setattr(agent_module.brain, "plan_search", no_model)
    agent = SourceAgent(archive=Archive(), signer=_signer(), config=settings)  # type: ignore[arg-type]
    reply = agent.handle_unsubscribed("budget cuts at Valley School District", "no credential")
    assert reply.text.index("u2") < reply.text.index("u1")


def _post(port, text, message_id, context_id, token):
    import json
    import urllib.request

    body = {"jsonrpc": "2.0", "id": "1", "method": "SendMessage",
            "params": {"message": {"role": "ROLE_USER", "messageId": message_id, "contextId": context_id,
                                   "parts": [{"text": text}]}}}
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"http://127.0.0.1:{port}/a2a", data=json.dumps(body).encode(), headers=headers)
    return json.loads(urllib.request.urlopen(request, timeout=10).read())["result"]["task"]


@pytest.fixture(params=["subscribers"])
def replay_server(request, settings, wordpress, monkeypatch):
    from dataclasses import replace
    from http.server import ThreadingHTTPServer

    from conftest import post, running
    from paywall_agent import importer, server
    from paywall_agent.agent import Reply
    from paywall_agent.signing import load_signer

    settings = replace(settings, access=replace(settings.access, mode=request.param),
                       wordpress=replace(settings.wordpress, api_base=wordpress.origin + "/wp-json"))
    wordpress.posts = [post(1)]
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test-key")
    load_signer(settings.server.data_dir, create=True)
    importer.run(settings)
    app = server.App(settings)
    calls = []

    class FakeAgent:
        def handle(self, context_id, text, caller_id, base_url):
            calls.append(text)
            state = "TASK_STATE_FAILED" if text == "fail" else "TASK_STATE_COMPLETED"
            return Reply(state, f"answer {len(calls)}")

        def handle_unsubscribed(self, text, reason, *, known=False):
            calls.append(text)
            return Reply("TASK_STATE_COMPLETED", f"headlines {len(calls)}")

    app.agent = FakeAgent()
    tokens = [app.subscribers.add("reader-1"), app.subscribers.add("reader-2")]
    handler = type("ReplayHandler", (server.Handler,), {"app": app})
    with running(ThreadingHTTPServer(("127.0.0.1", 0), handler)) as httpd:
        yield httpd.server_port, calls, tokens, app
    app.archive.close()


def test_redelivered_message_gets_the_first_reply_again(replay_server):
    port, calls, (one, two), _ = replay_server
    first = _post(port, "question", "m1", "c1", one)
    again = _post(port, "question", "m1", "c1", one)
    assert again == first and len(calls) == 1          # same task, agent ran once
    assert _post(port, "question", "m2", "c1", one) != first      # a new message is new work
    assert _post(port, "other words", "m1", "c1", one) != first   # reused id, different text
    assert _post(port, "question", "m1", "c1", two) != first      # another subscriber's thread
    assert len(calls) == 4
    _post(port, "fail", "m9", "c1", one)
    _post(port, "fail", "m9", "c1", one)
    assert len(calls) == 6                              # a failed reply is not replayed
    _post(port, "question", "m1", "c1", None)
    _post(port, "question", "m1", "c1", None)
    assert len(calls) == 8                              # callers without a credential are not cached


def test_redelivered_first_message_without_a_context_gets_the_first_reply_again(replay_server):
    # A caller may leave contextId out of its first message and learn it from the reply. If that
    # reply is lost, the resend cannot carry the id either, so the server must know the resend
    # without it. Found in HW9: such a resend ran the agent again and signed a second package.
    port, calls, (one, two), _ = replay_server
    first = _post(port, "question", "m1", None, one)
    again = _post(port, "question", "m1", None, one)
    assert again == first and len(calls) == 1               # same task, same conversation, agent ran once
    assert _post(port, "question", "m2", None, one)["contextId"] != first["contextId"]  # a new message opens a new conversation
    assert _post(port, "other words", "m1", None, one) != first    # reused id, different text
    assert _post(port, "question", "m1", None, two) != first       # another subscriber
    assert len(calls) == 4
    _post(port, "fail", "m9", None, one)
    _post(port, "fail", "m9", None, one)
    assert len(calls) == 6                                  # a failed reply is not replayed
    follow_up = _post(port, "question", "m1", first["contextId"], one)
    assert follow_up != first and len(calls) == 7           # the same words inside the conversation are a new turn


def test_sources_line_names_every_source_and_its_copy():
    from paywall_agent.package import sources_line

    assert sources_line([], "Example Valley News") == "This sentence links to no source in the story."
    line = sources_line([
        {"anchor": "plan", "url": "https://example.org/plan.pdf", "kind": "document",
         "copy": {"status": "located", "archive_url": "https://web.archive.org/web/2023id_/https://example.org/plan.pdf",
                  "captured_at": "2023-04-05T10:00:00Z", "days_from_publication": 1}},
        {"anchor": "earlier  story", "url": "https://news.example.org/2022/04/x/", "kind": "outlet_story"},
        {"anchor": "", "url": "https://example.org/gone", "kind": "document", "copy": {"status": "no_archived_copy"}},
        {"anchor": "memo", "url": "https://example.org/memo", "kind": "document",
         "copy": {"status": "copy_unavailable", "reason": "TimeoutError"}},
    ], "Example Valley News")
    assert line.startswith("Sources cited in this sentence: “plan” links to a document, https://example.org/plan.pdf")
    assert "captured 2023-04-05, 1 day after publication: https://web.archive.org/web/2023id_/" in line
    assert "“earlier story” links to a story from Example Valley News, https://news.example.org/2022/04/x/" in line
    assert "A link in it points to a document, https://example.org/gone (the web archive holds no copy)" in line
    assert "https://example.org/memo (no web archive copy could be fetched this time)" in line
    assert line.count(";") == 3 and line.endswith(".")


def test_match_reply_tells_the_caller_to_pass_the_sources_line_on():
    from paywall_agent.package import match_reply

    package = {"story": {"published": "2023-09-29 10:00:00", "title": "T"}, "correction": None,
               "publisher": {"agent_key": "did:key:zX"},
               "sentences": [{"n": 1, "text": "A.", "sources": [], "sources_line": "x"}]}
    reply = match_reply(package, "the topic", "https://h/packages/p", "https://h/card", "")
    assert "`sources_line`" in reply and "word for word" in reply



def test_lapsed_subscriber_uses_model_plan_and_revocation_blocks_replay(replay_server):
    port, calls, (one, _), app = replay_server
    assert _post(port, "question", "m1", None, one)["status"]["message"]["parts"][0]["text"] == "answer 1"
    app.subscribers.revoke("reader-1")
    assert _post(port, "question", "m1", None, one)["status"]["message"]["parts"][0]["text"] == "headlines 2"

    from paywall_agent.agent import SourceAgent

    agent = SourceAgent(app.archive, app.signer, app.config)
    queries = []
    agent._search_plan = lambda text: queries.append(text) or ["council"]
    lapsed = agent.handle_unsubscribed("question", "subscription lapsed", known=True)
    assert queries == ["question"]
    assert "Council bulletin" in lapsed.text and lapsed.package_id is None


def test_open_replays_first_message_with_no_context_and_applies_only_overall_cap(
        settings, wordpress, monkeypatch, stub_model, stub_archive):
    from dataclasses import replace
    from http.server import ThreadingHTTPServer
    from urllib.error import HTTPError

    from conftest import post, running
    from paywall_agent import importer, server
    from paywall_agent.signing import load_signer

    settings = replace(settings, access=replace(settings.access, mode="open", rate_per_caller_hour=1, rate_overall_hour=2),
                       wordpress=replace(settings.wordpress, api_base=wordpress.origin + "/wp-json"))
    wordpress.posts = [post(1, title="The school budget passed", raw="<p>The budget passed.</p>")]
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test-key")
    load_signer(settings.server.data_dir, create=True)
    importer.run(settings)
    app = server.App(settings)
    assert "security" not in server.agent_card(settings, app.signer.did)
    handler = type("OpenHandler", (server.Handler,), {"app": app})
    with running(ThreadingHTTPServer(("127.0.0.1", 0), handler)) as httpd:
        port = httpd.server_port
        first = _post(port, "question", "m1", None, None)
        again = _post(port, "question", "m1", None, "irrelevant token")
        assert first == again and len(stub_model) == 3
        second = _post(port, "new question", "m2", "new-context", None)
        assert second["contextId"] != "new-context" and len(stub_model) == 6
        with pytest.raises(HTTPError) as exc:
            _post(port, "another question", "m3", None, None)
        assert exc.value.code == 429
        assert _post(port, "question", "m1", None, None) == first
    app.archive.close()


def test_code_asks_once_and_uses_its_clarification_template(
        settings, wordpress, monkeypatch, stub_archive):
    from dataclasses import replace

    from conftest import post
    from paywall_agent import brain, importer
    from paywall_agent.agent import SourceAgent
    from paywall_agent.archive import Archive

    wordpress.posts = [post(1, title="Budget proposal"), post(2, title="Budget vote")]
    settings = replace(settings, wordpress=replace(settings.wordpress, api_base=wordpress.origin + "/wp-json"))
    importer.run(settings)
    archive = Archive(settings.server.data_dir / "archive.db")
    agent = SourceAgent(archive, _signer(), settings)
    monkeypatch.setattr(brain, "plan_search", lambda *args: {"queries": ["budget"], "quoted_text": None})
    verdict = {
        "decision": "package", "post_id": 1, "focus": "the budget",
        "message_to_caller": "ARBITRARY MODEL QUESTION",
        "events": [{"month_year": "April 2026", "label": "budget proposal", "post_id": 1},
                   {"month_year": "May 2026", "label": "budget vote", "post_id": 2}],
        "request_names_one_event": False, "groups": [],
    }
    monkeypatch.setattr(brain, "triage", lambda *args, **kwargs: verdict)
    monkeypatch.setattr(brain, "compose", lambda *args: {"sentence_numbers": [1]})
    first = agent.handle("thread", "What happened with the budget?", "open", settings.outlet.agent_url)
    assert first.state == "TASK_STATE_INPUT_REQUIRED" and first.package_id is None
    assert first.text == ("We’ve covered this in several stories: the April 2026 budget proposal "
                          "and the May 2026 budget vote. Which one do you need?")
    second = agent.handle("thread", "The April proposal", "open", settings.outlet.agent_url)
    assert second.state == "TASK_STATE_COMPLETED" and second.package_id
    archive.close()


def test_cleaned_post_without_story_text_cannot_make_a_match_package(settings, wordpress, stub_model):
    from dataclasses import replace

    from conftest import post
    from paywall_agent import importer
    from paywall_agent.agent import SourceAgent
    from paywall_agent.archive import Archive

    wordpress.posts = [post(1, title="Budget vote", raw='<div class="wp-block-latest-posts">Other news.</div>')]
    settings = replace(settings, wordpress=replace(settings.wordpress, api_base=wordpress.origin + "/wp-json"))
    importer.run(settings)
    archive = Archive(settings.server.data_dir / "archive.db")
    try:
        agent = SourceAgent(archive, _signer(), settings)
        reply = agent.handle("thread", "What happened with the budget?", "open", settings.outlet.agent_url)
        envelope = agent.packages[reply.package_id.removeprefix("df://")]
        assert envelope["package"]["result"] == "no_match"
        assert [name for name, _, _ in stub_model] == ["search_plan", "triage"]
    finally:
        archive.close()


def test_copy_gap_uses_calendar_days_and_fingerprint_failure_keeps_location(monkeypatch):
    from paywall_agent import copies

    monkeypatch.setattr(copies, "_closest_stamp", lambda url, date: ("20260302001000", True))

    def unavailable(url):
        raise TimeoutError("fixture timeout")

    monkeypatch.setattr(copies, "_fingerprint", unavailable)
    url = "https://records.example.org/calendar.pdf"
    result = copies.archived_copy(url, "2026-03-01T23:55:00Z", fingerprint=True)
    assert result["status"] == "located"
    assert result["days_from_publication"] == 1


def test_only_resolved_outlet_links_are_stories(settings, wordpress, stub_model, stub_archive):
    from contextlib import closing
    from dataclasses import replace

    from conftest import post
    from paywall_agent import importer
    from paywall_agent.agent import SourceAgent
    from paywall_agent.archive import Archive

    wordpress.posts = [post(1, title="School budget", raw=(
        '<p>The board posted <a href="/wp-content/uploads/budget.pdf">the budget PDF</a>, '
        '<a href="/?p=2#decision">earlier coverage</a>, <a href="#details">details here</a>, '
        'and <a href="/read-not-archived/">the agenda</a>.</p>'
    )), post(2)]
    settings = replace(settings, wordpress=replace(settings.wordpress, api_base=wordpress.origin + "/wp-json"))
    importer.run(settings)
    with closing(Archive(settings.server.data_dir / "archive.db")) as archive:
        agent = SourceAgent(archive, _signer(), settings)
        reply = agent.handle("thread", "What did the budget cover?", "open", settings.outlet.agent_url)
        envelope = agent.packages[reply.package_id.removeprefix("df://")]
        assert check_envelope(envelope, agent.signer.did) == (True, True)
        sources = envelope["package"]["sentences"][0]["sources"]
        assert [source["kind"] for source in sources] == ["document", "outlet_story", "outlet_story", "document"]
        assert sources[0]["copy"]["status"] == "no_archived_copy"
        assert "copy" not in sources[1] and "copy" not in sources[2]
        assert stub_archive == ["https://news.example.org/wp-content/uploads/budget.pdf",
                                "https://news.example.org/read-not-archived/"]


def test_verified_quotation_bypasses_model_rejection(settings, wordpress, monkeypatch, stub_archive):
    from contextlib import closing
    from dataclasses import replace

    from conftest import post
    from paywall_agent import brain, importer
    from paywall_agent.agent import SourceAgent
    from paywall_agent.archive import Archive

    raw = "<p>Earlier context. The mayor’s budget passed. The vote was close. Unrelated details followed.</p>"
    wordpress.posts = [post(1, raw=raw), post(2, raw=raw, published="2026-03-02T12:00:00")]
    settings = replace(settings, wordpress=replace(settings.wordpress, api_base=wordpress.origin + "/wp-json"))
    importer.run(settings)
    quotation = "the mayor's budget passed. The vote was close."
    monkeypatch.setattr(brain, "plan_search", lambda *args: {"queries": [], "quoted_text": quotation})
    triage_calls = []

    def triage(*args, **kwargs):
        triage_calls.append(True)
        return {"decision": "no_match", "message_to_caller": "Fixture model rejection"}

    monkeypatch.setattr(brain, "triage", triage)
    with closing(Archive(settings.server.data_dir / "archive.db")) as archive:
        agent = SourceAgent(archive, _signer(), settings)
        reply = agent.handle("thread", quotation, "open", settings.outlet.agent_url)
        envelope = agent.packages[reply.package_id.removeprefix("df://")]
        package = envelope["package"]
        assert package["result"] == "match" and package["story"]["post_id"] == 2
        assert [line["text"] for line in package["sentences"]] == ["The mayor’s budget passed.", "The vote was close."]
        assert not triage_calls
        assert check_envelope(envelope, agent.signer.did) == (True, True)

        quotation = "The mayor vetoed the budget."
        reply = agent.handle("thread", quotation, "open", settings.outlet.agent_url)
        envelope = agent.packages[reply.package_id.removeprefix("df://")]
        assert envelope["package"]["reason"] == "no_quotation"


def test_lapsed_headlines_fallback_or_rpc_error(replay_server, monkeypatch):
    import json
    import sqlite3
    import urllib.request

    from paywall_agent import brain
    from paywall_agent.agent import SourceAgent

    port, _, (token, _), app = replay_server
    app.subscribers.revoke("reader-1")
    app.agent = SourceAgent(app.archive, app.signer, app.config)
    monkeypatch.setattr(brain, "plan_search", lambda *args, **kwargs: {"queries": ["NEAR(council bulletin, x)"]})
    reply = _post(port, "Council bulletin", "m1", None, token)
    assert "Council bulletin" in reply["status"]["message"]["parts"][0]["text"]

    def unavailable(*args, **kwargs):
        raise sqlite3.DatabaseError("fixture failure")

    monkeypatch.setattr(app.archive, "search", unavailable)
    body = {"jsonrpc": "2.0", "id": "failed-headlines", "method": "SendMessage",
            "params": {"message": {"parts": [{"text": "Council bulletin"}]}}}
    request = urllib.request.Request(f"http://127.0.0.1:{port}/a2a", data=json.dumps(body).encode(),
                                     headers={"Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(request, timeout=5) as response:
        assert json.load(response) == {
            "jsonrpc": "2.0", "id": "failed-headlines", "error": {"code": -32603, "message": "internal error"}
        }


def test_deep_json_returns_parse_error(monkeypatch):
    import io
    from types import SimpleNamespace

    from paywall_agent import server

    def cannot_parse(data):
        raise RecursionError("fixture nesting limit")

    monkeypatch.setattr(server, "json", SimpleNamespace(loads=cannot_parse))
    handler = object.__new__(server.Handler)
    handler.path = "/a2a"
    handler.headers = {"Content-Length": "2"}
    handler.rfile = io.BytesIO(b"{}")
    errors = []
    handler._rpc_error = lambda *args: errors.append(args)
    handler.do_POST()
    assert errors == [(None, -32700, "parse error", 400)]


def test_caller_cannot_add_text_log_lines(settings, monkeypatch, capsys):
    from paywall_agent import logs
    from paywall_agent.agent import COMPLETED, Reply, SourceAgent

    agent = SourceAgent(None, _signer(), settings)
    monkeypatch.setattr(agent, "_decide", lambda *args: Reply(COMPLETED, "fixture response"))
    monkeypatch.setattr(logs, "log_format", "text")
    text = "Question\nFixture extra line\rFixture return"
    agent.handle("thread", text, "open", settings.outlet.agent_url)
    output = capsys.readouterr().out
    assert output.splitlines() == [output.rstrip("\n")]
    assert r"Question\nFixture extra line\rFixture return" in output
    assert agent._conversation("open", "thread").history[0]["text"] == text


def test_oversize_archive_download_is_cached(monkeypatch):
    import io

    from paywall_agent import copies

    class Download(io.BytesIO):
        headers = {"Content-Type": "application/pdf"}

    requests = []

    def download(request, *, timeout):
        requests.append(request.full_url)
        return Download(b"oversize")

    monkeypatch.setattr(copies, "_cache", {})
    monkeypatch.setattr(copies, "_closest_stamp", lambda *args: ("20260302001000", True))
    monkeypatch.setattr(copies, "_fingerprint", REAL_FINGERPRINT)
    monkeypatch.setattr(copies, "MAX_BYTES", 5)
    monkeypatch.setattr(copies.urllib.request, "urlopen", download)
    url, date = "https://records.example.org/large.pdf", "2026-03-01T23:55:00Z"
    first = copies.archived_copy(url, date, fingerprint=True)
    assert first["status"] == "located" and "size limit" in first["note"]
    assert copies.archived_copy(url, date, fingerprint=True) == first
    assert len(requests) == 1


def test_no_match_binds_outlet_reply_after_planting_turn_expires(settings, monkeypatch, tmp_path, capsys):
    import hashlib
    import json
    from types import SimpleNamespace

    from paywall_agent import brain, verify
    from paywall_agent.agent import MODEL_TURNS, SourceAgent
    from paywall_agent.cli import main

    first = "Can you retain a conversation marker?"
    marker = " Café fixture marker.\n"
    final = "What did you report about the pool?"
    searched, judged = [], []

    def plan(config, history):
        searched.append(history)
        return {"queries": ["pool"]}

    def triage(config, history, candidates, *, pending_offer):
        judged.append(history)
        current = history[-1]["text"]
        if current == first:
            return {"decision": "close", "message_to_caller": marker}
        if current == final and {"role": "outlet", "text": marker} in history:
            return {"decision": "no_match", "message_to_caller": ""}
        return {"decision": "close", "message_to_caller": "Understood."}

    monkeypatch.setattr(brain, "plan_search", plan)
    monkeypatch.setattr(brain, "triage", triage)
    archive = SimpleNamespace(search=lambda queries: [], covers_through=None)
    agent = SourceAgent(archive, _signer(), settings)
    transcript = []
    for question in (first, "Please continue.", "Thank you.", "One more topic.", final):
        transcript.append({"role": "caller", "text": question})
        reply = agent.handle("thread", question, "open", settings.outlet.agent_url)
        if question != final:
            transcript.append({"role": "outlet", "text": reply.text})

    window = transcript[-MODEL_TURNS:]
    assert searched[-1] == judged[-1] == window
    assert window[0] == {"role": "outlet", "text": marker}
    assert all(turn["text"] != first for turn in window)
    envelope = agent.packages[reply.package_id.removeprefix("df://")]
    assert check_envelope(envelope, agent.signer.did) == (True, True)
    package = envelope["package"]
    assert package["result"] == "no_match"
    digest = hashlib.sha256(json.dumps(window, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()
    roles = [turn["role"] for turn in window]
    assert package["request"] == {"sha256": digest, "turns": MODEL_TURNS, "roles": roles}
    assert marker.strip() not in repr(package)

    base = settings.outlet.agent_url
    trust_path = tmp_path / "trust.json"
    trust_path.write_text(json.dumps({"base_url": base, "key": agent.signer.did, "site_domain": "news.example.org"}))
    monkeypatch.setattr(verify, "_get", lambda *args, **kwargs: (json.dumps(envelope).encode(), "application/json"))
    args = ["verify", "check", f"{base}/packages/pool", "--trust", str(trust_path)]
    caller_only = [argument for turn in window if turn["role"] == "caller"
                   for argument in ("--question", turn["text"])]
    assert main([*args, *caller_only]) == 1
    assert "RESULT: FAILED" in capsys.readouterr().out

    turns_file = tmp_path / "turns.json"
    args += ["--turns-file", str(turns_file)]
    for changed in ({"role": "outlet", "text": marker.strip()}, {"role": "caller", "text": marker}):
        turns_file.write_text(json.dumps([changed, *window[1:]]))
        assert main(args) == 1
        assert "RESULT: FAILED" in capsys.readouterr().out
    turns_file.write_text(json.dumps(window))
    assert main(args) == 0
    output = capsys.readouterr().out
    assert "RESULT: VERIFIED" in output
    assert f"request.turns: {MODEL_TURNS}" in output
    assert "request.roles: " + ", ".join(roles) in output


def test_rate_limited_message_is_excluded_from_signed_conversation(replay_server, monkeypatch):
    import hashlib
    import json
    from urllib.error import HTTPError

    from paywall_agent import brain
    from paywall_agent.agent import SourceAgent
    from paywall_agent.subscribers import RateLimiter

    port, _, (token, _), app = replay_server
    app.agent = SourceAgent(app.archive, app.signer, app.config)
    app.limiter = RateLimiter(per_caller=1, overall=1)
    first, rejected, final = "First question.", "Rejected question.", "Final question."
    monkeypatch.setattr(brain, "plan_search", lambda *args: {"queries": ["council"]})

    def triage(config, history, candidates, *, pending_offer):
        if history[-1]["text"] == first:
            return {"decision": "close", "message_to_caller": "First reply."}
        return {"decision": "no_match", "message_to_caller": ""}

    monkeypatch.setattr(brain, "triage", triage)
    task = _post(port, first, "first", None, token)
    context = task["contextId"]
    with pytest.raises(HTTPError) as error:
        _post(port, rejected, "rejected", context, token)
    with error.value as response:
        assert response.code == 429
        assert json.load(response)["error"]["code"] == -32029

    app.limiter = RateLimiter(per_caller=1, overall=1)
    _post(port, final, "final", context, token)
    envelope, = app.agent.packages.values()
    window = [{"role": "caller", "text": first}, {"role": "outlet", "text": "First reply."},
              {"role": "caller", "text": final}]
    digest = hashlib.sha256(json.dumps(window, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    assert check_envelope(envelope, app.signer.did) == (True, True)
    assert envelope["package"]["request"] == {"sha256": digest, "turns": 3, "roles": ["caller", "outlet", "caller"]}


@pytest.mark.parametrize("sentences, copies, sentence_text, copy_text", [
    (1, 0, "1 sentence on the vote", "0 sources have a web archive copy"),
    (1, 1, "1 sentence on the vote", "1 source has a web archive copy"),
    (2, 2, "2 sentences on the vote", "2 sources have a web archive copy"),
])
def test_match_reply_agrees_with_sentence_and_copy_counts(sentences, copies, sentence_text, copy_text):
    from paywall_agent.package import match_reply

    package = {"story": {"published": "2026-03-01", "title": "The vote"}, "correction": None,
               "publisher": {"agent_key": "did:key:zX"},
               "sentences": [{"sources": [{"copy": {"status": "located"}}] if i < copies else []}
                             for i in range(sentences)]}
    reply = match_reply(package, "the vote", "https://agent.news.example.org/packages/vote",
                        "https://agent.news.example.org/.well-known/agent-card.json", "")
    assert f"It has {sentence_text}," in reply
    assert copy_text in reply
