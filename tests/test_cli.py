import hashlib
import ipaddress
import json
import re
import socket
import sqlite3
import ssl
import stat
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography import x509
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, NoEncryption, PrivateFormat
from cryptography.x509.oid import NameOID

from conftest import post
from paywall_agent import server, verify
from paywall_agent.cli import main
from paywall_agent.config import DEFAULT_STRIP_CLASSES, ConfigError, load
from paywall_agent.signing import load_signer


@pytest.mark.parametrize("old,new,field", [
    ('mode = "subscribers"', 'mode = "closed"', "access.mode"),
    ("https://agent.news.example.org", "http://agent.news.example.org", "outlet.agent_url"),
    ('name = "Example Valley News"', "", "outlet.name"),
    ("port = 8080", "port = -1", "server.port"),
    ("request_delay_seconds = 0", "request_delay_seconds = -1", "wordpress.request_delay_seconds"),
])
def test_config_validation(config_file, old, new, field):
    config_file.write_text(config_file.read_text().replace(old, new))
    with pytest.raises(ConfigError, match=re.escape(field)):
        load(config_file)


def test_strip_classes_default_and_override(config_file):
    original = config_file.read_text()
    prior_config = "\n".join(line for line in original.splitlines() if not line.startswith("strip_classes ="))
    config_file.write_text(prior_config)
    assert load(config_file).wordpress.strip_classes == list(DEFAULT_STRIP_CLASSES)
    for value, classes in [("[]", []), ('["theme-promos"]', ["theme-promos"])]:
        config_file.write_text(prior_config.replace("[wordpress]", f"[wordpress]\nstrip_classes = {value}"))
        assert load(config_file).wordpress.strip_classes == classes
    config_file.write_text(prior_config.replace("[wordpress]", '[wordpress]\nstrip_classes = ["two classes"]'))
    with pytest.raises(ConfigError, match=r"wordpress\.strip_classes"):
        load(config_file)


def test_init_key_is_private_and_stable(config_file, wordpress, monkeypatch, capsys):
    wordpress.posts = [post(1)]
    config_file.write_text(config_file.read_text().replace("https://news.example.org/wp-json", wordpress.origin + "/wp-json"))
    monkeypatch.chdir(config_file.parent)
    monkeypatch.setenv("PAYWALL_AGENT_CONFIG", str(config_file.parent / "missing.toml"))
    assert main(["--config", str(config_file), "init"]) == 0
    first = capsys.readouterr().out.splitlines()[0]
    key = config_file.parent / "data" / "signing-key"
    before = key.read_bytes(), key.stat().st_ino
    assert stat.S_IMODE(key.stat().st_mode) == 0o600

    monkeypatch.setenv("PAYWALL_AGENT_CONFIG", str(config_file))
    assert main(["init"]) == 0
    assert first == capsys.readouterr().out.splitlines()[0]
    assert before == (key.read_bytes(), key.stat().st_ino)
    monkeypatch.delenv("PAYWALL_AGENT_CONFIG")
    assert main(["init"]) == 0


def test_serve_requires_existing_key(config_file, monkeypatch, capsys):
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test-key")
    assert main(["serve", "--config", str(config_file)]) == 1
    assert "Signing key is missing" in capsys.readouterr().err


def test_key_secret_override_preserves_file(settings, monkeypatch, tmp_path):
    original = load_signer(settings.server.data_dir, create=True)
    other_path = tmp_path / "other"
    other = load_signer(other_path, create=True)
    monkeypatch.setenv("PAYWALL_AGENT_SIGNING_KEY", (other_path / "signing-key").read_text())
    assert load_signer(settings.server.data_dir, create=True).did == other.did
    monkeypatch.delenv("PAYWALL_AGENT_SIGNING_KEY")
    assert load_signer(settings.server.data_dir).did == original.did


def test_token_add_revoke_list(config_file, capsys):
    command = ["--config", str(config_file), "token"]
    assert main([*command, "add", "reader-1"]) == 0
    first = capsys.readouterr().out.strip()
    assert main([*command, "add", "reader-2"]) == 0
    second = capsys.readouterr().out.strip()
    assert first != second
    path = config_file.parent / "data" / "subscribers.json"
    content = path.read_text()
    assert first not in content and second not in content
    assert hashlib.sha256(first.encode()).hexdigest() in content
    assert main([*command, "revoke", "reader-1"]) == 0
    capsys.readouterr()
    assert main([*command, "list"]) == 0
    assert capsys.readouterr().out == "reader-1\trevoked\nreader-2\tactive\n"
    assert main([*command, "add", "reader-1"]) == 0
    assert capsys.readouterr().out.strip() not in (first, second)
    assert len(json.loads(path.read_text())["subscribers"]) == 3


def test_pin_rejects_non_loopback_http_and_wrong_domain(config_file, monkeypatch, tmp_path):
    settings = load(config_file)
    signer = load_signer(settings.server.data_dir, create=True)
    card = server.agent_card(settings, signer.did)
    calls = []

    def get(url, token=None, **kwargs):
        calls.append(url)
        if url.endswith("agent-card.json"):
            return json.dumps(card).encode(), "application/json"
        return json.dumps(signer.envelope({
            "publisher": {"agent_key": signer.did}, "story": {"url": "https://outside.example.org/story/"},
            "result": "match",
        })).encode(), "application/json"

    monkeypatch.setattr(verify, "_get", get)
    path = tmp_path / "pin.json"
    for address in ("http://agent.news.example.org", "http://localhost.example.org", "http://127.0.0.2:8080"):
        with pytest.raises(ValueError, match="HTTPS"):
            verify.pin(address, path)
    assert not calls
    trust = verify.pin(settings.outlet.agent_url, path)
    assert trust == verify.load_trust(path) == {
        "base_url": settings.outlet.agent_url, "key": signer.did, "site_domain": "news.example.org"}
    wrong_host = verify.verify(settings.outlet.agent_url + ".example.net/packages/p", None, trust)
    assert wrong_host["status"] == "FAILED"
    assert len(calls) == 1
    wrong_story = verify.verify(settings.outlet.agent_url + "/packages/p", None, trust)
    assert wrong_story["status"] == "FAILED"
    assert wrong_story["signature_valid"]
    assert "outside the pinned" in wrong_story["problems"][0]


@pytest.mark.parametrize("host", ["localhost", "127.0.0.1", "[::1]"])
def test_pin_allows_loopback_http(settings, monkeypatch, tmp_path, capsys, host):
    signer = load_signer(settings.server.data_dir, create=True)
    base = f"http://{host}:8080"
    card = server.agent_card(settings, signer.did)

    def get(url, **kwargs):
        assert url == f"{base}/.well-known/agent-card.json"
        return json.dumps(card).encode(), "application/json"

    monkeypatch.setattr(verify, "_get", get)
    file = tmp_path / "trust.json"
    assert main(["verify", "pin", base + "/", "--trust", str(file)]) == 0
    assert capsys.readouterr().out == (
        f"Pinned the agent at {base} (key {signer.did}). Stories must come from news.example.org.\n"
    )
    assert verify.load_trust(file) == {
        "base_url": base, "key": signer.did, "site_domain": "news.example.org",
    }


def _tls(tmp_path, monkeypatch):
    key = Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Paywall Agent Test")])
    now = datetime.now(UTC)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(days=1))
            .not_valid_after(now + timedelta(days=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
            .sign(key, algorithm=None))
    cert_file = tmp_path / "cert.pem"
    cert_file.write_bytes(cert.public_bytes(Encoding.PEM))
    key_file = tmp_path / "tls.pem"
    key_file.write_bytes(key.private_bytes(Encoding.PEM, PrivateFormat.PKCS8, NoEncryption()))
    server_context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    server_context.load_cert_chain(cert_file, key_file)
    client_context = ssl.create_default_context(cafile=str(cert_file))
    monkeypatch.setattr(ssl, "_create_default_https_context", lambda *args, **kwargs: client_context)
    return server_context


def test_end_to_end(config_file, wordpress, monkeypatch, tmp_path, capsys, stub_model, stub_archive):
    wordpress.posts = [post(1, title="The school budget passed", slug="budget",
                            host=wordpress.origin,
                            raw='<p>The board approved <a href="https://records.example.org/plan.pdf">the budget</a>. '
                                'The plan keeps 12 buses.</p><p>Correction: The board voted on Friday.</p>',
                            coauthors=["Mina Park", "Ari Brooks"])]
    wordpress.pages["/budget/"] = wordpress.posts[0]["content"]["rendered"]
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    base = f"https://127.0.0.1:{port}"
    config_file.write_text(config_file.read_text()
                           .replace("https://news.example.org/wp-json", wordpress.origin + "/wp-json")
                           .replace("https://news.example.org", wordpress.origin)
                           .replace("https://agent.news.example.org", base).replace("port = 8080", f"port = {port}"))
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test-key")
    config = ["--config", str(config_file)]
    assert main([*config, "init"]) == 0
    capsys.readouterr()
    assert main([*config, "token", "add", "fixture-reader"]) == 0
    token = capsys.readouterr().out.strip()
    context = _tls(tmp_path, monkeypatch)
    ready = threading.Event()
    service = []
    original_serve = server.serve

    def start(httpd):
        httpd.socket = context.wrap_socket(httpd.socket, server_side=True)
        service.append(httpd)
        ready.set()

    monkeypatch.setattr(server, "serve", lambda settings: original_serve(settings, ready=start))
    thread = threading.Thread(target=main, args=([*config, "serve"],), daemon=True)
    thread.start()
    assert ready.wait(5)
    try:
        question = "Could you find the school budget?"
        assert main([*config, "ask", question]) == 0
        headlines = capsys.readouterr().out
        assert "Example Valley News subscribers" in headlines
        assert "Package:" not in headlines and not stub_model
        assert main([*config, "ask", "--token", token, question]) == 0
        output = capsys.readouterr().out
        package_url = next(line.removeprefix("Package: ") for line in output.splitlines() if line.startswith("Package: "))
        assert main([*config, "verify", "pin", base]) == 0
        assert main([*config, "verify", "check", package_url, "--tamper", "--evidence",
                     "--token", token, "--question", question]) == 0
        assert "RESULT: VERIFIED" in (output := capsys.readouterr().out)
        assert "One-byte edit: content ID failed, signature failed." in output
        assert "2/2 sentences match" in output
        trust = verify.load_trust(config_file.parent / "data" / "trust.json")
        report = verify.verify(package_url, token, trust)
        package = report["envelope"]["package"]
        assert package["schema"] == "paywall-agent/source-package@0.1"
        assert package["story"]["authors"] == ["Mina Park", "Ari Brooks"]
        assert package["story"]["url"] == wordpress.origin + "/budget/"
        assert package["correction"]["applies_to_sentence"] == 2
        assert package["request"] == {
            "sha256": hashlib.sha256(b'[{"role":"caller","text":"Could you find the school budget?"}]').hexdigest(),
            "turns": 1, "roles": ["caller"],
        }
        assert "MODEL" not in repr(package) and "Could you" not in repr(package)
        assert package["sentences"][1]["sources_line"] == "This sentence links to no source in the story."
        assert "the budget" in package["sentences"][0]["sources_line"]
        assert stub_archive == ["https://records.example.org/plan.pdf"]
        assert [name for name, _, _ in stub_model] == ["search_plan", "triage", "compose"]
        assert all("Example Valley News" in instructions for _, instructions, _ in stub_model)
    finally:
        service[0].shutdown()
        thread.join(timeout=5)


@pytest.mark.parametrize("result, questions, expected", [
    ("no_match", None, "FAILED"),
    ("no_match", ["After the vote?"], "FAILED"),
    ("no_match", ["After the vote?", "Was the pool open?"], "FAILED"),
    ("no_match", ["Was the museum open?", "After the vote?"], "FAILED"),
    ("no_match", ["Was the pool open?", "After the vote?"], "VERIFIED"),
    ("match", None, "VERIFIED"),
    ("match", ["Was the museum open?", "After the vote?"], "FAILED"),
    ("match", ["Was the pool open?", "After the vote?"], "VERIFIED"),
])
def test_verify_question_binding(settings, tmp_path, monkeypatch, capsys, result, questions, expected):
    from paywall_agent.package import build_no_match

    signer = load_signer(settings.server.data_dir, create=True)
    turns = [{"role": "caller", "text": text} for text in ("Was the pool open?", "After the vote?")]
    digest = hashlib.sha256(json.dumps(turns, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    package = build_no_match(config=settings, reason="no_story", request_turns=turns,
                             signer_key=signer.did, covers_through=None)
    if result == "match":
        package.update(result="match", story={"url": "https://news.example.org/pool/",
                                               "title": "Pool hours", "published": "2026-04-01",
                                               "authors": []}, correction=None, sentences=[])
    envelope = signer.envelope(package)
    trust = tmp_path / "trust.json"
    trust.write_text(json.dumps({"base_url": settings.outlet.agent_url, "key": signer.did,
                                 "site_domain": "news.example.org"}))
    monkeypatch.setattr(verify, "_get", lambda *args, **kwargs: (json.dumps(envelope).encode(), "application/json"))
    args = ["verify", "check", settings.outlet.agent_url + "/packages/pool", "--trust", str(trust)]
    for text in questions or []:
        args += ["--question", "  " + text + " "]
    assert main(args) == (0 if expected == "VERIFIED" else 1)
    output = capsys.readouterr().out
    assert f"request.sha256: {digest}" in output
    assert "request.turns: 2" in output
    assert "request.roles: caller, caller" in output
    assert "RESULT: " + expected in output
    if expected == "FAILED":
        assert "--question" in output if questions is None else "do not match the signed request" in output


def test_startup_rejects_sqlite_below_minimum(config_file, monkeypatch, capsys):
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 23, 1))
    for command in ("serve", "init", "import"):
        assert main(["--config", str(config_file), command]) == 1
        assert "SQLite 3.24.0 or later is required (found 3.23.1)" in capsys.readouterr().err
    assert not (config_file.parent / "data").exists()


def test_startup_checks_fts5_support(config_file, monkeypatch, capsys):
    class SQLiteWithoutFTS:
        def execute(self, statement):
            raise sqlite3.OperationalError("no such module: fts5")

        def close(self):
            pass

    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: SQLiteWithoutFTS())
    assert main(["--config", str(config_file), "serve"]) == 1
    assert "SQLite FTS5" in capsys.readouterr().err


def test_old_archive_requires_a_full_rebuild(config_file, wordpress, monkeypatch, capsys):
    from contextlib import closing

    wordpress.posts = [post(1, raw="<p>The pool opened.</p>")]
    config_file.write_text(config_file.read_text().replace("https://news.example.org/wp-json", wordpress.origin + "/wp-json"))
    settings = load(config_file)
    load_signer(settings.server.data_dir, create=True)
    monkeypatch.setenv("OPENAI_API_KEY", "unit-test-key")

    path = settings.server.data_dir / "archive.db"
    with closing(sqlite3.connect(path)) as db:
        db.executescript("""
            CREATE TABLE stories (id INTEGER PRIMARY KEY);
            INSERT INTO stories VALUES (1);
            CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT);
            INSERT INTO meta VALUES ('schema_version', '1');
        """)

    args = ["--config", str(config_file)]
    for command in (["serve"], ["import", "--incremental"]):
        assert main([*args, *command]) == 1
        assert "Run paywall-agent import for a full rebuild" in capsys.readouterr().err
    assert not wordpress.requests
    assert main([*args, "import"]) == 0
    with closing(server.App(settings).archive) as archive:
        assert archive.meta("schema_version") == "2"
        assert archive.exact("The pool opened")[0]["post_id"] == 1


def test_ask_records_clarification_for_verification(config_file, wordpress, tmp_path, monkeypatch, capsys):
    import urllib.request
    from http.server import ThreadingHTTPServer

    from conftest import running
    from paywall_agent import brain
    from paywall_agent.subscribers import RateLimiter

    questions = ["What happened with the pool budget?", "The first vote."]
    wordpress.posts = [post(1, title="Pool budget vote", raw="<p>Voters approved the pool budget.</p>"),
                       post(2, title="Later pool budget vote", raw="<p>Voters approved a revised budget.</p>")]
    handler = type("RecordedAskHandler", (server.Handler,), {})
    with running(ThreadingHTTPServer(("127.0.0.1", 0), handler)) as httpd:
        base = f"http://127.0.0.1:{httpd.server_port}"
        config_file.write_text(config_file.read_text()
                               .replace("https://news.example.org/wp-json", wordpress.origin + "/wp-json")
                               .replace("https://agent.news.example.org", base))
        settings = load(config_file)
        assert main(["--config", str(config_file), "init"]) == 0
        monkeypatch.setenv("OPENAI_API_KEY", "unit-test-key")
        app = handler.app = server.App(settings)
        token = app.subscribers.add("fixture-reader")
        try:
            monkeypatch.setattr(brain, "plan_search", lambda *args: {"queries": ["pool"]})

            def triage(config, history, candidates, *, pending_offer):
                if len(history) == 1:
                    return {"decision": "package", "post_id": 1, "events": [
                        {"month_year": "April 2026", "label": "first vote", "post_id": 1},
                        {"month_year": "May 2026", "label": "later vote", "post_id": 2},
                    ]}
                if len(history) == 3:
                    return {"decision": "package", "post_id": 1}
                return {"decision": "close", "message_to_caller": "That is all."}

            clarification = " Which pool vote do you mean?\n"
            monkeypatch.setattr(brain, "triage", triage)
            monkeypatch.setattr(brain, "clarifying_question", lambda *args: clarification)
            monkeypatch.setattr(brain, "compose", lambda *args: {"sentence_numbers": [1]})

            def proxies():
                pytest.fail("Plain HTTP agent URLs must use a direct loopback connection.")

            monkeypatch.setattr(urllib.request, "getproxies", proxies)

            trust = tmp_path / "trust.json"
            assert main(["verify", "pin", base, "--trust", str(trust)]) == 0
            turns_path = tmp_path / "conversation.json"
            ask = ["ask", "--token", token, "--turns-file", str(turns_path)]
            assert main([*ask, "--agent-url", base, "  " + questions[0] + "  "]) == 0
            assert "TASK_STATE_INPUT_REQUIRED" in capsys.readouterr().out
            initial = turns_path.read_bytes()
            recording = json.loads(initial)
            assert recording == {"agent_url": base, "context_id": recording["context_id"], "turns": [
                {"role": "caller", "text": questions[0]}, {"role": "outlet", "text": clarification},
            ]}
            assert stat.S_IMODE(turns_path.stat().st_mode) == 0o600

            limiter = app.limiter
            app.limiter = RateLimiter(per_caller=None, overall=0)
            assert main([*ask, "This question hits the cap."]) == 1
            assert "HTTP 429" in capsys.readouterr().out
            assert turns_path.read_bytes() == initial
            app.limiter = limiter

            # Both the service address and the context come from the recording.
            assert main([*ask, questions[1]]) == 0
            output = capsys.readouterr().out
            package_url = next(line.removeprefix("Package: ") for line in output.splitlines() if line.startswith("Package: "))
            data = json.loads(turns_path.read_text())
            assert data["context_id"] == recording["context_id"]
            assert data["turns"][:3] == [*recording["turns"], {"role": "caller", "text": questions[1]}]

            check = ["verify", "check", package_url, "--trust", str(trust), "--token", token]
            assert main([*check, "--question", questions[1]]) == 1
            output = capsys.readouterr().out
            assert "--turns-file" in output and "RESULT: FAILED" in output
            assert main([*check, "--turns-file", str(turns_path)]) == 0
            assert "RESULT: VERIFIED" in capsys.readouterr().out

            assert main([*ask, "Thank you."]) == 0
            assert main([*check, "--turns-file", str(turns_path)]) == 0
            assert "RESULT: VERIFIED" in capsys.readouterr().out
        finally:
            app.archive.close()


def test_ask_refuses_mixed_conversation_files(tmp_path, monkeypatch, capsys):
    from paywall_agent import client

    file = tmp_path / "conversation.json"
    base = "http://localhost:8080"
    original = json.dumps({"agent_url": base, "context_id": "original", "turns": [
        {"role": "caller", "text": "First."}, {"role": "outlet", "text": "Reply."},
    ]})
    file.write_text(original)
    calls = []

    def send(url, text, *, token, context_id):
        calls.append((url, context_id))
        return {"state": "TASK_STATE_COMPLETED", "context_id": "different", "text": "Other reply."}

    monkeypatch.setattr(client, "send", send)
    command = ["ask", "--turns-file", str(file), "Next question."]
    for extra in (["--context", "wrong"], ["--agent-url", "http://127.0.0.1:8080"]):
        assert main([*command, *extra]) == 1
        assert "different agent or context" in capsys.readouterr().err
        assert not calls
    assert main(command) == 1
    assert "returned a different conversation context" in capsys.readouterr().err
    assert calls == [(base, "original")]
    assert file.read_text() == original


@pytest.mark.parametrize("command", ["init", "import"])
def test_init_and_import_report_page_progress(config_file, wordpress, monkeypatch, capsys, command):
    from paywall_agent.importer import WordPressClient

    wordpress.posts = [post(1), post(2)]
    wordpress.page_size = 1
    config_file.write_text(config_file.read_text().replace("https://news.example.org/wp-json", wordpress.origin + "/wp-json"))
    page = WordPressClient._page

    def read_page(self, url, **kwargs):
        if self.requests == 1:
            assert capsys.readouterr().err == "Fetched 1 of about 2 posts (page 1 of 2)\n"
        return page(self, url, **kwargs)

    monkeypatch.setattr(WordPressClient, "_page", read_page)
    assert main(["--config", str(config_file), command]) == 0
    output = capsys.readouterr()
    assert output.err == "Fetched 2 of about 2 posts (page 2 of 2)\n"
    assert "Fetched 2 posts, wrote 2" in output.out
    assert "page 2" not in output.out


def test_import_reports_progress_without_total_headers(config_file, wordpress, capsys):
    wordpress.responses = [(200, [post(1)], {})]
    config_file.write_text(config_file.read_text().replace("https://news.example.org/wp-json", wordpress.origin + "/wp-json"))
    assert main(["--config", str(config_file), "import"]) == 0
    assert capsys.readouterr().err == "Fetched 1 post (page 1)\n"


def test_import_progress_labels_incremental_queries(config_file, wordpress, capsys):
    wordpress.posts = [post(1)]
    config_file.write_text(config_file.read_text().replace("https://news.example.org/wp-json", wordpress.origin + "/wp-json"))
    command = ["--config", str(config_file), "import"]
    assert main(command) == 0
    capsys.readouterr()
    assert main([*command, "--incremental"]) == 0
    assert capsys.readouterr().err.splitlines() == [
        "Fetched 1 of about 1 post by modification time (page 1 of 1)",
        "Fetched 1 of about 1 post by publication time (page 1 of 1)",
    ]
