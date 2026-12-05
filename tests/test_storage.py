import hashlib
from pathlib import Path

import pytest

from booksync.errors import ApiError
from booksync.storage import BlobStore, IncomingBlob


def test_stream_hash_install_and_read(tmp_path: Path) -> None:
    store = BlobStore(tmp_path)
    data = b"hello" * 40_000
    sha256 = hashlib.sha256(data).hexdigest()
    with IncomingBlob(tmp_path, len(data)) as incoming:
        for offset in range(0, len(data), 8192):
            incoming.write(data[offset : offset + 8192])
        assert incoming.size == len(data)
        assert incoming.finish() == sha256
        store.install(incoming, sha256)
        assert not incoming.path.exists()
    target = tmp_path / "blobs" / sha256[:2] / sha256[2:4] / sha256
    assert target.read_bytes() == data
    assert b"".join(store.chunks(sha256, 17, 90_000)) == data[17:90_017]
    assert not list((tmp_path / "tmp").iterdir())


def test_install_never_overwrites_and_cleans_duplicate(tmp_path: Path) -> None:
    store = BlobStore(tmp_path)
    sha256 = hashlib.sha256(b"original").hexdigest()
    with IncomingBlob(tmp_path, 100) as incoming:
        incoming.write(b"original")
        incoming.finish()
        store.install(incoming, sha256)
    inode = store.path(sha256).stat().st_ino
    with IncomingBlob(tmp_path, 100) as incoming:
        incoming.write(b"replacement")
        incoming.finish()
        store.install(incoming, sha256)
    assert store.path(sha256).read_bytes() == b"original"
    assert store.path(sha256).stat().st_ino == inode
    assert not list((tmp_path / "tmp").iterdir())


def test_limit_checks_before_writing_and_cleans_temp(tmp_path: Path) -> None:
    with pytest.raises(ApiError) as error:
        with IncomingBlob(tmp_path, 5) as incoming:
            incoming.write(b"12345")
            incoming.write(b"6")
    assert error.value.status == 413
    assert incoming.size == 5
    assert not incoming.path.exists()


@pytest.mark.parametrize("digest", ["../outside", "/etc/passwd", "AB" * 32, "a" * 63])
def test_blob_paths_require_verified_digest(tmp_path: Path, digest: str) -> None:
    store = BlobStore(tmp_path)
    with pytest.raises(ValueError):
        store.path(digest)
