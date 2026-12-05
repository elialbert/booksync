import base64

import pytest
from pydantic import BaseModel

from booksync.api.pagination import Page, decode_page_token, encode_page_token
from booksync.errors import ApiError


@pytest.mark.parametrize(
    "value",
    [{}, {"id": "a1", "rev": 42}, {"title": "本 📚", "nested": [None, {"a": 1}]}],
)
def test_page_token_round_trip(value: dict) -> None:
    token = encode_page_token(value)
    assert decode_page_token(token) == value
    assert decode_page_token(token + "=" * (-len(token) % 4)) == value
    assert "+" not in token and "/" not in token


@pytest.mark.parametrize(
    "payload", [b"[]", b"null", b"1", b"{bad", b"\xff", b'{"n":NaN}']
)
def test_bad_token_payload(payload: bytes) -> None:
    with pytest.raises(ApiError) as exc:
        decode_page_token(base64.urlsafe_b64encode(payload).decode())
    assert exc.value.status == 400
    assert exc.value.code == "bad_request"


@pytest.mark.parametrize("token", ["", "a", "a!", "e30\n", "e30==extra", "/w==", "é"])
def test_bad_token_encoding(token: str) -> None:
    with pytest.raises(ApiError):
        decode_page_token(token)


def test_typed_page() -> None:
    class Item(BaseModel):
        id: int

    page = Page[Item].model_validate({"items": [{"id": 1}]})
    assert isinstance(page.items[0], Item)
    assert page.model_dump() == {"items": [{"id": 1}], "next_page_token": None}
    page.next_page_token = encode_page_token({"id": 1})
    assert page.model_dump()["next_page_token"] == page.next_page_token
