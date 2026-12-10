"""User preferences (§23): per-key last writer wins, with optional base revisions."""

import json
from datetime import UTC, datetime
from uuid import UUID, uuid5

from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import func, select, tuple_
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from booksync.auth.dependencies import (
    Principal,
    recheck_write_auth,
    tenant_read_snapshot,
)
from booksync.errors import ApiError
from booksync.library.serialize import _time
from booksync.models import SyncState, UserPref
from booksync.sync.cursors import expired
from booksync.sync.revisions import allocate_rev, lock_sync_state

MAX_PREF_KEY_LENGTH = 128
MAX_PREF_VALUE_BYTES = 4096
MAX_PREF_VALUE_DEPTH = 16
MAX_PREFS_PER_USER = 512
MAX_PREF_CHANGES = 512

KEY_PATTERN = r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+$"
SCOPE_PATTERN = r"^(global|device_type:[a-z][a-z0-9_]{0,31})$"

# Client-local settings, matched on a key's last segment in any namespace.
NEVER_SYNC_NAMES = frozenset({"keep_awake", "brightness", "screen_brightness"})


def canonical(value: object) -> str:
    return json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def too_deep(value: object) -> bool:
    level = [value]
    for _ in range(MAX_PREF_VALUE_DEPTH + 1):
        level = [item for item in level if isinstance(item, (dict, list))]
        if not level:
            return False
        level = [
            child
            for item in level
            for child in (item.values() if isinstance(item, dict) else item)
        ]
    return True


class PrefChange(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(pattern=KEY_PATTERN, max_length=MAX_PREF_KEY_LENGTH)
    scope: str = Field(pattern=SCOPE_PATTERN)
    # Required, so a forgotten value is never mistaken for a delete (null).
    value: object
    base_rev: int | None = Field(default=None, strict=True, ge=0, le=2**63 - 1)

    @field_validator("value")
    @classmethod
    def bounded(cls, value: object) -> object:
        # Depth first: encoding a deeply nested value could exhaust the stack.
        if too_deep(value):
            raise ValueError("Value is nested too deeply")
        if len(canonical(value).encode()) > MAX_PREF_VALUE_BYTES:
            raise ValueError("Value is too large")
        return value


class PrefPatch(BaseModel):
    model_config = ConfigDict(extra="forbid")

    epoch: str | None = None
    changes: list[PrefChange] = Field(min_length=1, max_length=MAX_PREF_CHANGES)


def rest_pref(row: UserPref) -> dict:
    result: dict = {
        "key": row.key,
        "scope": row.scope,
        "rev": row.rev,
        "deleted": row.deleted_at is not None,
    }
    if row.deleted_at is None:
        result.update(value=row.value, updated_at=_time(row.updated_at))
    return result


def pref_entity(row: UserPref) -> dict:
    data = rest_pref(row)
    return {
        "type": "pref",
        "id": str(uuid5(row.user_id, f"{row.scope}/{row.key}")),
        "rev": data.pop("rev"),
        "deleted": data.pop("deleted"),
        "data": data,
    }


def read_prefs(session: Session, user_id: UUID, since: int | None) -> dict:
    with tenant_read_snapshot(session, user_id):
        state = session.get(SyncState, 1)
        assert state is not None
        query = select(UserPref).where(UserPref.user_id == user_id)
        if since is None:
            query = query.where(UserPref.deleted_at.is_(None))
        elif since > state.head_rev:
            raise expired("epoch_changed")
        elif since < state.min_valid_rev:
            raise expired("pruned")
        else:
            query = query.where(UserPref.rev > since)
        rows = session.scalars(query.order_by(UserPref.rev))
        return {
            "prefs": [rest_pref(row) for row in rows],
            "epoch": state.epoch,
            "head_rev": state.head_rev,
        }


def reject_changes(changes: list[PrefChange]) -> None:
    errors = []
    seen = set()
    for index, change in enumerate(changes):
        if change.key.rsplit(".", 1)[-1] in NEVER_SYNC_NAMES:
            errors.append({"path": f"changes[{index}].key", "code": "never_synced"})
        if (change.scope, change.key) in seen:
            errors.append({"path": f"changes[{index}].key", "code": "duplicate"})
        seen.add((change.scope, change.key))
    if errors:
        raise ApiError(
            422,
            "validation_failed",
            "Invalid request",
            "A preference is client-local or repeated.",
            errors=errors,
        )


def write_prefs(
    session: Session, principal: Principal, patch: PrefPatch, if_match: int | None
) -> dict:
    """Apply every change or none. `if_match` is the default `base_rev`."""
    reject_changes(patch.changes)
    user_id, device_id = principal.user_id, principal.device_id
    lock_sync_state(session)
    recheck_write_auth(session, principal)
    state = session.get(SyncState, 1)
    assert state is not None
    bases = [
        if_match if change.base_rev is None else change.base_rev
        for change in patch.changes
    ]
    if (patch.epoch is not None and patch.epoch != state.epoch) or any(
        base is not None and base > state.head_rev for base in bases
    ):
        raise expired("epoch_changed")
    rows = {
        (row.scope, row.key): row
        for row in session.scalars(
            select(UserPref).where(
                UserPref.user_id == user_id,
                tuple_(UserPref.scope, UserPref.key).in_(
                    [(change.scope, change.key) for change in patch.changes]
                ),
            )
        )
    }
    pending = []
    conflicts = []
    errors = []
    added = 0
    for index, (change, base) in enumerate(zip(patch.changes, bases, strict=True)):
        row = rows.get((change.scope, change.key))
        live = row is not None and row.deleted_at is None
        # Compare encodings: Python considers 1, 1.0 and true equal.
        if canonical(row.value if row else None) == canonical(change.value):
            continue
        if (
            row is not None
            and base is not None
            and row.rev > base
            and row.device_id != device_id
        ):
            conflicts.append(rest_pref(row))
            errors.append({"path": f"changes[{index}]", "code": "conflict"})
            continue
        added += (change.value is not None) - live
        pending.append(change)
    if conflicts:
        raise ApiError(
            409,
            "precondition_failed",
            "Precondition failed",
            "A preference changed since the supplied revision",
            errors=errors,
            entity={"prefs": conflicts},
        )
    if added > 0:
        count = session.scalar(
            select(func.count())
            .select_from(UserPref)
            .where(UserPref.user_id == user_id, UserPref.deleted_at.is_(None))
        )
        assert count is not None
        if count + added > MAX_PREFS_PER_USER:
            raise ApiError(
                422,
                "pref_limit_reached",
                "Limit reached",
                "Preference limit reached.",
            )
    now = datetime.now(UTC)
    for change in pending:
        values = {
            "rev": allocate_rev(session),
            "value": change.value,
            "device_id": device_id,
            "updated_at": now,
            "deleted_at": now if change.value is None else None,
        }
        # Not an ORM update, which would skip a change from 1 to true as equal.
        rows[(change.scope, change.key)] = session.scalars(
            insert(UserPref)
            .values(user_id=user_id, scope=change.scope, key=change.key, **values)
            .on_conflict_do_update(
                index_elements=["user_id", "scope", "key"], set_=values
            )
            .returning(UserPref),
            execution_options={"populate_existing": True},
        ).one()
    result = []
    for change in patch.changes:
        row = rows.get((change.scope, change.key))
        result.append(
            rest_pref(row)
            if row is not None
            # Deleting a key the server never had changes nothing.
            else {"key": change.key, "scope": change.scope, "rev": 0, "deleted": True}
        )
    session.commit()
    return {"prefs": result}
