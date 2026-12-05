"""Pure conflict decisions; persistence and revision allocation live in the engine."""

from collections.abc import Iterable
from uuid import UUID

STATUS_PRIORITY = {"applied": 0, "merged": 1, "conflict": 2, "gone": 3}


def combine_statuses(statuses: Iterable[str]) -> str:
    return max(statuses, key=STATUS_PRIORITY.__getitem__, default="applied")


def field_is_concurrent(meta: dict | None, base_rev: int, device_id: UUID) -> bool:
    meta = meta or {}
    return meta.get("rev", 0) > base_rev and meta.get("device") != str(device_id)


def position_status(
    current_rev: int | None,
    last_device: UUID | None,
    base_rev: int,
    device_id: UUID,
    *,
    deleted: bool = False,
) -> str:
    if deleted:
        return "gone"
    if current_rev is None or current_rev == base_rev or last_device == device_id:
        return "applied"
    return "conflict"
