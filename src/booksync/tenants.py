"""Tenants, team membership and teammate visibility transitions (§3.1, §7.4).

Every function that changes membership or visibility takes the sync_state lock,
so revisions, reseed epochs and moves serialize with every feed writer. Callers
own the commit.
"""

from datetime import UTC, datetime
from uuid import UUID, uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from booksync.models import (
    Annotation,
    Book,
    BookState,
    DevicePosition,
    Position,
    TeamVisibilityTombstone,
    Tenant,
    Upload,
    User,
)
from booksync.sync.entities import ANNOTATION_FIELDS
from booksync.sync.revisions import allocate_rev, lock_sync_state
from booksync.sync.writes import write_fields

# Payload columns nulled on per-user tombstones; the same sets purge uses.
TOMBSTONE_PAYLOADS = (
    (Annotation, (*ANNOTATION_FIELDS, "total_progression", "created_device_id")),
    (BookState, ("favorite",)),
    (
        Position,
        ("locator", "total_progression", "file_sha256", "device_id", "client_time"),
    ),
)


def _validate_name(name: str) -> None:
    if not name or name != name.strip() or len(name) > 255:
        raise ValueError(
            "Tenant name must contain 1 to 255 characters without surrounding "
            "whitespace."
        )


def find_tenant(session: Session, ref: str) -> Tenant | None:
    """Resolve a tenant by UUID or case-insensitive name."""
    try:
        tenant = session.get(Tenant, UUID(ref))
    except ValueError:
        tenant = None
    if tenant is not None:
        return tenant
    return session.scalar(select(Tenant).where(func.lower(Tenant.name) == ref.lower()))


def _name_taken(session: Session, name: str) -> bool:
    return (
        session.scalar(select(Tenant.id).where(func.lower(Tenant.name) == name.lower()))
        is not None
    )


def create_tenant(session: Session, name: str) -> Tenant:
    _validate_name(name)
    if _name_taken(session, name):
        raise ValueError("Tenant name already exists.")
    tenant = Tenant(name=name, team_reseed_epoch=1)
    session.add(tenant)
    session.flush()
    return tenant


def create_solo_tenant(session: Session, base: str) -> Tenant:
    """A new tenant named `base`, or `base-<short-id>` if that name is taken."""
    name = base
    while _name_taken(session, name):
        name = f"{base}-{uuid4().hex[:8]}"
    tenant = Tenant(name=name, team_reseed_epoch=1)
    session.add(tenant)
    session.flush()
    return tenant


def bump_reseed(session: Session, tenant_id: UUID) -> None:
    session.execute(
        update(Tenant)
        .where(Tenant.id == tenant_id)
        .values(team_reseed_epoch=Tenant.team_reseed_epoch + 1)
    )


def hide_member(session: Session, tenant_id: UUID, user_id: UUID) -> None:
    """Upsert a visibility tombstone so teammates evict the user's rows."""
    rev = allocate_rev(session)
    statement = insert(TeamVisibilityTombstone).values(
        tenant_id=tenant_id, user_id=user_id, rev=rev, updated_at=func.now()
    )
    session.execute(
        statement.on_conflict_do_update(
            index_elements=["tenant_id", "user_id"],
            set_={"rev": rev, "updated_at": func.now()},
        )
    )


def reveal_member(session: Session, tenant_id: UUID, user_id: UUID) -> None:
    """Drop the user's visibility tombstone; always reseed in the same transaction."""
    session.execute(
        delete(TeamVisibilityTombstone).where(
            TeamVisibilityTombstone.tenant_id == tenant_id,
            TeamVisibilityTombstone.user_id == user_id,
        )
    )
    bump_reseed(session, tenant_id)


def _locked_user(session: Session, user_id: UUID) -> User:
    lock_sync_state(session)
    user = session.get(User, user_id, populate_existing=True)
    if user is None:
        raise ValueError("User not found.")
    return user


def set_share_with_team(session: Session, user_id: UUID, share: bool) -> User:
    user = _locked_user(session, user_id)
    if user.share_with_team == share:
        return user
    user.share_with_team = share
    if not share:
        hide_member(session, user.tenant_id, user.id)
    elif user.disabled_at is None:
        reveal_member(session, user.tenant_id, user.id)
    session.flush()
    return user


def set_disabled(session: Session, user_id: UUID, disabled: bool) -> User:
    user = _locked_user(session, user_id)
    if (user.disabled_at is not None) == disabled:
        return user
    if disabled:
        user.disabled_at = datetime.now(UTC)
        hide_member(session, user.tenant_id, user.id)
    else:
        user.disabled_at = None
        # With sharing off the user stays hidden: keep any undelivered eviction.
        if user.share_with_team:
            reveal_member(session, user.tenant_id, user.id)
    session.flush()
    return user


def _discard_uploads(session: Session, user_id: UUID, tenant_id: UUID) -> list[UUID]:
    return list(
        session.scalars(
            delete(Upload)
            .where(Upload.user_id == user_id, Upload.tenant_id == tenant_id)
            .returning(Upload.id)
        )
    )


def _join(session: Session, user: User, tenant: Tenant) -> None:
    """Point the user at `tenant`, clear a stale marker and reseed teammates."""
    from booksync.library.device_library import clear_user_library

    clear_user_library(session, user.id)
    user.tenant_id = tenant.id
    session.execute(
        delete(TeamVisibilityTombstone).where(
            TeamVisibilityTombstone.tenant_id == tenant.id,
            TeamVisibilityTombstone.user_id == user.id,
        )
    )
    bump_reseed(session, tenant.id)
    session.flush()


def join_new_user(session: Session, user: User, tenant: Tenant) -> None:
    """`user add --tenant`: the user row is new, so there is nothing to move."""
    lock_sync_state(session)
    _join(session, user, tenant)


def add_member(session: Session, tenant: Tenant, user_id: UUID) -> list[UUID]:
    """`team add`: move a solo user with an empty library into `tenant`.

    Returns the ids of discarded upload sessions so the caller can delete their
    partial files after commit.
    """
    user = _locked_user(session, user_id)
    prior = user.tenant_id
    if prior == tenant.id:
        raise ValueError("User is already a member of that tenant.")
    others = session.scalar(
        select(func.count())
        .select_from(User)
        .where(User.tenant_id == prior, User.id != user.id)
    )
    books = session.scalar(
        select(func.count())
        .select_from(Book)
        .where(Book.tenant_id == prior, Book.purged_at.is_(None))
    )
    if others or books:
        raise ValueError(
            "User's current tenant has other members or books; run "
            "`booksync team remove` first (libraries are never merged)."
        )
    discarded = _discard_uploads(session, user.id, prior)
    _join(session, user, tenant)
    return discarded


def remove_member(session: Session, tenant: Tenant, user_id: UUID) -> list[UUID]:
    """`team remove`: move the user to a new solo tenant without their old books.

    Returns the ids of discarded upload sessions (see `add_member`).
    """
    user = _locked_user(session, user_id)
    if user.tenant_id != tenant.id:
        raise ValueError("User is not a member of that tenant.")
    others = session.scalar(
        select(func.count())
        .select_from(User)
        .where(User.tenant_id == tenant.id, User.id != user.id)
    )
    if not others:
        raise ValueError("User is the sole member of that tenant.")
    solo = create_solo_tenant(session, user.username)
    from booksync.library.device_library import clear_user_library

    clear_user_library(session, user.id)
    user.tenant_id = solo.id
    discarded = _discard_uploads(session, user.id, tenant.id)
    hide_member(session, tenant.id, user.id)
    old_books = select(Book.id).where(Book.tenant_id == tenant.id)
    from booksync.sync.collections import tombstone_members

    tombstone_members(session, user_id=user.id, book_ids=old_books)
    now = datetime.now(UTC)
    for model, payload in TOMBSTONE_PAYLOADS:
        for row in session.scalars(
            select(model)
            .where(
                model.user_id == user.id,
                model.book_id.in_(old_books),
                model.deleted_at.is_(None),
            )
            .order_by(model.rev)
        ):
            values = dict.fromkeys(payload) | {"deleted_at": now}
            if model in (Annotation, BookState):
                values["field_meta"] = {}
            write_fields(session, row, values)
    session.execute(
        delete(DevicePosition).where(
            DevicePosition.user_id == user.id, DevicePosition.book_id.in_(old_books)
        )
    )
    session.flush()
    return discarded
