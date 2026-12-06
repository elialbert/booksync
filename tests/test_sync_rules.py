from uuid import uuid4

import pytest

from booksync.errors import ApiError
from booksync.sync.cursors import Cursor, decode_cursor, encode_cursor, validate_cursor
from booksync.sync.locators import validate_locator
from booksync.sync.rules import combine_statuses, field_is_concurrent, position_status


def test_position_decisions_do_not_use_clocks():
    first, second = uuid4(), uuid4()
    assert position_status(None, None, 0, first) == "applied"
    assert position_status(4, second, 4, first) == "applied"
    assert position_status(4, first, 0, first) == "applied"
    assert position_status(4, second, 0, first) == "conflict"
    assert position_status(4, second, 5, first) == "conflict"
    assert position_status(4, first, 4, first, deleted=True) == "gone"


def test_shared_field_provenance_and_status_precedence():
    device = uuid4()
    assert not field_is_concurrent(None, 0, device)
    assert not field_is_concurrent({"rev": 10, "device": str(device)}, 0, device)
    assert not field_is_concurrent({"rev": 10, "device": str(uuid4())}, 10, device)
    assert field_is_concurrent({"rev": 10, "device": str(uuid4())}, 9, device)
    assert combine_statuses([]) == "applied"
    assert combine_statuses(["applied", "merged"]) == "merged"
    assert combine_statuses(["conflict", "merged"]) == "conflict"
    assert combine_statuses(["gone", "conflict", "applied"]) == "gone"


@pytest.mark.parametrize("kind", ["s", "i"])
def test_cursors(kind):
    cursor = decode_cursor(encode_cursor(kind, "epoch", 50))
    assert cursor == Cursor(kind, "epoch", 50)
    validate_cursor(cursor, "epoch", 50, 50)
    for epoch, head, minimum, reason in [
        ("new", 50, 0, "epoch_changed"),
        ("epoch", 49, 0, "epoch_changed"),
    ]:
        with pytest.raises(ApiError) as caught:
            validate_cursor(cursor, epoch, head, minimum)
        assert caught.value.reason == reason
    if kind == "s":
        validate_cursor(cursor, "epoch", 60, 60)
    else:
        with pytest.raises(ApiError) as caught:
            validate_cursor(cursor, "epoch", 60, 60)
        assert caught.value.reason == "pruned"


@pytest.mark.parametrize("raw", ["", "invalid", "*", "é", "aTpleDoxLjA", "aTpleDotMQ"])
def test_bad_cursor(raw):
    with pytest.raises(ApiError) as caught:
        decode_cursor(raw)
    assert caught.value.status == 400


@pytest.mark.parametrize(
    "locator",
    [
        None,
        [],
        {},
        {"href": ""},
        {"href": "/chapter.xhtml"},
        {"href": "https://example.org/book"},
        {"href": "https://[invalid"},
        {"href": "../book"},
        {"href": "%2froot"},
        {"href": "a/../b"},
        {"href": "a\\b"},
        {"href": "a", "type": None},
        {"href": "a", "locations": []},
        {"href": "a", "locations": {"progression": True}},
        {"href": "a", "locations": {"totalProgression": float("nan")}},
        {"href": "a", "locations": {"progression": 1.01}},
        {"href": "a", "locations": {"position": 1.0}},
        {"href": "a", "locations": {"position": 0}},
        {"href": "a", "text": {"before": "é" * 2049}},
        {"href": "a", "text": {"highlight": 2}},
        {"href": "a", "text": None},
        {"href": "a", "extra": "x" * 16384},
    ],
)
def test_invalid_locators(locator):
    with pytest.raises(ApiError) as caught:
        validate_locator(locator)
    assert caught.value.status == 422 and caught.value.code == "invalid_locator"


def test_valid_locator_keeps_extras_and_type_is_optional():
    locator = {
        "href": "OEBPS/chapter.xhtml",
        "locations": {
            "progression": 0,
            "totalProgression": 1,
            "position": 1,
            "partialCfi": "/4/2",
        },
        "text": {"before": "é" * 2048},
        "extra": {"client": 1},
    }
    assert validate_locator(locator) == 1
    assert locator["extra"] == {"client": 1}
    assert validate_locator({"href": "a"}) is None
