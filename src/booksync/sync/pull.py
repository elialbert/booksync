from datetime import UTC, datetime
from uuid import UUID

from sqlalchemy import Engine, case, func, literal, select, union_all, update
from sqlalchemy.orm import Session, selectinload

from booksync.library.serialize import serialize_book
from booksync.models import (
    Annotation,
    Book,
    BookFile,
    BookState,
    Collection,
    CollectionMember,
    Device,
    Position,
    SyncState,
    User,
    UserPref,
)
from booksync.sync.collections import collection_entity, member_entity
from booksync.sync.cursors import decode_cursor, encode_cursor, validate_cursor
from booksync.sync.entities import annotation_entity, book_state_entity
from booksync.sync.positions import serialize_position
from booksync.sync.prefs import pref_entity


def feed_branches(user_id: UUID, tenant_id: UUID) -> list:
    """One indexed branch per tenant-library or caller-owned feed entity.

    Per-user rows are scoped by `user_id` alone (§7.2) so payload-free
    tombstones on a former team's books still reach their owner.
    """
    # Member rows use book_id in the union; globally unique revisions identify
    # their composite keys when serializing the page.
    return [
        select(
            literal("book").label("type"),
            Book.id.label("id"),
            Book.rev,
        ).where(Book.tenant_id == tenant_id),
        select(literal("collection"), Collection.id, Collection.rev).where(
            Collection.user_id == user_id
        ),
        select(
            literal("collection_member"),
            CollectionMember.book_id,
            CollectionMember.rev,
        ).where(CollectionMember.user_id == user_id),
        select(literal("position"), Position.book_id, Position.rev).where(
            Position.user_id == user_id
        ),
        select(literal("annotation"), Annotation.id, Annotation.rev).where(
            Annotation.user_id == user_id
        ),
        select(literal("book_state"), BookState.book_id, BookState.rev).where(
            BookState.user_id == user_id
        ),
        # Prefs have no UUID of their own; they too are found by revision.
        select(literal("pref"), UserPref.user_id, UserPref.rev).where(
            UserPref.user_id == user_id
        ),
    ]


def pull_changes(
    engine: Engine, user_id: UUID, device_id: UUID, cursor: str | None, limit: int
) -> dict:
    """§7.2. The caller's tenant is read inside the feed snapshot, so a
    concurrent team move cannot pair one tenant's cursor with another's rows."""
    incoming = decode_cursor(cursor) if cursor is not None else None
    with (
        engine.connect().execution_options(
            isolation_level="REPEATABLE READ", postgresql_readonly=True
        ) as connection,
        Session(connection) as session,
        session.begin(),
    ):
        # One round trip for both, keeping the page's query count constant.
        tenant = select(User.tenant_id).where(User.id == user_id).scalar_subquery()
        state, tenant_id = session.execute(
            select(SyncState, tenant).where(SyncState.id == 1)
        ).one()
        if incoming:
            validate_cursor(
                incoming, state.epoch, tenant_id, state.head_rev, state.min_valid_rev
            )
        after = incoming.rev if incoming else 0
        feed = union_all(*feed_branches(user_id, tenant_id)).subquery()
        rows = session.execute(
            select(feed).where(feed.c.rev > after).order_by(feed.c.rev).limit(limit + 1)
        ).all()
        has_more = len(rows) > limit
        changes = []
        # Load books and their files in batches within the same database snapshot.
        books = {
            book.id: book
            for book in session.scalars(
                select(Book)
                .where(
                    Book.tenant_id == tenant_id,
                    Book.id.in_([row.id for row in rows[:limit] if row.type == "book"]),
                )
                .options(selectinload(Book.files).selectinload(BookFile.blob))
            )
        }
        positions = {
            position.book_id: serialize_position(position, device_name)
            for position, device_name in session.execute(
                select(Position, Device.name)
                .outerjoin(
                    Device,
                    (Device.id == Position.device_id)
                    & (Device.user_id == Position.user_id),
                )
                .where(
                    Position.user_id == user_id,
                    Position.book_id.in_(
                        [row.id for row in rows[:limit] if row.type == "position"]
                    ),
                )
            )
        }
        private_entities = {}
        for model, kind, key, serialize in (
            (Annotation, "annotation", Annotation.id, annotation_entity),
            (BookState, "book_state", BookState.book_id, book_state_entity),
        ):
            ids = [row.id for row in rows[:limit] if row.type == kind]
            if not ids:
                continue
            for entity in session.scalars(
                select(model).where(model.user_id == user_id, key.in_(ids))
            ):
                serialized = serialize(entity)
                private_entities[(kind, serialized["id"])] = serialized
        collection_entities = {}
        member_revs = [
            row.rev for row in rows[:limit] if row.type == "collection_member"
        ]
        if member_revs:
            for member in session.scalars(
                select(CollectionMember).where(
                    CollectionMember.user_id == user_id,
                    CollectionMember.rev.in_(member_revs),
                )
            ):
                collection_entities[member.rev] = member_entity(member)
        collection_ids = [row.id for row in rows[:limit] if row.type == "collection"]
        if collection_ids:
            for collection in session.scalars(
                select(Collection).where(
                    Collection.user_id == user_id, Collection.id.in_(collection_ids)
                )
            ):
                collection_entities[collection.rev] = collection_entity(collection)
        pref_revs = [row.rev for row in rows[:limit] if row.type == "pref"]
        prefs = {}
        if pref_revs:
            for pref in session.scalars(
                select(UserPref).where(
                    UserPref.user_id == user_id, UserPref.rev.in_(pref_revs)
                )
            ):
                prefs[pref.rev] = pref_entity(pref)
        for row in rows[:limit]:
            if row.type == "book":
                book = books[row.id]
                changes.append(
                    {
                        "type": "book",
                        "id": str(book.id),
                        "rev": book.rev,
                        "deleted": book.purged_at is not None,
                        "data": {} if book.purged_at else serialize_book(book),
                    }
                )
            elif row.type in {"collection", "collection_member"}:
                changes.append(collection_entities[row.rev])
            elif row.type == "pref":
                changes.append(prefs[row.rev])
            elif row.type == "position":
                changes.append(positions[row.id])
            else:
                changes.append(private_entities[(row.type, str(row.id))])
        mode = incoming.kind if incoming else "s"
        next_rev = rows[limit - 1].rev if has_more else state.head_rev
        result = {
            "changes": changes,
            "cursor": encode_cursor(
                mode if has_more else "i", state.epoch, tenant_id, next_rev
            ),
            "epoch": state.epoch,
            "tenant_id": str(tenant_id),
            "has_more": has_more,
            "head_rev": state.head_rev,
        }
    # Acknowledge the supplied incremental cursor, not the page just returned:
    # the client has not yet durably applied that page.
    with Session(engine) as session, session.begin():
        values = {"last_seen_at": datetime.now(UTC)}
        if incoming and incoming.kind == "i":
            values["last_pull_rev"] = case(
                (
                    select(SyncState.id)
                    .where(SyncState.id == 1, SyncState.epoch == incoming.epoch)
                    .exists()
                    & select(User.id)
                    .where(User.id == user_id, User.tenant_id == incoming.tenant_id)
                    .exists(),
                    func.greatest(func.coalesce(Device.last_pull_rev, 0), incoming.rev),
                ),
                else_=Device.last_pull_rev,
            )
        session.execute(
            update(Device)
            .where(Device.id == device_id, Device.user_id == user_id)
            .values(**values)
        )
    return result
