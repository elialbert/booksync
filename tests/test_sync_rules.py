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


@pytest.mark.parametrize(
    "server,incoming,expected",
    [
        (None, None, None),
        (None, "", None),
        ("", None, ""),
        (None, "new", "new"),
        ("old", None, "old"),
        ("", "new", "new"),
        ("old", "", "old"),
        ("same", "same", "same"),
        ("long text", "text", "long text"),
        ("text", "long text", "long text"),
        ("old", "new", "old\n\nnew"),
    ],
)
def test_merge_note_edges(server, incoming, expected):
    from booksync.sync.rules import merge_note

    assert merge_note(server, incoming) == expected


@pytest.mark.parametrize(
    "same_device,base,expected",
    [
        (False, 0, "conflict"),
        (True, 0, "applied"),
        (False, 5, "applied"),
    ],
)
def test_scalar_field_rule(same_device, base, expected):
    from booksync.sync.rules import merge_fields

    device = uuid4()
    meta = {"color": {"rev": 5, "device": str(device if same_device else uuid4())}}
    accepted, conflicts, status = merge_fields(
        {"color": "pink"}, {"color": "green"}, meta, base, device
    )
    assert status == expected
    assert accepted == ({"color": "green"} if expected == "applied" else {})
    assert bool(conflicts) == (expected == "conflict")


def test_field_rules_missing_meta_equal_values_union_and_partial_apply():
    from booksync.sync.rules import merge_fields

    device = uuid4()
    meta = {
        key: {"rev": 5, "device": str(uuid4())} for key in ("title", "note", "tags")
    }
    accepted, conflicts, status = merge_fields(
        {"title": "server", "note": "one", "tags": ["a"]},
        {"title": "incoming", "note": "two", "tags": ["b"], "language": "en"},
        meta,
        0,
        device,
        note=True,
        tags=True,
    )
    assert accepted == {"note": "one\n\ntwo", "tags": ["a", "b"], "language": "en"}
    assert conflicts == [{"field": "title", "server": "server", "yours": "incoming"}]
    assert status == "conflict"
    assert (
        merge_fields({"title": "same"}, {"title": "same"}, meta, 0, device)[2]
        == "applied"
    )


@pytest.mark.parametrize(
    "exists,base,deleted,deleting,expected",
    [
        (False, 0, False, False, "applied"),
        (False, 1, False, False, "gone"),
        (True, 0, False, False, "applied"),
        (True, 1, False, False, "applied"),
        (True, 0, True, False, "gone"),
        (True, 1, False, True, "applied"),
        (True, 0, True, True, "applied"),
        (False, 0, False, True, "applied"),
        (False, 1, False, True, "applied"),
    ],
)
def test_annotation_lifecycle_rules(exists, base, deleted, deleting, expected):
    from booksync.sync.rules import annotation_status

    assert (
        annotation_status(exists, base, deleted=deleted, deleting=deleting) == expected
    )


def test_tag_union_and_missing_book_state_defaults():
    from booksync.sync.rules import merge_fields

    device = uuid4()
    accepted, conflicts, status = merge_fields(
        {"tags": ["a", "c"]},
        {"tags": ["b", "a"]},
        {"tags": {"rev": 3, "device": str(uuid4())}},
        0,
        device,
        tags=True,
    )
    assert accepted == {"tags": ["a", "b", "c"]} and not conflicts
    assert status == "merged"
    assert merge_fields({"favorite": False}, {"favorite": True}, {}, 0, device) == (
        {"favorite": True},
        [],
        "applied",
    )
