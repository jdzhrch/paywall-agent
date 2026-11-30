"""The conversation engine: one A2A context is one exchange with one subscriber's agent."""

from __future__ import annotations

import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Any

from . import brain, logs
from .archive import Archive, content_words, correction, keyword_query
from .config import Config
from .package import build_match, build_no_match, human_date, match_reply, no_match_reply
from .sentences import sentences_for_quotation, story_sentences
from .signing import Signer

COMPLETED = "TASK_STATE_COMPLETED"
INPUT_REQUIRED = "TASK_STATE_INPUT_REQUIRED"
FAILED = "TASK_STATE_FAILED"
MAX_CONVERSATIONS = 500
MAX_PACKAGES = 2000
MODEL_TURNS = 8  # bound the recent message history, including outlet replies
_OPERATORS = {"and", "or", "not", "near"}


@dataclass
class Conversation:
    history: list[dict[str, str]] = field(default_factory=list)
    candidates: dict[int, dict[str, Any]] = field(default_factory=dict)
    asked: bool = False
    offer: dict[str, Any] | None = None
    delivered: set[int] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class Reply:
    state: str
    text: str
    package_id: str | None = None


def _short(text: str, n: int = 90) -> str:
    return text if len(text) <= n else text[: n - 1] + "…"


def _title_words(title: str) -> set[str]:
    return {w.lower().strip("'’") for w in re.findall(r"[A-Za-z0-9'’]+", title)}


class SourceAgent:
    def __init__(self, archive: Archive, signer: Signer, config: Config) -> None:
        self.config = config
        self.archive = archive
        self.signer = signer
        self.packages: OrderedDict[str, dict[str, Any]] = OrderedDict()
        self._conversations: OrderedDict[tuple[str, str], Conversation] = OrderedDict()
        self._lock = threading.Lock()

    # ---- bookkeeping -------------------------------------------------------

    def _conversation(self, subscriber_id: str, context_id: str) -> Conversation:
        # Keyed by subscriber too: knowing another caller's context id must not open their thread.
        key = (subscriber_id, context_id)
        with self._lock:
            conversation = self._conversations.pop(key, None) or Conversation()
            self._conversations[key] = conversation
            while len(self._conversations) > MAX_CONVERSATIONS:
                self._conversations.popitem(last=False)
            return conversation

    def has_context(self, caller_id: str, context_id: str) -> bool:
        with self._lock:
            return (caller_id, context_id) in self._conversations

    def _store(self, envelope: dict[str, Any]) -> str:
        key = envelope["package_id"].removeprefix("df://")
        with self._lock:
            self.packages[key] = envelope
            while len(self.packages) > MAX_PACKAGES:
                self.packages.popitem(last=False)
        return key

    # ---- entry points ------------------------------------------------------

    def handle(self, context_id: str, text: str, caller_id: str, base_url: str) -> Reply:
        tag = f"[{context_id[:8]}]"
        conversation = self._conversation(caller_id, context_id)
        with conversation.lock:
            conversation.history.append({"role": "caller", "text": text})
            logs.step(f"{tag} caller: “{_short(text, 160)}”", event="question", context=context_id)
            try:
                reply = self._decide(conversation, tag, base_url)
            except Exception as exc:  # the caller gets a clean failure; the log keeps the type
                logs.step(f"{tag} failed: {type(exc).__name__}: {_short(str(exc), 200)}", event="error")
                reply = Reply(FAILED, "Sorry, something went wrong on our side. Please try again.")
            conversation.history.append({"role": "outlet", "text": reply.text})
            return reply

    def handle_unsubscribed(self, text: str, reason: str, *, known: bool = False) -> Reply:
        """Headlines and links only. A lapsed subscriber gets the model's search plan; a stranger
        gets keyword search alone, so it cannot spend the outlet's model budget."""
        queries = self._search_plan(text) if known else []
        found = (self.archive.search(queries, limit=8, cap=12) if queries else []) or self._headlines(text)
        # Prefer headlines whose titles share the caller’s topic words.
        terms = {w.lower() for w in content_words(" ".join([text, *queries]), limit=40)} - _OPERATORS
        items = sorted(found, key=lambda item: -len(terms & _title_words(item.get("title") or "")))[:3]
        lines = "\n".join(
            f"- {item['title']} ({human_date(item['published'])}): {item['url']}" for item in items
        )
        logs.step(f"returned {len(items)} headlines only, no package", event="headlines_only")
        return Reply(
            COMPLETED,
            f"Signed source packages are for {self.config.outlet.name} subscribers, and {reason}. "
            f"These stories may help, and you can read them on our site:\n{lines or '- (no match)'}",
        )

    def _search_plan(self, text: str) -> list[str]:
        try:
            queries = [q for q in brain.plan_search(self.config, [{"role": "caller", "text": text}])["queries"] if q.strip()]
        except Exception as exc:  # keyword search still answers
            logs.step(f"search plan failed: {type(exc).__name__}", event="error")
            return []
        logs.step(f"searching archive for headlines: {' | '.join(queries)}", event="search", queries=queries)
        return queries

    def _headlines(self, text: str) -> list[dict[str, Any]]:
        # Callers name the topic first and add qualifiers after it, so drop words from the end
        # until the rest appear together in one story; failing that, match any of them.
        words = content_words(text)
        for size in range(len(words), 1, -1):
            if items := self.archive.search([" AND ".join(f'"{w}"' for w in words[:size])], limit=8, cap=12):
                return items
        return self.archive.search([keyword_query(text)], limit=8, cap=12)

    # ---- decision ----------------------------------------------------------

    def _search(self, conversation: Conversation, history: list[dict[str, str]],
                tag: str) -> tuple[list[dict[str, Any]], str | None]:
        plan = brain.plan_search(self.config, history)
        queries = [q for q in plan["queries"] if q.strip()]
        logs.step(f"{tag} searching archive: {' | '.join(queries)}", event="search", queries=queries)
        quoted = (plan.get("quoted_text") or "").strip() or None
        if quoted:
            hits = self.archive.exact(quoted)
            logs.step(f"{tag} exact search for the quotation: {len(hits)} stories", event="exact_search")
            return hits, quoted
        found = self.archive.search(queries)
        for item in found:
            conversation.candidates.setdefault(item["post_id"], item)
        seen = {f["post_id"] for f in found}
        ordered = found + [c for pid, c in conversation.candidates.items() if pid not in seen]
        logs.step(f"{tag} found {len(found)} candidate stories", event="candidates",
                  candidates=[f"{c['post_id']} {str(c['published'])[:10]} {c['title']}" for c in found[:6]])
        return ordered[:16], None

    def _decide(self, conversation: Conversation, tag: str, base_url: str) -> Reply:
        history = conversation.history[-MODEL_TURNS:]
        candidates, quoted = self._search(conversation, history, tag)
        if quoted:
            if not candidates:
                return self._no_match(tag, base_url, history, "no_quotation", "")
            return self._package(conversation, tag, base_url, candidates[0]["post_id"],
                                 "the quotation", candidates, history, quotation=quoted)
        offer = conversation.offer
        verdict = brain.triage(self.config, history, candidates, pending_offer=offer)
        decision = verdict["decision"]
        allowed = {c["post_id"] for c in candidates}
        if offer:
            allowed.add(offer["post_id"])
        events = list({(e["month_year"], e["label"]): e for e in verdict.get("events", [])
                       if e.get("post_id") in allowed}.values())
        # The rule lives in code: ask once, when a broad request matches two or more distinct events.
        if (not conversation.asked and decision != "close" and len(events) >= 2
                and not verdict.get("request_names_one_event")):
            conversation.asked = True
            logs.step(f"{tag} {len(events)} distinct events match; asking the caller to choose: "
                      + "; ".join(f"{e['month_year']} {e['label']}" for e in events), event="clarify")
            return Reply(INPUT_REQUIRED, brain.clarifying_question(events, verdict.get("groups", [])))
        if decision == "close":
            conversation.offer = None
            logs.step(f"{tag} caller closed the exchange", event="close")
            return Reply(COMPLETED, verdict["message_to_caller"] or "Understood.")
        if decision == "package" and verdict.get("post_id") in allowed:
            return self._package(conversation, tag, base_url, int(verdict["post_id"]),
                                 verdict.get("focus") or "your question", candidates, history)
        return self._no_match(tag, base_url, history, "no_story", verdict.get("message_to_caller", ""))

    def _package(self, conversation: Conversation, tag: str, base_url: str, post_id: int,
                 focus: str, candidates: list[dict[str, Any]], history: list[dict[str, str]],
                 *, quotation: str | None = None) -> Reply:
        story = self.archive.story(post_id)
        if story is None:
            return self._no_match(tag, base_url, history, "withdrawn", "")
        logs.step(f"{tag} chose story {post_id}: “{_short(story.title)}” ({story.published[:10]}); focus: {focus}",
                  event="story", post_id=post_id)
        sentences = story_sentences(story.raw_html)
        chosen = sentences_for_quotation(sentences, quotation) if quotation is not None else []
        if quotation is not None and not chosen:
            return self._no_match(tag, base_url, history, "withdrawn", "The archived text changed before I could quote it.")
        if not sentences:
            conversation.offer = None
            return self._no_match(tag, base_url, history, "no_story", "The matching post has no story text to quote.")
        related: dict[int, dict[str, Any]] = {}
        plan: dict[str, Any] = {}
        if quotation is None:
            for item in [*self.archive.related(post_id), *candidates]:
                pid = item["post_id"]
                if pid != post_id and pid not in conversation.delivered:
                    related.setdefault(pid, item)
            found_note = correction(story.body, self.config.corrections)
            note = found_note["note"] if found_note else None
            caller_request = "\n".join(turn["text"] for turn in history if turn["role"] == "caller")
            plan = brain.compose(
                self.config, focus, caller_request, story.title, story.published,
                [(s.number, s.text, bool(s.links)) for s in sentences], note, list(related.values())[:10],
            )
            by_number = {s.number: s for s in sentences}
            numbers = sorted({n for n in plan["sentence_numbers"] if n in by_number})[:8]
            if not numbers:
                numbers = [s.number for s in sentences if s.links][:3] or [s.number for s in sentences[:3]]
            chosen = [by_number[n] for n in numbers]
        package = build_match(
            config=self.config, story=story, chosen=chosen, request_turns=history,
            resolved_links=self.archive.resolved_links(post_id),
            correction_sentence=plan.get("correction_sentence"),
            signer_key=self.signer.did, covers_through=self.archive.covers_through,
        )
        envelope = self.signer.envelope(package)
        key = self._store(envelope)
        sources = [src for s in package["sentences"] for src in s["sources"]]
        statuses = [src.get("copy", {}).get("status") for src in sources]
        logs.step(f"{tag} package: {len(chosen)} sentences, {len(sources)} sources; web archive copies: "
                  f"{statuses.count('archived')} fingerprinted, {statuses.count('located')} located",
                  event="package")
        if package.get("correction"):
            logs.step(f"{tag} correction attached: “{_short(package['correction']['note'], 120)}”", event="correction")
        logs.step(f"{tag} signed {envelope['package_id'][:30]}… with {self.signer.did[:24]}…", event="signed")
        conversation.delivered.add(post_id)
        offer_id = plan.get("offer_post_id")
        conversation.offer = related.get(offer_id) if offer_id in related else None
        offer_text = plan.get("offer_pitch", "").strip() if conversation.offer else ""
        if conversation.offer:
            logs.step(f"{tag} offering follow-up: {conversation.offer['post_id']} “{_short(conversation.offer['title'])}”",
                      event="offer")
        reply = match_reply(package, focus, f"{base_url}/packages/{key}",
                            f"{base_url}/.well-known/agent-card.json", offer_text)
        return Reply(COMPLETED, reply, envelope["package_id"])

    def _no_match(self, tag: str, base_url: str, history: list[dict[str, str]], reason: str, note: str) -> Reply:
        package = build_no_match(config=self.config, reason=reason, request_turns=history,
                                 signer_key=self.signer.did, covers_through=self.archive.covers_through)
        envelope = self.signer.envelope(package)
        key = self._store(envelope)
        logs.step(f"{tag} no match ({reason}); signed a no-match result", event="no_match")
        return Reply(COMPLETED, no_match_reply(package, note, f"{base_url}/packages/{key}"), envelope["package_id"])
