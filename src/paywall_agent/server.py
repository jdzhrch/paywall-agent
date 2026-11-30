"""Serve the agent card, A2A conversation, and signed package downloads."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import uuid
from contextlib import contextmanager, nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import __version__, logs
from .agent import SourceAgent
from .archive import Archive, require_current_schema, require_sqlite
from .config import Config
from .importer import schedule
from .package import now_iso
from .signing import caller_text, load_signer
from .subscribers import RateLimiter, Subscribers

MAX_BODY = 64_000
MAX_TEXT = 2_000
ReplayKey = tuple[str, str, str, str]


class ReplayCache:
    """First replies, kept by message identity, so a redelivered message gets the same answer.

    Delivery between agents is at least once: a caller that times out resends, and it cannot
    tell a lost request from a lost reply. Without this, each resend ran the model again and
    signed a second package with a new id for the same question.
    """

    def __init__(self, size: int = 2000) -> None:
        self._size = size
        self._replies: dict[ReplayKey, dict[str, Any]] = {}
        self._lock = threading.Lock()
        self._working: dict[ReplayKey, threading.Lock] = {}
        self._waiters: dict[ReplayKey, int] = {}

    @staticmethod
    def key(subscriber_id: str, context_id: str, message_id: str, text: str) -> ReplayKey:
        # The text is part of the identity: a reused id with different words is a new message.
        return subscriber_id, context_id, message_id, hashlib.sha256(text.encode("utf-8")).hexdigest()

    def get(self, key: ReplayKey) -> dict[str, Any] | None:
        with self._lock:
            return self._replies.get(key)

    def put(self, key: ReplayKey, task: dict[str, Any]) -> None:
        with self._lock:
            self._replies[key] = task
            while len(self._replies) > self._size:
                self._replies.pop(next(iter(self._replies)))


    @contextmanager
    def serialize(self, key: ReplayKey):
        with self._lock:
            work = self._working.setdefault(key, threading.Lock())
            self._waiters[key] = self._waiters.get(key, 0) + 1
        try:
            with work:
                yield
        finally:
            with self._lock:
                self._waiters[key] -= 1
                if self._waiters[key] == 0:
                    del self._waiters[key], self._working[key]


def agent_card(config: Config, did: str) -> dict[str, Any]:
    outlet = config.outlet
    base = outlet.agent_url
    card = {
        "name": f"{outlet.name} Source Agent",
        "description": outlet.description,
        "version": __version__,
        "provider": {"organization": outlet.name, "url": outlet.site_url},
        "supportedInterfaces": [{"url": f"{base}/a2a", "protocolBinding": "JSONRPC", "protocolVersion": "1.0"}],
        "url": f"{base}/a2a",
        "capabilities": {"streaming": False, "pushNotifications": False},
        "defaultInputModes": ["text/plain"],
        "defaultOutputModes": ["text/plain"],
        "skills": [{
            "id": "source-package",
            "name": "Signed source packages",
            "description": f"Ask about published reporting from {outlet.name}. "
                           "The agent can send exact quotes with sources and suggest related coverage.",
            "tags": ["news", "provenance", "corrections"],
            "examples": [outlet.example_question],
        }],
        "signing": {"alg": "Ed25519", "key": did, "packages": f"{base}/packages/{{id}}"},
    }
    if config.access.mode == "subscribers":
        card["skills"][0]["description"] += " An active subscriber token unlocks packages."
        card["securitySchemes"] = {"subscriber": {"httpAuthSecurityScheme": {"scheme": "bearer"}}}
        card["security"] = [{"subscriber": []}]
    return card


def _text_of(message: dict[str, Any]) -> str:
    parts = message.get("parts") if isinstance(message.get("parts"), list) else []
    text = "\n".join(str(p["text"]) for p in parts if isinstance(p, dict) and "text" in p)
    return caller_text(text)


def _task(task_id: str, context_id: str, state: str, text: str) -> dict[str, Any]:
    message = {"role": "ROLE_AGENT", "parts": [{"text": text, "mediaType": "text/plain"}],
               "messageId": uuid.uuid4().hex, "contextId": context_id}
    task: dict[str, Any] = {"id": task_id, "contextId": context_id,
                            "status": {"state": state, "timestamp": now_iso(), "message": message}}
    if state == "TASK_STATE_COMPLETED":
        task["artifacts"] = [{"artifactId": uuid.uuid4().hex, "name": "reply", "parts": [message["parts"][0]]}]
    return task


class App:
    def __init__(self, config: Config) -> None:
        require_sqlite()
        self.config = config
        self.signer = load_signer(config.server.data_dir)
        if not os.environ.get("OPENAI_API_KEY"):
            raise ValueError("OPENAI_API_KEY is required to serve requests.")
        self.subscribers = Subscribers(config.server.data_dir / "subscribers.json")
        self.open = config.access.mode == "open"
        self.limiter = RateLimiter(None if self.open else config.access.rate_per_caller_hour,
                                   config.access.rate_overall_hour)
        # Keyword-only traffic has a separate budget from model-backed requests.
        self.anonymous = RateLimiter(None, config.access.rate_overall_hour)
        self.archive = Archive(config.server.data_dir / "archive.db")
        try:
            require_current_schema(self.archive.meta("schema_version"))
        except (OSError, sqlite3.Error) as exc:
            self.archive.close()
            raise ValueError(f"Archive unavailable. Run paywall-agent init first. {exc}") from exc
        except ValueError:
            self.archive.close()
            raise
        self.agent = SourceAgent(self.archive, self.signer, config)
        self.replays = ReplayCache()
        self._tasks: dict[str, tuple[str, dict[str, Any]]] = {}
        self._lock = threading.Lock()

    def _caller(self, token: str | None):
        subscriber = None if self.open else self.subscribers.lookup(token)
        if self.open:
            return "open", subscriber
        if subscriber:
            return f"{subscriber.status}:{subscriber.subscriber_id}", subscriber
        if token:
            return "unknown:" + hashlib.sha256(token.encode()).hexdigest(), None
        return "unknown", None

    def get_task(self, task_id: str, token: str | None) -> dict[str, Any] | None:
        caller, _ = self._caller(token)
        with self._lock:
            earlier = self._tasks.get(task_id)
            return earlier[1] if earlier and earlier[0] == caller else None

    def send(self, message: dict, params: dict, text: str, token: str | None) -> dict[str, Any] | None:
        caller, subscriber = self._caller(token)
        active = self.open or bool(subscriber and subscriber.active)
        given_context = str(message.get("contextId") or params.get("contextId") or "")[:128]
        message_id = str(message.get("messageId") or "")[:128]
        # Key a replay on the context the caller sent, even when that context is empty.
        key = (ReplayCache.key(caller, given_context, message_id, text)
               if message_id and (self.open or subscriber is not None) else None)
        with self.replays.serialize(key) if key else nullcontext():
            earlier = self.replays.get(key) if key else None
            if earlier is not None:
                logs.step("Repeated message; returned the first reply.", event="replayed")
                return earlier
            limiter = self.limiter if self.open or subscriber else self.anonymous
            if not limiter.allow(caller):
                return None
            context_id = given_context
            if not context_id or (self.open and not self.agent.has_context(caller, context_id)):
                context_id = uuid.uuid4().hex
            if active:
                reply = self.agent.handle(context_id, text, caller, self.config.outlet.agent_url)
            else:
                if subscriber:
                    reason = f"this subscription is {subscriber.status}"
                else:
                    reason = ("this request carried no subscriber credential" if not token
                              else "this credential is unknown")
                reply = self.agent.handle_unsubscribed(text, reason, known=subscriber is not None)

            task_id = str(message.get("taskId") or "")
            with self._lock:
                existing = self._tasks.get(task_id)
                if not existing or existing[0] != caller or existing[1]["contextId"] != context_id:
                    task_id = uuid.uuid4().hex
                task = _task(task_id, context_id, reply.state, reply.text)
                self._tasks[task_id] = (caller, task)
                while len(self._tasks) > 2000:
                    self._tasks.pop(next(iter(self._tasks)))
            if key and reply.state != "TASK_STATE_FAILED":
                self.replays.put(key, task)
            return task


class Handler(BaseHTTPRequestHandler):
    app: App
    server_version = f"PaywallAgent/{__version__}"
    timeout = 30  # a slow or stalled request body must not hold a worker thread

    def log_message(self, fmt: str, *args: Any) -> None:  # access lines would bury the step log
        return

    def _json(self, status: int, body: dict[str, Any]) -> None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _token(self) -> str | None:
        header = self.headers.get("Authorization", "")
        return header[7:].strip() if header.lower().startswith("bearer ") else None

    def do_GET(self) -> None:  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path in ("/.well-known/agent-card.json", "/.well-known/agent.json"):
            self._json(200, agent_card(self.app.config, self.app.signer.did))
        elif path == "/health":
            self._json(200, {"ok": True, "archive_covers_through": self.app.archive.covers_through})
        elif path.startswith("/packages/"):
            subscriber = None if self.app.open else self.app.subscribers.lookup(self._token())
            if not self.app.open and (subscriber is None or not subscriber.active):
                self._json(401, {"error": "an active subscriber credential is required"})
                return
            envelope = self.app.agent.packages.get(path.removeprefix("/packages/"))
            if envelope is None:
                self._json(404, {"error": "unknown package"})
            else:
                self._json(200, envelope)
        else:
            self._json(404, {"error": "not found"})

    def _rpc_error(self, rpc_id: Any, code: int, message: str, status: int = 200) -> None:
        self._json(status, {"jsonrpc": "2.0", "id": rpc_id, "error": {"code": code, "message": message}})

    def do_POST(self) -> None:  # noqa: N802
        if self.path.split("?", 1)[0] not in ("/a2a", "/"):
            self._json(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length <= 0 or length > MAX_BODY:
            self._json(413, {"error": "request body missing or too large"})
            return
        try:
            rpc = json.loads(self.rfile.read(length))
        except (ValueError, OSError, RecursionError):
            self._rpc_error(None, -32700, "parse error", 400)
            return
        if not isinstance(rpc, dict) or not isinstance(rpc.get("params", {}), dict):
            self._rpc_error(None, -32600, "invalid request")
            return
        rpc_id = rpc.get("id")
        method = rpc.get("method")
        params = rpc.get("params") or {}
        if method in ("GetTask", "tasks/get"):
            task = self.app.get_task(str(params.get("id", "")), self._token())
            if task is None:
                self._rpc_error(rpc_id, -32001, "task not found")
            else:
                self._json(200, {"jsonrpc": "2.0", "id": rpc_id, "result": task})
            return
        if method not in ("SendMessage", "message/send"):
            self._rpc_error(rpc_id, -32601, "method not found")
            return
        message = params.get("message")
        if not isinstance(message, dict):
            self._rpc_error(rpc_id, -32602, "params.message must be an object")
            return
        text = _text_of(message)
        if not text or len(text) > MAX_TEXT:
            self._rpc_error(rpc_id, -32602, f"message text must be 1 to {MAX_TEXT} characters")
            return
        try:
            task = self.app.send(message, params, text, self._token())
        except Exception as exc:
            logs.step(f"Request failed: {type(exc).__name__}: {exc}", event="error")
            self._rpc_error(rpc_id, -32603, "internal error")
            return
        if task is None:
            logs.step("Hourly request cap reached.", event="rate_limited")
            self._rpc_error(rpc_id, -32029, "hourly request cap reached", 429)
            return
        self._json(200, {"jsonrpc": "2.0", "id": rpc_id, "result": {"task": task}})


def serve(config: Config, *, ready=None) -> None:
    logs.log_format = config.server.log_format
    app = App(config)
    handler = type("ServiceHandler", (Handler,), {"app": app})
    stop = threading.Event()
    importer = threading.Thread(target=schedule, args=(config, stop), daemon=True)
    try:
        with ThreadingHTTPServer(("0.0.0.0", config.server.port), handler) as httpd:
            logs.step(f"{config.outlet.name} listens on port {config.server.port} as {app.signer.did}",
                      event="start")
            importer.start()
            if ready is not None:
                ready(httpd)
            httpd.serve_forever()
    finally:
        stop.set()
        app.archive.close()
