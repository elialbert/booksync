from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError

# argon2-cffi's RFC 9106 low-memory defaults: Argon2id, 64 MiB, 3 passes.
_hasher = PasswordHasher(type=Type.ID)
_dummy_hash = _hasher.hash("booksync dummy password; never a credential")


def hash_password(password: str) -> str:
    return _hasher.hash(password)


def check_needs_rehash(password_hash: str) -> bool:
    return _hasher.check_needs_rehash(password_hash)


def verify_password(password: str, password_hash: str | None) -> bool:
    """Missing users still perform a full Argon2 verification."""
    try:
        valid = _hasher.verify(password_hash or _dummy_hash, password)
    except (VerificationError, InvalidHashError):
        return False
    return valid and password_hash is not None
