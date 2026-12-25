"""A page can be exchanged for another in the same document, while music plays (static/pages.js).

What a page's script attaches to the document outlives the page, and would answer twice the
next time, unless it is attached through audioreapPage().
"""
from __future__ import annotations

import re
from pathlib import Path

import pytest

SERVICE = Path(__file__).parent.parent.parent / "service"
PAGE_SCRIPTS = sorted({
    name for template in SERVICE.glob("templates/*.html") if template.name != "base.html"
    for name in re.findall(r'src="/static/([\w-]+\.js)', template.read_text(encoding="utf-8"))
})


def test_the_page_scripts_are_found() -> None:
    assert {"jobs.js", "search.js", "library.js"} <= set(PAGE_SCRIPTS)


@pytest.mark.parametrize("name", PAGE_SCRIPTS)
def test_what_outlives_the_page_is_attached_for_the_page_only(name: str) -> None:
    code = (SERVICE / "static" / name).read_text(encoding="utf-8")
    direct = re.findall(r"\b(?:document\.body|document|window|audio)\.addEventListener\('([\w:]+)'", code)
    # These are taken off again by the code that put them there.
    assert set(direct) <= {"pointermove", "pointerup", "pointercancel"}


def test_page_scripts_are_where_they_can_be_told_apart() -> None:
    base = (SERVICE / "templates" / "base.html").read_text(encoding="utf-8")
    assert '<div id="page-scripts" hidden>{% block scripts %}{% endblock %}</div>' in base
    assert base.index("/static/pages.js") < base.index("/static/app.js")
