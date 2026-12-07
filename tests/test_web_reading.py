"""Geometry and fallbacks that do not need the database."""

import pytest

from booksync.web.reading import ink_color, ink_preview


def test_ink_preview_uniformly_scales_and_centers_landscape_page():
    preview = ink_preview(
        {
            "layout": {"aspect_ratio": 2},
            "strokes": [[0, 0, 10000, 10000], [5000, 5000]],
            "width": 0.25,
            "opacity": 1,
            "color": "#f0d25a",
        }
    )
    assert preview["strokes"][0]["points"] == "0.0,40.0 320.0,200.0"
    assert preview["strokes"][1]["dot"] == (160.0, 120.0)
    assert preview["width"] == 80
    assert preview["radius"] == 40
    assert preview["opacity"] == 1
    assert preview["color"] == "#f0d25a"


@pytest.mark.parametrize(
    "layout",
    [
        None,
        {},
        [],
        "odd",
        {"aspect_ratio": None},
        {"aspect_ratio": True},
        {"aspect_ratio": "0.5"},
        {"aspect_ratio": 0},
        {"aspect_ratio": -2},
        {"aspect_ratio": 0.1},
        {"aspect_ratio": 10},
        {"aspect_ratio": 10**400},
        {"aspect_ratio": float("nan")},
        {"aspect_ratio": float("inf")},
    ],
)
def test_ink_preview_missing_or_odd_layout_falls_back_to_square(layout):
    preview = ink_preview({"layout": layout, "strokes": [[0, 0, 10000, 10000]]})
    assert preview["strokes"][0]["points"] == "40.0,0.0 280.0,240.0"
    assert preview["width"] == 7.2
    assert preview["opacity"] == 0.35


@pytest.mark.parametrize(
    "color", [None, "url(https://bad.invalid/a)", '"><script>', "var(--x)"]
)
def test_ink_color_rejects_external_paint_or_markup(color):
    assert ink_color(color) == "yellow"


@pytest.mark.parametrize(
    "color", ["yellow", "purple", "#fff", "#f0d25a", "#abcd", "#12345678"]
)
def test_ink_color_supports_named_and_legacy_hex_colors(color):
    assert ink_color(color) == color
