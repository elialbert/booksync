"""Collection merge engine. All writers hold the sync_state lock."""

import re
import unicodedata
from datetime import UTC, datetime
from uuid import UUID, uuid5

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from booksync.errors import ApiError
from booksync.library.serialize import _time
from booksync.models import Collection, CollectionMember
from booksync.sync.edits import persist_merge
from booksync.sync.operations import Operation, invalid_op, reject_unknown, resolve_book
from booksync.sync.writes import write_fields

MAX_COLLECTIONS = 200
MAX_MEMBERS = 5000
POSITION = re.compile(r"[0-9A-Za-z]{0,127}[1-9A-Za-z]\Z")


def normalize_name(value: object) -> str:
    if not isinstance(value, str):
        raise invalid_op()
    name = unicodedata.normalize("NFC", value.strip())
    if not 1 <= len(name) <= 100 or any(
        unicodedata.category(c) in {"Cc", "Cs"} for c in name
    ):
        raise invalid_op()
    return name


def limit_error() -> ApiError:
    return ApiError(
        409, "collection_limit_reached", "Limit reached", "Collection limit reached."
    )


def collection_entity(row: Collection) -> dict:
    return dict(
        type="collection",
        id=str(row.id),
        rev=row.rev,
        deleted=row.deleted_at is not None,
        data={}
        if row.deleted_at
        else dict(
            name=row.name,
            created_at=_time(row.created_at),
            updated_at=_time(row.updated_at),
        ),
    )


def member_entity(row: CollectionMember) -> dict:
    data: dict = dict(collection_id=str(row.collection_id), book_id=str(row.book_id))
    if row.deleted_at is None:
        data.update(
            position=row.position,
            added_at=_time(row.added_at),
            updated_at=_time(row.updated_at),
        )
    return dict(
        type="collection_member",
        id=str(uuid5(row.collection_id, str(row.book_id))),
        rev=row.rev,
        deleted=row.deleted_at is not None,
        data=data,
    )


def members(
    session: Session, user_id: UUID, collection_id: UUID
) -> list[CollectionMember]:
    return list(
        session.scalars(
            select(CollectionMember)
            .where(
                CollectionMember.user_id == user_id,
                CollectionMember.collection_id == collection_id,
                CollectionMember.deleted_at.is_(None),
            )
            .order_by(CollectionMember.position, CollectionMember.book_id)
        )
    )


def available_name(
    session: Session, user_id: UUID, collection_id: UUID, name: str
) -> bool:
    return (
        session.scalar(
            select(Collection.id).where(
                Collection.user_id == user_id,
                Collection.id != collection_id,
                Collection.name_key == name.casefold(),
                Collection.deleted_at.is_(None),
            )
        )
        is None
    )


def set_member(
    session: Session,
    collection: Collection,
    book_id: UUID,
    action: str,
    position: str | None = None,
) -> tuple[CollectionMember | None, bool]:
    row = session.get(CollectionMember, (collection.user_id, collection.id, book_id))
    live = row is not None and row.deleted_at is None
    if action == "remove" and not live:
        return row, False
    if action == "move" and not live:
        return row, False
    if action != "remove" and not live:
        count = session.scalar(
            select(func.count())
            .select_from(CollectionMember)
            .where(
                CollectionMember.user_id == collection.user_id,
                CollectionMember.collection_id == collection.id,
                CollectionMember.deleted_at.is_(None),
            )
        )
        assert count is not None
        if count >= MAX_MEMBERS:
            raise limit_error()
    if live and action != "remove" and row.position == position:
        return row, False
    now = datetime.now(UTC)
    if row is None:
        row = CollectionMember(
            user_id=collection.user_id, collection_id=collection.id, book_id=book_id
        )
    values = dict(
        position=None if action == "remove" else position,
        deleted_at=now if action == "remove" else None,
    )
    if not live and action != "remove":
        values["added_at"] = now
    write_fields(session, row, values)
    session.add(row)
    collection.members_rev = row.rev
    session.flush()
    return row, True


def tombstone_members(
    session: Session,
    *,
    user_id: UUID | None = None,
    book_ids=None,
    collection_id: UUID | None = None,
) -> None:
    query = select(CollectionMember).where(CollectionMember.deleted_at.is_(None))
    if user_id is not None:
        query = query.where(CollectionMember.user_id == user_id)
    if collection_id is not None:
        query = query.where(CollectionMember.collection_id == collection_id)
    if book_ids is not None:
        query = query.where(CollectionMember.book_id.in_(book_ids))
    for row in session.scalars(
        query.order_by(
            CollectionMember.user_id,
            CollectionMember.collection_id,
            CollectionMember.book_id,
        )
    ):
        collection = session.get(Collection, (row.user_id, row.collection_id))
        assert collection is not None
        set_member(session, collection, row.book_id, "remove")


def delete_collection(session: Session, row: Collection) -> None:
    if row.deleted_at is not None:
        return
    tombstone_members(session, user_id=row.user_id, collection_id=row.id)
    write_fields(
        session,
        row,
        dict(name=None, name_key=None, field_meta=None, deleted_at=datetime.now(UTC)),
    )
    session.flush()


def upsert_collection(
    session: Session,
    user_id: UUID,
    device_id: UUID,
    op: Operation,
    *,
    suffix: bool = True,
) -> dict:
    if (
        op.id is None
        or op.book_id is not None
        or op.book is not None
        or op.collection_id is not None
    ):
        raise invalid_op()
    reject_unknown(op.fields, {"name"} if op.action == "upsert" else set())
    row = session.get(Collection, (user_id, op.id))
    if (
        row is not None
        and row.deleted_at is not None
        or row is None
        and (op.base_rev > 0 or op.action == "delete")
    ):
        return dict(op_id=str(op.op_id), status="gone")
    if op.action == "delete":
        assert row is not None
        delete_collection(session, row)
        return dict(op_id=str(op.op_id), status="applied", rev=row.rev)
    fields = {"name": normalize_name(op.fields["name"])} if "name" in op.fields else {}
    if row is None:
        if not fields:
            raise invalid_op()
        count = session.scalar(
            select(func.count())
            .select_from(Collection)
            .where(Collection.user_id == user_id, Collection.deleted_at.is_(None))
        )
        assert count is not None
        if count >= MAX_COLLECTIONS:
            raise limit_error()
        row = Collection(user_id=user_id, id=op.id, field_meta={}, members_rev=0)
    # Determine conflicts before suffixing so rejected concurrent renames do not
    # claim another name. Persist through the scalar-field engine used by books.
    from booksync.sync.rules import merge_fields

    accepted, _, _ = merge_fields(
        {"name": row.name}, fields, row.field_meta or {}, op.base_rev, device_id
    )
    merged = False
    if "name" in accepted and not available_name(
        session, user_id, row.id, accepted["name"]
    ):
        if not suffix:
            raise ApiError(
                409, "collection_name_taken", "Name taken", "Collection name is in use."
            )
        base = accepted["name"]
        index = 2
        while True:
            ending = f" ({index})"
            candidate = base[: 100 - len(ending)] + ending
            if available_name(session, user_id, row.id, candidate):
                fields["name"] = candidate
                break
            index += 1
        merged = True
    status, conflicts = persist_merge(session, row, fields, op, device_id)
    assert row.name is not None
    if row.name_key != row.name.casefold():
        row.name_key = row.name.casefold()
        session.flush()
    if merged:
        status = "merged"
    result: dict = dict(op_id=str(op.op_id), status=status, rev=row.rev)
    if status in {"conflict", "merged"}:
        result["entity"] = collection_entity(row)
    if conflicts:
        result["conflicts"] = conflicts
    return result


def apply_collection(
    session: Session, user_id: UUID, tenant_id: UUID, device_id: UUID, op: Operation
) -> dict:
    if op.type == "collection":
        if op.action not in {"upsert", "delete"}:
            raise invalid_op()
        return upsert_collection(session, user_id, device_id, op)
    if (
        op.action not in {"add", "move", "remove"}
        or op.collection_id is None
        or op.id is not None
    ):
        raise invalid_op()
    if (op.book_id is None) == (op.book is None):
        raise invalid_op()
    reject_unknown(op.fields, set() if op.action == "remove" else {"position"})
    if op.action != "remove":
        position = op.fields.get("position")
        if not isinstance(position, str) or POSITION.fullmatch(position) is None:
            raise invalid_op()
    row = session.get(Collection, (user_id, op.collection_id))
    gone = dict(op_id=str(op.op_id), status="gone")
    if row is None or row.deleted_at is not None:
        return gone
    book = resolve_book(session, tenant_id, op)
    if book is None:
        if op.action == "remove":
            return dict(op_id=str(op.op_id), status="applied", rev=0)
        return gone
    if book.purged_at is not None and op.action != "remove":
        return gone
    member, _ = set_member(session, row, book.id, op.action, op.fields.get("position"))
    if op.action == "move" and (member is None or member.deleted_at is not None):
        return gone
    return dict(op_id=str(op.op_id), status="applied", rev=member.rev if member else 0)
