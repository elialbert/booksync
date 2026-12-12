from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from booksync.api.schemas.auth import LoginInput, LoginResult, UserInfo
from booksync.auth.passwords import check_needs_rehash, hash_password, verify_password
from booksync.auth.rate_limit import LoginRateLimiter
from booksync.auth.tokens import auth_error, mint_token
from booksync.auth.users import find_user
from booksync.models import Device, User


def login(
    session: Session,
    data: LoginInput,
    limiter: LoginRateLimiter,
    ip: str,
    *,
    keep_device_name: bool = False,
) -> LoginResult:
    with limiter.attempt(data.username, ip) as reservation:
        user = find_user(session, data.username)
        # Always verify, including unknown and disabled users.
        password = data.password.get_secret_value()
        valid = verify_password(password, user.password_hash if user else None)
        if not valid or user is None or user.disabled_at is not None:
            reservation.failed = True
            raise auth_error("invalid_credentials")
        if check_needs_rehash(user.password_hash):
            # Do not overwrite a password changed concurrently through the CLI.
            session.execute(
                update(User)
                .where(User.id == user.id, User.password_hash == user.password_hash)
                .values(password_hash=hash_password(password))
            )

    device = None
    if data.device.id is not None:
        device = session.scalar(
            select(Device).where(
                Device.id == data.device.id,
                Device.user_id == user.id,
                Device.revoked_at.is_(None),
            )
        )
    if device is None:
        device = Device(user_id=user.id)
        session.add(device)
        device.name = data.device.name
    elif not keep_device_name:
        device.name = data.device.name
    device.platform = data.device.platform
    device.client_version = data.device.client_version
    # Authentication requests are activity too; throttle reuse of an existing device.
    now = datetime.now(UTC)
    session.flush()
    session.execute(
        update(Device)
        .where(
            Device.id == device.id,
            Device.user_id == user.id,
            or_(
                Device.last_seen_at.is_(None),
                Device.last_seen_at <= now - timedelta(minutes=1),
            ),
        )
        .values(last_seen_at=now)
    )
    secret, token = mint_token(session, user_id=user.id, device_id=device.id)
    token.last_used_at = now
    session.flush()
    result = LoginResult(
        token=secret,
        token_id=token.id,
        device_id=device.id,
        user=UserInfo.model_validate(user),
        scopes=token.scopes,
    )
    session.commit()
    return result
