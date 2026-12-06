from sqlalchemy import func, select
from sqlalchemy.orm import Session

from booksync.auth.passwords import hash_password
from booksync.models import Tenant, User
from booksync.tenants import create_solo_tenant, join_new_user


def find_user(session: Session, username: str) -> User | None:
    return session.scalar(
        select(User).where(func.lower(User.username) == func.lower(username))
    )


def create_user(
    session: Session, username: str, password: str, tenant: Tenant | None = None
) -> User:
    """Create a user in `tenant` (reseeding it), or in a new solo tenant."""

    if not username or username != username.strip() or len(username) > 255:
        raise ValueError(
            "Username must contain 1 to 255 characters without surrounding whitespace."
        )
    if not password or len(password) > 4096:
        raise ValueError("Password must contain 1 to 4096 characters.")
    if tenant is None:
        user = User(
            username=username,
            password_hash=hash_password(password),
            tenant_id=create_solo_tenant(session, username).id,
        )
        session.add(user)
        session.flush()
        return user
    user = User(
        username=username, password_hash=hash_password(password), tenant_id=tenant.id
    )
    session.add(user)
    session.flush()
    join_new_user(session, user, tenant)
    return user
