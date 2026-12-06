import asyncio
import hashlib
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from threading import Barrier
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.requests import Request

from booksync.auth.tokens import mint_token
from booksync.config import Settings
from booksync.errors import ApiError
from booksync.library import upload
from booksync.library.resumable import expire_uploads, patch_upload, upload_path
from booksync.main import create_app
from booksync.models import (
    Blob,
    Book,
    BookFile,
    Device,
    SyncState,
    Tenant,
    Upload,
    User,
)
from booksync.storage import BlobStore
from booksync.sync.prune import prune

OFFSET_CT = "application/offset+octet-stream"


@pytest.fixture
def upload_users(db_engine):
    results = []
    with Session(db_engine) as session:
        # One shared tenant: the existing suites exercise a household library.
        tenant = Tenant(name="household", team_reseed_epoch=1)
        session.add(tenant)
        session.flush()
        for index in range(2):
            user = User(
                username=f"uploader-{index}",
                password_hash="unused",
                tenant_id=tenant.id,
            )
            session.add(user)
            session.flush()
            device = Device(user_id=user.id, name=f"Phone {index}", platform="ios")
            session.add(device)
            session.flush()
            secret, _ = mint_token(session, user_id=user.id, device_id=device.id)
            read_secret, _ = mint_token(
                session,
                user_id=user.id,
                device_id=device.id,
                kind="api",
                name="reader-only",
                scopes=["read"],
            )
            session.flush()
            results.append(
                SimpleNamespace(
                    headers={"Authorization": f"Bearer {secret}"},
                    read_headers={"Authorization": f"Bearer {read_secret}"},
                    user_id=user.id,
                    device_id=device.id,
                    tenant_id=tenant.id,
                )
            )
        session.commit()
    return results


def counts_and_rev(engine):
    with Session(engine) as session:
        return (
            *(
                session.scalar(select(func.count()).select_from(model))
                for model in (Book, Blob, BookFile, Upload)
            ),
            session.get(SyncState, 1).head_rev,
        )


def start_upload(client, user, data, *, sha256=None, size=None, filename="lhod.epub"):
    return client.post(
        "/v1/uploads",
        headers=user.headers,
        json={
            "sha256": sha256
            if sha256 is not None
            else hashlib.sha256(data).hexdigest(),
            "size": size if size is not None else len(data),
            "filename": filename,
        },
    )


def send_chunk(client, user, upload_id, offset, chunk, *, content_type=OFFSET_CT):
    return client.patch(
        f"/v1/uploads/{upload_id}",
        headers={
            **user.headers,
            "Upload-Offset": str(offset),
            "Content-Type": content_type,
        },
        content=chunk,
    )


def test_chunked_upload_in_three_parts(client, db_engine, upload_users, epub_factory):
    first, second = upload_users
    data = epub_factory("The Left Hand of Darkness")
    sha256 = hashlib.sha256(data).hexdigest()
    split1 = len(data) // 3
    split2 = (2 * len(data)) // 3
    parts = [data[:split1], data[split1:split2], data[split2:]]

    created = start_upload(client, first, data, sha256=sha256.upper())
    assert created.status_code == 201
    body = created.json()
    upload_id = body["id"]
    assert UUID(upload_id).version == 4
    assert body["offset"] == 0
    assert body["chunk_size"] == client.app.state.settings.upload_chunk_size
    assert body["expires_at"].endswith("Z")
    expires_at = datetime.fromisoformat(body["expires_at"])
    assert (
        timedelta(hours=23)
        < expires_at - datetime.now(UTC)
        <= timedelta(hours=24, minutes=1)
    )

    partial = upload_path(client.app.state.settings.data_dir, UUID(upload_id))
    assert partial.exists()
    assert partial.read_bytes() == b""

    r1 = send_chunk(client, first, upload_id, 0, parts[0])
    assert r1.status_code == 204
    assert r1.content == b""
    assert r1.headers["upload-offset"] == str(len(parts[0]))
    assert partial.read_bytes() == parts[0]

    r2 = send_chunk(client, first, upload_id, len(parts[0]), parts[1])
    assert r2.status_code == 204
    assert r2.content == b""
    assert r2.headers["upload-offset"] == str(len(parts[0]) + len(parts[1]))
    assert partial.read_bytes() == parts[0] + parts[1]

    r3 = send_chunk(client, first, upload_id, len(parts[0]) + len(parts[1]), parts[2])
    assert r3.status_code == 201
    result = r3.json()
    assert result["deduplicated"] is False
    book = result["book"]
    assert book["rev"] == 1
    assert book["title"] == "The Left Hand of Darkness"
    assert book["removed"] is False
    assert book["file"] == {
        "sha256": sha256,
        "size": len(data),
        "fingerprint": f"epub:{sha256}:{len(data)}",
        "url": f"/v1/books/{book['id']}/file",
    }

    assert counts_and_rev(db_engine) == (1, 1, 1, 0, 1)
    assert not partial.exists()
    assert (
        BlobStore(client.app.state.settings.data_dir).path(sha256).read_bytes() == data
    )
    assert (
        client.head(f"/v1/uploads/{upload_id}", headers=first.headers).status_code
        == 404
    )
    download = client.get(book["file"]["url"], headers=second.headers)
    assert download.status_code == 200 and download.content == data


def test_resume_after_simulated_interruption(
    client, db_engine, upload_users, epub_factory
):
    user = upload_users[0]
    data = epub_factory("Resumed Book")
    split1 = len(data) // 3
    split2 = (2 * len(data)) // 3

    upload_id = start_upload(client, user, data).json()["id"]
    assert send_chunk(client, user, upload_id, 0, data[:split1]).status_code == 204

    # Simulate a dropped connection mid-chunk: partial bytes written before abort
    # must be rolled back so HEAD reports the last durable offset.
    sent_first = False

    async def broken_receive():
        nonlocal sent_first
        if not sent_first:
            sent_first = True
            return {
                "type": "http.request",
                "body": b"corrupt-prefix",
                "more_body": True,
            }
        raise ConnectionResetError("client disconnected")

    broken_request = Request(
        {
            "type": "http",
            "method": "PATCH",
            "path": f"/v1/uploads/{upload_id}",
            "headers": [
                (b"content-type", OFFSET_CT.encode()),
                (b"upload-offset", str(split1).encode()),
            ],
        },
        broken_receive,
    )
    with Session(db_engine) as session:
        with pytest.raises(ConnectionResetError):
            asyncio.run(
                patch_upload(
                    broken_request,
                    session,
                    data_dir=client.app.state.settings.data_dir,
                    upload_id=UUID(upload_id),
                    user_id=user.user_id,
                    tenant_id=user.tenant_id,
                    device_id=user.device_id,
                )
            )

    head = client.head(f"/v1/uploads/{upload_id}", headers=user.headers)
    assert head.status_code == 204
    assert head.content == b""
    offset = int(head.headers["upload-offset"])
    assert offset == split1
    partial = upload_path(client.app.state.settings.data_dir, UUID(upload_id))
    assert partial.read_bytes() == data[:split1]

    # Resume from HEAD offset across two remaining chunks.
    r2 = send_chunk(client, user, upload_id, offset, data[offset:split2])
    assert r2.status_code == 204
    assert r2.headers["upload-offset"] == str(split2)
    r3 = send_chunk(client, user, upload_id, split2, data[split2:])
    assert r3.status_code == 201
    assert r3.json()["book"]["title"] == "Resumed Book"
    assert counts_and_rev(db_engine) == (1, 1, 1, 0, 1)


def test_offset_mismatch(client, db_engine, upload_users, epub_factory):
    user = upload_users[0]
    data = epub_factory("Offset Book")
    mid = len(data) // 2

    upload_id = start_upload(client, user, data).json()["id"]
    assert send_chunk(client, user, upload_id, 0, data[:mid]).status_code == 204

    for wrong in (0, mid - 1, mid + 1):
        resp = send_chunk(client, user, upload_id, wrong, data[mid:])
        assert resp.status_code == 409
        assert resp.headers["content-type"] == "application/problem+json"
        assert resp.headers["upload-offset"] == str(mid)
        body = resp.json()
        assert body["code"] == "upload_offset_mismatch"
        assert body["offset"] == mid

    # Upload can still finish cleanly with the right offset.
    done = send_chunk(client, user, upload_id, mid, data[mid:])
    assert done.status_code == 201
    assert counts_and_rev(db_engine) == (1, 1, 1, 0, 1)


def test_oversize_create_and_patch(client, db_engine, upload_users, epub_factory):
    user = upload_users[0]
    client.app.state.settings.max_upload_mb = 1
    data = epub_factory("Bounded Book")

    too_big = start_upload(client, user, data, size=1024 * 1024 + 1)
    assert too_big.status_code == 413
    assert too_big.headers["content-type"] == "application/problem+json"
    assert too_big.json()["code"] == "payload_too_large"
    assert counts_and_rev(db_engine) == (0, 0, 0, 0, 0)

    upload_id = start_upload(client, user, data).json()["id"]
    mid = len(data) // 2
    assert send_chunk(client, user, upload_id, 0, data[:mid]).status_code == 204

    # Reject bytes beyond declared size with Content-Length.
    over = send_chunk(client, user, upload_id, mid, data[mid:] + b"extra")
    assert over.status_code == 413
    assert over.json()["code"] == "payload_too_large"

    # Reject streamed bytes beyond declared size without Content-Length.
    consumed = 0

    async def unbounded_receive():
        nonlocal consumed
        consumed += 1
        return {"type": "http.request", "body": b"x" * 1024, "more_body": True}

    stream_request = Request(
        {
            "type": "http",
            "method": "PATCH",
            "path": f"/v1/uploads/{upload_id}",
            "headers": [
                (b"content-type", OFFSET_CT.encode()),
                (b"upload-offset", str(mid).encode()),
            ],
        },
        unbounded_receive,
    )
    with Session(db_engine) as session:
        with pytest.raises(ApiError) as error:
            asyncio.run(
                patch_upload(
                    stream_request,
                    session,
                    data_dir=client.app.state.settings.data_dir,
                    upload_id=UUID(upload_id),
                    user_id=user.user_id,
                    tenant_id=user.tenant_id,
                    device_id=user.device_id,
                )
            )
    assert error.value.status == 413
    assert error.value.code == "payload_too_large"
    assert consumed <= (len(data) - mid) // 1024 + 2

    # Partial file was restored to mid and upload still succeeds.
    head = client.head(f"/v1/uploads/{upload_id}", headers=user.headers)
    assert head.status_code == 204
    assert head.headers["upload-offset"] == str(mid)
    assert send_chunk(client, user, upload_id, mid, data[mid:]).status_code == 201


def test_checksum_mismatch_discards_upload(
    client, db_engine, upload_users, epub_factory
):
    user = upload_users[0]
    data = epub_factory("Wrong Checksum")
    mid = len(data) // 2

    upload_id = start_upload(client, user, data, sha256="0" * 64).json()["id"]
    partial = upload_path(client.app.state.settings.data_dir, UUID(upload_id))
    assert send_chunk(client, user, upload_id, 0, data[:mid]).status_code == 204
    final = send_chunk(client, user, upload_id, mid, data[mid:])
    assert final.status_code == 422
    assert final.headers["content-type"] == "application/problem+json"
    assert final.json()["code"] == "checksum_mismatch"

    assert counts_and_rev(db_engine) == (0, 0, 0, 0, 0)
    assert not partial.exists()
    assert not (client.app.state.settings.data_dir / "blobs").exists()
    assert (
        client.head(f"/v1/uploads/{upload_id}", headers=user.headers).status_code == 404
    )


def test_invalid_epub_discards_upload(client, db_engine, upload_users):
    user = upload_users[0]
    bad_bytes = b"definitely not an epub archive"
    mid = len(bad_bytes) // 2

    upload_id = start_upload(client, user, bad_bytes).json()["id"]
    partial = upload_path(client.app.state.settings.data_dir, UUID(upload_id))
    assert send_chunk(client, user, upload_id, 0, bad_bytes[:mid]).status_code == 204
    final = send_chunk(client, user, upload_id, mid, bad_bytes[mid:])
    assert final.status_code == 422
    assert final.json()["code"] == "invalid_epub"

    assert counts_and_rev(db_engine) == (0, 0, 0, 0, 0)
    assert not partial.exists()
    assert not (client.app.state.settings.data_dir / "blobs").exists()
    assert (
        client.head(f"/v1/uploads/{upload_id}", headers=user.headers).status_code == 404
    )


def test_dedup_short_circuit_cross_user_and_unremove(
    client, db_engine, upload_users, epub_factory
):
    first, second = upload_users
    data = epub_factory("Shared Book")

    created = client.post(
        "/v1/books",
        headers=first.headers,
        files={"file": ("shared.epub", data, "application/epub+zip")},
    )
    assert created.status_code == 201
    book = created.json()["book"]

    # Both the original uploader and another user get exists short-circuit.
    for user in (first, second):
        resp = start_upload(client, user, data)
        assert resp.status_code == 200
        assert resp.json() == {"status": "exists", "book": book}
    assert counts_and_rev(db_engine) == (1, 1, 1, 0, 1)

    # Remove the book, then re-initiate upload from the other user: un-removes first.
    assert (
        client.delete(f"/v1/books/{book['id']}", headers=first.headers).status_code
        == 204
    )
    assert counts_and_rev(db_engine) == (1, 1, 1, 0, 2)

    restored = start_upload(client, second, data)
    assert restored.status_code == 200
    body = restored.json()
    assert body["status"] == "exists"
    assert body["book"]["id"] == book["id"]
    assert body["book"]["removed"] is False
    assert body["book"]["rev"] == 3
    assert counts_and_rev(db_engine) == (1, 1, 1, 0, 3)

    with Session(db_engine) as session:
        row = session.get(Book, UUID(book["id"]))
        assert row.removed_at is None
        assert row.rev == 3
        assert row.field_meta["removed"] == {
            "rev": 3,
            "device": str(second.device_id),
        }


def test_final_patch_dedup_when_bytes_arrived_meanwhile(
    client, db_engine, upload_users, epub_factory
):
    first, second = upload_users
    data = epub_factory("Racing Book")
    mid = len(data) // 2

    # User 1 starts a resumable upload and sends chunk 1.
    upload_id = start_upload(client, first, data).json()["id"]
    partial = upload_path(client.app.state.settings.data_dir, UUID(upload_id))
    assert send_chunk(client, first, upload_id, 0, data[:mid]).status_code == 204

    # Meanwhile user 2 uploads the same bytes via single-shot POST /v1/books.
    other = client.post(
        "/v1/books",
        headers=second.headers,
        files={"file": ("race.epub", data, "application/epub+zip")},
    )
    assert other.status_code == 201
    book = other.json()["book"]

    # User 1's final PATCH returns 200 dedup with the existing book.
    final = send_chunk(client, first, upload_id, mid, data[mid:])
    assert final.status_code == 200
    assert final.json() == {"book": book, "deduplicated": True}
    assert counts_and_rev(db_engine) == (1, 1, 1, 0, 1)
    assert not partial.exists()

    # Also verify un-removing on final PATCH if the arrived book was removed meanwhile.
    data2 = epub_factory("Racing Removed Book")
    mid2 = len(data2) // 2
    upload_id2 = start_upload(client, first, data2).json()["id"]
    assert send_chunk(client, first, upload_id2, 0, data2[:mid2]).status_code == 204

    other2 = client.post(
        "/v1/books",
        headers=second.headers,
        files={"file": ("race2.epub", data2, "application/epub+zip")},
    )
    book2_id = other2.json()["book"]["id"]
    assert (
        client.delete(f"/v1/books/{book2_id}", headers=second.headers).status_code
        == 204
    )

    final2 = send_chunk(client, first, upload_id2, mid2, data2[mid2:])
    assert final2.status_code == 200
    assert final2.json()["deduplicated"] is True
    assert final2.json()["book"]["id"] == book2_id
    assert final2.json()["book"]["removed"] is False
    assert final2.json()["book"]["rev"] == 4
    with Session(db_engine) as session:
        row = session.get(Book, UUID(book2_id))
        assert row.removed_at is None
        assert row.field_meta["removed"] == {
            "rev": 4,
            "device": str(first.device_id),
        }


def test_other_user_upload_id_is_404_and_delete(
    client, db_engine, upload_users, epub_factory
):
    first, second = upload_users
    data = epub_factory("Private Session")
    mid = len(data) // 2

    upload_id = start_upload(client, first, data).json()["id"]
    partial = upload_path(client.app.state.settings.data_dir, UUID(upload_id))
    assert send_chunk(client, first, upload_id, 0, data[:mid]).status_code == 204

    # Another user gets 404 (never 403) on HEAD, PATCH, and DELETE.
    assert (
        client.head(f"/v1/uploads/{upload_id}", headers=second.headers).status_code
        == 404
    )
    patch_resp = send_chunk(client, second, upload_id, mid, data[mid:])
    assert patch_resp.status_code == 404
    assert patch_resp.json()["code"] == "not_found"
    delete_resp = client.delete(f"/v1/uploads/{upload_id}", headers=second.headers)
    assert delete_resp.status_code == 404
    assert delete_resp.json()["code"] == "not_found"

    # Non-existent upload id also returns 404.
    missing = uuid4()
    assert (
        client.head(f"/v1/uploads/{missing}", headers=first.headers).status_code == 404
    )

    # Owner's upload is still intact, and owner can DELETE it cleanly.
    head = client.head(f"/v1/uploads/{upload_id}", headers=first.headers)
    assert head.status_code == 204 and head.headers["upload-offset"] == str(mid)
    abandoned = client.delete(f"/v1/uploads/{upload_id}", headers=first.headers)
    assert abandoned.status_code == 204
    assert abandoned.content == b""
    assert not partial.exists()
    assert counts_and_rev(db_engine) == (0, 0, 0, 0, 0)
    assert (
        client.head(f"/v1/uploads/{upload_id}", headers=first.headers).status_code
        == 404
    )


def test_upload_expiry_direct_and_registered_job(
    client, db_engine, upload_users, epub_factory
):
    user = upload_users[0]
    data_a = epub_factory("Stale Book")
    data_b = epub_factory("Fresh Book")
    data_dir = client.app.state.settings.data_dir

    id_a = start_upload(client, user, data_a).json()["id"]
    id_b = start_upload(client, user, data_b).json()["id"]
    assert send_chunk(client, user, id_a, 0, data_a[:10]).status_code == 204
    assert send_chunk(client, user, id_b, 0, data_b[:10]).status_code == 204

    path_a = upload_path(data_dir, UUID(id_a))
    path_b = upload_path(data_dir, UUID(id_b))
    assert path_a.exists() and path_b.exists()

    # Backdate upload A past the 24 h expiry window.
    with Session(db_engine) as session:
        row_a = session.get(Upload, UUID(id_a))
        row_a.expires_at = datetime.now(UTC) - timedelta(minutes=1)
        session.commit()

    # Even before the sweep runs, expired uploads are not usable.
    assert client.head(f"/v1/uploads/{id_a}", headers=user.headers).status_code == 404
    assert send_chunk(client, user, id_a, 10, data_a[10:]).status_code == 404
    assert client.delete(f"/v1/uploads/{id_a}", headers=user.headers).status_code == 404

    # The per-app expire-uploads job in jobs.lifespan sweeps expired rows and files.
    job_settings = Settings(
        database_url=db_engine.url.render_as_string(hide_password=False),
        data_dir=data_dir,
        jobs_enabled=True,
    )
    # Age upload B's partial file mtime > 1 h so blob GC's orphan-file sweep would
    # catch it if it mistakenly walked <data_dir>/uploads.
    old_mtime = (datetime.now(UTC) - timedelta(hours=2)).timestamp()
    os.utime(path_b, (old_mtime, old_mtime))
    with TestClient(create_app(job_settings)) as job_client:
        assert job_client.get("/healthz").status_code == 200
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            with Session(db_engine) as session:
                if session.get(Upload, UUID(id_a)) is None and not path_a.exists():
                    break
            time.sleep(0.05)

    # Also invoke sync prune directly and confirm it never touches <data_dir>/uploads.
    with Session(db_engine) as session:
        prune(session, job_settings)
        assert session.get(Upload, UUID(id_a)) is None
        assert session.get(Upload, UUID(id_b)) is not None
    assert not path_a.exists()
    assert path_b.exists()

    # Direct expire_uploads call with future cutoff sweeps the remaining upload.
    removed = expire_uploads(
        db_engine, data_dir, now=datetime.now(UTC) + timedelta(hours=25)
    )
    assert removed == 1
    assert not path_b.exists()
    assert counts_and_rev(db_engine) == (0, 0, 0, 0, 0)


def test_headers_validation_and_scopes(client, upload_users, epub_factory):
    user = upload_users[0]
    data = epub_factory("Validation Book")
    sha256 = hashlib.sha256(data).hexdigest()

    # Unauthenticated and read-only token rejected.
    assert (
        client.post(
            "/v1/uploads",
            json={"sha256": sha256, "size": len(data), "filename": "a.epub"},
        ).status_code
        == 401
    )
    assert (
        client.post(
            "/v1/uploads",
            headers=user.read_headers,
            json={"sha256": sha256, "size": len(data), "filename": "a.epub"},
        ).status_code
        == 403
    )

    # Validation failures on POST /v1/uploads.
    for payload in (
        {"sha256": "not-hex", "size": len(data), "filename": "a.epub"},
        {"sha256": sha256, "size": 0, "filename": "a.epub"},
        {"sha256": sha256, "size": -5, "filename": "a.epub"},
        {"sha256": sha256, "size": True, "filename": "a.epub"},
        {"sha256": sha256, "size": len(data), "filename": ""},
    ):
        resp = client.post("/v1/uploads", headers=user.headers, json=payload)
        assert resp.status_code == 422
        assert resp.json()["code"] == "validation_failed"

    upload_id = start_upload(client, user, data).json()["id"]

    # Read-only token rejected on HEAD / PATCH / DELETE.
    assert (
        client.head(f"/v1/uploads/{upload_id}", headers=user.read_headers).status_code
        == 403
    )
    assert (
        client.patch(
            f"/v1/uploads/{upload_id}",
            headers={
                **user.read_headers,
                "Upload-Offset": "0",
                "Content-Type": OFFSET_CT,
            },
            content=data,
        ).status_code
        == 403
    )
    assert (
        client.delete(f"/v1/uploads/{upload_id}", headers=user.read_headers).status_code
        == 403
    )

    # Wrong content-type -> 415.
    wrong_ct = send_chunk(
        client, user, upload_id, 0, data, content_type="application/octet-stream"
    )
    assert wrong_ct.status_code == 415
    assert wrong_ct.json()["code"] == "unsupported_media_type"

    # Missing or invalid Upload-Offset -> 400.
    missing_offset = client.patch(
        f"/v1/uploads/{upload_id}",
        headers={**user.headers, "Content-Type": OFFSET_CT},
        content=data,
    )
    assert missing_offset.status_code == 400
    assert missing_offset.json()["code"] == "bad_request"

    for bad_offset in ("-1", "abc", "1.5", ""):
        bad = client.patch(
            f"/v1/uploads/{upload_id}",
            headers={
                **user.headers,
                "Content-Type": OFFSET_CT,
                "Upload-Offset": bad_offset,
            },
            content=data,
        )
        assert bad.status_code == 400
        assert bad.json()["code"] == "bad_request"


def test_concurrent_resumable_and_single_shot_converge(
    client, db_engine, upload_users, epub_factory, monkeypatch
):
    first, second = upload_users
    data = epub_factory("Concurrent Book")
    mid = len(data) // 2
    upload_id = start_upload(client, first, data).json()["id"]
    assert send_chunk(client, first, upload_id, 0, data[:mid]).status_code == 204

    barrier = Barrier(2)
    real_lock = upload.lock_sync_state

    def lock_together(session):
        barrier.wait(timeout=10)
        return real_lock(session)

    monkeypatch.setattr(upload, "lock_sync_state", lock_together)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(send_chunk, client, first, upload_id, mid, data[mid:])
        f2 = pool.submit(
            client.post,
            "/v1/books",
            headers=second.headers,
            files={"file": ("concurrent.epub", data, "application/epub+zip")},
        )
        responses = [f1.result(timeout=15), f2.result(timeout=15)]

    assert sorted(r.status_code for r in responses) == [200, 201]
    assert len({r.json()["book"]["id"] for r in responses}) == 1
    assert sorted(r.json()["deduplicated"] for r in responses) == [False, True]
    assert counts_and_rev(db_engine) == (1, 1, 1, 0, 1)


@pytest.mark.parametrize(
    "overrides,constraint",
    [
        ({"sha256": "G" * 64}, "ck_uploads_sha256"),
        ({"size": 0}, "ck_uploads_size"),
        ({"offset": -1}, "ck_uploads_offset"),
        ({"offset": 101}, "ck_uploads_offset"),
    ],
)
def test_uploads_table_check_constraints(
    db_engine, upload_users, overrides, constraint
):
    with Session(db_engine) as session:
        row = Upload(
            user_id=upload_users[0].user_id,
            tenant_id=session.get(User, upload_users[0].user_id).tenant_id,
            sha256="a" * 64,
            size=100,
            offset=0,
            filename="book.epub",
            expires_at=datetime.now(UTC) + timedelta(hours=24),
        )
        for key, value in overrides.items():
            setattr(row, key, value)
        session.add(row)
        with pytest.raises(IntegrityError) as error:
            session.flush()
        assert error.value.orig.diag.constraint_name == constraint
