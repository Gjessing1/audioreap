"""Text has to be readable on every surface it is used on, in both themes: 4.5:1 (WCAG AA),
computed from the tokens at the top of app.css."""
import re
from pathlib import Path

import pytest

CSS = (Path(__file__).parents[2] / "service/static/app.css").read_text()
SURFACES = ("--bg", "--s1", "--s2", "--s3")
Colour = tuple[float, float, float, float]


def _tokens(start: str) -> dict[str, Colour]:
    block = CSS[CSS.index(start):]
    found: dict[str, Colour] = {}
    for name, value in re.findall(r"(--[\w-]+):\s*(#[0-9a-f]{6}|rgba\([^)]*\))", block[:block.index("}")]):
        if value.startswith("#"):
            found[name] = (*(int(value[i:i + 2], 16) for i in (1, 3, 5)), 1.0)
        else:
            found[name] = tuple(float(part) for part in value[5:-1].split(","))
    return found


THEMES = {
    "light": _tokens(":root {"),
    "dark": _tokens(':root[data-theme="dark"] {'),
    "dark (system)": _tokens(':root:not([data-theme="light"]) {'),
}


def _over(top: Colour, below: Colour) -> Colour:
    alpha = top[3]
    return (*(top[i] * alpha + below[i] * (1 - alpha) for i in range(3)), 1.0)


def _luminance(colour: Colour) -> float:
    parts = [c / 255 for c in colour[:3]]
    r, g, b = (c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in parts)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a: Colour, b: Colour) -> float:
    light, dark = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (light + 0.05) / (dark + 0.05)


@pytest.mark.parametrize("theme", THEMES)
def test_text_is_readable_on_every_surface(theme) -> None:
    tokens = THEMES[theme]
    pairs = [(text, surface, tokens[surface])
             for text in ("--t1", "--t2", "--t3", "--t4", "--primary", "--success", "--warn", "--danger")
             for surface in SURFACES]
    # Tinted boxes and the selected chip, over whatever they lie on.
    pairs += [(text, tint, _over(tokens[tint], tokens[surface]))
              for text, tint in (("--primary-fg", "--primary-dim"), ("--success", "--success-bg"),
                                 ("--warn", "--warn-bg"), ("--danger", "--danger-bg"), ("--t2", "--warn-bg"))
              for surface in ("--bg", "--s1", "--s2")]
    low = {f"{text} on {name}": round(_contrast(tokens[text], ground), 2)
           for text, name, ground in pairs if _contrast(tokens[text], ground) < 4.5}
    assert not low


@pytest.mark.parametrize("theme", THEMES)
def test_white_is_readable_on_filled_buttons(theme) -> None:
    white = (255, 255, 255, 1.0)
    for fill in ("--primary-fill", "--primary-h"):
        assert _contrast(white, THEMES[theme][fill]) >= 4.5


def test_both_ways_to_dark_are_the_same_dark() -> None:
    assert THEMES["dark"] == THEMES["dark (system)"]
