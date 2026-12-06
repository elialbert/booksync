import logging

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from booksync.config import Settings
from booksync.epub.text import extract_text
from booksync.models import BookFile, BookText
from booksync.storage import BlobStore

logger = logging.getLogger(__name__)


def index_pending(session: Session, settings: Settings) -> None:
    """Sweep pending files; each claim, its chunks and state commit together.

    A file's row lock stays held during extraction. Other workers skip it, and
    a crash rolls back the claim so the next startup/poll can retry it.
    """
    store = BlobStore(settings.data_dir)
    while True:
        file = session.scalar(
            select(BookFile)
            .where(BookFile.index_state == "pending", BookFile.role == "epub")
            .order_by(BookFile.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if file is None:
            session.commit()
            return
        try:
            with session.begin_nested():
                exists = session.scalar(
                    select(BookText.seq)
                    .where(BookText.blob_sha256 == file.blob_sha256)
                    .limit(1)
                )
                # book_text is global per blob: another tenant's copy of the
                # same bytes may already have indexed it (or be doing so now).
                if exists is None:
                    batch = []
                    for seq, chunk in enumerate(
                        extract_text(store.path(file.blob_sha256))
                    ):
                        batch.append(
                            dict(
                                blob_sha256=file.blob_sha256,
                                seq=seq,
                                spine_index=chunk.spine_index,
                                href=chunk.href,
                                char_start=chunk.char_start,
                                text=chunk.text,
                            )
                        )
                        if len(batch) == 100:
                            session.execute(
                                insert(BookText).on_conflict_do_nothing(), batch
                            )
                            batch.clear()
                    if batch:
                        session.execute(
                            insert(BookText).on_conflict_do_nothing(), batch
                        )
                file.index_state = "ready"
                session.flush()
        except Exception:
            logger.exception("Text indexing failed for blob %s", file.blob_sha256)
            file.index_state = "failed"
        session.commit()
