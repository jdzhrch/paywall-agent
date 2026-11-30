"""Split a story's raw HTML into sentences and attach each link to its sentence.

The package promises that every sentence is the outlet's own words, copied exactly,
and that each source belongs to the sentence whose text carries the link. Both
come from here, so the split works on the raw paragraphs, never on model output.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

ABBREVIATIONS = {
    "St", "Ave", "Blvd", "Dr", "Mr", "Mrs", "Ms", "Jr", "Sr", "No", "Prop", "Inc", "Co",
    "Corp", "Ltd", "vs", "Gov", "Sen", "Rep", "Supt", "Lt", "Sgt", "Capt", "Det", "Ofc",
    "Jan", "Feb", "Mar", "Apr", "Aug", "Sept", "Sep", "Oct", "Nov", "Dec", "Calif",
    "approx", "est", "Mt", "Ft", "e.g", "i.e", "a.m", "p.m", "etc",
}
_BOUNDARY = re.compile(r"[.!?][\"”’)\]]*\s+(?=[\"“‘(\[$]?[A-Z0-9])")
_DOTTED = re.compile(r"(?:[A-Za-z]\.)+[A-Za-z]?$")
# A single capital before a full stop is usually an initial ("John F. Kennedy"), but not
# after these words ("passed Proposition C. The board voted").
_LETTER_NAMES = {"Proposition", "Prop", "Measure", "Question", "Plan", "Phase", "Option", "Section"}

_VOID_TAGS = {
    "area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param",
    "source", "track", "wbr",
}
_PARAGRAPH_BREAKS = set(
    "address article aside blockquote details dialog div dl dt dd fieldset figcaption figure footer "
    "form h1 h2 h3 h4 h5 h6 header hgroup hr li main menu nav ol p pre search section table ul".split()
)
_IMPLIED_ENDS = {
    "li": ({"li"}, {"menu", "ol", "ul"}),
    "dt": ({"dt", "dd"}, {"dl"}),
    "dd": ({"dt", "dd"}, {"dl"}),
    "td": ({"td", "th"}, {"tr", "table"}),
    "th": ({"td", "th"}, {"tr", "table"}),
    "tr": ({"tr"}, {"table"}),
}
_TEXT_AFTER = re.compile(r"\s*[^<\s]")
_QUOTE_PUNCTUATION = str.maketrans({"‘": "'", "’": "'", "“": '"', "”": '"',
                                   "\u2013": "--", "\u2014": "--", "…": "..."})
_QUOTE_SEPARATORS = re.compile(r"--+|\.{3}")
_SPACED_HYPHEN = re.compile(r"(?<=\s)-(?=\s)")


def normalize_quotation(text: str) -> str:
    text = text.translate(_QUOTE_PUNCTUATION).casefold()
    text = _SPACED_HYPHEN.sub("--", text)
    text = _QUOTE_SEPARATORS.sub(lambda match: f" {match[0]} ", text)
    return " ".join(text.split())


def quotation_pattern(normalized: str) -> re.Pattern[str]:
    """Match a normalized quotation without cutting through a word or number."""
    first, last = normalized[:1], normalized[-1:]
    start = r"(?<![^\W_])(?<![^\W_]-)" if first.isalnum() else ""
    end = r"(?![^\W_])(?!-[^\W_])" if last.isalnum() else ""
    if first.isdecimal():
        start += r"(?<!\d[.,])"
    if last.isdecimal():
        end += r"(?![.,]\d)"
    return re.compile(start + re.escape(normalized) + end)


class _StripClasses(HTMLParser):
    """Find matched element spans and leave all other source HTML intact."""

    def __init__(self, source: str, classes: set[str]) -> None:
        super().__init__()
        self.source = source
        self.classes = classes
        self.line_offsets = [0, *(i + 1 for i, c in enumerate(source) if c == "\n")]
        self.open_tags: list[str] = []
        self.removals: list[tuple[int, int, str]] = []
        self.removing: tuple[int, int] | None = None  # tag stack index and source offset

    def _offset(self) -> int:
        line, column = self.getpos()
        return self.line_offsets[line - 1] + column

    def _find_open(self, tags: set[str], boundaries: set[str] | None = None) -> int | None:
        for index in range(len(self.open_tags) - 1, -1, -1):
            tag = self.open_tags[index]
            if boundaries and tag in boundaries:
                break
            if tag in tags:
                return index
        return None

    def _close(self, index: int, offset: int, closing_end: int | None = None) -> None:
        if self.removing is not None:
            root, start = self.removing
            if root >= index:
                end = closing_end if root == index and closing_end is not None else offset
                self.removals.append((start, end, self.open_tags[root]))
                self.removing = None
        del self.open_tags[index:]

    def _start(self, tag: str, attrs: list[tuple[str, str | None]], *, empty: bool) -> None:
        offset = self._offset()
        if tag in _PARAGRAPH_BREAKS:
            index = self._find_open({"p"}, {"button", "table", "template"})
            if index is not None:
                self._close(index, offset)
        if tag in _IMPLIED_ENDS:
            tags, boundaries = _IMPLIED_ENDS[tag]
            index = self._find_open(tags, boundaries)
            if index is not None:
                self._close(index, offset)

        matches = any(key == "class" and self.classes.intersection((value or "").split())
                      for key, value in attrs)
        if matches and self.removing is None:
            if empty:
                self.removals.append((offset, offset + len(self.get_starttag_text()), tag))
            else:
                self.removing = (len(self.open_tags), offset)
        if not empty:
            self.open_tags.append(tag)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._start(tag, attrs, empty=tag in _VOID_TAGS)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        foreign = {"svg", "math"}
        # In HTML a slash only closes a void element or an element in foreign content.
        empty = tag in _VOID_TAGS or tag in foreign or self._find_open(foreign, {"foreignobject"}) is not None
        self._start(tag, attrs, empty=empty)

    def handle_endtag(self, tag: str) -> None:
        index = self._find_open({tag})
        if index is not None:
            offset = self._offset()
            self._close(index, offset, self.source.index(">", offset) + 1)


def strip_html_classes(source: str, classes: set[str]) -> tuple[str, bool]:
    """Return the cleaned HTML and whether an unclosed block consumed the tail."""
    if not classes:
        return source, False
    parser = _StripClasses(source, classes)
    parser.feed(source)
    parser.close()
    truncated = parser.removing is not None
    if parser.removing is not None:
        # With no end boundary, the remaining content still belongs to the matched element.
        root, start = parser.removing
        parser.removals.append((start, len(source), parser.open_tags[root]))
    parts = []
    cursor = 0
    for start, end, tag in parser.removals:
        before = source[cursor:start]
        parts.append(before)
        stripped_before = before.rstrip()
        if (tag in _PARAGRAPH_BREAKS and stripped_before and not stripped_before.endswith(">")
                and _TEXT_AFTER.match(source, end)):
            # Adjacent bare text still needs the block boundary the removed element created.
            parts.append("<div></div>")
        cursor = end
    parts.append(source[cursor:])
    return "".join(parts), truncated


@dataclass
class Link:
    url: str
    anchor: str
    start: int
    end: int


@dataclass
class Sentence:
    number: int
    text: str
    links: list[Link] = field(default_factory=list)


class _Body(HTMLParser):
    """Read visible blocks and preserve offsets for their anchors."""

    _blocks = {
        "article", "aside", "blockquote", "dd", "div", "dl", "dt", "footer", "h1", "h2",
        "h3", "h4", "h5", "h6", "header", "li", "main", "ol", "p", "pre", "section",
        "table", "td", "th", "tr", "ul",
    }
    _hidden_tags = {"script", "style", "template", "figure", "noscript"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[tuple[str, list[Link]]] = []
        self.text = ""
        self.links: list[Link] = []
        self._open: tuple[str, int] | None = None
        self._hidden: list[str] = []

    def _append(self, data: str) -> None:
        data = re.sub(r"\s+", " ", data)
        if self.text.endswith(" ") or not self.text:
            data = data.lstrip(" ")
        self.text += data

    def _anchor(self) -> None:
        if self._open:
            url, start = self._open
            end = len(self.text.rstrip())
            while start < end and self.text[start] == " ":
                start += 1
            if url and end > start:
                self.links.append(Link(url, self.text[start:end], start, end))

    def _flush(self) -> None:
        self._anchor()
        if self.text.strip():
            self.blocks.append((self.text.rstrip(), self.links))
        if self._open:
            self._open = (self._open[0], 0)
        self.text, self.links = "", []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        chart_label = tag == "p" and any(c.startswith("g-") for c in (attributes.get("class") or "").split())
        if tag in self._hidden_tags or chart_label:
            self._hidden.append(tag)
        elif self._hidden:
            return
        elif tag in self._blocks or tag == "hr":
            self._flush()
        elif tag == "br":
            self._append(" ")
        elif tag == "a":
            self._anchor()
            self._open = ((attributes.get("href") or "").strip(), len(self.text))

    def handle_endtag(self, tag: str) -> None:
        if self._hidden:
            if tag == self._hidden[-1]:
                self._hidden.pop()
            return
        if tag in self._blocks:
            self._flush()
        elif tag == "a":
            self._anchor()
            self._open = None

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self._append(data)

    def close(self) -> None:
        super().close()
        self._flush()


def _body(raw_html: str) -> list[tuple[str, list[Link]]]:
    parser = _Body()
    parser.feed(raw_html)
    parser.close()
    return parser.blocks


def extract_body(raw_html: str) -> tuple[str, list[Link]]:
    blocks = _body(raw_html)
    return "\n".join(text for text, _ in blocks), [link for _, links in blocks for link in links]


def split_sentences(text: str) -> list[tuple[int, int]]:
    spans: list[tuple[int, int]] = []
    start = 0
    for match in _BOUNDARY.finditer(text):
        before = text[start : match.start() + 1]
        word = re.search(r"([A-Za-z.]+)\.$", before)
        token = word.group(1) if word else ""
        previous = re.search(r"([A-Za-z]+)\.?\s+[A-Za-z]\.$", before)
        named_letter = len(token) == 1 and previous is not None and previous.group(1) in _LETTER_NAMES
        if not named_letter and (token in ABBREVIATIONS or len(token) == 1 or _DOTTED.fullmatch(token + ".")):
            continue
        end = match.start() + len(match.group(0).rstrip())
        spans.append((start, end))
        start = match.end()
    if start < len(text.rstrip()):
        spans.append((start, len(text.rstrip())))
    return spans


def story_sentences(raw_html: str) -> list[Sentence]:
    sentences: list[Sentence] = []
    for text, anchors in _body(raw_html):
        for start, end in split_sentences(text):
            body = text[start:end]
            if not body:
                continue
            links = [
                Link(link.url, text[max(start, link.start):min(end, link.end)],
                     max(start, link.start) - start, min(end, link.end) - start)
                for link in anchors if link.start < end and link.end > start
            ]
            sentences.append(Sentence(number=len(sentences) + 1, text=body, links=links))
    return sentences


def sentences_for_quotation(sentences: list[Sentence], quotation: str) -> list[Sentence]:
    needle = normalize_quotation(quotation)
    if not needle:
        return []
    parts = [normalize_quotation(sentence.text) for sentence in sentences]
    match = quotation_pattern(needle).search(" ".join(parts))
    if match is None:
        return []
    start, end = match.span()
    selected = []
    offset = 0
    for sentence, part in zip(sentences, parts):
        if offset >= end:
            break
        if offset + len(part) > start:
            selected.append(sentence)
        offset += len(part) + 1
    return selected
