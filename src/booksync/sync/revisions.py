from sqlalchemy import select, update
from sqlalchemy.orm import Session

from booksync.models import SyncState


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
