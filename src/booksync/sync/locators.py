"""Readium validation without normalizing or discarding opaque locator fields."""

import json
import math
import re
from urllib.parse import unquote, urlsplit

from booksync.errors import ApiError


def validate_locator(
    locator: object, *, require_progression: bool = False
) -> float | None:
    """Validate a locator and return its optional totalProgression."""

    def invalid() -> None:
        raise ApiError(
            422, "invalid_locator", "Invalid locator", "Invalid Readium locator"
        )

    if not isinstance(locator, dict):
        invalid()
    try:
        encoded = json.dumps(
            locator, ensure_ascii=False, allow_nan=False, separators=(",", ":")
        ).encode()
    except (ValueError, TypeError, UnicodeError):
        invalid()
    if len(encoded) > 16 * 1024:
        invalid()
    href = locator.get("href")
    if not isinstance(href, str) or not href or href.startswith(("/", "\\")):
        invalid()
    path = unquote(href)
    try:
        scheme = urlsplit(href).scheme
    except ValueError:
        invalid()
    if (
        scheme
        or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*:", path)
        or path.startswith(("/", "\\"))
        or "\\" in path
        or ".." in path.split("/")
        or any(ord(char) < 32 for char in path)
    ):
        invalid()
    if "type" in locator and not isinstance(locator["type"], str):
        invalid()
    locations = locator.get("locations", {})
    if not isinstance(locations, dict):
        invalid()
    if require_progression and "progression" not in locations:
        invalid()
    for field in ("progression", "totalProgression"):
        if field in locations:
            value = locations[field]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not 0 <= value <= 1
                or not math.isfinite(value)
            ):
                invalid()
    if "position" in locations:
        value = locations["position"]
        if type(value) is not int or value < 1:
            invalid()
    text = locator.get("text", {})
    if not isinstance(text, dict):
        invalid()
    for value in text.values():
        if not isinstance(value, str) or len(value.encode()) > 4096:
            invalid()
    return locations.get("totalProgression")
