"""Write one line per service event in the configured format."""

from __future__ import annotations

import json
import sys
import threading
from datetime import UTC, datetime

_lock = threading.Lock()
log_format = "text"


def step(message: str, *, event: str, **fields: object) -> None:
    """Write one step of the agent's work. Never pass tokens or subscriber secrets."""
    if log_format == "text":
        stamp = datetime.now(UTC).strftime("%H:%M:%S")
        message = message.replace("\\", "\\\\").replace("\r", "\\r").replace("\n", "\\n")
        line = f"{stamp}  {message}"
    else:
        line = json.dumps(
            {"severity": "INFO", "message": message, "event": event, **fields},
            ensure_ascii=False,
            default=str,
        )
    line = line.encode("utf-8", "replace").decode("utf-8")
    with _lock:
        sys.stdout.write(line + "\n")
        sys.stdout.flush()
