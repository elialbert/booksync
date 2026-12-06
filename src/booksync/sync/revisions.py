from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.orm import Session

from booksync.models import SyncState, User


def lock_sync_state(session: Session) -> None:
    """Serialize decisions as well as writes; the lock lasts until commit."""
    session.execute(
        select(SyncState.id).where(SyncState.id == 1).with_for_update()
    ).one()


def allocate_rev(session: Session) -> int:
    """Allocate a revision in the caller's transaction, never committing here."""
    return session.execute(
        update(SyncState)
        .where(SyncState.id == 1)
        .values(head_rev=SyncState.head_rev + 1)
        .returning(SyncState.head_rev)
    ).scalar_one()


def locked_tenant_id(session: Session, user_id: UUID) -> UUID:
    """Take the sync_state lock, then read the caller's tenant from the database.

    Team moves hold the same lock, so the tenant cannot change before commit,
    and a request authenticated just before a move never writes as the old
    tenant (the principal's cached `User` may predate the move).
    """
    lock_sync_state(session)
    return session.execute(
        select(User.tenant_id).where(User.id == user_id)
    ).scalar_one()
