"""Field-level annotation, shared metadata and private flag writes."""

import json
import math
from datetime import UTC, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from fastapi.encoders import jsonable_encoder
from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    TypeAdapter,
)
from sqlalchemy import select
from sqlalchemy.orm import Session

from booksync.library.serialize import _time
from booksync.models import Annotation, Book, BookState
from booksync.sync.entities import (
    ANNOTATION_FIELDS,
    annotation_entity,
    book_entity,
    book_state_entity,
)
from booksync.sync.locators import validate_locator
from booksync.sync.operations import Operation, invalid_op, reject_unknown, resolve_book
from booksync.sync.rules import annotation_status, merge_fields
from booksync.sync.writes import write_fields

SHORT_TEXT_LIMIT = 1024
LONG_TEXT_LIMIT = 64 * 1024
MAX_TAGS = 64
MAX_AUTHORS = 32
MAX_TAG_LENGTH = 256
MAX_AUTHOR_FIELD_LENGTH = 256
ShortText = Annotated[str, Field(max_length=SHORT_TEXT_LIMIT)]
TagText = Annotated[str, Field(max_length=MAX_TAG_LENGTH)]
AuthorText = Annotated[str, Field(max_length=MAX_AUTHOR_FIELD_LENGTH)]


def bounded_long_text(value: str) -> str:
    if len(value.encode()) > LONG_TEXT_LIMIT:
        raise ValueError("Text exceeds 64 KiB")
    return value


LongText = Annotated[str, AfterValidator(bounded_long_text)]


class AnnotationFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["highlight", "note", "bookmark", "ink"] | None = None
    book_id: UUID | None = None
    locator: dict | None = None
    file_sha256: str | None = Field(default=None, pattern=r"^[a-fA-F0-9]{64}$")
    color: str | None = Field(default=None, max_length=32)
    style: str | None = Field(default=None, max_length=32)
    note: str | None = None
    title: ShortText | None = None
    strokes: list | None = None
    opacity: object = None
    width: object = None
    layout: dict | None = None
    client_data: dict | None = None
    client_created_at: AwareDatetime | None = None


def validate_json_size(value: object, limit: int) -> None:
    encoded = json.dumps(
        value, ensure_ascii=False, allow_nan=False, separators=(",", ":")
    ).encode()
    if len(encoded) > limit:
        raise invalid_op()


def validate_strokes(strokes: object) -> None:
    if not isinstance(strokes, list) or not strokes:
        raise invalid_op()
    points = 0
    for stroke in strokes:
        if not isinstance(stroke, list) or len(stroke) < 2 or len(stroke) % 2:
            raise invalid_op()
        if any(type(n) is not int or not 0 <= n <= 10000 for n in stroke):
            raise invalid_op()
        points += len(stroke) // 2
    if points > 4000:
        raise invalid_op()
    # Shape first: the size check serializes, which must only see valid JSON.
    validate_json_size(strokes, 65536)


def validate_number(value: object, lower: float, upper: float) -> None:
    if (
        type(value) not in (int, float)
        or not lower < value <= upper
        or not math.isfinite(value)
    ):
        raise invalid_op()


def validate_layout(layout: object) -> None:
    if not isinstance(layout, dict):
        raise invalid_op()
    keys = {"aspect_ratio", "font_size", "layout_id"}
    reject_unknown(layout, keys)
    if layout.keys() != keys:
        raise invalid_op()
    validate_number(layout["aspect_ratio"], 0.1, 10.0)
    if layout["aspect_ratio"] == 10.0:
        raise invalid_op()
    validate_number(layout["font_size"], 0, 1000)
    if (
        not isinstance(layout["layout_id"], str)
        or not 1 <= len(layout["layout_id"]) <= 128
    ):
        raise invalid_op()
    validate_json_size(layout, 1024)


class Author(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: AuthorText
    sort_name: AuthorText | None = None
    role: AuthorText | None = None


class BookFields(BaseModel):
    title: ShortText = Field(min_length=1)
    authors: list[Author] = Field(max_length=MAX_AUTHORS)
    series: ShortText | None
    series_index: Decimal | None = Field(allow_inf_nan=False)
    tags: list[TagText] = Field(max_length=MAX_TAGS)
    removed: StrictBool
    language: ShortText | None
    description: LongText | None


class StateFields(BaseModel):
    model_config = ConfigDict(extra="forbid")

    favorite: StrictBool


def validated_patch(model: type[BaseModel], fields: dict) -> dict:
    # Book fields are required in the schema but optional in a partial update.
    # Validate only supplied known fields, using Pydantic's field adapters.
    reject_unknown(fields, model.model_fields)
    result = {}
    for key, info in model.model_fields.items():
        if key in fields:
            result[key] = TypeAdapter(info.rebuild_annotation()).validate_python(
                fields[key]
            )
    if "authors" in result:
        result["authors"] = [
            author.model_dump(exclude_unset=True) for author in result["authors"]
        ]
    return result


def persist_merge(
    session: Session,
    row,
    fields: dict,
    op: Operation,
    device_id: UUID,
    *,
    note: bool = False,
    tags: bool = False,
) -> tuple[str, list[dict]]:
    current = {key: getattr(row, key) for key in fields if key != "removed"}
    if "removed" in fields:
        current["removed"] = row.removed_at is not None
    accepted, conflicts, status = merge_fields(
        current,
        fields,
        row.field_meta or {},
        op.base_rev,
        device_id,
        note=note,
        tags=tags,
        atomic=isinstance(row, Annotation)
        and (row.kind or fields.get("kind")) == "ink",
    )
    if tags and len(accepted.get("tags", [])) > MAX_TAGS:
        raise invalid_op()
    values = dict(accepted)
    if "removed" in values:
        removed = values.pop("removed")
        values["removed_at"] = row.removed_at or datetime.now(UTC) if removed else None
    if "locator" in values:
        values["total_progression"] = validate_locator(values["locator"])
    if "title" in values and isinstance(row, Book):
        values["sort_title"] = values["title"]
    if isinstance(row, BookState) and row.deleted_at is not None:
        values["deleted_at"] = None
    creating = row.rev is None
    changed = write_fields(session, row, values)
    provenance = (
        set(fields)
        if creating
        else {"removed" if key == "removed_at" else key for key in changed}
        & set(accepted)
    )
    if provenance:
        row.field_meta = {
            **(row.field_meta or {}),
            **{key: {"rev": row.rev, "device": str(device_id)} for key in provenance},
        }
    session.add(row)
    session.flush()
    return status, conflicts


def result_for(op: Operation, row, status: str, conflicts: list, entity) -> dict:
    result = {"op_id": str(op.op_id), "status": status, "rev": row.rev}
    if status in {"conflict", "merged", "gone"}:
        result["entity"] = entity(row)
    if conflicts:
        result["conflicts"] = jsonable_encoder(
            conflicts, custom_encoder={datetime: _time, Decimal: float}
        )
    return result


def annotation_patch(op: Operation, row: Annotation | None) -> dict:
    fields = AnnotationFields.model_validate(op.fields).model_dump(exclude_unset=True)
    if row is not None:
        if (
            "kind" in fields
            and fields["kind"] != row.kind
            or "book_id" in fields
            and fields["book_id"] != row.book_id
            or "client_created_at" in fields
            and fields["client_created_at"] != row.client_created_at
            or op.book_id is not None
            and op.book_id != row.book_id
        ):
            raise invalid_op("immutable_field")
    fields.pop("book_id", None)
    if row is not None:
        fields.pop("client_created_at", None)
    kind = row.kind if row else fields.get("kind")
    allowed = {
        "highlight": {"color", "style", "note"},
        "note": {"note"},
        "bookmark": {"title"},
        "ink": {"color", "strokes", "opacity", "width", "layout"},
    }
    if kind not in allowed:
        raise invalid_op()
    kind_fields = {
        "color",
        "style",
        "note",
        "title",
        "strokes",
        "opacity",
        "width",
        "layout",
    }
    for key in kind_fields - allowed[kind]:
        if key in fields:
            raise invalid_op()
    if row is None and ("kind" not in fields or "locator" not in fields):
        raise invalid_op()
    if kind == "ink":
        if row is None:
            if not {"color", "strokes", "width", "layout"} <= fields.keys():
                raise invalid_op()
            fields.setdefault("opacity", 0.35)
        if "color" in fields and not fields["color"]:
            raise invalid_op()
        if "strokes" in fields:
            validate_strokes(fields["strokes"])
        if "opacity" in fields:
            validate_number(fields["opacity"], 0, 1)
        if "width" in fields:
            validate_number(fields["width"], 0, 0.25)
        if "layout" in fields:
            validate_layout(fields["layout"])
    if kind == "note" and (
        row is None
        and "note" not in fields
        or "note" in fields
        and fields["note"] is None
    ):
        raise invalid_op()
    if "locator" in fields:
        validate_locator(fields["locator"], require_progression=kind == "ink")
        if kind == "highlight" and not isinstance(
            fields["locator"].get("text", {}).get("highlight"), str
        ):
            raise invalid_op("invalid_locator")
    if fields.get("note") is not None and len(fields["note"].encode()) > 64 * 1024:
        raise invalid_op()
    if (
        fields.get("client_data") is not None
        and len(
            json.dumps(
                fields["client_data"],
                ensure_ascii=False,
                allow_nan=False,
                separators=(",", ":"),
            ).encode()
        )
        > 16 * 1024
    ):
        raise invalid_op()
    if fields.get("file_sha256") is not None:
        fields["file_sha256"] = fields["file_sha256"].lower()
    return fields


def apply_annotation(
    session: Session, user_id: UUID, tenant_id: UUID, device_id: UUID, op: Operation
) -> dict:
    if op.id is None or op.action not in {"upsert", "delete"}:
        raise invalid_op()
    row = session.get(Annotation, (user_id, op.id))
    deleting = op.action == "delete"
    deleted = row is not None and row.deleted_at is not None
    status = annotation_status(
        row is not None, op.base_rev, deleted=deleted, deleting=deleting
    )
    if status == "gone" or deleting and (row is None or deleted):
        return (
            result_for(op, row, status, [], annotation_entity)
            if row is not None
            else {"op_id": str(op.op_id), "status": status}
        )
    if row is not None:
        book = session.scalar(
            select(Book).where(Book.id == row.book_id, Book.tenant_id == tenant_id)
        )
        if op.book is not None:
            referenced = resolve_book(session, tenant_id, op)
            if referenced is None or referenced.id != row.book_id:
                raise invalid_op("immutable_field")
    else:
        book = resolve_book(session, tenant_id, op)
    if book is None or book.purged_at is not None:
        return {"op_id": str(op.op_id), "status": "gone"}
    if op.action == "delete":
        values = {field: None for field in ANNOTATION_FIELDS}
        values.update(
            total_progression=None,
            created_device_id=None,
            deleted_at=datetime.now(UTC),
            field_meta={},
        )
        write_fields(session, row, values)
        session.flush()
        return result_for(op, row, "applied", [], annotation_entity)
    fields = annotation_patch(op, row)
    if row is None:
        row = Annotation(
            user_id=user_id,
            id=op.id,
            book_id=book.id,
            created_device_id=device_id,
            field_meta={},
        )
    status, conflicts = persist_merge(session, row, fields, op, device_id, note=True)
    result = result_for(op, row, status, conflicts, annotation_entity)
    result.update(id=str(row.id), book_id=str(row.book_id))
    return result


def apply_edit(
    session: Session, user_id: UUID, tenant_id: UUID, device_id: UUID, op: Operation
) -> dict:
    if op.type == "annotation":
        return apply_annotation(session, user_id, tenant_id, device_id, op)
    if op.type not in {"book", "book_state"} or op.action != "update":
        raise invalid_op()
    if op.type == "book":
        if op.id is None:
            raise invalid_op()
        # Another tenant's book id is indistinguishable from a purged one.
        row = session.scalar(
            select(Book).where(Book.id == op.id, Book.tenant_id == tenant_id)
        )
        book = row
        fields = validated_patch(BookFields, op.fields)
        entity = book_entity
    else:
        book = resolve_book(session, tenant_id, op)
        if book is None or book.purged_at is not None:
            return {"op_id": str(op.op_id), "status": "gone"}
        row = session.get(BookState, (user_id, book.id))
        fields = StateFields.model_validate(op.fields).model_dump()
        entity = book_state_entity
        if row is None:
            row = BookState(user_id=user_id, book_id=book.id, field_meta={})
    if book is None or book.purged_at is not None:
        return {"op_id": str(op.op_id), "status": "gone"}
    status, conflicts = persist_merge(
        session, row, fields, op, device_id, tags=op.type == "book"
    )
    return result_for(op, row, status, conflicts, entity)
