"""Server-wide tombstone, idempotency and unreferenced blob retention."""

import re
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from booksync.config import Settings
from booksync.models import (
    Annotation,
    AppliedOp,
    Blob,
    Book,
    BookFile,
    BookState,
    Collection,
    CollectionMember,
    Position,
    SyncState,
    TeamVisibilityTombstone,
    UserPref,
)
from booksync.storage import BlobStore
from booksync.sync.revisions import lock_sync_state


def reset_epoch(session: Session) -> None:
    lock_sync_state(session)
    session.execute(
        update(SyncState).where(SyncState.id == 1).values(epoch=secrets.token_hex(16))
    )
    session.commit()


def prune(
    session: Session, settings: Settings, *, now: datetime | None = None
) -> dict[str, int]:
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(days=settings.tombstone_retention_days)
    lock_sync_state(session)
    from booksync.library.device_library import prune_activity

    prune_activity(session, now=now)
    highest = 0
    counts = {}
    for model, column in (
        (CollectionMember, CollectionMember.deleted_at),
        (Collection, Collection.deleted_at),
        (UserPref, UserPref.deleted_at),
        (Annotation, Annotation.deleted_at),
        (BookState, BookState.deleted_at),
        (Position, Position.deleted_at),
        (Book, Book.purged_at),
        (TeamVisibilityTombstone, TeamVisibilityTombstone.updated_at),
    ):
        revs = session.scalars(
            delete(model).where(column < cutoff).returning(model.rev)
        ).all()
        counts[model.__tablename__] = len(revs)
        highest = max(highest, max(revs, default=0))
    session.execute(
        update(SyncState)
        .where(SyncState.id == 1)
        .values(min_valid_rev=func.greatest(SyncState.min_valid_rev, highest))
    )
    counts["applied_ops"] = session.execute(
        delete(AppliedOp).where(AppliedOp.created_at < now - timedelta(days=30))
    ).rowcount
    # Upload installation takes this same lock. References cannot appear between
    # checking a blob and removing it, including re-imports of old orphan blobs.
    unreferenced = (
        ~select(BookFile.id).where(BookFile.blob_sha256 == Blob.sha256).exists(),
        ~select(Book.id).where(Book.cover_sha256 == Blob.sha256).exists(),
    )
    digests = session.scalars(
        delete(Blob)
        .where(Blob.created_at < now - timedelta(hours=1), *unreferenced)
        .returning(Blob.sha256)
    ).all()
    store = BlobStore(settings.data_dir)
    for digest in digests:
        store.path(digest).unlink(missing_ok=True)
    # A failed upload can leave a file without even a blobs row.
    known = set(session.scalars(select(Blob.sha256)))
    for path in (settings.data_dir / "blobs").glob("*/*/*"):
        if (
            re.fullmatch(r"[0-9a-f]{64}", path.name) is not None
            and path.name not in known
            and path.is_file()
            and path.stat().st_mtime < (now - timedelta(hours=1)).timestamp()
            and path == store.path(path.name)
        ):
            path.unlink()
    counts["blobs"] = len(digests)
    session.commit()
    return counts
