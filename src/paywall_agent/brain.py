"""The outlet agent's judgment calls, each a single structured model response.

The model plans searches, decides whether to ask the caller a clarifying question,
picks the story, chooses sentences by number and proposes a follow-up. It never
writes package content: sentences, links, dates and the correction note are copied
from the archive by code.
"""

from __future__ import annotations

import json
from typing import Any

from openai import OpenAI

from .config import Config

_client: OpenAI | None = None


def _model_call(config: Config, name: str, instructions: str, user: str, schema: dict[str, Any]) -> dict[str, Any]:
    global _client
    if _client is None:
        _client = OpenAI(timeout=45.0, max_retries=1)
    kwargs: dict[str, Any] = {}
    effort = config.model.reasoning
    if effort:
        kwargs["reasoning"] = {"effort": effort}
    response = _client.responses.create(
        model=config.model.name,
        instructions=instructions,
        input=user,
        text={"format": {"type": "json_schema", "name": name, "schema": schema, "strict": True}},
        **kwargs,
    )
    return json.loads(response.output_text)


def _transcript(history: list[dict[str, str]]) -> str:
    return "\n".join(f"{turn['role'].upper()}: {turn['text']}" for turn in history)


def _candidates(items: list[dict[str, Any]]) -> str:
    lines = []
    for item in items:
        excerpt = (item.get("excerpt") or "").replace("<<", "").replace(">>", "")
        lines.append(f"- id {item['post_id']} | {str(item['published'])[:10]} | {item['title']} | {excerpt[:220]}")
    return "\n".join(lines) or "(none)"


PLAN_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["queries", "quoted_text"],
    "properties": {
        "queries": {"type": "array", "items": {"type": "string"}, "minItems": 1, "maxItems": 3},
        "quoted_text": {"type": ["string", "null"]},
    },
}

PLAN_RULES = """You plan searches over an outlet’s archive of published stories.
Write 1 to 3 SQLite FTS5 queries that together find every story relevant to the latest request in the conversation.
Use double-quoted phrases for names and multiword terms, list common variants with OR (for example "Valley Schools" OR "Valley School District"), and join concepts with AND. Prefer recall over precision.
If the caller asks whether a specific quotation appeared, copy the quoted words exactly into quoted_text; otherwise set quoted_text to null."""


def _instructions(config: Config, rules: str, *, search: bool = False) -> str:
    hints = ""
    if search and config.model.search_hints:
        hints = "\nSearch hints:\n" + "\n".join(config.model.search_hints)
    return f"Outlet: {config.outlet.name}\nCoverage: {config.outlet.coverage}{hints}\n\n{rules}"


def plan_search(config: Config, history: list[dict[str, str]]) -> dict[str, Any]:
    return _model_call(config, "search_plan", _instructions(config, PLAN_RULES, search=True), _transcript(history), PLAN_SCHEMA)


TRIAGE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["events", "request_names_one_event", "groups", "decision", "message_to_caller", "post_id", "focus"],
    "properties": {
        "events": {
            "type": "array",
            "maxItems": 4,
            "items": {
                "type": "object",
                "additionalProperties": False,
                "required": ["month_year", "label", "post_id"],
                "properties": {
                    "month_year": {"type": "string"},
                    "label": {"type": "string"},
                    "post_id": {"type": "integer"},
                },
            },
        },
        "request_names_one_event": {"type": "boolean"},
        "groups": {"type": "array", "items": {"type": "string"}, "maxItems": 3},
        "decision": {"type": "string", "enum": ["package", "no_match", "close"]},
        "message_to_caller": {"type": "string"},
        "post_id": {"type": ["integer", "null"]},
        "focus": {"type": "string"},
    },
}

TRIAGE_RULES = """You are the outlet’s source agent. Another agent is asking on behalf of a reader. Describe the candidates, then pick the next step.
- events: the distinct real-world events or periods on the requested topic that the candidates report, ignoring candidates about other topics. One entry per event, oldest first, at most 4. month_year like "September 2023"; label a short noun phrase like "proposed budget cuts" or "school board vote"; post_id the candidate that reports it.
- request_names_one_event: true if the conversation already pins down one event or period (for example "the September 2023 vote") or the caller is accepting a pending offer; otherwise false.
- groups: the main groups of people the coverage concerns, when there are several (for example "teachers", "students", "parents"); at most 3; otherwise empty.
- decision package: pick the single candidate story (post_id) that best answers the request. If the caller accepts a pending offer, use the offered post_id. Set focus to a short noun phrase, written as it would read mid-sentence, naming what the caller wants from the story, including any limit they set, for example "how the vote affects teachers".
- decision no_match: no candidate actually reports on what was asked, or a quotation the caller asks about does not appear in any candidate. Say plainly in message_to_caller what you could not find.
- decision close: the caller declines or ends the exchange. Acknowledge in one sentence in message_to_caller.
message_to_caller is empty for package. Never state facts about a story beyond its title and date. Write in plain English."""


def clarifying_question(events: list[dict[str, Any]], groups: list[str]) -> str:
    """Code writes the question from the model's event list, so it reads the same every time."""
    names = [f"the {e['month_year']} {e['label']}" for e in events]
    listed = names[0] if len(names) == 1 else ", ".join(names[:-1]) + f" and {names[-1]}"
    question = f"We’ve covered this in several stories: {listed}. Which one do you need?"
    if len(groups) >= 2:
        options = ", ".join(groups[:-1]) + f" or {groups[-1]}"
        question += f" And should we focus on a particular group, such as {options}?"
    return question


def triage(
    config: Config,
    history: list[dict[str, str]],
    candidates: list[dict[str, Any]],
    *,
    pending_offer: dict[str, Any] | None,
) -> dict[str, Any]:
    offer = (
        f"id {pending_offer['post_id']} | {pending_offer['published'][:10]} | {pending_offer['title']}"
        if pending_offer
        else "none"
    )
    user = (
        f"CONVERSATION:\n{_transcript(history)}\n\nCANDIDATES:\n{_candidates(candidates)}\n\n"
        f"PENDING OFFER: {offer}"
    )
    return _model_call(config, "triage", _instructions(config, TRIAGE_RULES), user, TRIAGE_SCHEMA)


COMPOSE_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "required": ["sentence_numbers", "correction_sentence", "offer_post_id", "offer_pitch"],
    "properties": {
        "sentence_numbers": {"type": "array", "items": {"type": "integer"}, "minItems": 1, "maxItems": 8},
        "correction_sentence": {"type": ["integer", "null"]},
        "offer_post_id": {"type": ["integer", "null"]},
        "offer_pitch": {"type": "string"},
    },
}

COMPOSE_RULES = """You assemble a source package from one of the outlet’s stories for another agent.
- sentence_numbers: choose 3 to 6 sentences that directly answer the focus, in story order. Prefer sentences that carry [sources]. Skip scene-setting, chart residue and sentences about unrelated people.
- correction_sentence: if a correction note is given and it concerns one of your chosen sentences, give that sentence's number; otherwise null.
- offer_post_id and offer_pitch: from RELATED STORIES, choose the one the caller would most likely want next, preferring later follow-ups on the same events. offer_pitch is one sentence that names its date and topic and ends with "Want a package on that too?". Use null and an empty pitch if nothing fits. Never offer a story already delivered."""


def compose(
    config: Config,
    focus: str,
    request: str,
    title: str,
    published: str,
    numbered: list[tuple[int, str, bool]],
    correction_note: str | None,
    related: list[dict[str, Any]],
) -> dict[str, Any]:
    lines = "\n".join(f"{n}. {text}{' [sources]' if linked else ''}" for n, text, linked in numbered)
    rel = "\n".join(f"- id {r['post_id']} | {str(r['published'])[:10]} | {r['title']}" for r in related) or "(none)"
    user = (
        f"REQUEST: {request}\nFOCUS: {focus}\nSTORY: {title} ({published[:10]})\n\nSENTENCES:\n{lines}\n\n"
        f"CORRECTION NOTE: {correction_note or 'none'}\n\nRELATED STORIES:\n{rel}"
    )
    return _model_call(config, "compose", _instructions(config, COMPOSE_RULES), user, COMPOSE_SCHEMA)
