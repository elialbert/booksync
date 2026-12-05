"""Shared persistence helpers for feed writers holding the sync_state lock."""

from datetime import UTC, datetime

from sqlalchemy.orm import Session

from booksync.sync.revisions import allocate_rev


def write_fields(session: Session, row, values: dict) -> set[str]:
    """Apply changed fields together, allocating one rev only for a real change.

    The caller decides conflicts before passing accepted values here, and owns
    adding/flushing the row and recording any per-field provenance.
    """
    changed = {key for key, value in values.items() if getattr(row, key) != value}
    if row.rev is None or changed:
        row.rev = allocate_rev(session)
        row.updated_at = datetime.now(UTC)
        for key in changed:
            setattr(row, key, values[key])
    return changed
