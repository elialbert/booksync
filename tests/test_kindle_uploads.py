import hashlib
import shutil
import signal
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from booksync.converter import ConversionServer, SocketConverter, conversion_failed
from booksync.errors import ApiError
from booksync.library import upload
from booksync.models import Blob, Book, BookFile, Tenant, Upload, User
from booksync.search.indexer import index_pending
from booksync.storage import BlobStore
from booksync.sync.operations import Operation, resolve_book
from booksync.sync.prune import prune

KINDLE = bytes(60) + b"BOOKMOBI" + b"original Kindle bytes"


def digest(data):
    return hashlib.sha256(data).hexdigest()


class FakeConverter:
    def __init__(self, data):
        self.data = data
        self.calls = 0

    def convert(self, source, output):
        self.calls += 1
        assert source.read_bytes()[60:68] == b"BOOKMOBI"
        if isinstance(self.data, Exception):
            raise self.data
        output.write(self.data)


@pytest.fixture
def converted(client, epub_factory):
    fake = FakeConverter(epub_factory("Converted Kindle book"))
    client.app.state.converter = fake
    return fake


def start(client, user, data=KINDLE, filename="book.azw3"):
    return client.post(
        "/v1/uploads",
        headers=user.headers,
        json={"sha256": digest(data), "size": len(data), "filename": filename},
    )


def finish(client, user, upload_id, data=KINDLE):
    return client.patch(
        f"/v1/uploads/{upload_id}",
        headers={
            **user.headers,
            "Upload-Offset": "0",
            "Content-Type": "application/offset+octet-stream",
        },
        content=data,
    )


def send(client, user, data=KINDLE, *, path="single", filename="book.azw3"):
    if path == "single":
        return client.post(
            "/v1/books",
            headers=user.headers,
            files={"file": (filename, data, "application/octet-stream")},
        )
    created = start(client, user, data, filename)
    assert created.status_code == 201, created.text
    return finish(client, user, created.json()["id"], data)


@pytest.mark.parametrize("path", ["single", "resumable"])
@pytest.mark.parametrize(
    "filename", ["book.mobi", "book.azw", "book.azw3", "disguised.epub", "no-extension"]
)
def test_kindle_success_detected_by_magic(
    client, db_engine, library_users, converted, path, filename
):
    user = library_users[0]
    response = send(client, user, path=path, filename=filename)
    assert response.status_code == 201, response.text
    book = response.json()["book"]
    assert book["title"] == "Converted Kindle book"
    assert book["file"]["sha256"] == digest(converted.data)
    assert (
        client.get(book["file"]["url"], headers=user.headers).content == converted.data
    )
    assert (
        client.get(f"/v1/books/{book['id']}/original", headers=user.headers).status_code
        == 404
    )
    with Session(db_engine) as session:
        files = session.scalars(select(BookFile)).all()
        assert {f.role for f in files} == {"epub", "original"}
        original = next(f for f in files if f.role == "original")
        assert original.blob_sha256 == digest(KINDLE)
        assert original.filename == filename
        assert original.index_state == "skipped"
        assert session.get(Blob, digest(KINDLE)).media_type == (
            "application/vnd.amazon.ebook"
            if filename.endswith(".azw3")
            else "application/x-mobipocket-ebook"
        )
        assert session.scalar(select(func.count()).select_from(Upload)) == 0
    store = BlobStore(client.app.state.settings.data_dir)
    assert store.path(digest(KINDLE)).read_bytes() == KINDLE
    assert list((store.data_dir / "tmp").iterdir()) == []


def test_epub_disguised_as_mobi_does_not_convert(client, library_users, converted):
    response = send(client, library_users[0], converted.data, filename="book.mobi")
    assert response.status_code == 201
    assert converted.calls == 0


@pytest.mark.parametrize("path", ["single", "resumable"])
@pytest.mark.parametrize("failure", ["drm", "timeout", "missing", "unavailable"])
def test_converter_errors_are_422(client, db_engine, library_users, path, failure):
    error = (
        ApiError(
            422, "unsupported_format", "Unsupported format", "Calibre is not installed."
        )
        if failure == "missing"
        else conversion_failed(
            {
                "drm": "DRM protected.",
                "timeout": "Conversion timed out.",
                "unavailable": "Converter unavailable.",
            }[failure]
        )
    )
    client.app.state.converter = FakeConverter(error)
    response = send(client, library_users[0], path=path)
    assert response.status_code == 422
    assert response.json()["code"] == error.code
    assert len(response.json()["detail"]) <= 200
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Book)) == 0
        assert session.scalar(select(func.count()).select_from(Blob)) == 0
        assert session.scalar(select(func.count()).select_from(Upload)) == 0
    assert list((client.app.state.settings.data_dir / "tmp").iterdir()) == []


@pytest.mark.parametrize("path", ["single", "resumable"])
def test_socket_absent_has_no_process_fallback(client, library_users, tmp_path, path):
    settings = client.app.state.settings.model_copy(
        update={"convert_spool_dir": tmp_path / "absent"}
    )
    client.app.state.converter = SocketConverter(settings)
    result = send(client, library_users[0], path=path)
    assert result.status_code == 422 and result.json()["code"] == "conversion_failed"


@pytest.mark.parametrize("path", ["single", "resumable"])
def test_converted_output_is_validated(client, library_users, path):
    client.app.state.converter = FakeConverter(b"not an epub")
    response = send(client, library_users[0], path=path)
    assert response.status_code == 422 and response.json()["code"] == "invalid_epub"


@pytest.mark.parametrize("path", ["single", "resumable"])
def test_original_dedup_preserves_first_epub(
    client, db_engine, library_users, converted, epub_factory, path
):
    user = library_users[0]
    pending = start(client, user).json()["id"] if path == "resumable" else None
    original = send(client, user).json()["book"]
    converted.data = epub_factory("Different bytes from second conversion")
    response = finish(client, user, pending) if pending else send(client, user)
    assert response.status_code == 200
    assert response.json() == {"book": original, "deduplicated": True}
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Book)) == 1
        assert session.scalar(select(func.count()).select_from(BookFile)) == 2
        assert session.get(Blob, digest(converted.data)) is None


@pytest.mark.parametrize("path", ["single", "resumable"])
def test_known_original_deduplicates_with_converter_down(
    client, db_engine, library_users, converted, path
):
    user = library_users[0]
    pending = start(client, user).json()["id"] if path == "resumable" else None
    book = send(client, user).json()["book"]
    converted.data = conversion_failed("Converter unavailable.")
    response = finish(client, user, pending) if pending else send(client, user)
    assert response.status_code == 200, response.text
    assert response.json() == {"book": book, "deduplicated": True}
    assert converted.calls == 1
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Upload)) == 0


@pytest.mark.parametrize("change", ["purge", "tenant_move"])
def test_original_precheck_rechecked_under_lock(
    client, db_engine, library_users, converted, monkeypatch, change
):
    user = library_users[0]
    book = send(client, user).json()["book"]
    real_lock = upload.lock_sync_state
    changed = False

    def change_before_lock(session):
        nonlocal changed
        if not changed:
            changed = True
            if change == "purge":
                response = client.delete(
                    f"/v1/books/{book['id']}?purge=true", headers=user.headers
                )
                assert response.status_code == 204
            else:
                with Session(db_engine) as other:
                    tenant = Tenant(name="moved", team_reseed_epoch=1)
                    other.add(tenant)
                    other.flush()
                    other.get(User, user.user_id).tenant_id = tenant.id
                    other.commit()
        return real_lock(session)

    monkeypatch.setattr(upload, "lock_sync_state", change_before_lock)
    response = send(client, user)
    assert changed
    assert response.status_code == 201, response.text
    assert response.json()["book"]["id"] != book["id"]
    assert converted.calls == 2


def _queue_timeout_hang(signum, frame):
    pytest.fail("queue timeout did not fire within 30 s (would hang)")


@pytest.mark.parametrize("path", ["single", "resumable"])
def test_converter_queue_timeout_is_retryable(client, library_users, path):
    converter = SocketConverter(client.app.state.settings)
    converter.queue_timeout = 0.01
    client.app.state.converter = converter
    # Hold through the request: a timer may expire during resumable upload
    # setup under suite load, letting conversion reach an absent worker (422).
    # Semaphore.acquire has its own bounded timeout, so no release timer is needed.
    converter.slots.acquire()
    # Safety net: a regression must fail the test, not hang the suite.
    previous = signal.signal(signal.SIGALRM, _queue_timeout_hang)
    signal.alarm(30)
    try:
        response = send(client, library_users[0], path=path)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, previous)
        converter.slots.release()
    assert response.status_code == 503, response.text
    assert response.headers["Retry-After"] == "1"


def test_exists_and_push_resolve_original_hash(
    client, db_engine, library_users, converted
):
    user = library_users[0]
    book = send(client, user).json()["book"]
    exists = start(client, user)
    assert exists.status_code == 200
    assert exists.json() == {"status": "exists", "book": book}
    assert converted.calls == 1
    with Session(db_engine) as session:
        op = Operation(
            op_id=uuid4(),
            type="book",
            action="update",
            base_rev=0,
            book={"sha256": digest(KINDLE)},
        )
        assert str(resolve_book(session, user.tenant_id, op).id) == book["id"]
        other = Tenant(name="other", team_reseed_epoch=1)
        session.add(other)
        session.flush()
        with pytest.raises(ApiError) as error:
            resolve_book(session, other.id, op)
        assert error.value.code == "book_not_found"


@pytest.mark.parametrize("path", ["single", "resumable"])
def test_other_tenant_original_creates_new_book(
    client, db_engine, library_users, converted, path
):
    first, second = library_users
    with Session(db_engine) as session:
        other = Tenant(name="isolated", team_reseed_epoch=1)
        session.add(other)
        session.flush()
        session.get(User, second.user_id).tenant_id = other.id
        session.commit()
    original = send(client, first).json()["book"]
    response = send(client, second, path=path)
    assert response.status_code == 201 and response.json()["deduplicated"] is False
    assert response.json()["book"]["id"] != original["id"]
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(BookFile)) == 4
        assert session.scalar(select(func.count()).select_from(Blob)) == 2


@pytest.mark.parametrize("path", ["single", "resumable", "exists"])
def test_removed_original_restored(client, library_users, converted, path):
    user = library_users[0]
    pending = start(client, user).json()["id"] if path == "resumable" else None
    book = send(client, user).json()["book"]
    assert (
        client.delete(f"/v1/books/{book['id']}", headers=user.headers).status_code
        == 204
    )
    if path == "resumable":
        response = finish(client, user, pending)
    elif path == "exists":
        response = start(client, user)
    else:
        response = send(client, user)
    restored = response.json()["book"]
    assert response.status_code == 200
    assert restored["id"] == book["id"] and restored["removed"] is False
    assert restored["rev"] == book["rev"] + 2


@pytest.mark.parametrize("path", ["single", "resumable"])
def test_existing_epub_collision_attaches_multiple_originals(
    client, db_engine, library_users, converted, path
):
    user = library_users[0]
    book = send(client, user, converted.data).json()["book"]
    for data in (KINDLE, KINDLE + b"different original"):
        response = send(client, user, data, path=path)
        assert response.status_code == 200
        assert response.json() == {"book": book, "deduplicated": True}
    with Session(db_engine) as session:
        files = session.scalars(select(BookFile)).all()
        assert len(files) == 3
        assert len([f for f in files if f.role == "epub"]) == 1
        assert {f.blob_sha256 for f in files if f.role == "original"} == {
            digest(KINDLE),
            digest(KINDLE + b"different original"),
        }
        assert session.scalar(select(func.count()).select_from(Book)) == 1


@pytest.mark.parametrize("path", ["single", "resumable"])
def test_two_originals_producing_same_epub_converge(
    client, db_engine, library_users, converted, path
):
    first = send(client, library_users[0], path=path).json()["book"]
    second = send(client, library_users[0], KINDLE + b"another", path=path)
    assert second.status_code == 200 and second.json()["book"] == first
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Book)) == 1
        assert session.scalar(select(func.count()).select_from(BookFile)) == 3


@pytest.mark.parametrize("path", ["single", "resumable"])
def test_concurrent_identical_originals_preserve_epub(
    client, db_engine, library_users, converted, epub_factory, monkeypatch, path
):
    barrier = threading.Barrier(2)
    real_lock = upload.lock_sync_state
    versions = [epub_factory("First conversion"), epub_factory("Second conversion")]
    guard = threading.Lock()

    def convert(source, output):
        with guard:
            result = versions.pop()
        output.write(result)

    def together(session):
        barrier.wait(timeout=10)
        return real_lock(session)

    monkeypatch.setattr(converted, "convert", convert)
    monkeypatch.setattr(upload, "lock_sync_state", together)
    pending = (
        [start(client, user).json()["id"] for user in library_users]
        if path == "resumable"
        else None
    )
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [
            pool.submit(finish, client, user, pending[index])
            if pending
            else pool.submit(send, client, user)
            for index, user in enumerate(library_users)
        ]
        responses = [f.result(timeout=20) for f in futures]
    assert sorted(r.status_code for r in responses) == [200, 201]
    assert responses[0].json()["book"] == responses[1].json()["book"]
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Book)) == 1
        assert session.scalar(select(func.count()).select_from(BookFile)) == 2
        assert session.scalar(select(func.count()).select_from(Blob)) == 2


def test_purge_and_gc_include_all_originals(
    client, db_engine, library_users, converted
):
    user = library_users[0]
    book = send(client, user).json()["book"]
    send(client, user, KINDLE + b"second")
    settings = client.app.state.settings
    now = datetime.now(UTC)
    with Session(db_engine) as session:
        for blob in session.scalars(select(Blob)):
            blob.created_at = now - timedelta(hours=2)
        session.commit()
        assert prune(session, settings, now=now)["blobs"] == 0
    assert (
        client.delete(
            f"/v1/books/{book['id']}?purge=true", headers=user.headers
        ).status_code
        == 204
    )
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(BookFile)) == 0
        assert prune(session, settings, now=now)["blobs"] == 3
        assert session.scalar(select(func.count()).select_from(Blob)) == 0
    assert list((settings.data_dir / "blobs").glob("*/*/*")) == []


def test_indexer_never_reads_original(client, db_engine, library_users, converted):
    send(client, library_users[0])
    with Session(db_engine) as session:
        original = session.scalar(select(BookFile).where(BookFile.role == "original"))
        original.index_state = "pending"  # even if a future writer forgets skipped
        session.commit()
        index_pending(session, client.app.state.settings)
        session.refresh(original)
        assert original.index_state == "pending"
        assert (
            session.scalar(select(BookFile.index_state).where(BookFile.role == "epub"))
            == "ready"
        )


def test_search_pending_ignores_skipped_original(
    client, db_engine, library_users, converted
):
    user = library_users[0]
    book = send(client, user).json()["book"]
    assert client.get("/v1/search?q=Converted", headers=user.headers).json()[
        "index_pending"
    ] == [book["id"]]
    with Session(db_engine) as session:
        index_pending(session, client.app.state.settings)
    result = client.get("/v1/search?q=Converted", headers=user.headers)
    assert result.status_code == 200, result.text
    assert result.json()["index_pending"] == []


@pytest.mark.skipif(
    shutil.which("ebook-convert") is None, reason="Calibre is not on PATH"
)
def test_real_calibre_round_trip(
    client, library_users, epub_factory, tmp_path, monkeypatch
):
    # This test's server shares the host PID namespace; the separate Docker
    # regression exercises namespace-wide cleanup with a real PID 1 worker.
    monkeypatch.setattr("booksync.converter._sweep_processes", lambda: None)
    epub = tmp_path / "fixture.epub"
    mobi = tmp_path / "fixture.mobi"
    epub.write_bytes(epub_factory("Real conversion"))
    subprocess.run(
        ["ebook-convert", str(epub), str(mobi)],
        check=True,
        capture_output=True,
        timeout=120,
    )
    settings = client.app.state.settings.model_copy(
        update={"convert_spool_dir": tmp_path / "spool"}
    )
    settings.convert_spool_dir.mkdir()
    client.app.state.converter = SocketConverter(settings)
    with ConversionServer(settings) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            response = send(client, library_users[0], mobi.read_bytes())
        finally:
            server.shutdown()
            thread.join(timeout=5)
    assert response.status_code == 201, response.text
    book = response.json()["book"]
    assert book["title"] == "Real conversion"
    assert client.get(
        book["file"]["url"], headers=library_users[0].headers
    ).content.startswith(b"PK")


def test_web_picker_and_kindle_upload(client, db_engine, converted):
    import re

    from booksync.auth.users import create_user

    with Session(db_engine) as session:
        create_user(session, "kindle-web", "password")
        session.commit()
    csrf_pattern = re.compile(r'name="csrf" value="([^"]+)"')
    csrf = csrf_pattern.search(client.get("/web/login").text).group(1)
    login = client.post(
        "/web/login",
        data={"username": "kindle-web", "password": "password", "csrf": csrf},
        follow_redirects=False,
    )
    assert login.status_code == 303
    page = client.get("/web/books")
    assert ".mobi,.azw,.azw3" in page.text
    csrf = csrf_pattern.search(page.text).group(1)
    result = client.post(
        "/web/books/upload",
        data={"csrf": csrf},
        files={"file": ("web.azw", KINDLE, "application/octet-stream")},
        follow_redirects=False,
    )
    assert result.status_code == 303 and "uploaded" in result.headers["location"]
    with Session(db_engine) as session:
        assert session.scalar(select(func.count()).select_from(Book)) == 1
        assert session.scalar(
            select(BookFile.blob_sha256).where(BookFile.role == "epub")
        ) == digest(converted.data)
        assert session.scalar(
            select(BookFile.blob_sha256).where(BookFile.role == "original")
        ) == digest(KINDLE)
