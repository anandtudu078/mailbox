"""Utilities for reducing email HTML to safe, compact plain text."""

import re
from html.parser import HTMLParser


class _EmailBodyParser(HTMLParser):
    """Collect visible HTML text while discarding scripts, styles, and tags."""

    _BLOCK_TAGS = {
        "address",
        "article",
        "blockquote",
        "br",
        "div",
        "footer",
        "h1",
        "h2",
        "h3",
        "h4",
        "h5",
        "h6",
        "header",
        "li",
        "p",
        "section",
        "td",
        "th",
        "tr",
    }
    _IGNORED_TAGS = {"script", "style"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.parts: list[str] = []
        self._suppressed_tags: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if self._suppressed_tags:
            if tag in self._IGNORED_TAGS:
                self._suppressed_tags.append(tag)
            return
        if tag in self._IGNORED_TAGS:
            self._suppressed_tags.append(tag)
        elif tag in self._BLOCK_TAGS:
            self.parts.append(" ")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not self._suppressed_tags and tag in self._BLOCK_TAGS:
            self.parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if self._suppressed_tags:
            if tag in self._suppressed_tags:
                self._suppressed_tags.pop()
            return
        if tag in self._BLOCK_TAGS:
            self.parts.append(" ")

    def handle_data(self, data: str) -> None:
        if not self._suppressed_tags:
            self.parts.append(data)


def sanitize_email_body(raw_body: str, max_chars: int = 6000) -> str:
    """Strip markup and tracking content, normalize whitespace, and cap length.

    HTML attributes (including image URLs commonly used for tracking pixels) are
    never included in the output. Text from script and style blocks is discarded.
    Truncation uses Python character boundaries and never exceeds ``max_chars``.
    """
    if max_chars <= 0 or not raw_body:
        return ""

    parser = _EmailBodyParser()
    parser.feed(raw_body)
    parser.close()
    text = " ".join(parser.parts)
    text = re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:max_chars].rstrip()