"""Regression guards for the shared web/desktop UI stylesheet."""

from __future__ import annotations

import importlib.resources
import re


def _stylesheet() -> str:
    css = importlib.resources.files("freeproxy") / "static" / "ui" / "app.css"
    return re.sub(r"/\*.*?\*/", "", css.read_text(encoding="utf-8"), flags=re.S)


def test_brand_focus_outline_stays_inside_clipping_sidebar() -> None:
    css = _stylesheet()
    outline = re.search(r"^:focus-visible\s*\{([^}]+)}", css, re.M)
    brand = re.search(r"^\.brand:focus-visible\s*\{([^}]+)}", css, re.M)
    assert outline is not None
    assert brand is not None
    width = re.search(r"outline:\s*(\d+)px\s+solid\s+var\(--accent\);", outline[1])
    offset = re.search(r"outline-offset:\s*(-\d+)px;", brand[1])
    assert width is not None
    assert offset is not None
    assert int(width[1]) <= -int(offset[1])


def test_reduced_motion_stops_animations_and_transitions() -> None:
    css = _stylesheet()
    reduced_motion = re.search(
        r"@media\s*\(prefers-reduced-motion:\s*reduce\)\s*\{\s*"
        r"\*,\s*\*::before,\s*\*::after\s*\{([^}]+)}",
        css,
    )
    assert reduced_motion is not None
    for property_, value in (
        ("animation", "none"),
        ("transition", "none"),
        ("scroll-behavior", "auto"),
    ):
        assert re.search(rf"{property_}:\s*{value}\s+!important;", reduced_motion[1])
