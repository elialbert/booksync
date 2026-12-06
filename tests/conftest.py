import os
import secrets
from collections.abc import Iterator
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from xml.sax.saxutils import escape
from zipfile import ZIP_STORED, ZipFile

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import Engine, inspect, text
from sqlalchemy.orm import Session

from booksync.auth.tokens import mint_token
from booksync.config import Settings
from booksync.db import create_db_engine
from booksync.main import create_app
from booksync.models import Device, Tenant, User


@pytest.fixture(autouse=True)
def _disable_jobs(monkeypatch: pytest.MonkeyPatch) -> None:
    # Jobs tests opt in through explicit Settings or the registry lifespan.
    monkeypatch.setenv("BOOKSYNC_JOBS_ENABLED", "false")


@pytest.fixture(scope="session")
def database_url() -> str:
    url = os.environ.get("BOOKSYNC_TEST_DATABASE_URL")
    if not url:
        pytest.skip("BOOKSYNC_TEST_DATABASE_URL is not set")
    return url


@pytest.fixture(scope="session")
def db_engine(database_url: str) -> Iterator[Engine]:
    config = Config(str(Path(__file__).resolve().parents[1] / "alembic.ini"))
    config.set_main_option("sqlalchemy.url", database_url.replace("%", "%%"))
    command.upgrade(config, "head")
    engine = create_db_engine(Settings(database_url=database_url, jobs_enabled=False))
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture(autouse=True)
def _truncate_database(request: pytest.FixtureRequest) -> Iterator[None]:
    # Only tests using the database need a configured URL. Run after their
    # connections/clients close, and discover tables added by later tasks too.
    engine = (
        request.getfixturevalue("db_engine")
        if "db_engine" in request.fixturenames
        else None
    )
    yield
    if engine is not None:
        with engine.begin() as connection:
            preparer = engine.dialect.identifier_preparer
            tables = [
                preparer.quote(table)
                for table in inspect(connection).get_table_names()
                if table != "alembic_version"
            ]
            if tables:
                connection.execute(
                    text(f"TRUNCATE TABLE {', '.join(tables)} RESTART IDENTITY CASCADE")
                )
            if "sync_state" in tables:
                connection.execute(
                    text(
                        "INSERT INTO sync_state (id, head_rev, min_valid_rev, epoch) "
                        "VALUES (1, 0, 0, :epoch)"
                    ),
                    {"epoch": secrets.token_hex(16)},
                )


@pytest.fixture
def client(
    db_engine: Engine, tmp_path: Path, request: pytest.FixtureRequest
) -> Iterator[TestClient]:
    settings = Settings(
        database_url=db_engine.url.render_as_string(hide_password=False),
        data_dir=tmp_path,
        jobs_enabled=False,
    )
    options = getattr(request, "param", {})
    with TestClient(create_app(settings), **options) as client:
        yield client


@pytest.fixture
def database_client(client: TestClient) -> TestClient:
    return client


@pytest.fixture
def epub_factory():
    """Original tiny EPUBs generated in memory; never external book artifacts."""

    def make(
        title="A tiny book",
        *,
        overrides=None,
        extra=None,
        mimetype_first=True,
        compression=ZIP_STORED,
    ):
        entries = {
            "mimetype": b"application/epub+zip",
            "META-INF/container.xml": (
                b'<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container">'
                b'<rootfiles><rootfile full-path="OEBPS/book.opf" '
                b'media-type="application/oebps-package+xml"/></rootfiles></container>'
            ),
            "OEBPS/book.opf": (
                '<package xmlns="http://www.idpf.org/2007/opf" version="3.0">'
                '<metadata xmlns:dc="http://purl.org/dc/elements/1.1/">'
                + (f"<dc:title>{escape(title)}</dc:title>" if title else "")
                + '</metadata><manifest><item id="c" href="chapter.xhtml" '
                'media-type="application/xhtml+xml"/></manifest>'
                '<spine><itemref idref="c"/></spine></package>'
            ).encode(),
            "OEBPS/chapter.xhtml": (
                b'<html xmlns="http://www.w3.org/1999/xhtml">'
                b"<body><p>A tiny original story.</p></body></html>"
            ),
        }
        for name, value in (overrides or {}).items():
            if value is None:
                entries.pop(name, None)
            else:
                entries[name] = value
        entries.update(extra or {})
        if not mimetype_first and "mimetype" in entries:
            entries["mimetype"] = entries.pop("mimetype")
        output = BytesIO()
        with ZipFile(output, "w", compression=compression) as archive:
            for name, value in entries.items():
                archive.writestr(name, value)
        return output.getvalue()

    return make


@pytest.fixture
def library_users(db_engine):
    results = []
    with Session(db_engine) as session:
        # One shared tenant: the existing suites exercise a household library.
        tenant = Tenant(name="household", team_reseed_epoch=1)
        session.add(tenant)
        session.flush()
        for index in range(2):
            user = User(
                username=f"reader-{index}", password_hash="unused", tenant_id=tenant.id
            )
            session.add(user)
            session.flush()
            device = Device(user_id=user.id, name=f"Phone {index}", platform="ios")
            session.add(device)
            session.flush()
            secret, token = mint_token(session, user_id=user.id, device_id=device.id)
            session.flush()
            results.append(
                SimpleNamespace(
                    headers={"Authorization": f"Bearer {secret}"},
                    user_id=user.id,
                    device_id=device.id,
                    token_id=token.id,
                    tenant_id=tenant.id,
                )
            )
        session.commit()
    return results
