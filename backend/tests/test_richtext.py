"""Event descriptions keep a small allowlist of HTML; nothing that runs (ADR 0002)."""

import pytest

from app.events.richtext import sanitize_description

EVENT = 7


def clean(html: str) -> str:
    return sanitize_description(html, EVENT)


def test_allowed_formatting_is_kept():
    html = "<h2>Day 1</h2><p><strong>Doors</strong> at <em>7 pm</em><br></p><ul><li>A</li></ul>"
    assert clean(html) == html


@pytest.mark.parametrize(
    ("html", "expected"),
    [
        ("<script>alert(1)</script>ok", "alert(1)ok"),  # tag gone, its text kept as text
        ('<p onclick="steal()">hi</p>', "<p>hi</p>"),  # every attribute dropped
        ('<a href="javascript:steal()">x</a>', "x"),  # links are not allowed at all
        ('<iframe src="https://evil.example"></iframe>', ""),
        ("<p>1 &lt; 2 &amp; <b>3</b></p>", "<p>1 &lt; 2 &amp; <b>3</b></p>"),  # text stays escaped
    ],
)
def test_anything_that_could_run_is_removed(html, expected):
    assert clean(html) == expected


def test_images_must_be_this_events_own_uploads():
    own = f'<img src="/api/v1/events/{EVENT}/images/3" alt="Stage" onerror="steal()">'
    assert clean(own) == f'<img src="/api/v1/events/{EVENT}/images/3" alt="Stage">'
    for src in (
        "https://evil.example/x.png",
        "javascript:steal()",
        f"/api/v1/events/{EVENT + 1}/images/3",  # another event's image
        f"/api/v1/events/{EVENT}/images/3?x=1",
    ):
        assert clean(f'<img src="{src}">') == ""


def test_unclosed_tags_are_closed():
    assert clean("<ul><li>A") == "<ul><li>A</li></ul>"
