"""Allow a small, safe subset of HTML for event descriptions."""

import re
from html import escape
from html.parser import HTMLParser

_ALLOWED = {
    "p", "div", "br", "strong", "b", "em", "i", "u", "ul", "ol", "li",
    "h2", "h3", "blockquote", "img",
}  # fmt: skip
_VOID = {"br", "img"}


class _DescriptionParser(HTMLParser):
    def __init__(self, event_id: int):
        super().__init__(convert_charrefs=True)
        self.event_id = event_id
        self.parts: list[str] = []
        self.stack: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in _ALLOWED:
            return
        safe_attrs: list[str] = []
        values = dict(attrs)
        if tag == "img":
            src = values.get("src") or ""
            if not re.fullmatch(rf"/api/v1/events/{self.event_id}/images/[1-9][0-9]*", src):
                return
            safe_attrs.append(f'src="{escape(src, quote=True)}"')
            if values.get("alt"):
                safe_attrs.append(f'alt="{escape(values["alt"] or "", quote=True)}"')
        attr_text = " " + " ".join(safe_attrs) if safe_attrs else ""
        self.parts.append(f"<{tag}{attr_text}>")
        if tag not in _VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag: str) -> None:
        if tag not in self.stack:
            return
        while self.stack:
            opened = self.stack.pop()
            self.parts.append(f"</{opened}>")
            if opened == tag:
                break

    def handle_data(self, data: str) -> None:
        self.parts.append(escape(data))


def sanitize_description(value: str, event_id: int) -> str:
    parser = _DescriptionParser(event_id)
    parser.feed(value)
    parser.close()
    while parser.stack:
        parser.parts.append(f"</{parser.stack.pop()}>")
    return "".join(parser.parts)
