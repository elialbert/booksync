"""Immutable, content-addressed files on the local data volume."""

import hashlib
import os
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO
from uuid import UUID

from booksync.errors import ApiError

CHUNK_SIZE = 64 * 1024


def upload_path(data_dir: Path, upload_id: UUID) -> Path:
    return data_dir / "uploads" / str(upload_id)


class IncomingBlob:
    """Bounded streaming write; always use as a context manager for cleanup."""

    def __init__(self, data_dir: Path, max_size: int):
        scratch = data_dir / "tmp"
        scratch.mkdir(parents=True, exist_ok=True)
        self.file = tempfile.NamedTemporaryFile(dir=scratch, delete=False)
        self.path = Path(self.file.name)
        self.max_size = max_size
        self.size = 0
        self.digest = hashlib.sha256()

    def __enter__(self) -> "IncomingBlob":
        return self

    def __exit__(self, *args: object) -> None:
        self.file.close()
        self.path.unlink(missing_ok=True)

    def write(self, chunk: bytes) -> None:
        if self.size + len(chunk) > self.max_size:
            raise ApiError(
                413, "payload_too_large", "Payload too large", "Upload too large"
            )
        self.file.write(chunk)
        self.digest.update(chunk)
        self.size += len(chunk)

    def finish(self) -> str:
        self.file.flush()
        self.file.close()
        return self.digest.hexdigest()


class BlobStore:
    def __init__(self, data_dir: Path):
        self.data_dir = data_dir

    def path(self, sha256: str) -> Path:
        # Even internal callers must not turn an unverified digest into a path.
        if re.fullmatch(r"[0-9a-f]{64}", sha256) is None:
            raise ValueError("Invalid blob digest")
        return self.data_dir / "blobs" / sha256[:2] / sha256[2:4] / sha256

    def install(self, source: IncomingBlob | Path, sha256: str) -> None:
        source_path = source.path if isinstance(source, IncomingBlob) else source
        target = self.path(sha256)
        target.parent.mkdir(parents=True, exist_ok=True)
        # rename() overwrites on POSIX. link + unlink is an atomic no-clobber
        # move on the same volume: readers see either no file or complete bytes.
        # In particular, a concurrent upload can never replace an existing blob.
        try:
            os.link(source_path, target)
        except FileExistsError:
            pass
        source_path.unlink()

    def open(self, sha256: str) -> BinaryIO:
        return self.path(sha256).open("rb")

    def chunks(self, sha256: str, start: int, length: int) -> Iterator[bytes]:
        with self.open(sha256) as source:
            source.seek(start)
            while length:
                chunk = source.read(min(CHUNK_SIZE, length))
                if not chunk:
                    raise OSError("Stored blob is truncated")
                length -= len(chunk)
                yield chunk
