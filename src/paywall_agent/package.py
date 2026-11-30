"""Assemble source packages from archive content that code, not the model, copies."""

from __future__ import annotations

import urllib.parse
from datetime import UTC, datetime
from typing import Any

from .archive import Story, correction, link_key
from .config import Config, site_domain
from .copies import archived_copies
from .sentences import Sentence
from .signing import request_hash

SCHEMA = "paywall-agent/source-package@0.1"
LIMITS = [
    "The signature proves that the package came from the named outlet and that its content is intact.",
    "The source copies come from web archive snapshots nearest publication.",
]
_ORDINALS = ["first", "second", "third", "fourth", "fifth", "sixth", "seventh", "eighth"]


def now_iso() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def human_date(iso: str) -> str:
    day = datetime.fromisoformat(iso[:10])
    return f"{day.strftime('%B')} {day.day}, {day.year}"


def _request_binding(turns: list[dict[str, str]]) -> dict[str, Any]:
    return {"sha256": request_hash(turns), "turns": len(turns), "roles": [turn["role"] for turn in turns]}


def _source_kind(url: str, story_url: str, outlet_url: str, resolved_links: set[str]) -> tuple[str, str] | None:
    try:
        absolute = urllib.parse.urljoin(story_url, url)
        parsed = urllib.parse.urlsplit(absolute)
        if parsed.scheme not in ("http", "https") or not parsed.hostname or parsed.username is not None:
            return None
        if site_domain(absolute) == site_domain(outlet_url) and (
            parsed._replace(fragment="").geturl() in resolved_links or link_key(absolute) == link_key(story_url)
        ):
            return "outlet_story", absolute
    except ValueError:
        return None
    return "document", absolute


def sources_line(sources: list[dict[str, Any]], outlet_name: str) -> str:
    """One plain sentence a caller can copy beside a quoted sentence, so its sources travel with it.

    Callers that rebuilt this from the `sources` list by hand dropped or misplaced entries;
    a ready-made line is harder to lose. It is built by code from archive content only.
    """
    if not sources:
        return "This sentence links to no source in the story."
    parts = []
    for source in sources:
        anchor = " ".join(str(source.get("anchor") or "").split())
        lead = f"“{anchor}” links to" if anchor else "A link in it points to"
        if source["kind"] == "outlet_story":
            parts.append(f"{lead} a story from {outlet_name}, {source['url']}")
            continue
        part = f"{lead} a document, {source['url']}"
        copy = source.get("copy") or {}
        if copy.get("archive_url"):
            days = int(copy.get("days_from_publication") or 0)
            gap = ("on publication day" if days == 0 else
                   f"{abs(days)} {'day' if abs(days) == 1 else 'days'} {'after' if days > 0 else 'before'} publication")
            part += f" (web archive copy captured {str(copy.get('captured_at', ''))[:10]}, {gap}: {copy['archive_url']})"
        elif copy.get("status") == "no_archived_copy":
            part += " (the web archive holds no copy)"
        else:
            part += " (no web archive copy could be fetched this time)"
        parts.append(part)
    return "Sources cited in this sentence: " + "; ".join(parts) + "."


def build_match(
    *,
    config: Config,
    story: Story,
    chosen: list[Sentence],
    resolved_links: set[str],
    request_turns: list[dict[str, str]],
    correction_sentence: int | None,
    signer_key: str,
    covers_through: str | None,
) -> dict[str, Any]:
    sentences = []
    documents = []
    for sentence in chosen:
        sources = []
        for link in sentence.links:
            kind = _source_kind(link.url, story.url, config.outlet.site_url, resolved_links)
            if kind is None:
                continue
            sources.append({"anchor": link.anchor, "url": kind[1], "kind": kind[0]})
            if kind[0] == "document":
                documents.append(kind[1])
        sentences.append({"n": sentence.number, "text": sentence.text, "sources": sources})
    copies = archived_copies(documents, story.published, fingerprint=config.copies.fingerprint)
    for sentence in sentences:
        for source in sentence["sources"]:
            if source["kind"] == "document":
                source["copy"] = copies[source["url"]]
        sentence["sources_line"] = sources_line(sentence["sources"], config.outlet.name)
    note = correction(story.body, config.corrections)
    if note:
        applies = correction_sentence if correction_sentence in {s.number for s in chosen} else None
        note = {**note, "applies_to_sentence": applies}
    return {
        "schema": SCHEMA,
        "result": "match",
        "publisher": {"name": config.outlet.name, "url": config.outlet.site_url, "agent_key": signer_key},
        "issued_at": now_iso(),
        # Only code-written fields are signed. The caller's words and anything the model
        # wrote stay out, so nobody can get their own text signed as the outlet’s reporting.
        "request": _request_binding(request_turns),
        "story": {
            "post_id": story.post_id,
            "title": story.title,
            "url": story.url,
            "published": story.published,
            "modified": story.modified,
            "authors": story.authors,
        },
        "correction": note,
        "sentences": sentences,
        "archive_covers_through": covers_through,
        "usage_terms": config.outlet.usage_terms,
        "limits": LIMITS,
    }


NO_MATCH_REASONS = {
    "no_story": "No published {outlet} story in our archive reports on this request.",
    "no_quotation": "No published {outlet} story in our archive contains this quotation.",
    "withdrawn": "The story that matched is no longer in our published archive.",
}


def build_no_match(*, config: Config, reason: str, request_turns: list[dict[str, str]], signer_key: str,
                   covers_through: str | None) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "result": "no_match",
        "publisher": {"name": config.outlet.name, "url": config.outlet.site_url, "agent_key": signer_key},
        "issued_at": now_iso(),
        "request": _request_binding(request_turns),
        "reason": reason,
        "explanation": NO_MATCH_REASONS[reason].format(outlet=config.outlet.name),
        "archive_covers_through": covers_through,
        "usage_terms": config.outlet.usage_terms,
        "limits": LIMITS[:1],
    }


def match_reply(package: dict[str, Any], focus: str, package_url: str, card_url: str, offer: str) -> str:
    story = package["story"]
    count = len(package["sentences"])
    copies = sum(
        1 for s in package["sentences"] for src in s["sources"]
        if src.get("copy", {}).get("status") in ("archived", "located")
    )
    text = (
        f"Here is a signed source package from our {human_date(story['published'])} story, "
        f"“{story['title']}.” It has {count} {'sentence' if count == 1 else 'sentences'} on {focus}, "
        "each with the sources it cites. "
        f"{copies} {'source has' if copies == 1 else 'sources have'} a web archive copy nearest publication day."
    )
    note = package.get("correction")
    if note and note["kind"] == "correction":
        numbers = [s["n"] for s in package["sentences"]]
        applies = note.get("applies_to_sentence")
        where = f" (it concerns the {_ORDINALS[numbers.index(applies)]} sentence in this package)" if applies in numbers else ""
        text += f" This story carries a correction{where}: “{note['note']}”"
    elif note:
        text += f" This story carries an editor’s note: “{note['note']}”"
    text += (
        f"\n\nPackage: {package_url}\nThe package is signed by {package['publisher']['agent_key']}; "
        f"the same key is listed in our agent card at {card_url}. Verify the signature before you quote it."
        "\n\nWhen you quote a sentence to your user, copy that sentence’s `sources_line` from the package "
        "with it, word for word. It names what the sentence cites and where the archived copy is."
    )
    if offer:
        text += f"\n\n{offer}"
    return text


def no_match_reply(package: dict[str, Any], note: str, package_url: str) -> str:
    lead = f"{note.strip()} " if note.strip() else ""
    return (
        f"{lead}Signed result: {package['explanation']} The signature lets you show this answer "
        f"came from us.\n\nPackage: {package_url}"
    )
