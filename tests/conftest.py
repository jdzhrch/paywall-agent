import contextlib
import ipaddress
import json
import socket
import threading
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import pytest

from paywall_agent import brain, copies, package
from paywall_agent.config import load


@pytest.fixture(autouse=True)
def local_only(monkeypatch):
    """Allow fake servers on loopback and fail if an external service is used."""
    connect = socket.socket.connect

    def checked_connect(sock, address):
        if sock.family in (socket.AF_INET, socket.AF_INET6):
            assert address[0] == "localhost" or ipaddress.ip_address(address[0]).is_loopback, address
        return connect(sock, address)

    def unexpected(*args, **kwargs):
        pytest.fail("This test must stub the model or archive lookup.")

    monkeypatch.setattr(socket.socket, "connect", checked_connect)
    monkeypatch.setattr(brain, "_model_call", unexpected)
    monkeypatch.setattr(copies, "_get_small", unexpected)
    monkeypatch.setattr(copies, "_fingerprint", unexpected)
    for key in ("WP_USER", "WP_APP_PASSWORD", "PAYWALL_AGENT_CONFIG", "PAYWALL_AGENT_SIGNING_KEY", "OPENAI_API_KEY"):
        monkeypatch.delenv(key, raising=False)


@contextlib.contextmanager
def running(httpd):
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    try:
        yield httpd
    finally:
        httpd.shutdown()
        thread.join()
        httpd.server_close()


@dataclass
class FakeWP:
    posts: list[dict] = field(default_factory=list)
    pages: dict[str, str] = field(default_factory=dict)
    requests: list[tuple[dict, dict]] = field(default_factory=list)
    responses: list[tuple[int, dict, dict]] = field(default_factory=list)
    post_types: dict[str, list[dict]] = field(default_factory=dict)
    reject_modified: bool = False
    ignore_modified: bool = False
    page_size: int = 100
    origin: str = ""


def post(post_id, *, host="https://news.example.org", slug=None, title=None, raw="<p>The council met.</p>",
         modified="2026-03-01T12:00:00", published="2026-03-01T12:00:00", coauthors=None):
    return {"id": post_id, "link": f"{host}/{slug or f'story-{post_id}'}/",
            "title": {"rendered": title or f"Council bulletin {post_id}"},
            "date_gmt": published, "modified_gmt": modified, "coauthors": coauthors,
            "_embedded": {"author": [{"name": "Jordan Reed"}]}, "content": {"rendered": raw}}


@pytest.fixture
def wordpress():
    wp = FakeWP()

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def send_body(self, code, body, kind="application/json", **headers):
            self.send_response(code)
            self.send_header("Content-Type", kind)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            parsed = urlsplit(self.path)
            if not parsed.path.startswith("/wp-json/wp/v2/"):
                if parsed.path in wp.pages:
                    self.send_body(200, wp.pages[parsed.path].encode(), "text/html")
                else:
                    self.send_error(404)
                return
            params = {key: values[0] for key, values in parse_qs(parsed.query).items()}
            wp.requests.append((params, dict(self.headers)))
            if wp.responses:
                code, body, headers = wp.responses.pop(0)
                self.send_body(code, json.dumps(body).encode(), **headers)
                return
            modified_after = params.get("modified_after")
            if modified_after and wp.reject_modified:
                self.send_body(400, b'{"code":"rest_invalid_param","message":"Invalid parameter: modified_after"}')
                return
            post_type = parsed.path.rsplit("/", 1)[-1]
            rows = wp.post_types.get(post_type, wp.posts if post_type == "posts" else [])
            if modified_after and not wp.ignore_modified:
                rows = [row for row in rows if row["modified_gmt"] and row["modified_gmt"] > modified_after.removesuffix("Z")]
            if after := params.get("after"):
                rows = [row for row in rows if row["date_gmt"] > after.removesuffix("Z")]
            key = {"modified": "modified_gmt", "date": "date_gmt", "id": "id"}[params["orderby"]]
            rows = sorted(rows, key=lambda row: (row[key] or "", row["id"]), reverse=params["order"] == "desc")
            size = min(int(params["per_page"]), wp.page_size)
            page = int(params["page"])
            self.send_body(200, json.dumps(rows[(page - 1)*size:page*size]).encode(),
                           **{"X-WP-TotalPages": str((len(rows) + size - 1) // size), "X-WP-Total": str(len(rows))})

    with running(ThreadingHTTPServer(("127.0.0.1", 0), Handler)) as httpd:
        wp.origin = f"http://127.0.0.1:{httpd.server_port}"
        yield wp


@pytest.fixture
def config_file(tmp_path):
    path = tmp_path / "paywall-agent.toml"
    example = (Path(__file__).resolve().parents[1] / "paywall-agent.example.toml").read_text()
    path.write_text(example.replace("incremental_minutes = 15", "incremental_minutes = 0")
                    .replace("full_rebuild_hours = 24", "full_rebuild_hours = 0")
                    .replace("request_delay_seconds = 0.5", "request_delay_seconds = 0"))
    return path


@pytest.fixture
def settings(config_file):
    return load(config_file)


@pytest.fixture
def stub_model(monkeypatch):
    calls = []

    def stub(config, name, instructions, user, schema):
        calls.append((name, instructions, user))
        if name == "search_plan":
            return {"queries": ["budget"], "quoted_text": None}
        if name == "triage":
            return {"decision": "package", "post_id": 1, "events": [], "focus": "MODEL FOCUS"}
        return {"sentence_numbers": [1, 2, 999], "correction_sentence": 2, "offer_pitch": "MODEL PITCH"}

    monkeypatch.setattr(brain, "_model_call", stub)
    return calls


@pytest.fixture
def stub_archive(monkeypatch):
    calls = []

    def stub(urls, published, *, fingerprint):
        calls.extend(urls)
        return {url: {"status": "no_archived_copy"} for url in urls}

    monkeypatch.setattr(package, "archived_copies", stub)
    return calls
