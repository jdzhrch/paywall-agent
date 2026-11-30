"""Keep an exact, private record of a CLI conversation."""

from __future__ import annotations

import fcntl
import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path

from .config import base_url
from .files import write_private

TURN_ROLES = ("caller", "outlet")


def valid_turns(value: object) -> bool:
    return isinstance(value, list) and all(
        isinstance(turn, dict) and turn.keys() == {"role", "text"}
        and turn["role"] in TURN_ROLES and isinstance(turn["text"], str) for turn in value
    )


@dataclass
class Transcript:
    agent_url: str
    context_id: str
    turns: list[dict[str, str]]

    @classmethod
    def from_json(cls, value: object) -> Transcript:
        if isinstance(value, dict):
            agent_url, context_id, turns = value.get("agent_url"), value.get("context_id"), value.get("turns")
            if (isinstance(agent_url, str) and isinstance(context_id, str) and context_id
                    and valid_turns(turns) and turns and len(turns) % 2 == 0
                    and all(turn["role"] == TURN_ROLES[i % 2] for i, turn in enumerate(turns))):
                return cls(base_url(agent_url), context_id, turns)
        raise ValueError("Expected a turns file recorded by paywall-agent ask.")

    def save(self, path: Path) -> None:
        write_private(path, json.dumps(asdict(self), ensure_ascii=False, indent=2) + "\n")

    def windows(self, count: int) -> Iterator[list[dict[str, str]]]:
        # Each outlet reply follows the last caller message in its signed window.
        for end in range(len(self.turns) - 1, count - 1, -2):
            yield self.turns[end - count:end]


@contextmanager
def transcript_lock(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_name(f"{path.name}.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield
