"""Verify an outlet’s signature and optionally compare its sources."""

from __future__ import annotations

import copy
import gzip
import hashlib
import html
import io
import json
import logging
import re
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from . import USER_AGENT
from .config import base_url, site_domain
from .files import write_private
from .signing import caller_text, check_envelope, public_from_did, request_hash
from .transcript import TURN_ROLES, Transcript, valid_turns

_INLINE = re.compile(r"</?(?:a|span|em|strong|i|b|u|sup|sub|abbr|cite|code|mark|small|time|font)\b[^>]*>", re.I)
_FIGURE = re.compile(r"\$?\d[\d,]*(?:\.\d+)?")


class _EvidenceRedirect(urllib.request.HTTPRedirectHandler):
    def __init__(self, allowed_domain: str | None) -> None:
        self.allowed_domain = allowed_domain

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if (self.allowed_domain and urllib.parse.urlsplit(newurl).scheme == "https"
                and site_domain(newurl) == self.allowed_domain):
            return super().redirect_request(req, fp, code, msg, headers, newurl)
        return None


def _get(url: str, token: str | None = None, limit: int = 16_000_000,
         *, evidence: bool = False) -> tuple[bytes, str]:
    parsed = urllib.parse.urlsplit(url)
    base_url(parsed._replace(query="", fragment="").geturl())
    headers = {"User-Agent": USER_AGENT}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    handlers = [_EvidenceRedirect(site_domain(url) if evidence and not token else None)]
    if parsed.scheme == "http":
        handlers.append(urllib.request.ProxyHandler({}))
    opener = urllib.request.build_opener(*handlers)
    with opener.open(urllib.request.Request(url, headers=headers), timeout=60) as response:
        body = response.read(limit + 1)
        if len(body) > limit:
            raise ValueError("response larger than the verifier accepts")
        return body, response.headers.get("Content-Type", "")


def normalize(text: str) -> str:
    text = unicodedata.normalize("NFKC", html.unescape(text))
    text = text.translate(str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', " ": " "}))
    text = re.sub(r"\s+", " ", text)
    return re.sub(r" ([,.;:!?)])", r"\1", text).strip()


def page_text(raw: bytes) -> str:
    page = raw.decode("utf-8", "replace")
    page = re.sub(r"<(script|style)\b.*?</\1>", " ", page, flags=re.S | re.I)
    page = _INLINE.sub("", page)  # inline tags join words; block tags separate them
    return normalize(re.sub(r"<[^>]+>", " ", page))


def copy_text(raw: bytes, content_type: str) -> str:
    if raw[:2] == b"\x1f\x8b":  # the web archive sometimes serves the stored gzip bytes
        try:
            raw = gzip.decompress(raw)
        except OSError:
            return ""
    if "pdf" in content_type or raw[:5] == b"%PDF-":
        try:
            from pypdf import PdfReader

            logging.getLogger("pypdf").setLevel(logging.ERROR)

            reader = PdfReader(io.BytesIO(raw))
            return normalize(" ".join(page.extract_text() or "" for page in reader.pages))
        except Exception:
            return ""
    return page_text(raw)


def figures_in(sentence: str) -> list[str]:
    found = []
    for raw in _FIGURE.findall(sentence):
        figure = raw.strip("$,.")
        if figure and figure not in found:
            found.append(figure)
    return found


def pin(agent_url: str, path: Path) -> dict[str, str]:
    base = base_url(agent_url)
    raw, _ = _get(f"{base}/.well-known/agent-card.json", limit=200_000)
    card = json.loads(raw)
    signing = card.get("signing") or {}
    if signing.get("alg") != "Ed25519":
        raise ValueError("The agent card must advertise Ed25519 signing.")
    key = signing.get("key")
    public_from_did(key)
    provider = base_url((card.get("provider") or {}).get("url") or "", allow_http=True)
    trust = {"base_url": base, "key": key, "site_domain": site_domain(provider)}
    write_private(path, json.dumps(trust, indent=2) + "\n")
    return trust


def load_trust(path: Path) -> dict[str, str]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ValueError("No pinned outlet. Run paywall-agent verify pin first.") from None


def verify(package_url: str, token: str | None, trust: dict[str, str],
           *, evidence: bool = False, question: list[str] | str | None = None,
           turns: list[dict[str, str]] | Transcript | None = None) -> dict[str, Any]:
    if question is not None:
        if turns is not None:
            raise ValueError("Use either --question or --turns-file.")
        texts = [question] if isinstance(question, str) else question
        turns = [{"role": "caller", "text": caller_text(text)} for text in texts]
    if turns is not None and not isinstance(turns, Transcript) and not valid_turns(turns):
        raise ValueError("Expected a JSON array of role/text objects with caller or outlet roles.")

    report: dict[str, Any] = {"package_id": None, "result": None, "card_key": trust["key"],
                              "request_sha256": None, "request_turns": None, "request_roles": None,
                              "signature_valid": False, "content_id_matches": False, "problems": [],
                              "sentences": [], "copies": {}, "figures": {"found": 0, "checked": 0},
                              "envelope": {}, "status": "FAILED"}
    if not package_url.startswith(trust["base_url"].rstrip("/") + "/packages/"):
        report["problems"].append("package does not come from the pinned outlet address")
        return report
    raw, _ = _get(package_url, token, limit=2_000_000)
    envelope = json.loads(raw)
    if not isinstance(envelope, dict):
        report["problems"].append("invalid package envelope")
        return report
    report["envelope"] = envelope
    id_ok, sig_ok = check_envelope(envelope, trust["key"])
    package = envelope.get("package") if isinstance(envelope.get("package"), dict) else {}
    request = package.get("request")
    if isinstance(request, dict) and isinstance(request.get("sha256"), str):
        report["request_sha256"] = request["sha256"]
        if type(request.get("turns")) is int and request["turns"] > 0:
            report["request_turns"] = request["turns"]
        roles = request.get("roles")
        if isinstance(roles, list) and len(roles) == report["request_turns"] and all(
            role in TURN_ROLES for role in roles
        ):
            report["request_roles"] = roles
    publisher = package.get("publisher")
    if not isinstance(publisher, dict) or publisher.get("agent_key") != trust["key"]:
        report["problems"].append("publisher key inside the package is not the pinned key")
    report.update(package_id=envelope.get("package_id"), result=package.get("result"),
                  signature_valid=sig_ok, content_id_matches=id_ok)
    if not (sig_ok and id_ok) or report["problems"]:
        return report
    result = package.get("result")
    if turns is None and result == "no_match":
        report["problems"].append("provide the signed conversation with --turns-file or --question to verify a no-match package")
        return report
    if turns is not None:
        count, roles, digest = report["request_turns"], report["request_roles"], report["request_sha256"]
        if question is not None and roles and "outlet" in roles:
            report["problems"].append("this package includes outlet replies. Use --turns-file with the conversation.")
            return report
        windows = turns.windows(count or 0) if isinstance(turns, Transcript) else (turns,)
        if not any([turn["role"] for turn in window] == roles and request_hash(window) == digest for window in windows):
            report["problems"].append("the supplied turns do not match the signed request")
            return report
    if result == "no_match":
        report["status"] = "VERIFIED"
        return report
    if result != "match":
        report["problems"].append("unknown package result")
        return report
    story_url = package["story"]["url"]
    parsed = urllib.parse.urlsplit(story_url)
    if (parsed.scheme not in ("http", "https") or parsed.username is not None
            or site_domain(story_url) != trust["site_domain"]):
        report["problems"].append("story address is outside the pinned site domain")
        return report
    if not evidence:
        report["status"] = "VERIFIED"
        return report
    try:
        live, _ = _get(story_url, limit=4_000_000, evidence=True)
        live_text = page_text(live)
    except Exception:
        live_text = None
    copy_texts: dict[str, str] = {}
    for sentence in package["sentences"]:
        match = None if live_text is None else normalize(sentence["text"]) in live_text
        entry = {"n": sentence["n"], "text": sentence["text"], "matches_published_story": match, "figures": []}
        for source in sentence["sources"]:
            info = source.get("copy") or {}
            if info.get("status") not in ("archived", "located"):
                continue
            url = info["archive_url"]
            if not url.startswith("https://web.archive.org/web/"):
                report["copies"][url] = False
                continue
            if url not in report["copies"]:
                try:
                    body, ctype = _get(url, evidence=True)
                    digest = hashlib.sha256(body).hexdigest()
                    # A located copy has no signed fingerprint; record the one taken here.
                    report["copies"][url] = digest == info["sha256"] if info.get("sha256") else True
                    report.setdefault("fingerprints_taken", {})[url] = digest
                    copy_texts[url] = copy_text(body, ctype or info.get("content_type", ""))
                except Exception:
                    report["copies"][url] = None
                    copy_texts[url] = ""
        cited = " ".join(copy_texts.get((s.get("copy") or {}).get("archive_url", ""), "") for s in sentence["sources"])
        if cited.strip():
            for figure in figures_in(sentence["text"]):
                hit = figure in cited or figure.replace(",", "") in cited
                entry["figures"].append((figure, hit))
                report["figures"]["checked"] += 1
                report["figures"]["found"] += int(hit)
        report["sentences"].append(entry)
    checks = [s["matches_published_story"] for s in report["sentences"]] + list(report["copies"].values())
    if any(c is False for c in checks):
        report["status"] = "FAILED"
    elif any(c is None for c in checks):
        report["status"] = "INCOMPLETE"
    else:
        report["status"] = "VERIFIED"
    return report


def tampered(envelope: dict[str, Any], key: str) -> tuple[bool, bool]:
    altered = copy.deepcopy(envelope)
    sentences = altered.get("package", {}).get("sentences") or []
    field, key_name = (sentences[0], "text") if sentences else (altered["package"]["request"], "sha256")
    value = field[key_name]
    index = next((i for i, c in enumerate(value) if c.isascii() and c.isalnum()), None)
    if index is None:
        field, key_name = altered["package"]["request"], "sha256"
        value, index = field[key_name], 0
    field[key_name] = value[:index] + ("1" if value[index] == "0" else "0") + value[index + 1:]
    return check_envelope(altered, key)


def _mark(ok: bool | None) -> str:
    return "✓" if ok else ("?" if ok is None else "✗")


def render(report: dict[str, Any]) -> str:
    received = report["envelope"].get("package")
    package = received if isinstance(received, dict) else {}
    publisher = package.get("publisher")
    name = publisher.get("name", "?") if isinstance(publisher, dict) else "?"
    lines = [f"Package {str(report['package_id'])[:32]}… from {name}"]
    lines.append(f"{_mark(report['signature_valid'])} signature valid under the pinned key ({report['card_key'][:24]}…)")
    lines.append(f"{_mark(report['content_id_matches'])} content fingerprint matches the package id")
    lines.append(f"request.sha256: {report['request_sha256'] or '(unavailable)'}")
    lines.append(f"request.turns: {report['request_turns'] or '(unavailable)'}")
    lines.append(f"request.roles: {', '.join(report['request_roles'] or []) or '(unavailable)'}")
    for problem in report["problems"]:
        lines.append(f"✗ {problem}")
    if package.get("result") != "match" or report["status"] == "FAILED" and not report["sentences"]:
        if package.get("result") == "no_match" and report["status"] == "VERIFIED":
            lines.append(f"result: no match: {package.get('explanation', '')}")
        lines.append(f"RESULT: {report['status']}")
        return "\n".join(lines)
    if report["sentences"]:
        matched = [s["matches_published_story"] for s in report["sentences"]]
        if any(m is None for m in matched):
            lines.append("? could not reach the published story to compare sentences")
        else:
            lines.append(f"{_mark(all(matched))} {sum(matched)}/{len(matched)} sentences match the published story word for word")
        copies = report["copies"]
        taken = len(report.get("fingerprints_taken", {}))
        signed = sum(1 for s in package["sentences"] for src in s["sources"] if (src.get("copy") or {}).get("sha256"))
        ok = sum(v is True for v in copies.values())
        if signed:
            lines.append(f"{_mark(all(v is True for v in copies.values()))} {ok}/{len(copies)} archived source copies match their signed fingerprints")
        else:
            lines.append(f"{_mark(all(v is True for v in copies.values()))} {ok}/{len(copies)} archived source copies retrieved; "
                         f"{taken} fingerprints taken here (the outlet signed where and when each was captured)")
        figs = report["figures"]
        if figs["checked"]:
            lines.append(f"• {figs['found']}/{figs['checked']} figures in the sentences also appear in the cited source copies")
    note = package.get("correction")
    if note:
        lines.append(f"! {note['kind'].replace('_', ' ')}: {note['note']}")
    lines.append(f"RESULT: {report['status']}" + ("  (quote only VERIFIED packages)" if report["status"] != "VERIFIED" else ""))
    story = package["story"]
    lines.append("")
    lines.append(f"Story: {story['title']} | published {story['published'][:10]} | by {', '.join(story.get('authors') or ['(byline not found)'])} | {story['url']}")
    for sentence in package["sentences"]:
        lines.append(f"[{sentence['n']}] {sentence['text']}")
        for source in sentence["sources"]:
            info = source.get("copy") or {}
            if info.get("status") in ("archived", "located"):
                lines.append(f"     source: {source['url']} | archived copy {info['captured_at'][:10]} "
                             f"({info['days_from_publication']:+d} days) {info['archive_url']}")
            elif source["kind"] == "outlet_story":
                lines.append(f"     source: outlet story {source['url']}")
            else:
                lines.append(f"     source: {source['url']} | {info.get('status', 'no copy')}")
    lines.append(f"Usage terms: {package['usage_terms']}")
    return "\n".join(lines)
