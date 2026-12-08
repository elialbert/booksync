"""Atomic REST operations over the collection merge engine."""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import UUID, uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.auth.dependencies import (
    Principal,
    recheck_write_auth,
    tenant_read_snapshot,
)
from booksync.errors import ApiError
from booksync.library.collection_order import position_member, stable_members
from booksync.library.serialize import _time
from booksync.models import AppliedOp, Book, Collection, CollectionMember, SyncState
from booksync.sync.collections import (
    MAX_MEMBERS,
    delete_collection,
    limit_error,
    members,
    normalize_name,
    set_member,
    upsert_collection,
)
from booksync.sync.operations import Operation
from booksync.sync.push import payload_hash
from booksync.sync.rest import base_revision, precondition_failed
from booksync.sync.revisions import locked_tenant_id


class StrictBody(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Named(StrictBody):
    name: str

    @field_validator("name")
    @classmethod
    def normalized(cls, value):
        return normalize_name(value)


class Create(Named):
    id: UUID = Field(default_factory=uuid4)
    book_ids: list[UUID] = Field(default_factory=list)

    @field_validator("book_ids")
    @classmethod
    def unique(cls, value):
        if len(value) != len(set(value)):
            raise ValueError("Duplicate books")
        return value


class SetMembers(StrictBody):
    base_members_rev: int = Field(strict=True, ge=0, le=2**63 - 1)
    book_ids: list[UUID]

    _unique = field_validator("book_ids")(Create.unique.__func__)


class Anchor(StrictBody):
    before: UUID | None = None
    after: UUID | None = None

    @model_validator(mode="after")
    def one_anchor(self):
        if len(self.model_fields_set) != 1 or (self.before or self.after) is None:
            raise ValueError("Exactly one anchor is required")
        return self


class MemberOp(StrictBody):
    op: Literal["add", "move", "remove"]
    book_id: UUID
    at: Literal["start", "end"] | Anchor | None = None


class MemberOps(StrictBody):
    op_id: UUID
    ops: list[MemberOp] = Field(min_length=1, max_length=500)


def error(code="not_found", status=404, *, path=None):
    return ApiError(
        status,
        code,
        "Collection request failed",
        "Collection request could not be applied.",
        errors=[{"path": path, "code": code}] if path else [],
    )


def get_collection(
    session: Session, user_id: UUID, key: UUID, *, deleted=False
) -> Collection:
    row = session.get(Collection, (user_id, key))
    if row is None or row.deleted_at is not None and not deleted:
        raise error()
    return row


def summary(session: Session, row: Collection) -> dict:
    count = session.scalar(
        select(func.count())
        .select_from(CollectionMember)
        .where(
            CollectionMember.user_id == row.user_id,
            CollectionMember.collection_id == row.id,
            CollectionMember.deleted_at.is_(None),
        )
    )
    return dict(
        id=str(row.id),
        name=row.name,
        rev=row.rev,
        members_rev=row.members_rev,
        member_count=count,
        created_at=_time(row.created_at),
        updated_at=_time(row.updated_at),
    )


def ordered_ids(session: Session, row: Collection) -> list[str]:
    return [str(m.book_id) for m in members(session, row.user_id, row.id)]


def state_body(session: Session, row: Collection) -> dict:
    return dict(collection=summary(session, row), book_ids=ordered_ids(session, row))


def read_collection(session: Session, principal: Principal, key: UUID) -> dict:
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        row = get_collection(session, principal.user_id, key)
        result = summary(session, row)
        result["members"] = [
            dict(
                book_id=str(member.book_id),
                position=member.position,
                added_at=_time(member.added_at),
                title=book.title,
                authors=book.authors,
                removed=book.removed_at is not None,
            )
            for member, book in session.execute(
                select(CollectionMember, Book)
                .join(Book, Book.id == CollectionMember.book_id)
                .where(
                    CollectionMember.user_id == principal.user_id,
                    CollectionMember.collection_id == key,
                    CollectionMember.deleted_at.is_(None),
                    Book.tenant_id == tenant_id,
                    Book.purged_at.is_(None),
                )
                .order_by(CollectionMember.position, CollectionMember.book_id)
            )
        ]
        return result


def list_collections(
    session: Session,
    principal: Principal,
    name: str | None,
    limit: int,
    page_token: str | None,
) -> dict:
    name_key = normalize_name(name).casefold() if name is not None else None
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        epoch = session.scalar(select(SyncState.epoch).where(SyncState.id == 1))
        context = dict(
            route="collections",
            user=str(principal.user_id),
            tenant=str(tenant_id),
            epoch=epoch,
            name=name_key,
        )
        query = select(Collection).where(
            Collection.user_id == principal.user_id, Collection.deleted_at.is_(None)
        )
        if name_key is not None:
            query = query.where(Collection.name_key == name_key)
        if page_token:
            token = decode_page_token(page_token)
            try:
                if any(token.get(k) != v for k, v in context.items()) or not isinstance(
                    token["last_name"], str
                ):
                    raise ValueError
                last = UUID(token["last_id"])
            except (ValueError, TypeError, KeyError) as exc:
                raise error("bad_request", 400, path="page_token") from exc
            query = query.where(
                (Collection.name_key > token["last_name"])
                | ((Collection.name_key == token["last_name"]) & (Collection.id > last))
            )
        rows = list(
            session.scalars(
                query.order_by(Collection.name_key, Collection.id).limit(limit + 1)
            )
        )
        next_token = None
        if len(rows) > limit:
            last_row = rows[limit - 1]
            next_token = encode_page_token(
                context | dict(last_name=last_row.name_key, last_id=str(last_row.id))
            )
        return dict(
            collections=[summary(session, row) for row in rows[:limit]],
            next_page_token=next_token,
        )


def check_books(session: Session, tenant_id: UUID, book_ids, *, path=None) -> None:
    ids = set(book_ids)
    if not ids:
        return
    visible = set(
        session.scalars(
            select(Book.id).where(
                Book.id.in_(ids), Book.tenant_id == tenant_id, Book.purged_at.is_(None)
            )
        )
    )
    if visible != ids:
        raise error(path=path)


def apply_member_op(
    session: Session, row: Collection, tenant_id: UUID, item: MemberOp, index: int
) -> bool:
    path = f"ops[{index}]"
    at = (
        item.at.model_dump(exclude_unset=True)
        if isinstance(item.at, Anchor)
        else item.at
    )
    supplied = "at" in item.model_fields_set
    if (
        item.op == "remove"
        and supplied
        or item.op == "move"
        and not supplied
        or supplied
        and at is None
    ):
        raise error("validation_failed", 422, path=path + ".at")
    anchor = None
    if isinstance(at, dict):
        if set(at) not in ({"before"}, {"after"}):
            raise error("validation_failed", 422, path=path + ".at")
        anchor = next(iter(at.values()))
        if anchor == item.book_id:
            raise error("validation_failed", 422, path=path + ".at")
    elif at is not None and at not in {"start", "end"}:
        raise error("validation_failed", 422, path=path + ".at")
    if item.op == "remove":
        visible = session.scalar(
            select(Book.id).where(
                Book.id == item.book_id,
                Book.tenant_id == tenant_id,
                Book.purged_at.is_(None),
            )
        )
        if visible is None:
            return False
        return set_member(session, row, item.book_id, "remove")[1]
    check_books(
        session, tenant_id, [item.book_id] + ([anchor] if anchor else []), path=path
    )
    ordered = members(session, row.user_id, row.id)
    current = [m.book_id for m in ordered]
    present = item.book_id in current
    if (
        item.op == "move"
        and not present
        or anchor is not None
        and anchor not in current
    ):
        raise error("not_a_member", 409, path=path)
    if present and not supplied:
        return False
    target = list(current)
    if present:
        target.remove(item.book_id)
    offset = 0 if at == "start" else len(target)
    if anchor:
        assert isinstance(at, dict)
        offset = target.index(anchor) + int("after" in at)
    target.insert(offset, item.book_id)
    if target == current:
        return False
    ordered = [m for m in ordered if m.book_id != item.book_id]
    return position_member(session, row, ordered, offset, item.book_id)


def write_collection(
    session: Session,
    principal: Principal,
    action: str,
    data: Create | Named | MemberOps | SetMembers | None = None,
    key: UUID | None = None,
    if_match: str | None = None,
) -> tuple[dict | None, int]:
    tenant_id = locked_tenant_id(session, principal.user_id)
    recheck_write_auth(session, principal)
    if action == "create":
        assert isinstance(data, Create)
        key = data.id
    assert key is not None
    row = session.get(Collection, (principal.user_id, key))
    # Replay precedes the usual deleted-row 404, with current ownership and
    # tenant checks. Historical book IDs remain part of the successful result
    # even if those books have since been purged.
    digest = None
    if action == "ops":
        assert isinstance(data, MemberOps)
        digest = payload_hash(
            dict(
                route="collection_members_ops",
                collection=str(key),
                body=data.model_dump(mode="json", exclude_unset=True),
            )
        )
        stored = session.get(AppliedOp, (principal.user_id, data.op_id))
        if stored is not None and stored.created_at < datetime.now(UTC) - timedelta(
            days=30
        ):
            session.delete(stored)
            session.flush()
            stored = None
        if stored is not None:
            if stored.payload_hash != digest:
                raise error("op_id_reused", 409)
            if (
                stored.tenant_id != tenant_id
                or row is None
                or row.deleted_at is not None
            ):
                raise error("gone", 410)
            result = stored.result
            session.commit()
            return {**result, "replayed": True}, 200
    if action == "create":
        assert isinstance(data, Create)
        if row is not None:
            if row.deleted_at is not None:
                raise error("gone", 410)
            if row.name != data.name:
                raise precondition_failed(summary(session, row))
            result = summary(session, row)
            session.commit()
            return result, 200
        if len(data.book_ids) > MAX_MEMBERS:
            raise limit_error()
        check_books(session, tenant_id, data.book_ids)
        upsert_collection(
            session,
            principal.user_id,
            principal.device_id,
            Operation(
                op_id=uuid4(),
                type="collection",
                action="upsert",
                id=key,
                base_rev=0,
                fields={"name": data.name},
            ),
            suffix=False,
        )
        row = get_collection(session, principal.user_id, key)
        # Generate a single stepped run for the initial order.
        from booksync.library.collection_order import keys_between

        positions = (
            keys_between(None, None, len(data.book_ids)) if data.book_ids else []
        )
        assert positions is not None
        for book_id, position in zip(data.book_ids, positions, strict=True):
            set_member(session, row, book_id, "add", position)
        result, status = summary(session, row), 201
    else:
        row = get_collection(
            session, principal.user_id, key, deleted=action == "delete"
        )
        if action == "delete":
            delete_collection(session, row)
            result, status = None, 204
        elif action == "rename":
            assert isinstance(data, Named)
            base = base_revision(if_match, row.rev)
            if base != row.rev and row.name != data.name:
                raise precondition_failed(summary(session, row))
            upsert_collection(
                session,
                principal.user_id,
                principal.device_id,
                Operation(
                    op_id=uuid4(),
                    type="collection",
                    action="upsert",
                    id=key,
                    base_rev=row.rev,
                    fields={"name": data.name},
                ),
                suffix=False,
            )
            result, status = summary(session, row), 200
        elif action == "ops":
            assert isinstance(data, MemberOps)
            assert digest is not None
            results = []
            for index, item in enumerate(data.ops):
                changed = apply_member_op(session, row, tenant_id, item, index)
                results.append(
                    dict(op=item.op, book_id=str(item.book_id), changed=changed)
                )
            result = {**state_body(session, row), "results": results, "replayed": False}
            session.add(
                AppliedOp(
                    user_id=principal.user_id,
                    op_id=data.op_id,
                    tenant_id=tenant_id,
                    payload_hash=digest,
                    rev=row.members_rev,
                    result=result,
                )
            )
            status = 200
        elif action == "set":
            assert isinstance(data, SetMembers)
            if len(data.book_ids) > MAX_MEMBERS:
                raise limit_error()
            check_books(session, tenant_id, data.book_ids)
            ordered = members(session, principal.user_id, key)
            current = [m.book_id for m in ordered]
            if current != data.book_ids:
                if row.members_rev != data.base_members_rev:
                    raise precondition_failed(state_body(session, row))
                desired = set(data.book_ids)
                for book_id in current:
                    if book_id not in desired:
                        set_member(session, row, book_id, "remove")
                keep = stable_members(current, data.book_ids)
                ordered = [m for m in ordered if m.book_id in keep]
                for index, book_id in enumerate(data.book_ids):
                    if book_id in keep:
                        continue
                    position_member(session, row, ordered, index, book_id)
                    member = session.get(
                        CollectionMember, (principal.user_id, key, book_id)
                    )
                    assert member is not None
                    ordered.insert(index, member)
            result, status = state_body(session, row), 200
        else:
            raise AssertionError("Unknown collection action")
    session.commit()
    return result, status
