from sqlalchemy import func, select
from sqlalchemy.orm import Session

from booksync.auth.passwords import hash_password
from booksync.models import User


def find_user(session: Session, username: str) -> User | None:
    return session.scalar(
        select(User).where(func.lower(User.username) == func.lower(username))
    )


def create_user(session: Session, username: str, password: str) -> User:
    if not username or username != username.strip() or len(username) > 255:
        raise ValueError(
            "Username must contain 1 to 255 characters without surrounding whitespace."
        )
    if not password or len(password) > 4096:
        raise ValueError("Password must contain 1 to 4096 characters.")
    user = User(username=username, password_hash=hash_password(password))
    session.add(user)
    session.flush()
    return user
