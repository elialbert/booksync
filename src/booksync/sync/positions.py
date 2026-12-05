from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from booksync.library.serialize import _time
from booksync.models import Device, DevicePosition, Position


def position_data(row: Position | DevicePosition, device_name: str | None) -> dict:
    data = {
        "book_id": str(row.book_id),
        "locator": row.locator,
        "file_sha256": row.file_sha256,
        "device_id": str(row.device_id) if row.device_id else None,
        "device_name": device_name,
        "client_time": _time(row.client_time) if row.client_time else None,
    }
    if isinstance(row, Position):
        data["updated_at"] = _time(row.updated_at)
    else:
        data["received_at"] = _time(row.received_at)
    return data


def position_entity(session: Session, row: Position) -> dict:
    device = session.scalar(
        select(Device).where(Device.id == row.device_id, Device.user_id == row.user_id)
    )
    return serialize_position(row, device.name if device else None)


def serialize_position(row: Position, device_name: str | None) -> dict:
    """Build a feed entity from a position and its already-loaded device name."""
    return {
        "type": "position",
        "id": str(row.book_id),
        "rev": row.rev,
        "deleted": row.deleted_at is not None,
        "data": {"book_id": str(row.book_id)}
        if row.deleted_at
        else position_data(row, device_name),
    }


def current_position(session: Session, user_id: UUID, book_id: UUID) -> dict | None:
    row = session.get(Position, (user_id, book_id))
    if row is None or row.deleted_at is not None:
        return None
    return {"rev": row.rev, **position_entity(session, row)["data"]}


def book_positions(session: Session, user_id: UUID, book_id: UUID) -> dict:
    rows = session.execute(
        select(DevicePosition, Device.name)
        .join(
            Device,
            (Device.id == DevicePosition.device_id)
            & (Device.user_id == DevicePosition.user_id),
        )
        .where(DevicePosition.user_id == user_id, DevicePosition.book_id == book_id)
        .order_by(DevicePosition.received_at.desc(), DevicePosition.device_id)
    )
    return {
        "position": current_position(session, user_id, book_id),
        "device_positions": [position_data(row, name) for row, name in rows],
    }
