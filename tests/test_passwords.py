from booksync.auth.passwords import hash_password, verify_password


def test_argon2id_salts_and_verification() -> None:
    first = hash_password("a password")
    second = hash_password("a password")
    assert first.startswith("$argon2id$")
    assert first != second
    assert verify_password("a password", first)
    assert not verify_password("a different password", first)
    assert not verify_password("booksync dummy password; never a credential", None)
    assert not verify_password("a password", "invalid hash")
