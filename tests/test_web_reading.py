"""Geometry and fallbacks that do not need the database."""

from unittest.mock import Mock
from uuid import uuid4

import pytest
from sqlalchemy.orm import Session

from booksync.web.reading import ink_color, ink_preview, library_reading_data


def test_empty_library_reading_data_does_not_query():
    session = Mock(spec=Session)
    assert library_reading_data(session, uuid4(), uuid4(), []) == {}
    session.execute.assert_not_called()


@pytest.mark.parametrize(
    "stroke",
    [
        [],
        [0],
        [0, 0, 1],
        [0, "bad"],
        [0, None],
        [0, True],
        [0, {}],
        [0, []],
        [0, float("nan")],
        [0, float("inf")],
        [0, 10**400],
        [0, -1],
        None,
        42,
        "00",
        {"x": 0, "y": 0},
    ],
)
def test_ink_preview_skips_bad_strokes_and_keeps_valid_ones(stroke):
    preview = ink_preview({"strokes": [[0, 0], stroke, [10000, 10000]]})
    assert [stroke["dot"] for stroke in preview["strokes"]] == [
        (40.0, 0.0),
        (280.0, 240.0),
    ]


@pytest.mark.parametrize("strokes", [None, 42, "bad", {"points": [0, 0]}])
def test_ink_preview_ignores_malformed_stroke_collections(strokes):
    assert ink_preview({"strokes": strokes})["strokes"] == []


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
