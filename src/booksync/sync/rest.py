"""REST adapter for the shared engine; callers commit only after all ops succeed."""

import re
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy.exc import DataError
from sqlalchemy.orm import Session

from booksync.errors import ApiError
from booksync.sync.operations import Operation, invalid_op, validation_failure
from booksync.sync.push import apply_operation


def base_revision(if_match: str | None, current: int) -> int:
    if if_match is None:
        return current
    if not re.fullmatch(r'"[0-9]+"', if_match):
        raise ApiError(400, "bad_request", "Bad request", "Invalid If-Match revision")
    return int(if_match[1:-1])


def precondition_failed(entity: dict) -> ApiError:
    return ApiError(
        409,
        "precondition_failed",
        "Precondition failed",
        "The row changed since the supplied revision",
        entity=entity,
    )


def rest_write(
    session: Session,
    user_id: UUID,
    tenant_id: UUID,
    device_id: UUID,
    current: dict,
    *,
    base_rev: int,
    **operation,
) -> dict:
    try:
        op = Operation(op_id=uuid4(), base_rev=base_rev, **operation)
        result = apply_operation(session, user_id, tenant_id, device_id, op)
    except ValidationError as exc:
        session.rollback()
        raise validation_failure(exc) from exc
    except (ValueError, UnicodeError, DataError) as exc:
        session.rollback()
        raise invalid_op() from exc
    if result["status"] == "conflict":
        session.rollback()
        raise precondition_failed(current)
    if result["status"] == "gone":
        session.rollback()
        raise ApiError(404, "not_found", "Not found", "Entity not found")
    return result
