"""Account-scoped residency intents, inventory, snapshots and diagnostics (§21)."""

from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal
from uuid import UUID, uuid4

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    model_validator,
)
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.auth.dependencies import Principal, tenant_read_snapshot
from booksync.auth.management import get_device
from booksync.errors import ApiError
from booksync.models import (
    AppliedOp,
    Book,
    BookFile,
    Device,
    SyncState,
)
from booksync.models import (
    DeviceLibraryActivity as Activity,
)
from booksync.models import (
    DeviceLibraryIntent as Intent,
)
from booksync.models import (
    DeviceLibraryReport as Report,
)
from booksync.sync.cursors import expired
from booksync.sync.operations import validation_failure
from booksync.sync.push import op_error, payload_hash
from booksync.sync.revisions import allocate_rev, locked_tenant_id

Revision = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]


class Envelope(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    epoch: str = Field(min_length=1)
    tenant_id: UUID
    items: list


class IntentItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_id: UUID
    book_id: UUID
    desired_state: Literal["pinned", "evicted"] | None
    base_rev: Revision = 0


class ReportItem(BaseModel):
    model_config = ConfigDict(extra="forbid")
    op_id: UUID
    book_id: UUID
    observation_seq: Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
    present: StrictBool
    file_sha256: str | None = Field(pattern=r"^[0-9a-fA-F]{64}$")
    desired_rev: Revision
    outcome: Literal["downloaded", "evicted", "failed", "skipped", "observed"]
    reason: str | None

    @model_validator(mode="after")
    def valid_observation(self):
        reasons = {
            "failed": {
                "network_error",
                "storage_full",
                "checksum_mismatch",
                "book_removed",
                "file_unavailable",
                "io_error",
            },
            "skipped": {"local_only", "unsynced_data", "book_in_use", "intent_changed"},
        }
        if (
            self.present != (self.file_sha256 is not None)
            or self.outcome == "downloaded"
            and not self.present
            or self.outcome == "evicted"
            and self.present
            or self.reason not in reasons.get(self.outcome, {None})
        ):
            raise ValueError("Invalid report field combination.")
        if self.file_sha256 is not None:
            self.file_sha256 = self.file_sha256.lower()
        return self


def invalid(code="validation_failed", status=422, reason=None):
    return ApiError(
        status,
        code,
        "Invalid device library request",
        "Device library request failed validation.",
        reason=reason,
    )


def desired(row: Intent | None) -> dict:
    if row is None:
        return {
            "state": None,
            "rev": 0,
            "actor": None,
            "actor_device_id": None,
            "actor_token_id": None,
            "updated_at": None,
        }
    return {
        "state": row.desired_state,
        "rev": row.rev,
        "actor": row.actor,
        "actor_device_id": str(row.actor_device_id),
        "actor_token_id": str(row.actor_token_id),
        "updated_at": row.updated_at.isoformat(),
    }


def target(session, principal, device_id, *, mutation=False, report=False):
    device = get_device(session, principal.user_id, device_id)
    session.refresh(device)
    if mutation:
        if report:
            if (
                principal.token_kind != "device"
                or principal.device_id != device_id
                or device.platform not in {"ios", "android", "other"}
            ):
                raise invalid("forbidden", 403)
        elif principal.token_kind not in {"device", "agent"}:
            raise invalid("forbidden", 403)
        if device.revoked_at is not None:
            raise invalid("gone", 410)
        if not report and not device.library_management_supported:
            raise invalid("device_library_unsupported", 409)
    return device


def check_context(state, tenant_id, epoch, requested_tenant, above_head=False):
    tenant_changed = str(requested_tenant) != str(tenant_id)
    epoch_changed = epoch != state.epoch or above_head
    if tenant_changed or epoch_changed:
        raise expired(
            "tenant_and_epoch_changed"
            if tenant_changed and epoch_changed
            else "tenant_changed"
            if tenant_changed
            else "epoch_changed"
        )


def parse_envelope(raw: object, report: bool) -> Envelope:
    try:
        # UUID JSON strings are accepted while numeric fields remain strictly typed.
        if isinstance(raw, dict) and isinstance(raw.get("tenant_id"), str):
            raw = {**raw, "tenant_id": UUID(raw["tenant_id"])}
        data = Envelope.model_validate(raw)
    except ValidationError as exc:
        if any(error["type"] == "extra_forbidden" for error in exc.errors()):
            raise invalid("unknown_field") from exc
        raise invalid() from exc
    except ValueError as exc:
        raise invalid() from exc
    if not (0 if report else 1) <= len(data.items) <= 100:
        raise invalid()
    seen = set()
    for item in data.items:
        if isinstance(item, dict):
            try:
                book_id = UUID(str(item.get("book_id")))
            except ValueError:
                continue
            if book_id in seen:
                raise invalid()
            seen.add(book_id)
    return data


def prune_activity(session, *, now=None, device=None):
    now = now or datetime.now(UTC)
    session.execute(
        delete(Activity).where(Activity.created_at < now - timedelta(days=30))
    )
    excess = select(Device.id).where(
        Device.id == Activity.device_id,
        Activity.seq <= Device.library_activity_seq - 1000,
    )
    if device is not None:
        excess = excess.where(Device.id == device.id)
    session.execute(
        delete(Activity)
        .where(excess.exists())
        .execution_options(synchronize_session=False)
    )


def clear_user_library(session, user_id):
    # Preserve the namespace/hash to prevent old requests executing again, while
    # erasing residency payloads even if the user later rejoins the same tenant.
    for stored in session.scalars(
        select(AppliedOp).where(
            AppliedOp.user_id == user_id, AppliedOp.result.has_key("book_id")
        )
    ):
        stored.result = {
            "op_id": stored.result.get("op_id"),
            "book_id": stored.result["book_id"],
            "status": "gone",
        }
        stored.rev = None
    for model in (Intent, Report, Activity):
        session.execute(delete(model).where(model.user_id == user_id))
    # Keep activity sequence numbers monotonic across tenant rejoins, so old
    # activity cursors cannot refer to new events.
    session.execute(
        update(Device)
        .where(Device.user_id == user_id)
        .values(
            library_management_supported=False,
            library_last_reported_at=None,
            library_report_generation=0,
        )
    )


def record_event(session, principal, tenant_id, device, book_id, event, **values):
    device.library_activity_seq += 1
    session.add(
        Activity(
            id=uuid4(),
            seq=device.library_activity_seq,
            user_id=principal.user_id,
            tenant_id=tenant_id,
            device_id=device.id,
            book_id=book_id,
            payload={
                "event": event,
                "actor": "user" if principal.token_kind == "device" else "agent",
                "actor_device_id": str(principal.device_id),
                "actor_token_id": str(principal.token.id),
                **values,
            },
            created_at=datetime.now(UTC),
        )
    )


def apply_intent(session, principal, tenant_id, device, item):
    key = (principal.user_id, tenant_id, device.id, item.book_id)
    row = session.get(Intent, key)
    if "base_rev" in item.model_fields_set and item.base_rev != (row.rev if row else 0):
        return {
            "status": "conflict",
            "desired": desired(row),
            "error": op_error(
                item.op_id, "conflict", invalid("precondition_failed", 409)
            )["error"],
        }
    if row is None and item.desired_state is None:
        return {"status": "applied", "desired": desired(None)}
    actor = "user" if principal.token_kind == "device" else "agent"
    values = {
        "desired_state": item.desired_state,
        "actor": actor,
        "actor_device_id": principal.device_id,
        "actor_token_id": principal.token.id,
    }
    if row is None and item.desired_state is None:
        # Clearing an intent that does not exist changes nothing: no row, rev or event.
        pass
    elif row is None or any(
        getattr(row, key) != value for key, value in values.items()
    ):
        if row is None:
            row = Intent(
                user_id=principal.user_id,
                tenant_id=tenant_id,
                device_id=device.id,
                book_id=item.book_id,
            )
            session.add(row)
        for key, value in values.items():
            setattr(row, key, value)
        with session.no_autoflush:
            row.rev = allocate_rev(session)
        row.updated_at = datetime.now(UTC)
        record_event(
            session,
            principal,
            tenant_id,
            device,
            item.book_id,
            "intent_cleared" if item.desired_state is None else "intent_set",
            desired_rev=row.rev,
            desired_state=item.desired_state,
        )
    return {"status": "applied", "desired": desired(row)}


def apply_report(session, principal, tenant_id, device, item):
    key = (principal.user_id, tenant_id, device.id, item.book_id)
    row = session.get(Report, key)
    if row is not None and item.observation_seq <= row.observation_seq:
        return {
            "status": "conflict",
            "observation_seq": row.observation_seq,
            "error": op_error(
                item.op_id, "conflict", invalid("precondition_failed", 409)
            )["error"],
        }
    if item.present:
        digest = session.scalar(
            select(BookFile.blob_sha256).where(
                BookFile.tenant_id == tenant_id,
                BookFile.book_id == item.book_id,
                BookFile.role == "epub",
            )
        )
        if item.file_sha256 != digest:
            raise invalid("checksum_mismatch")
    values = item.model_dump(exclude={"op_id", "book_id", "observation_seq"})
    changed = row is None or any(
        getattr(row, key) != value for key, value in values.items()
    )
    if row is None:
        row = Report(
            user_id=principal.user_id,
            tenant_id=tenant_id,
            device_id=device.id,
            book_id=item.book_id,
        )
        session.add(row)
    for key, value in values.items():
        setattr(row, key, value)
    row.observation_seq = item.observation_seq
    row.reported_at = datetime.now(UTC)
    if changed:
        device.library_report_generation += 1
        record_event(
            session,
            principal,
            tenant_id,
            device,
            item.book_id,
            "device_report",
            **{
                key: values[key]
                for key in ("desired_rev", "outcome", "reason", "present")
            },
        )
    return {
        "status": "applied",
        "observation_seq": row.observation_seq,
        "reported_at": row.reported_at.isoformat(),
    }


def write_batch(
    session: Session, principal: Principal, device_id: UUID, raw, *, report=False
):
    from booksync.auth.dependencies import recheck_write_auth

    data = parse_envelope(raw, report)
    tenant_id = locked_tenant_id(session, principal.user_id)
    recheck_write_auth(session, principal)
    state = session.get(SyncState, 1, populate_existing=True)
    assert state is not None
    revisions = [
        item.get("desired_rev" if report else "base_rev", 0)
        for item in data.items
        if isinstance(item, dict)
    ]
    check_context(
        state,
        tenant_id,
        data.epoch,
        data.tenant_id,
        any(
            type(value) is int and state.head_rev < value <= 2**63 - 1
            for value in revisions
        ),
    )
    device = target(session, principal, device_id, mutation=True, report=report)
    now = datetime.now(UTC)
    session.execute(
        delete(AppliedOp).where(AppliedOp.created_at < now - timedelta(days=30))
    )
    if report:
        device.library_management_supported = True
        device.library_last_reported_at = now
    results = []
    result: dict
    for raw_item in data.items:
        op_id = raw_item.get("op_id") if isinstance(raw_item, dict) else None
        book_id = raw_item.get("book_id") if isinstance(raw_item, dict) else None
        try:
            with session.begin_nested():
                item = (ReportItem if report else IntentItem).model_validate(raw_item)
                op_id, book_id = str(item.op_id), str(item.book_id)
                digest = payload_hash(
                    {
                        "family": "library_report" if report else "library_intent",
                        "target": str(device_id),
                        "epoch": data.epoch,
                        "tenant": str(tenant_id),
                        "item": {k: v for k, v in raw_item.items() if k != "op_id"},
                    }
                )
                stored = session.get(AppliedOp, (principal.user_id, item.op_id))
                if stored is not None and stored.payload_hash != digest:
                    raise invalid("op_id_reused")
                book = session.scalar(
                    select(Book.id).where(
                        Book.id == item.book_id,
                        Book.tenant_id == tenant_id,
                        Book.purged_at.is_(None),
                    )
                )
                if book is None or stored is not None and stored.tenant_id != tenant_id:
                    result = {"op_id": op_id, "book_id": book_id, "status": "gone"}
                    if stored is not None:
                        result["replayed"] = True
                elif stored is not None:
                    result = {**stored.result, "replayed": True}
                else:
                    details = (apply_report if report else apply_intent)(
                        session, principal, tenant_id, device, item
                    )
                    result = {"op_id": op_id, "book_id": book_id, **details}
                if stored is None:
                    session.add(
                        AppliedOp(
                            user_id=principal.user_id,
                            tenant_id=tenant_id,
                            op_id=item.op_id,
                            payload_hash=digest,
                            result=result,
                            rev=result.get("desired", {}).get("rev"),
                        )
                    )
                session.flush()
        except ValidationError as exc:
            result = {
                **op_error(op_id, "rejected", validation_failure(exc)),
                "book_id": book_id,
            }
        except (ValueError, UnicodeError):
            result = {**op_error(op_id, "rejected", invalid()), "book_id": book_id}
        except ApiError as exc:
            result = {**op_error(op_id, "rejected", exc), "book_id": book_id}
        results.append(result)
    prune_activity(session, device=device)
    head = session.scalar(select(SyncState.head_rev).where(SyncState.id == 1))
    session.commit()
    return {"results": results, **({} if report else {"head_rev": head})}


def read_library(
    session: Session,
    principal: Principal,
    device_id: UUID,
    *,
    route="library",
    limit=100,
    page_token=None,
    since_rev=None,
):
    with tenant_read_snapshot(session, principal.user_id) as tenant_id:
        device = target(session, principal, device_id)
        state = session.get(SyncState, 1)
        assert state is not None
        if since_rev is not None and since_rev > state.head_rev:
            raise expired("epoch_changed")
        binding = {
            "route": route,
            "user": str(principal.user_id),
            "tenant": str(tenant_id),
            "device": str(device_id),
            "epoch": state.epoch,
            "since": since_rev,
        }
        page = None
        if page_token:
            page = decode_page_token(page_token)
            expected = (
                {*binding, "last", "max_seq"}
                if route == "activity"
                else {*binding, "last", "head", "generation"}
            )
            if set(page) != expected or any(
                page.get(key) != binding[key]
                for key in ("route", "user", "device", "since")
            ):
                raise invalid("bad_request", 400)
            if not isinstance(page.get("epoch"), str) or not isinstance(
                page.get("tenant"), str
            ):
                raise invalid("bad_request", 400)
            try:
                UUID(page["tenant"])
                if not page["epoch"] or (
                    page["since"] is not None and type(page["since"]) is not int
                ):
                    raise ValueError
            except ValueError as exc:
                raise invalid("bad_request", 400) from exc
            check_context(state, tenant_id, page["epoch"], page["tenant"])
            try:
                if route == "activity":
                    if any(
                        type(page[key]) is not int or page[key] < 0
                        for key in ("last", "max_seq")
                    ):
                        raise ValueError
                else:
                    UUID(page["last"])
                    if any(
                        type(page[key]) is not int or page[key] < 0
                        for key in ("head", "generation")
                    ):
                        raise ValueError
            except (ValueError, TypeError, AttributeError) as exc:
                raise invalid("bad_request", 400) from exc
            if route != "activity" and (
                page["head"] != state.head_rev
                or page["generation"] != device.library_report_generation
            ):
                raise invalid("precondition_failed", 409, "library_changed")
        if route == "activity":
            maximum = page["max_seq"] if page else device.library_activity_seq
            query = (
                select(Activity)
                .join(
                    Book,
                    (Book.id == Activity.book_id)
                    & (Book.tenant_id == Activity.tenant_id),
                )
                .where(
                    Activity.user_id == principal.user_id,
                    Activity.tenant_id == tenant_id,
                    Activity.device_id == device_id,
                    Activity.seq <= maximum,
                    Activity.seq > device.library_activity_seq - 1000,
                    Activity.created_at >= datetime.now(UTC) - timedelta(days=30),
                    Book.purged_at.is_(None),
                )
            )
            if page:
                query = query.where(Activity.seq < page["last"])
            rows = session.scalars(
                query.order_by(Activity.seq.desc()).limit(limit + 1)
            ).all()
            events = [
                {
                    "id": str(row.id),
                    "seq": row.seq,
                    "device_id": str(device_id),
                    "book_id": str(row.book_id),
                    **row.payload,
                    "created_at": row.created_at.isoformat(),
                }
                for row in rows[:limit]
            ]
            token = (
                encode_page_token(
                    {**binding, "max_seq": maximum, "last": rows[limit - 1].seq}
                )
                if len(rows) > limit
                else None
            )
            return {"events": events, "next_page_token": token}
        match = (
            (Intent.user_id == principal.user_id)
            & (Intent.tenant_id == tenant_id)
            & (Intent.device_id == device_id)
            & (Intent.book_id == Book.id)
        )
        report_match = (
            (Report.user_id == principal.user_id)
            & (Report.tenant_id == tenant_id)
            & (Report.device_id == device_id)
            & (Report.book_id == Book.id)
        )
        query = (
            select(Book, Intent, Report)
            .outerjoin(Intent, match)
            .outerjoin(Report, report_match)
            .where(Book.tenant_id == tenant_id, Book.purged_at.is_(None))
        )
        if route == "desired":
            query = query.where(Intent.rev.is_not(None))
            if since_rev is not None:
                query = query.where(Intent.rev > since_rev)
        if page:
            query = query.where(Book.id > UUID(page["last"]))
        rows = session.execute(query.order_by(Book.id).limit(limit + 1)).all()
        items = []
        for book, intent, observation in rows[:limit]:
            item = {
                "book_id": str(book.id),
                "removed": book.removed_at is not None,
                "desired": desired(intent),
            }
            if route == "library":
                item["on_device"] = (
                    None
                    if observation is None
                    else {
                        **{
                            key: getattr(observation, key)
                            for key in (
                                "present",
                                "file_sha256",
                                "observation_seq",
                                "desired_rev",
                                "outcome",
                                "reason",
                            )
                        },
                        "reported_at": observation.reported_at.isoformat(),
                    }
                )
            items.append(item)
        token = (
            encode_page_token(
                {
                    **binding,
                    "head": state.head_rev,
                    "generation": device.library_report_generation,
                    "last": str(rows[limit - 1][0].id),
                }
            )
            if len(rows) > limit
            else None
        )
        return {
            "device_id": str(device_id),
            "tenant_id": str(tenant_id),
            "epoch": state.epoch,
            "head_rev": state.head_rev,
            "items": items,
            "next_page_token": token,
        }
