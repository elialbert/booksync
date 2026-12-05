import os
from collections.abc import Iterator

import pytest
from fastapi.testclient import TestClient

from booksync.config import Settings
from booksync.main import create_app


@pytest.fixture
def database_url() -> str:
    url = os.environ.get("BOOKSYNC_TEST_DATABASE_URL")
    if not url:
        pytest.skip("BOOKSYNC_TEST_DATABASE_URL is not set")
    return url


@pytest.fixture
def database_client(database_url: str) -> Iterator[TestClient]:
    with TestClient(create_app(Settings(database_url=database_url))) as client:
        yield client
