import hashlib
import json
from datetime import UTC, datetime
from uuid import UUID

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session

from booksync.errors import ApiError, Problem
from booksync.models import (
    AppliedOp,
    DevicePosition,
    Position,
    SyncState,
)
from booksync.sync.cursors import expired
from booksync.sync.edits import AnnotationFields, BookFields, StateFields, apply_edit
from booksync.sync.locators import validate_locator
from booksync.sync.operations import (
    Operation,
    invalid_op,
    reject_unknown,
    resolve_book,
    validation_failure,
)
from booksync.sync.positions import position_entity
from booksync.sync.revisions import lock_sync_state
from booksync.sync.rules import position_status
from booksync.sync.writes import write_fields


class PositionFields(BaseModel):
    model_config = ConfigDict(extra="forbid")
    locator: object
    file_sha256: str = Field(pattern=r"^[0-9a-fA-F]{64}$")
    client_time: AwareDatetime | None = None


def op_error(op_id: object, status: str, error: ApiError) -> dict:
    # Normalize valid UUIDs even when another field prevented model validation.
    # Preserve malformed JSON values as submitted so the client can identify
    # the rejected op; missing op_id is represented as null.
    try:
        op_id = str(UUID(str(op_id)))
    except ValueError:
        pass
    return {
        "op_id": op_id,
        "status": status,
        "error": Problem(
            title=error.title,
            status=error.status,
            code=error.code,
            detail=error.detail,
            errors=error.errors,
        ).model_dump(exclude_none=True),
    }


def payload_hash(raw: dict) -> bytes:
    return hashlib.sha256(
        json.dumps(
            {key: value for key, value in raw.items() if key != "op_id"},
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
        ).encode()
    ).digest()


def apply_position(
    session: Session, user_id: UUID, device_id: UUID, op: Operation
) -> dict:
    if op.type != "position" or op.action != "set":
        raise invalid_op()
    book = resolve_book(session, op)
    if book is None or book.purged_at is not None:
        return {"op_id": str(op.op_id), "status": "gone"}
    fields = PositionFields.model_validate(op.fields)
    progression = validate_locator(fields.locator)
    now = datetime.now(UTC)
    values = {
        "locator": fields.locator,
        "total_progression": progression,
        "file_sha256": fields.file_sha256.lower(),
        "client_time": fields.client_time,
    }
    report = insert(DevicePosition).values(
        user_id=user_id, book_id=book.id, device_id=device_id, received_at=now, **values
    )
    session.execute(
        report.on_conflict_do_update(
            index_elements=["user_id", "book_id", "device_id"],
            set_={**values, "received_at": now},
        )
    )
    row = session.get(Position, (user_id, book.id))
    status = position_status(
        row.rev if row else None,
        row.device_id if row else None,
        op.base_rev,
        device_id,
        deleted=row is not None and row.deleted_at is not None,
    )
    if status == "applied":
        if row is None:
            row = Position(user_id=user_id, book_id=book.id)
        # Writer identity is part of the stored position. Server receipt time
        # alone does not turn an identical report into a new feed revision.
        write_fields(session, row, {**values, "device_id": device_id})
        session.add(row)
        session.flush()
    result = {
        "op_id": str(op.op_id),
        "status": status,
        "rev": row.rev,
    }
    if status == "conflict":
        result["conflicts"] = [
            {
                "field": "locator",
                "server": row.locator,
                "yours": fields.locator,
            }
        ]
        result["entity"] = position_entity(session, row)
    return result


def apply_operation(
    session: Session, user_id: UUID, device_id: UUID, op: Operation
) -> dict:
    field_schemas = {
        ("position", "set"): PositionFields.model_fields,
        ("annotation", "upsert"): AnnotationFields.model_fields,
        ("annotation", "delete"): (),
        ("book", "update"): BookFields.model_fields,
        ("book_state", "update"): StateFields.model_fields,
    }
    if (op.type, op.action) not in field_schemas:
        raise invalid_op()
    reject_unknown(op.fields, field_schemas[(op.type, op.action)])
    if op.book is not None:
        reject_unknown(op.book, {"sha256"})
    if op.type == "position":
        return apply_position(session, user_id, device_id, op)
    return apply_edit(session, user_id, device_id, op)


def push_ops(
    session: Session, user_id: UUID, device_id: UUID, epoch: str | None, ops: list
) -> dict:
    lock_sync_state(session)
    state = session.get(SyncState, 1)
    # Check the complete envelope before any op, including malformed ops whose
    # base_rev is nevertheless a valid integer from another timeline.
    bases = [raw.get("base_rev", 0) for raw in ops if isinstance(raw, dict)]
    if (
        epoch is not None
        and epoch != state.epoch
        or any(type(base) is int and base > state.head_rev for base in bases)
    ):
        raise expired("epoch_changed")
    if epoch is None and any(base != 0 for base in bases):
        raise ApiError(400, "bad_request", "Bad request", "An epoch is required")
    results = []
    for raw in ops:
        op_id = raw.get("op_id") if isinstance(raw, dict) else None
        try:
            with session.begin_nested():
                op = Operation.model_validate(raw)
                op_id = op.op_id
                digest = payload_hash(raw)
                stored = session.get(AppliedOp, (user_id, op.op_id))
                if stored is not None:
                    if stored.payload_hash != digest:
                        raise invalid_op("op_id_reused")
                    result = {**stored.result, "replayed": True}
                else:
                    result = apply_operation(session, user_id, device_id, op)
                    if result["status"] in {"applied", "merged", "conflict", "gone"}:
                        session.add(
                            AppliedOp(
                                user_id=user_id,
                                op_id=op.op_id,
                                payload_hash=digest,
                                rev=result.get("rev"),
                                result=result,
                            )
                        )
                session.flush()
        except ValidationError as exc:
            result = op_error(op_id, "rejected", validation_failure(exc))
        except (ValueError, UnicodeError, DataError):
            result = op_error(op_id, "rejected", invalid_op())
        except ApiError as exc:
            result = op_error(
                op_id, "retry" if exc.code == "book_not_found" else "rejected", exc
            )
        results.append(result)
    head_rev = session.scalar(select(SyncState.head_rev).where(SyncState.id == 1))
    session.commit()
    return {"results": results, "head_rev": head_rev}
