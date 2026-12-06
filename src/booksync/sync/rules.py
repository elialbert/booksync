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


def annotation_status(
    exists: bool, base_rev: int, *, deleted: bool = False, deleting: bool = False
) -> str:
    if deleting:
        return "applied"
    if deleted or not exists and base_rev > 0:
        return "gone"
    return "applied"


def merge_note(server: str | None, incoming: str | None) -> str | None:
    if not server:
        return incoming or server
    if not incoming:
        return server
    if incoming in server:
        return server
    if server in incoming:
        return incoming
    return server + "\n\n" + incoming


def merge_fields(
    current: dict,
    incoming: dict,
    field_meta: dict,
    base_rev: int,
    device_id: UUID,
    *,
    note: bool = False,
    tags: bool = False,
    atomic: bool = False,
) -> tuple[dict, list[dict], str]:
    """Decide each field independently, leaving persistence to the writer."""
    if atomic and any(
        field_is_concurrent(meta, base_rev, device_id) for meta in field_meta.values()
    ):
        conflicts = [
            {"field": field, "server": current.get(field), "yours": value}
            for field, value in incoming.items()
            if current.get(field) != value
        ]
        if conflicts:
            return {}, conflicts, "conflict"
    accepted, conflicts, statuses = {}, [], []
    for field, value in incoming.items():
        server = current.get(field)
        if server == value or not field_is_concurrent(
            field_meta.get(field), base_rev, device_id
        ):
            accepted[field] = value
        elif note and field == "note":
            accepted[field] = merge_note(server, value)
            statuses.append("merged")
        elif tags and field == "tags":
            accepted[field] = sorted(set(server) | set(value))
            statuses.append("merged")
        else:
            conflicts.append({"field": field, "server": server, "yours": value})
            statuses.append("conflict")
    return accepted, conflicts, combine_statuses(statuses)
