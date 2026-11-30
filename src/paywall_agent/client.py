"""Send one plain-text A2A message."""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
import uuid
from typing import Any

from .config import base_url


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def send(base: str, text: str, *, token: str | None, context_id: str | None = None,
         timeout: int = 300) -> dict[str, Any]:
    base = base_url(base)
    body = {
        "jsonrpc": "2.0",
        "id": uuid.uuid4().hex,
        "method": "SendMessage",
        "params": {"message": {"role": "ROLE_USER", "messageId": uuid.uuid4().hex, "contextId": context_id,
                               "parts": [{"text": text, "mediaType": "text/plain"}]}},
    }
    if context_id is None:
        del body["params"]["message"]["contextId"]
    headers = {"Content-Type": "application/json", "A2A-Version": "1.0"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    request = urllib.request.Request(f"{base.rstrip('/')}/a2a", data=json.dumps(body).encode(), headers=headers)
    handlers = [_NoRedirect()]
    if urllib.parse.urlsplit(base).scheme == "http":
        handlers.append(urllib.request.ProxyHandler({}))
    try:
        with urllib.request.build_opener(*handlers).open(request, timeout=timeout) as response:
            payload = json.loads(response.read())
    except urllib.error.HTTPError as exc:
        return {"state": f"HTTP {exc.code}", "text": exc.read().decode("utf-8", "replace"), "context_id": context_id}
    if "error" in payload:
        return {"state": "ERROR", "text": payload["error"].get("message", ""), "context_id": context_id}
    task = payload["result"]["task"]
    text = "\n".join(p.get("text", "") for p in task["status"]["message"]["parts"])
    return {"state": task["status"]["state"], "text": text, "context_id": task["contextId"]}
