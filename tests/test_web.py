import hashlib
import re
from datetime import UTC, datetime, timedelta
from html import unescape
from unittest.mock import Mock
from urllib.parse import parse_qs, urlencode, urlsplit
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, event, func, select
from sqlalchemy.orm import Session

from booksync.api.pagination import decode_page_token, encode_page_token
from booksync.auth.users import create_user
from booksync.errors import ApiError
from booksync.library.books import list_books
from booksync.main import create_app
from booksync.models import Book, Device, Position, Tenant, Token, User
from booksync.tenants import create_tenant
from booksync.web import reading

PASSWORD = "password"
CSRF = re.compile(r'name="csrf" value="([^"]+)"')


def bearer(secret: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {secret}"}


def rest_login(client: TestClient, username: str, platform: str = "ios") -> dict:
    response = client.post(
        "/v1/auth/login",
        json={
            "username": username,
            "password": PASSWORD,
            "device": {"name": "Phone", "platform": platform},
        },
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.fixture
def users(db_engine: Engine) -> None:
    with Session(db_engine) as session:
        tenant = create_tenant(session, "household")
        create_user(session, "eli", PASSWORD, tenant)
        create_user(session, "sara", PASSWORD, tenant)
        create_user(session, "mallory", PASSWORD)
        session.commit()


class Browser:
    """A cookie-keeping web client with an optional logged-in session."""

    def __init__(self, app, base_url: str = "http://testserver") -> None:
        self.http = TestClient(app, base_url=base_url, follow_redirects=False)
        self.csrf = ""

    def login(self, username: str, password: str = PASSWORD):
        page = self.http.get("/web/login")
        token = CSRF.search(page.text).group(1)
        response = self.http.post(
            "/web/login",
            data={"username": username, "password": password, "csrf": token},
        )
        if response.status_code == 303:
            self.csrf = CSRF.search(self.http.get("/web/books").text).group(1)
        return response

    def post(self, path: str, data: dict | None = None, csrf: str | None = None):
        data = {"csrf": self.csrf if csrf is None else csrf, **(data or {})}
        return self.http.post(path, data=data)

    def __getattr__(self, name: str):
        return getattr(self.http, name)


@pytest.fixture
def web(client: TestClient, users: None) -> Browser:
    browser = Browser(client.app)
    assert browser.login("eli").status_code == 303
    return browser


def make_web(client: TestClient, username: str) -> Browser:
    browser = Browser(client.app)
    assert browser.login(username).status_code == 303
    return browser


def upload(browser: Browser, epub_factory, title: str = "Tiny story"):
    response = browser.http.post(
        "/web/books/upload",
        data={"csrf": browser.csrf},
        files={"file": ("tiny.epub", epub_factory(title), "application/epub+zip")},
    )
    assert response.status_code == 303, response.text
    return response.headers["location"].split("?")[0].rsplit("/", 1)[1]


def book_rev(client: TestClient, secret: str, book_id: str) -> dict:
    response = client.get(f"/v1/books/{book_id}", headers=bearer(secret))
    assert response.status_code == 200, response.text
    return response.json()


def feed(client: TestClient, secret: str, cursor: str | None = None) -> dict:
    params = {"cursor": cursor} if cursor else {}
    response = client.get("/v1/sync/changes", headers=bearer(secret), params=params)
    assert response.status_code == 200, response.text
    return response.json()


def highlight_fields(book: dict) -> dict:
    return {
        "kind": "highlight",
        "locator": {
            "href": "OEBPS/chapter.xhtml",
            "type": "application/xhtml+xml",
            "locations": {"totalProgression": 0.2},
            "text": {"before": "a ", "highlight": "tiny story", "after": " ends"},
        },
        "file_sha256": book["file"]["sha256"],
        "note": "remember this",
    }


# --- login and logout -------------------------------------------------------


@pytest.mark.parametrize("path", ["/web", "/web/"])
def test_web_index_redirect_preserves_tls_proxy_scheme(path):
    # Uvicorn sees HTTP behind the TLS proxy and ignores forwarded headers.
    with TestClient(create_app(), follow_redirects=False) as browser:
        response = browser.get(path, headers={"X-Forwarded-Proto": "https"})
        assert response.status_code == 303
        assert response.headers["location"] == "/web/books"


def test_login_branding_and_favicons_without_database() -> None:
    with TestClient(create_app()) as browser:
        response = browser.get("/web/login")
        assert response.status_code == 200
        assert "<title>Log in · Shpindex</title>" in response.text
        assert ">Shpindex</strong>" in response.text
        assert '<img src="/web/static/spool-64.png"' in response.text
        for path, media_type in (
            ("/web/static/spool-180.png", "image/png"),
            ("/web/static/spool-32.png", "image/png"),
        ):
            assert f'href="{path}"' in response.text
            asset = browser.get(path)
            assert asset.status_code == 200
            assert asset.headers["content-type"].startswith(media_type)
            assert asset.content


def test_login_sets_hardened_cookie_and_logout_revokes(
    client: TestClient, db_engine: Engine, users: None
) -> None:
    browser = Browser(client.app)
    response = browser.login("eli")
    assert response.status_code == 303
    assert response.headers["location"] == "/web/books"
    cookies = response.headers.get_list("set-cookie")
    session_cookie = next(c for c in cookies if c.startswith("booksync_session="))
    assert "HttpOnly" in session_cookie
    assert "SameSite=lax" in session_cookie
    assert "Path=/web" in session_cookie
    assert "Secure" not in session_cookie
    assert response.headers["cache-control"] == "no-store"
    with Session(db_engine) as session:
        device = session.scalar(select(Device).where(Device.platform == "web"))
        assert device is not None and device.name == "Web browser"
        token = session.scalar(select(Token).where(Token.device_id == device.id))
        assert token.kind == "device" and token.revoked_at is None
    assert browser.get("/web/books").status_code == 200

    out = browser.post("/web/logout")
    assert out.status_code == 303 and out.headers["location"] == "/web/login"
    with Session(db_engine) as session:
        assert session.scalar(select(Token)).revoked_at is not None
    # The revoked cookie (a stale copy) no longer works.
    stale = Browser(client.app)
    stale.http.cookies.set("booksync_session", session_cookie.split(";")[0][17:])
    assert stale.get("/web/books").headers["location"] == "/web/login"


def test_cookie_is_secure_over_https_and_device_is_reused(
    client: TestClient, db_engine: Engine, users: None
) -> None:
    browser = Browser(client.app, "https://testserver")
    response = browser.login("eli")
    assert response.status_code == 303
    for cookie in response.headers.get_list("set-cookie"):
        if cookie.startswith(("booksync_session=", "booksync_device=")):
            assert "Secure" in cookie and "HttpOnly" in cookie
    browser.post("/web/logout")
    assert browser.login("eli").status_code == 303
    with Session(db_engine) as session:
        assert session.scalar(select(func.count(Device.id))) == 1
        assert session.scalar(select(func.count(Token.id))) == 2


def test_wrong_password_and_unknown_user(client: TestClient, users: None) -> None:
    for name, password in (("eli", "nope"), ("ghost", PASSWORD)):
        browser = Browser(client.app)
        response = browser.login(name, password)
        assert response.status_code == 401
        assert "Wrong username or password" in response.text
        assert "booksync_session" not in browser.http.cookies


def test_disabled_user_cannot_log_in_and_session_stops(
    client: TestClient, db_engine: Engine, web: Browser
) -> None:
    with Session(db_engine) as session:
        for username in ("eli",):
            user = session.scalar(select(User).where(User.username == username))
            user.disabled_at = datetime.now(UTC)
        session.commit()
    assert web.get("/web/books").headers["location"] == "/web/login"
    fresh = Browser(client.app)
    response = fresh.login("eli")
    assert response.status_code == 401
    assert "booksync_session" not in fresh.http.cookies


def test_login_rate_limit_is_shared_with_rest(client: TestClient, users: None) -> None:
    statuses = [Browser(client.app).login("eli", "bad").status_code for _ in range(30)]
    assert 429 in statuses
    assert (
        client.post(
            "/v1/auth/login",
            json={
                "username": "eli",
                "password": PASSWORD,
                "device": {"name": "x", "platform": "ios"},
            },
        ).status_code
        == 429
    )


def test_login_requires_its_csrf_cookie(client: TestClient, users: None) -> None:
    browser = Browser(client.app)
    browser.get("/web/login")
    response = browser.http.post(
        "/web/login", data={"username": "eli", "password": PASSWORD, "csrf": "x"}
    )
    assert response.status_code == 403
    bare = Browser(client.app).http.post(
        "/web/login", data={"username": "eli", "password": PASSWORD}
    )
    assert bare.status_code == 403


def test_anonymous_and_non_web_tokens_are_not_logged_in(
    client: TestClient, users: None
) -> None:
    anonymous = Browser(client.app)
    assert anonymous.get("/web/books").headers["location"] == "/web/login"
    assert anonymous.post("/web/logout", csrf="x").headers["location"] == "/web/login"
    phone = rest_login(client, "eli")
    pasted = Browser(client.app)
    pasted.http.cookies.set("booksync_session", phone["token"], path="/web")
    assert pasted.get("/web/books").headers["location"] == "/web/login"
    assert pasted.get("/web/login").status_code == 200


# --- CSRF -------------------------------------------------------------------


def test_every_post_rejects_missing_and_wrong_csrf(
    client: TestClient, web: Browser, epub_factory
) -> None:
    book_id = upload(web, epub_factory)
    zero = "00000000-0000-0000-0000-000000000000"
    paths = [
        "/web/logout",
        f"/web/books/{book_id}/edit",
        f"/web/books/{book_id}/remove",
        f"/web/books/{book_id}/restore",
        f"/web/books/{book_id}/purge",
        f"/web/annotations/{zero}/delete",
        f"/web/devices/{zero}/rename",
        f"/web/devices/{zero}/delete",
        f"/web/tokens/{zero}/revoke",
        "/web/tokens",
        "/web/team/share",
    ]
    for path in paths:
        for data in ({}, {"csrf": "wrong"}, {"csrf": web.csrf[:-1]}):
            response = web.http.post(path, data={"title": "x", "name": "x", **data})
            assert response.status_code == 403, path
            assert "security token" in response.text
    # Upload carries the token as a multipart field.
    files = {"file": ("t.epub", epub_factory("Other"), "application/epub+zip")}
    for data in ({}, {"csrf": "wrong"}):
        response = web.http.post("/web/books/upload", data=data, files=files)
        assert response.status_code == 403
    # Nothing changed, and the session still works.
    assert web.get(f"/web/books/{book_id}").status_code == 200
    listing = web.get("/web/books").text
    assert "Tiny story" in listing and "Other" not in listing


def test_csrf_token_is_per_session(client: TestClient, users: None) -> None:
    first, second = make_web(client, "eli"), make_web(client, "eli")
    assert first.csrf != second.csrf
    assert first.post("/web/team/share", csrf=second.csrf).status_code == 403


# --- library ----------------------------------------------------------------


def library_book_ids(page):
    return re.findall(r'<td><a href="/web/books/([^"]+)">', page)


SORT_DEFAULTS = {
    "title": "asc",
    "author": "asc",
    "added": "desc",
    "size": "desc",
    "recent": "desc",
}


@pytest.fixture
def sortable_library(web, epub_factory, db_engine):
    ids = [
        upload(web, epub_factory, title)
        for title in (
            "Beta",
            "Alpha",
            "Gamma",
            "Delta",
            "Echo",
            "Foxtrot",
            "Hotel",
            "India",
        )
    ]
    # Duplicate and missing values exercise both parts of the keyset cursor.
    keys = {
        "title": ["beta", "alpha", "gamma", "alpha", None, "foxtrot", "hotel", None],
        "author": ["able", "baker", "zed", "baker", None, None, "unknown", None],
        "added": [3, 1, 2, 1, 5, 6, 4, 6],
        "size": [300, 100, 200, 100, None, 600, 400, None],
        "recent": [3, 1, None, 1, None, None, 2, None],
    }
    authors = [
        [{"name": "Zed", "sort_name": "Able"}, {"name": "Ignored coauthor"}],
        [{"name": "baker"}],
        [{"name": "Able", "sort_name": "Zed"}],
        [{"name": "BAKER", "sort_name": ""}],
        [],
        [{"name": "  "}],
        [{"name": "Unknown", "sort_name": None}],
        [{}],
    ]
    with Session(db_engine) as session:
        user = session.scalar(select(User).where(User.username == "eli"))
        teammate = session.scalar(select(User).where(User.username == "sara"))
        tenant_id, user_id = user.tenant_id, user.id
        for index, book_id in enumerate(ids):
            book = session.get(Book, UUID(book_id))
            book.sort_title = keys["title"][index]
            book.authors = authors[index]
            book.created_at = datetime(2026, 1, keys["added"][index], tzinfo=UTC)
            if keys["size"][index] is None:
                session.delete(book.files[0])
            else:
                book.files[0].blob.size = keys["size"][index]
            day = keys["recent"][index]
            if day is not None or index == 5:
                session.add(
                    Position(
                        user_id=user_id,
                        book_id=book.id,
                        rev=1,
                        updated_at=datetime(2026, 1, day or 31, tzinfo=UTC),
                        deleted_at=datetime.now(UTC) if index == 5 else None,
                    )
                )
        session.add(
            Position(
                user_id=teammate.id,
                book_id=UUID(ids[2]),
                rev=1,
                updated_at=datetime(2026, 1, 31, tzinfo=UTC),
            )
        )
        session.commit()
    return ids, keys, tenant_id, user_id


def expected_library_order(ids, values, direction):
    known = [
        (value, book_id) for book_id, value in zip(ids, values) if value is not None
    ]
    missing = [book_id for book_id, value in zip(ids, values) if value is None]
    reverse = direction == "desc"
    return [book_id for _, book_id in sorted(known, reverse=reverse)] + sorted(
        missing, reverse=reverse
    )


@pytest.mark.parametrize("sort", [None, "invalid", *SORT_DEFAULTS])
def test_library_default_sort_and_natural_directions(web, sortable_library, sort):
    ids, keys, _, _ = sortable_library
    response = web.get("/web/books", params={"sort": sort} if sort else {})
    assert response.status_code == 200
    active = sort if sort in SORT_DEFAULTS else "added"
    direction = SORT_DEFAULTS[active]
    assert library_book_ids(response.text) == expected_library_order(
        ids, keys[active], direction
    )
    assert f'name="sort" value="{active}"' in response.text
    assert f'name="direction" value="{direction}"' in response.text


@pytest.mark.parametrize("sort", SORT_DEFAULTS)
@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_library_sort_headers_and_keyset_pagination(
    web, db_engine, sortable_library, sort, direction
):
    ids, keys, tenant_id, user_id = sortable_library
    expected = expected_library_order(ids, keys[sort], direction)
    response = web.get("/web/books", params={"sort": sort, "direction": direction})
    assert response.status_code == 200
    assert library_book_ids(response.text) == expected
    assert "library-sorts" not in response.text
    assert response.text.count("aria-sort=") == 1
    aria = "ascending" if direction == "asc" else "descending"
    active_header = re.search(
        rf'<th scope="col" aria-sort="{aria}">(.*?)</th>', response.text, re.S
    ).group(1)
    assert ("▲" if direction == "asc" else "▼") in active_header
    assert response.text.count("↕") == 4
    assert 'title="Sort by your last-read time"' in response.text
    links = re.findall(r'<a class="library-sort" href="([^"]+)"', response.text)
    assert len(links) == 5
    for href in links:
        params = parse_qs(urlsplit(unescape(href)).query)
        key = params["sort"][0]
        target_direction = (
            ("desc" if direction == "asc" else "asc")
            if key == sort
            else SORT_DEFAULTS[key]
        )
        assert params["direction"] == [target_direction]
        clicked = web.get(unescape(href))
        assert library_book_ids(clicked.text) == expected_library_order(
            ids, keys[key], target_direction
        )
    with Session(db_engine) as session:
        options = dict(
            tenant_id=tenant_id,
            user_id=user_id,
            q=None,
            tag=None,
            removed=False,
            sort=sort,
            direction=direction,
            limit=1,
        )
        seen, token = [], None
        for _ in ids:
            page = list_books(session, **options, page_token=token)
            seen.extend(book["id"] for book in page["items"])
            token = page["next_page_token"]
            if token is None:
                break
            # A token cannot be reused for the opposite direction or another key.
            with pytest.raises(ApiError, match="Invalid page token"):
                list_books(
                    session,
                    **{**options, "direction": "desc" if direction == "asc" else "asc"},
                    page_token=token,
                )
            with pytest.raises(ApiError, match="Invalid page token"):
                list_books(
                    session,
                    **{**options, "sort": "title" if sort != "title" else "added"},
                    page_token=token,
                )
        assert token is None
        assert seen == expected


@pytest.mark.parametrize("direction", ["asc", "desc"])
def test_size_sort_keeps_books_without_an_epub_file_last(
    db_engine, sortable_library, direction
):
    from booksync.models import BookFile

    ids, keys, tenant_id, user_id = sortable_library
    with Session(db_engine) as session:
        # An import path that left no epub behind must not drop the book.
        session.execute(
            BookFile.__table__.delete().where(BookFile.book_id == UUID(ids[0]))
        )
        session.commit()
        values = [
            None if book == ids[0] else keys["size"][i] for i, book in enumerate(ids)
        ]
        expected = expected_library_order(ids, values, direction)
        seen, token = [], None
        for _ in ids:
            page = list_books(
                session,
                tenant_id=tenant_id,
                user_id=user_id,
                q=None,
                tag=None,
                removed=False,
                sort="size",
                direction=direction,
                limit=3,
                page_token=token,
            )
            seen.extend(book["id"] for book in page["items"])
            for book in page["items"]:
                if values[ids.index(book["id"])] is None:
                    assert book["file"] is None
                    assert book["search_index"] is None
            token = page["next_page_token"]
            if token is None:
                break
    assert token is None
    assert seen == expected
    assert ids[0] in seen


@pytest.mark.parametrize("sort", ["title", "added", "recent"])
def test_library_api_sort_compatibility(client, sortable_library, sort):
    ids, keys, _, _ = sortable_library
    secret = rest_login(client, "eli")["token"]
    expected = expected_library_order(ids, keys[sort], SORT_DEFAULTS[sort])
    response = client.get(
        "/v1/books", headers=bearer(secret), params={"sort": sort, "limit": 1}
    )
    assert response.status_code == 200
    result = response.json()
    seen = [book["id"] for book in result["items"]]
    for _ in ids:
        if result["next_page_token"] is None:
            break
        # Cursors issued before direction was explicit remain usable by API clients.
        token = decode_page_token(result["next_page_token"])
        del token["filters"]["direction"]
        if sort == "recent" and token["key"] is None:
            token["key"] = datetime.min.replace(tzinfo=UTC).isoformat()
        response = client.get(
            "/v1/books",
            headers=bearer(secret),
            params={"sort": sort, "limit": 1, "page_token": encode_page_token(token)},
        )
        assert response.status_code == 200
        result = response.json()
        seen.extend(book["id"] for book in result["items"])
    assert result["next_page_token"] is None
    assert seen == expected
    if sort == "title":
        default = client.get("/v1/books", headers=bearer(secret))
        assert [book["id"] for book in default.json()["items"]] == expected


@pytest.mark.parametrize("sort", SORT_DEFAULTS)
@pytest.mark.parametrize("direction", ["asc", "desc"])
@pytest.mark.parametrize("removed", [False, True])
def test_library_sort_pagination_preserves_filters(
    web, epub_factory, db_engine, sort, direction, removed
):
    ids = [upload(web, epub_factory, f"Match & book {index:02}") for index in range(51)]
    with Session(db_engine) as session:
        for index, book_id in enumerate(ids):
            book = session.get(Book, UUID(book_id))
            book.removed_at = datetime.now(UTC) if removed else None
            book.created_at = datetime(2026, 1, 1, tzinfo=UTC) + timedelta(days=index)
        session.commit()
    first = web.get(
        "/web/books",
        params={
            "sort": sort,
            "direction": direction,
            "q": "Match &",
            "removed": str(removed).lower(),
        },
    )
    assert first.status_code == 200
    assert len(library_book_ids(first.text)) == 50
    target = unescape(re.search(r'href="([^"]+)">Next page</a>', first.text).group(1))
    params = parse_qs(urlsplit(target).query)
    assert params["q"] == ["Match &"]
    assert params["removed"] == [str(removed).lower()]
    assert params["sort"] == [sort]
    assert params["direction"] == [direction]
    second = web.get(target)
    assert second.status_code == 200
    assert len(library_book_ids(second.text)) == 1
    assert set(library_book_ids(first.text) + library_book_ids(second.text)) == set(ids)
    assert "Next page" not in second.text
    sort_links = re.findall(r'<a class="library-sort" href="([^"]+)"', second.text)
    assert len(sort_links) == 5
    for href in sort_links:
        filters = parse_qs(urlsplit(unescape(href)).query)
        assert filters["q"] == ["Match &"]
        assert filters["removed"] == [str(removed).lower()]
        assert "page_token" not in filters
        assert web.get(unescape(href)).status_code == 200
    for changed in (
        {"sort": ["title" if sort != "title" else "added"]},
        {"direction": ["desc" if direction == "asc" else "asc"]},
        {"page_token": ["invalid"]},
    ):
        stale = web.get("/web/books?" + urlencode({**params, **changed}, doseq=True))
        assert stale.status_code == 303
        restart_params = parse_qs(urlsplit(stale.headers["location"]).query)
        assert "page_token" not in restart_params
        assert restart_params["q"] == ["Match &"]
        assert restart_params["removed"] == [str(removed).lower()]
        restarted = web.get(stale.headers["location"])
        assert restarted.status_code == 200
        assert "Showing the first page." in restarted.text
        assert len(library_book_ids(restarted.text)) == 50


def test_library_badge_labels_distinguish_case_only_names():
    book_id, first, second = uuid4(), uuid4(), uuid4()
    session = Mock()
    session.execute.side_effect = [
        Mock(all=lambda: []),
        [(first, "Eli"), (second, "eli")],
        [(book_id, first, 0, True), (book_id, second, 0, True)],
    ]
    data = reading.library_reading_data(session, uuid4(), first, [book_id])
    labels = [member["label"] for member in data[str(book_id)]["members"]]
    assert labels == ["Eli 1", "Eli 2"]


def test_library_member_badges_are_scoped_and_batched(web, epub_factory, db_engine):
    ids = [
        UUID(upload(web, epub_factory, title))
        for title in ("Started", "Unread", "Progress only")
    ]
    now = datetime.now(UTC)
    with Session(db_engine) as session:
        users = {user.username: user for user in session.scalars(select(User))}
        tenant_id = users["eli"].tenant_id
        user_id = users["eli"].id
        tenant = session.get(Tenant, tenant_id)
        for name in ("emma", "unstarted", "disabled", "private", "deleted", "<script>"):
            users[name] = create_user(session, name, PASSWORD, tenant)
        users["disabled"].disabled_at = now
        users["private"].share_with_team = False
        session.flush()
        session.add_all(
            [
                Position(
                    user_id=users["unstarted"].id,
                    book_id=ids[0],
                    rev=1,
                    locator=None,
                    total_progression=0,
                ),
                Position(
                    user_id=users["sara"].id,
                    book_id=ids[2],
                    rev=1,
                    locator=None,
                    total_progression=0.979,
                ),
            ]
        )
        for name, progress in (
            ("eli", 0),
            ("sara", 0.98),
            ("emma", None),
            ("mallory", 1),
            ("disabled", 1),
            ("private", 1),
            ("deleted", 1),
            ("<script>", 0),
        ):
            # Include an inconsistent cross-tenant row to exercise both tenant checks.
            session.add(
                Position(
                    user_id=users[name].id,
                    book_id=ids[0],
                    rev=1,
                    locator={"href": "chapter.xhtml"},
                    total_progression=progress,
                    deleted_at=now if name == "deleted" else None,
                )
            )
        session.commit()
        statements = []

        def record(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(db_engine, "before_cursor_execute", record)
        try:
            data = reading.library_reading_data(session, tenant_id, user_id, ids)
        finally:
            event.remove(db_engine, "before_cursor_execute", record)
        # Counts, member roster, positions: a constant number of queries per
        # page, never one per book or member.
        assert len(statements) <= 3
        assert [
            (b["name"], b["label"], b["finished"]) for b in data[str(ids[0])]["members"]
        ] == [
            ("<script>", "<", False),
            ("eli", "El", False),
            ("emma", "Em", False),
            ("sara", "S", True),
        ]
        assert data[str(ids[1])]["members"] == []
        assert data[str(ids[2])]["members"] == [
            {"name": "sara", "label": "S", "finished": False}
        ]
    page = web.get("/web/books").text
    for name in ("eli", "emma", "sara"):
        assert f'title="{name}' in page and f'aria-label="{name}' in page
    assert 'class="member-badge finished"' in page and "S ✓" in page
    assert 'title="&lt;script&gt;' in page
    assert 'aria-label="&lt;script&gt;' in page
    assert "<script>" not in page
    for name in ("mallory", "unstarted", "disabled", "private", "deleted"):
        assert f'title="{name}' not in page


def test_library_member_labels_are_case_insensitive_and_escaped(
    web: Browser, epub_factory, db_engine: Engine
) -> None:
    book = UUID(upload(web, epub_factory, "Shared"))
    with Session(db_engine) as session:
        eli = session.scalar(select(User).where(User.username == "eli"))
        tenant = session.get(Tenant, eli.tenant_id)
        # Usernames are unique case-insensitively, so only prefixes can collide.
        names = ("Dana", "danny", "<script>x</script>")
        for name in names:
            user = create_user(session, name, PASSWORD, tenant)
            session.add(
                Position(
                    user_id=user.id,
                    book_id=book,
                    rev=1,
                    locator={"href": "c.xhtml"},
                    total_progression=0.5,
                )
            )
        session.commit()
        data = reading.library_reading_data(session, eli.tenant_id, eli.id, [book])
    members = {m["name"]: m["label"] for m in data[str(book)]["members"]}
    assert members["Dana"] == "Dana" and members["danny"] == "Dann"
    page = web.get("/web/books").text
    assert "<script>x" not in page
    assert "&lt;script&gt;x&lt;/script&gt;" in page


def test_library_upload_list_search_download_and_escaping(
    client: TestClient, web: Browser, epub_factory
) -> None:
    title = "<script>alert(1)</script> & co"
    book_id = upload(web, epub_factory, title)
    page = web.get("/web/books").text
    assert "&lt;script&gt;alert(1)&lt;/script&gt; &amp; co" in page
    assert "<script>" not in page
    assert book_id in page
    detail = web.get(f"/web/books/{book_id}")
    assert detail.status_code == 200 and "<script>" not in detail.text
    assert "Content-Security-Policy" in detail.headers
    found = web.get("/web/books", params={"q": "script"}).text
    assert book_id in found
    assert book_id not in web.get("/web/books", params={"q": "zzzz"}).text
    download = web.get(f"/web/books/{book_id}/file")
    assert download.status_code == 200
    assert download.content[:2] == b"PK"
    assert web.get(f"/web/books/{book_id}/cover").status_code == 404
    again = web.http.post(
        "/web/books/upload",
        data={"csrf": web.csrf},
        # Reuse the bytes: rebuilding a ZIP can change its entry timestamps.
        files={"file": ("t.epub", download.content, "application/epub+zip")},
    )
    assert again.status_code == 303
    assert again.headers["location"] == f"/web/books/{book_id}?notice=duplicate"


def test_upload_rejects_non_epub(web: Browser) -> None:
    response = web.http.post(
        "/web/books/upload",
        data={"csrf": web.csrf},
        files={"file": ("a.epub", b"not an epub", "application/epub+zip")},
    )
    assert response.status_code in (400, 415, 422)
    assert "<h1>" in response.text


def test_edit_book_matches_rest_change_feed(
    client: TestClient, web: Browser, epub_factory
) -> None:
    book_id = upload(web, epub_factory)
    sara = rest_login(client, "sara")
    cursor = feed(client, sara["token"])["cursor"]
    before = book_rev(client, sara["token"], book_id)
    page = web.get(f"/web/books/{book_id}").text
    assert f'name="rev" value="{before["rev"]}"' in page
    response = web.post(
        f"/web/books/{book_id}/edit",
        {
            "rev": before["rev"],
            "title": "Renamed",
            "authors": "Ursula K. Le Guin\nSomeone Else",
            "series": "Hainish",
            "series_index": "4",
            "tags": "scifi, classic",
            "language": "en",
            "description": "A book.",
            "favorite": "on",
        },
    )
    assert response.status_code == 303, response.text
    after = book_rev(client, sara["token"], book_id)
    assert after["title"] == "Renamed"
    assert [a["name"] for a in after["authors"]] == [
        "Ursula K. Le Guin",
        "Someone Else",
    ]
    assert after["tags"] == ["scifi", "classic"]
    assert after["series"] == "Hainish" and after["series_index"] == 4
    assert after["rev"] > before["rev"]
    eli_rest = rest_login(client, "eli")
    assert book_rev(client, eli_rest["token"], book_id)["favorite"] is True
    changes = feed(client, sara["token"], cursor)["changes"]
    entry = next(c for c in changes if c["type"] == "book" and c["id"] == book_id)
    assert entry["rev"] == after["rev"] and entry["data"]["title"] == "Renamed"
    # No-op form submissions do not bump revisions.
    again = web.get(f"/web/books/{book_id}").text
    assert 'value="Renamed"' in again
    unchanged = web.post(
        f"/web/books/{book_id}/edit",
        {
            "rev": after["rev"],
            "title": "Renamed",
            "authors": "Ursula K. Le Guin\nSomeone Else",
            "series": "Hainish",
            "series_index": "4",
            "tags": "scifi, classic",
            "language": "en",
            "description": "A book.",
            "favorite": "on",
        },
    )
    assert unchanged.headers["location"].endswith("notice=nochange")
    assert book_rev(client, sara["token"], book_id)["rev"] == after["rev"]


def test_edit_with_stale_rev_conflicts(
    client: TestClient, web: Browser, epub_factory
) -> None:
    book_id = upload(web, epub_factory)
    token = rest_login(client, "eli")["token"]
    stale = book_rev(client, token, book_id)["rev"]
    patched = client.patch(
        f"/v1/books/{book_id}", headers=bearer(token), json={"title": "From REST"}
    )
    assert patched.status_code == 200
    response = web.post(
        f"/web/books/{book_id}/edit", {"rev": stale, "title": "From web"}
    )
    assert response.status_code == 409
    assert "Reload" in response.text
    assert book_rev(client, token, book_id)["title"] == "From REST"


def test_remove_restore_and_purge_with_confirm(
    client: TestClient, web: Browser, epub_factory
) -> None:
    book_id = upload(web, epub_factory)
    token = rest_login(client, "eli")["token"]
    rev = book_rev(client, token, book_id)["rev"]
    removed = web.post(f"/web/books/{book_id}/remove", {"rev": rev})
    assert removed.status_code == 303
    assert book_rev(client, token, book_id)["removed"] is True
    assert book_id not in web.get("/web/books").text
    assert book_id in web.get("/web/books", params={"removed": "true"}).text
    rev = book_rev(client, token, book_id)["rev"]
    assert web.post(f"/web/books/{book_id}/restore", {"rev": rev}).status_code == 303
    assert book_rev(client, token, book_id)["removed"] is False
    # The confirm page is a GET that changes nothing.
    confirm = web.get(f"/web/books/{book_id}/purge")
    assert confirm.status_code == 200 and "permanently" in confirm.text
    assert book_rev(client, token, book_id)["removed"] is False
    rev = book_rev(client, token, book_id)["rev"]
    cursor = feed(client, token)["cursor"]
    assert web.post(f"/web/books/{book_id}/purge", {"rev": rev}).status_code == 303
    assert client.get(f"/v1/books/{book_id}", headers=bearer(token)).status_code == 404
    assert web.get(f"/web/books/{book_id}").status_code == 404
    tomb = [c for c in feed(client, token, cursor)["changes"] if c["id"] == book_id]
    assert tomb and tomb[0]["deleted"] is True


def test_teammate_shares_library_but_other_tenant_is_isolated(
    client: TestClient, users: None, web: Browser, epub_factory
) -> None:
    book_id = upload(web, epub_factory)
    sara = make_web(client, "sara")
    assert book_id in sara.get("/web/books").text
    assert sara.get(f"/web/books/{book_id}").status_code == 200
    mallory = make_web(client, "mallory")
    assert book_id not in mallory.get("/web/books").text
    rev = book_rev(client, rest_login(client, "eli")["token"], book_id)["rev"]
    for path in (
        f"/web/books/{book_id}",
        f"/web/books/{book_id}/file",
        f"/web/books/{book_id}/cover",
        f"/web/books/{book_id}/purge",
    ):
        assert mallory.get(path).status_code == 404, path
    for action in ("edit", "remove", "restore", "purge"):
        response = mallory.post(
            f"/web/books/{book_id}/{action}", {"rev": rev, "title": "pwned"}
        )
        assert response.status_code == 404, action
    assert book_rev(client, rest_login(client, "eli")["token"], book_id)["title"] == (
        "Tiny story"
    )
    assert "Tiny story" not in mallory.get("/web/books", params={"q": "Tiny"}).text
    assert mallory.get("/web/annotations", params={"book": book_id}).status_code == 404
    roster = mallory.get("/web/team").text
    assert "eli" not in roster and "sara" not in roster


# --- annotations and positions ---------------------------------------------


def make_annotation(client: TestClient, secret: str, book_id: str) -> dict:
    book = book_rev(client, secret, book_id)
    response = client.post(
        f"/v1/books/{book_id}/annotations",
        headers=bearer(secret),
        json=highlight_fields(book),
    )
    assert response.status_code == 201, response.text
    return response.json()


def test_annotations_list_and_delete_matches_rest(
    client: TestClient, web: Browser, epub_factory
) -> None:
    book_id = upload(web, epub_factory)
    phone = rest_login(client, "eli")
    tablet = rest_login(client, "eli")
    annotation = make_annotation(client, phone["token"], book_id)
    cursor = feed(client, tablet["token"])["cursor"]
    page = web.get("/web/annotations").text
    assert "tiny story" in page and "remember this" in page
    assert annotation["id"] in page
    assert "Tiny story" in web.get("/web/annotations", params={"book": book_id}).text
    assert (
        "tiny story"
        not in web.get("/web/annotations", params={"kind": "bookmark"}).text
    )
    response = web.post(
        f"/web/annotations/{annotation['id']}/delete", {"rev": annotation["rev"]}
    )
    assert response.status_code == 303
    listed = client.get(
        f"/v1/books/{book_id}/annotations", headers=bearer(phone["token"])
    ).json()
    assert listed["items"] == []
    assert (
        client.get(
            f"/v1/annotations/{annotation['id']}", headers=bearer(phone["token"])
        ).status_code
        == 404
    )
    tomb = next(
        c
        for c in feed(client, tablet["token"], cursor)["changes"]
        if c["type"] == "annotation" and c["id"] == annotation["id"]
    )
    assert tomb["deleted"] is True and tomb["rev"] > annotation["rev"]


def test_shared_annotations_are_read_only_for_teammates(
    client: TestClient, users: None, web: Browser, epub_factory
) -> None:
    book_id = upload(web, epub_factory)
    annotation = make_annotation(client, rest_login(client, "eli")["token"], book_id)
    sara = make_web(client, "sara")
    page = sara.get("/web/annotations").text
    assert "remember this" in page and "shared, read-only" in page
    assert f"/web/annotations/{annotation['id']}/delete" not in page
    response = sara.post(
        f"/web/annotations/{annotation['id']}/delete", {"rev": annotation["rev"]}
    )
    assert response.status_code == 404
    eli = rest_login(client, "eli")
    assert (
        client.get(
            f"/v1/annotations/{annotation['id']}", headers=bearer(eli["token"])
        ).status_code
        == 200
    )


def test_positions_page_is_read_only(
    client: TestClient, web: Browser, epub_factory
) -> None:
    book_id = upload(web, epub_factory)
    token = rest_login(client, "eli")["token"]
    epoch = feed(client, token)["epoch"]
    pushed = client.post(
        "/v1/sync/push",
        headers=bearer(token),
        json={
            "epoch": epoch,
            "ops": [
                {
                    "op_id": "00000000-0000-4000-8000-000000000001",
                    "type": "position",
                    "action": "set",
                    "book_id": book_id,
                    "base_rev": 0,
                    "fields": {
                        "locator": {
                            "href": "OEBPS/chapter.xhtml",
                            "locations": {"totalProgression": 0.42},
                        },
                        "file_sha256": book_rev(client, token, book_id)["file"][
                            "sha256"
                        ],
                        "client_time": "2026-12-05T01:02:03Z",
                    },
                }
            ],
        },
    )
    assert pushed.status_code == 200, pushed.text
    page = web.get("/web/positions")
    assert page.status_code == 200
    assert "42%" in page.text and "Tiny story" in page.text
    assert "<form" not in page.text.split("</header>")[1]


# --- devices and tokens -----------------------------------------------------


def test_revoke_token_from_web(
    client: TestClient, db_engine: Engine, web: Browser
) -> None:
    phone = rest_login(client, "eli")
    page = web.get("/web/devices").text
    assert "(this browser)" in page and "(this session)" in page
    with Session(db_engine) as session:
        token_id = session.scalar(
            select(Token.id).where(Token.id == UUID(phone["token_id"]))
        )
    assert str(token_id) in page
    response = web.post(f"/web/tokens/{token_id}/revoke")
    assert response.status_code == 303 and response.headers["location"].startswith(
        "/web/devices"
    )
    rest = client.get("/v1/me", headers=bearer(phone["token"]))
    assert rest.status_code == 401 and rest.json()["code"] == "token_revoked"
    assert web.get("/web/books").status_code == 200


def test_revoking_own_session_logs_out(
    client: TestClient, db_engine: Engine, web: Browser
) -> None:
    with Session(db_engine) as session:
        token_id = session.scalar(select(Token.id))
    response = web.post(f"/web/tokens/{token_id}/revoke")
    assert response.headers["location"] == "/web/login"
    assert web.get("/web/books").headers["location"] == "/web/login"


def test_rename_and_remove_device(client: TestClient, web: Browser) -> None:
    phone = rest_login(client, "eli")
    headers = bearer(phone["token"])
    response = web.post(
        f"/web/devices/{phone['device_id']}/rename", {"name": "Kitchen"}
    )
    assert response.status_code == 303
    names = {
        d["id"]: d["name"] for d in client.get("/v1/devices", headers=headers).json()
    }
    assert names[phone["device_id"]] == "Kitchen"
    assert (
        web.post(f"/web/devices/{phone['device_id']}/rename", {"name": " "}).status_code
        == 422
    )
    response = web.post(f"/web/devices/{phone['device_id']}/delete")
    assert response.status_code == 303
    assert client.get("/v1/me", headers=headers).status_code == 401
    other = make_web_other(web)
    assert other.post(f"/web/devices/{phone['device_id']}/delete").status_code == 404


def make_web_other(web: Browser) -> Browser:
    other = Browser(web.http.app)
    assert other.login("mallory").status_code == 303
    return other


def test_create_api_token_shows_secret_once(client: TestClient, web: Browser) -> None:
    response = web.post("/web/tokens", {"name": "backup script"})
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    secret = re.search(r'class="secret">(bks_[A-Z2-7]+)<', response.text).group(1)
    me = client.get("/v1/me", headers=bearer(secret))
    assert me.status_code == 200 and me.json()["scopes"] == ["read"]
    assert secret not in web.get("/web/devices").text
    assert "backup script" in web.get("/web/devices").text
    written = web.post(
        "/web/tokens", {"name": "writer", "scope_write": "on", "expires_days": "7"}
    )
    other = re.search(r'class="secret">(bks_[A-Z2-7]+)<', written.text).group(1)
    assert client.get("/v1/me", headers=bearer(other)).json()["scopes"] == [
        "read",
        "write",
    ]
    assert (
        web.post(
            "/web/tokens",
            {
                "name": "",
            },
        ).status_code
        == 422
    )
    assert (
        web.post("/web/tokens", {"name": "x", "expires_days": "abc"}).status_code == 422
    )


# --- team -------------------------------------------------------------------


def test_team_page_and_share_toggle(
    client: TestClient, db_engine: Engine, web: Browser
) -> None:
    page = web.get("/web/team").text
    assert "eli" in page and "sara" in page and "mallory" not in page
    assert "checked" in page
    token = rest_login(client, "eli")["token"]
    assert client.get("/v1/me", headers=bearer(token)).json()["share_with_team"] is True
    response = web.post("/web/team/share", {})
    assert response.status_code == 303
    assert (
        client.get("/v1/me", headers=bearer(token)).json()["share_with_team"] is False
    )
    assert "checked" not in web.get("/web/team").text.split("Sharing")[1]
    assert web.post("/web/team/share", {"share_with_team": "on"}).status_code == 303
    assert client.get("/v1/me", headers=bearer(token)).json()["share_with_team"] is True
    # Same eviction/reseed bookkeeping as REST: the toggle moves the team epoch.
    sara = rest_login(client, "sara")["token"]
    cursor = feed(client, sara)["cursor"]
    web.post("/web/team/share", {})
    assert feed(client, sara, cursor) is not None


def test_stylesheet_link_carries_content_hash_cache_buster(web: Browser) -> None:
    import hashlib

    from booksync.web.routes import HERE

    expected = hashlib.sha256((HERE / "static" / "style.css").read_bytes()).hexdigest()[
        :12
    ]
    for path in ("/web/books", "/web/login"):
        page = web.get(path).text
        assert f'href="/web/static/style.css?v={expected}"' in page
    # The static mount ignores the query string.
    assert web.get(f"/web/static/style.css?v={expected}").status_code == 200
    assert "visually-hidden" not in web.get("/web/static/style.css").text


def test_static_css_and_no_management_routes(client: TestClient, web: Browser) -> None:
    page = web.get("/web/books")
    assert "<title>Library · Shpindex</title>" in page.text
    href = re.search(r'href="(/web/static/style.css\?v=[0-9a-f]{12})"', page.text)
    assert href
    css = web.get(href[1])
    assert css.status_code == 200 and "text/css" in css.headers["content-type"]
    assert href[1].endswith(hashlib.sha256(css.content).hexdigest()[:12])
    assert page.headers["cache-control"] == "no-store"
    for path in ("/web/users", "/web/tenants", "/web/admin"):
        assert web.get(path).status_code == 404


def test_trailing_slash_index_redirect_is_path_only(client: TestClient):
    browser = Browser(client.app)
    response = browser.get("/web/", headers={"X-Forwarded-Proto": "https"})
    assert response.status_code == 303
    assert response.headers["location"] == "/web/books"


def test_upload_with_unknown_xml_encoding_is_422(
    client: TestClient, users: None, epub_factory
):
    secret = rest_login(client, "eli")["token"]
    opf = b'<?xml version="1.0" encoding="not-a-real-encoding"?><package/>'
    response = client.post(
        "/v1/books",
        headers=bearer(secret),
        files={"file": ("bad.epub", epub_factory(overrides={"OEBPS/book.opf": opf}))},
    )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "invalid_epub"


# --- book reading-data hub --------------------------------------------------


def reading_annotation(client, secret, book_id, kind, progression=0.2, **fields):
    locator = {
        "href": "OEBPS/chapter.xhtml",
        "title": "Chapter One",
        "locations": {"progression": progression, "totalProgression": progression},
    }
    body = {"kind": kind, "locator": locator}
    if kind == "highlight":
        locator["text"] = {"highlight": "A highlighted passage"}
        body.update(color="#f0d25a", style="underline")
    elif kind == "note":
        body["note"] = "A note body"
    elif kind == "bookmark":
        body["title"] = "Saved place"
    else:
        body.update(
            color="purple",
            strokes=[[0, 0, 10000, 10000], [5000, 5000]],
            width=0.03,
            opacity=0.6,
            layout={"aspect_ratio": 0.5, "font_size": 18, "layout_id": "test"},
        )
    response = client.post(
        f"/v1/books/{book_id}/annotations",
        headers=bearer(secret),
        json={**body, **fields},
    )
    assert response.status_code == 201, response.text
    return response.json()


def report_position(client, secret, book_id, progression, chapter="Reading chapter"):
    state = feed(client, secret)
    response = client.post(
        "/v1/sync/push",
        headers=bearer(secret),
        json={
            "epoch": state["epoch"],
            "ops": [
                {
                    "op_id": str(uuid4()),
                    "type": "position",
                    "action": "set",
                    "book_id": book_id,
                    "base_rev": book_rev(client, secret, book_id)["position"]["rev"]
                    if book_rev(client, secret, book_id)["position"]
                    else 0,
                    "fields": {
                        "locator": {
                            "href": "OEBPS/chapter.xhtml",
                            "title": chapter,
                            "locations": {"totalProgression": progression},
                        },
                        "file_sha256": book_rev(client, secret, book_id)["file"][
                            "sha256"
                        ],
                        "client_time": "2026-12-07T01:02:03Z",
                    },
                }
            ],
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["results"][0]["status"] == "applied", response.text


def annotation_ids(page):
    return re.findall(r'data-annotation-id="([^"]+)"', page)


def test_book_reading_hub_renders_all_kinds_and_filters(client, web, epub_factory):
    book_id = upload(web, epub_factory)
    phone = rest_login(client, "eli")
    secret = phone["token"]
    ink = reading_annotation(
        client,
        secret,
        book_id,
        "ink",
        0.8,
        locator={
            "href": "OEBPS/second.xhtml",
            "title": "Chapter Two",
            "locations": {"progression": 0.2, "totalProgression": 0.8, "position": 42},
        },
    )
    bookmark = reading_annotation(client, secret, book_id, "bookmark", 0.4)
    note = reading_annotation(client, secret, book_id, "note", 0.3)
    highlight = reading_annotation(client, secret, book_id, "highlight", 0.1)
    path = f"/web/books/{book_id}"
    response = web.get(path)
    assert response.status_code == 200
    page = response.text
    assert annotation_ids(page) == [a["id"] for a in (highlight, note, bookmark, ink)]
    assert "All (4)" in page
    for label in ("Highlights", "Notes", "Bookmarks", "Ink"):
        assert f"{label} (1)" in page
    assert "<h3>Chapter One</h3>" in page and "<h3>Chapter Two</h3>" in page
    assert 'fill="#f0d25a"' in page and "underlined" in page
    assert "Saved place" in page and "Page 42" in page and "80% overall" in page
    assert 'class="ink-preview"' in page and 'viewBox="0 0 320 240"' in page
    assert 'stroke="purple"' in page and 'stroke-opacity="0.6"' in page
    assert 'stroke-width="3.6"' in page and 'stroke-linecap="round"' in page
    assert 'points="100.0,0.0 220.0,240.0"' in page
    assert '<circle cx="160.0" cy="120.0" r="1.8"' in page
    assert "Created <time" in page and "Updated <time" in page and "Phone" in page
    for item in (highlight, note, bookmark, ink):
        filtered = web.get(path, params={"kind": item["kind"]})
        assert filtered.status_code == 200
        assert annotation_ids(filtered.text) == [item["id"]]
        assert "All (4)" in filtered.text  # Counts describe the whole book.
        global_page = web.get("/web/annotations", params={"kind": item["kind"]})
        assert global_page.status_code == 200
        assert annotation_ids(global_page.text) == [item["id"]]
        assert f'href="{path}">Tiny story</a>' in global_page.text
    assert web.get(path, params={"kind": "bad"}).status_code == 422
    assert web.get("/web/annotations", params={"kind": "bad"}).status_code == 422


def test_book_progress_has_each_device_and_library_summary(client, web, epub_factory):
    book_id = upload(web, epub_factory)
    phone = rest_login(client, "eli")
    tablet = rest_login(client, "eli")
    web.post(f"/web/devices/{phone['device_id']}/rename", {"name": "iPhone"})
    web.post(f"/web/devices/{tablet['device_id']}/rename", {"name": "iPad"})
    report_position(client, phone["token"], book_id, 0.21, "Chapter Alpha")
    report_position(client, tablet["token"], book_id, 0.64, "Chapter Beta")
    reading_annotation(client, phone["token"], book_id, "note")
    page = web.get(f"/web/books/{book_id}").text
    assert '<progress value="0.64" max="1"' in page
    table = page.split("<caption>My per-device reading positions</caption>")[1].split(
        "</table>"
    )[0]
    assert "iPhone" in table and "iPad" in table
    assert "21%" in table and "64%" in table
    assert "Chapter Alpha" in table and "Chapter Beta" in table
    assert table.count("<time datetime=") == 3  # Current plus two device reports.
    assert "ago" in table or "just now" in table
    listing = web.get("/web/books").text
    assert "64%" in listing and "<td>1</td>" in listing


def test_annotations_escape_text_and_preserve_note_lines(client, web, epub_factory):
    book_id = upload(web, epub_factory)
    secret = rest_login(client, "eli")["token"]
    quote = '<script>alert("quote")</script>'
    body = '<img src=x onerror="alert(1)">\nSecond line & more'
    reading_annotation(
        client,
        secret,
        book_id,
        "highlight",
        locator={"href": "chapter.xhtml", "text": {"highlight": quote}},
        note=body,
        color="url(https://bad.invalid/x)",
        style='<svg onload="alert(1)">',
    )
    reading_annotation(client, secret, book_id, "note", note=body)
    reading_annotation(
        client, secret, book_id, "ink", color="url(https://bad.invalid/x)"
    )
    for path in (f"/web/books/{book_id}", "/web/annotations"):
        page = web.get(path).text
        assert "<script>" not in page and "<img src=x" not in page
        assert "<svg onload=" not in page and 'stroke="url(' not in page
        assert 'fill="url(' not in page
        assert "&lt;script&gt;alert(&#34;quote&#34;)&lt;/script&gt;" in page
        assert (
            "&lt;img src=x onerror=&#34;alert(1)&#34;&gt;\nSecond line &amp; more"
            in page
        )
        assert 'class="note-body preserve-lines"' in page
    assert "white-space: pre-wrap" in web.get("/web/static/style.css").text


def test_reading_hub_hides_deleted_annotations(client, web, epub_factory):
    book_id = upload(web, epub_factory)
    secret = rest_login(client, "eli")["token"]
    for kind in ("highlight", "note", "bookmark", "ink"):
        item = reading_annotation(client, secret, book_id, kind)
        response = web.post(
            f"/web/annotations/{item['id']}/delete", {"rev": item["rev"]}
        )
        assert response.status_code == 303
    for path in (f"/web/books/{book_id}", "/web/annotations"):
        page = web.get(path).text
        assert annotation_ids(page) == [] and 'class="ink-preview"' not in page
    assert "All (0)" in web.get(f"/web/books/{book_id}").text
    assert "<td>0</td>" in web.get("/web/books").text


def test_reading_order_uses_locator_when_progress_is_tied(client, web, epub_factory):
    book_id = upload(web, epub_factory)
    secret = rest_login(client, "eli")["token"]
    later = reading_annotation(
        client,
        secret,
        book_id,
        "bookmark",
        locator={"href": "z.xhtml", "locations": {"totalProgression": 0.2}},
    )
    middle = reading_annotation(
        client,
        secret,
        book_id,
        "bookmark",
        locator={
            "href": "a.xhtml",
            "locations": {"totalProgression": 0.2, "progression": 0.8},
        },
    )
    earlier = reading_annotation(
        client,
        secret,
        book_id,
        "bookmark",
        locator={
            "href": "a.xhtml",
            "locations": {"totalProgression": 0.2, "progression": 0.1},
        },
    )
    unknown = reading_annotation(
        client, secret, book_id, "note", locator={"href": "a.xhtml"}
    )
    page = web.get(f"/web/books/{book_id}").text
    assert annotation_ids(page) == [a["id"] for a in (earlier, middle, later, unknown)]


@pytest.mark.parametrize("hidden_by", ("share_off", "disabled"))
def test_reading_hub_team_visibility_and_tenant_isolation(
    client, db_engine, web, epub_factory, hidden_by
):
    book_id = upload(web, epub_factory)
    own_secret = rest_login(client, "eli")["token"]
    own = reading_annotation(
        client, own_secret, book_id, "note", note="My own annotation"
    )
    sara = make_web(client, "sara")
    teammate = rest_login(client, "sara")
    sara.post(
        f"/web/devices/{teammate['device_id']}/rename",
        {"name": "Private teammate device"},
    )
    shared = reading_annotation(
        client,
        teammate["token"],
        book_id,
        "ink",
        client_data={"secret": "private client data"},
    )
    report_position(client, teammate["token"], book_id, 0.73, "Shared teammate chapter")
    outsider = make_web(client, "mallory")
    other_book = upload(outsider, epub_factory, "Other tenant book")
    other_secret = rest_login(client, "mallory")["token"]
    other = reading_annotation(
        client,
        other_secret,
        other_book,
        "note",
        note="Other tenant annotation secret",
    )
    report_position(
        client, other_secret, other_book, 0.99, "Other tenant position secret"
    )
    page = web.get(f"/web/books/{book_id}").text
    assert set(annotation_ids(page)) == {own["id"], shared["id"]}
    assert "shared, read-only" in page and "sara" in page
    assert "73%" in page and "Shared teammate chapter" in page
    assert f"/web/annotations/{shared['id']}/delete" not in page
    assert "Private teammate device" not in page and "private client data" not in page
    assert "All (2)" in page
    assert "<td>2</td>" in web.get("/web/books").text
    for path in (
        f"/web/books/{book_id}",
        "/web/annotations",
        "/web/positions",
        "/web/books",
    ):
        text = web.get(path).text
        assert other["id"] not in text and other_book not in text
        assert "Other tenant" not in text and "99%" not in text
    assert outsider.get(f"/web/books/{book_id}").status_code == 404
    assert outsider.get("/web/annotations", params={"book": book_id}).status_code == 404
    assert own["id"] not in outsider.get("/web/annotations").text
    if hidden_by == "share_off":
        response = client.patch(
            "/v1/me",
            headers=bearer(teammate["token"]),
            json={"share_with_team": False},
        )
        assert response.status_code == 200
        # A user's own rows stay visible even when they stop sharing them.
        assert shared["id"] in sara.get(f"/web/books/{book_id}").text
    else:
        from booksync.tenants import set_disabled

        with Session(db_engine) as session:
            member_id = session.scalar(select(User.id).where(User.username == "sara"))
            set_disabled(session, member_id, True)
            session.commit()
    for path in (f"/web/books/{book_id}", "/web/annotations"):
        text = web.get(path).text
        assert shared["id"] not in text and own["id"] in text
        assert "Shared teammate chapter" not in text and "73%" not in text
    assert "All (1)" in web.get(f"/web/books/{book_id}").text
    assert "<td>1</td>" in web.get("/web/books").text


@pytest.mark.parametrize("kind", (None, "ink"))
def test_global_and_book_hub_annotation_lists_are_bounded(
    client, web, epub_factory, kind, monkeypatch
):
    from html import unescape

    book_id = upload(web, epub_factory)
    secret = rest_login(client, "eli")["token"]
    teammate = rest_login(client, "sara")["token"]
    ids = []
    for index in range(102):
        item = reading_annotation(
            client,
            secret if index % 2 else teammate,
            book_id,
            "ink",
            progression=index / 102,
        )
        ids.append(item["id"])
    note = reading_annotation(client, secret, book_id, "note", progression=1)
    if kind is None:
        ids.append(note["id"])
    params = {"book": book_id}
    if kind:
        params["kind"] = kind
    first = web.get("/web/annotations", params=params)
    assert first.status_code == 200
    assert annotation_ids(first.text) == ids[:100]
    target = unescape(re.search(r'href="([^"]+)">Next page</a>', first.text).group(1))
    second = web.get(target)
    assert second.status_code == 200
    assert annotation_ids(second.text) == ids[100:]
    assert "Next page" not in second.text
    assert f"book={book_id}" in target
    if kind:
        assert "kind=ink" in target
    # Filter links preserve the selected book and drop pagination.
    assert f'href="/web/annotations?book={book_id}&amp;kind=ink"' in first.text
    preview = Mock(wraps=reading.ink_preview)
    monkeypatch.setattr(reading, "ink_preview", preview)
    queries = []

    def record_query(connection, cursor, statement, parameters, context, executemany):
        if "FROM annotations JOIN books" in statement:
            queries.append((statement, parameters))

    engine = client.app.state.engine
    event.listen(engine, "before_cursor_execute", record_query)
    try:
        hub = web.get(f"/web/books/{book_id}", params={"kind": kind} if kind else {})
    finally:
        event.remove(engine, "before_cursor_execute", record_query)
    assert hub.status_code == 200
    assert annotation_ids(hub.text) == ids[:100]
    assert "All (103)" in hub.text
    assert "Ink (102)" in hub.text and "Notes (1)" in hub.text
    assert preview.call_count == 100  # No preview for the lookahead or hidden rows.
    assert len(queries) == 2  # One aggregate and one bounded list, regardless of size.
    aggregate = next(sql for sql, _ in queries if "GROUP BY" in sql)
    assert "GROUP BY annotations.kind" in aggregate
    assert "annotations.strokes" not in aggregate
    listing, parameters = next(query for query in queries if "GROUP BY" not in query[0])
    assert "LIMIT" in listing and 101 in parameters.values()
    if kind:
        assert "annotations.kind =" in listing
        assert "ink" in parameters.values()
    more = unescape(
        re.search(r'href="([^"]+)">More annotations</a>', hub.text).group(1)
    )
    assert more.startswith("/web/annotations?") and f"book={book_id}" in more
    if kind:
        assert "kind=ink" in more
    assert annotation_ids(web.get(more).text) == ids[100:]
    preview.reset_mock()
    filtered = web.get(f"/web/books/{book_id}", params={"kind": "note"})
    assert annotation_ids(filtered.text) == [note["id"]]
    assert "All (103)" in filtered.text
    assert "More annotations" not in filtered.text
    preview.assert_not_called()
    assert (
        web.get("/web/annotations", params={"page_token": "invalid"}).status_code == 400
    )
    changed_filter = (
        target.replace("kind=ink", "kind=note") if kind else target + "&kind=note"
    )
    assert web.get(changed_filter).status_code == 400


def test_create_agent_token_uses_csrf_and_fixed_scopes(
    web: Browser, db_engine: Engine
) -> None:
    page = web.get("/web/devices")
    assert 'value="agent"' in page.text
    assert (
        web.post(
            "/web/tokens", {"kind": "agent", "name": "Librarian"}, csrf="wrong"
        ).status_code
        == 403
    )
    response = web.post(
        "/web/tokens", {"kind": "agent", "name": "Librarian", "expires_days": "30"}
    )
    assert response.status_code == 200
    assert response.headers["cache-control"] == "no-store"
    with Session(db_engine) as session:
        token = session.scalar(select(Token).where(Token.kind == "agent"))
        assert token.name == "Librarian"
        assert token.expires_at > datetime.now(UTC)
        assert token.scopes == ["read", "write"]
        assert session.get(Device, token.device_id).platform == "agent"


def test_web_search_snippets_escape_hostile_text_and_wildcards(
    client: TestClient, db_engine: Engine, web: Browser, epub_factory
) -> None:
    from test_search import search_epub as search_epub_fixture

    from booksync.search.indexer import index_pending

    make = search_epub_fixture.__wrapped__(epub_factory)
    hostile = (
        "<p>Runs &lt;script&gt;alert(1)&lt;/script&gt; "
        "&lt;img src=x onerror=alert(1)&gt; 100% sure_thing.</p>"
    )
    upload_response = web.http.post(
        "/web/books/upload",
        data={"csrf": web.csrf},
        files={
            "file": (
                "h.epub",
                make(chapters=[hostile], title="Hostile"),
                "application/epub+zip",
            )
        },
    )
    assert upload_response.status_code == 303
    with Session(db_engine) as session:
        index_pending(session, client.app.state.settings)
    page = web.get("/web/books", params={"q": "runs"}).text
    assert "Matches inside books" in page
    matches = page.split("Matches inside books", 1)[1].split("</ul>", 1)[0]
    assert "<script" not in matches and "<img" not in matches
    assert "&lt;script&gt;" in matches and "&lt;img" in matches
    assert "<mark>Runs</mark>" in matches
    # `%` and `_` in a library query are literals, not LIKE wildcards.
    assert "Hostile" in web.get("/web/books", params={"q": "Hostile"}).text
    for wildcard in ("%", "_", "H_stile", "H%e"):
        assert "Hostile" not in web.get("/web/books", params={"q": wildcard}).text


def test_web_device_and_token_actions_are_owner_only(
    client: TestClient, db_engine: Engine, web: Browser
) -> None:
    phone = rest_login(client, "eli")
    device_id, token_id = phone["device_id"], phone["token_id"]
    # `sara` shares eli's tenant; `mallory` does not. Neither may act on eli's
    # device or token, and neither may learn that they exist.
    for who in ("sara", "mallory"):
        other = make_web(client, who)
        assert str(device_id) not in other.get("/web/devices").text
        assert str(token_id) not in other.get("/web/devices").text
        rename = other.post(f"/web/devices/{device_id}/rename", {"name": "Pwned"})
        delete = other.post(f"/web/devices/{device_id}/delete")
        revoke = other.post(f"/web/tokens/{token_id}/revoke")
        assert rename.status_code == 404, who
        assert delete.status_code == 404, who
        assert revoke.status_code == 404, who
    headers = bearer(phone["token"])
    assert client.get("/v1/me", headers=headers).status_code == 200
    names = {
        d["id"]: d["name"] for d in client.get("/v1/devices", headers=headers).json()
    }
    assert names[device_id] != "Pwned"


def test_library_badge_labels_are_unique_within_the_team():
    book_id, ids = uuid4(), [uuid4() for _ in range(4)]
    names = ["Eli", "Eli 1", "Eli 1b", "eli"]
    session = Mock()
    session.execute.side_effect = [
        Mock(all=lambda: []),
        list(zip(ids, names, strict=True)),
        [(book_id, i, 0, True) for i in ids],
    ]
    data = reading.library_reading_data(session, uuid4(), ids[0], [book_id])
    labels = [member["label"] for member in data[str(book_id)]["members"]]
    assert len(labels) == 4 and len(set(labels)) == 4


def test_web_relogin_keeps_a_renamed_device_name(
    client: TestClient, db_engine: Engine, users: None
) -> None:
    browser = Browser(client.app)
    assert browser.login("eli").status_code == 303
    with Session(db_engine) as session:
        device = session.scalar(select(Device).where(Device.platform == "web"))
        device.name = "Kitchen tablet"
        session.commit()
    browser.post("/web/logout")
    assert browser.login("eli").status_code == 303
    with Session(db_engine) as session:
        names = session.scalars(select(Device.name).where(Device.platform == "web"))
        assert list(names) == ["Kitchen tablet"]


def _cookie_header(response, name: str) -> str | None:
    return next(
        (
            c
            for c in response.headers.get_list("set-cookie")
            if c.startswith(f"{name}=")
        ),
        None,
    )


def test_session_cookie_lasts_a_year_and_renews_on_use(
    client: TestClient, db_engine: Engine, users: None
) -> None:
    browser = Browser(client.app)
    response = browser.login("eli")
    year = 365 * 24 * 3600
    assert f"Max-Age={year}" in _cookie_header(response, "booksync_session")
    with Session(db_engine) as session:
        # Nothing server-side expires: neither the login token nor the device.
        assert session.scalar(select(Token)).expires_at is None
    page = browser.get("/web/books")
    renewed = _cookie_header(page, "booksync_session")
    assert renewed is not None and f"Max-Age={year}" in renewed
    assert "HttpOnly" in renewed and "SameSite=lax" in renewed
    assert "Path=/web" in renewed
    # Anonymous pages do not mint a session cookie.
    assert (
        _cookie_header(Browser(client.app).get("/web/login"), "booksync_session")
        is None
    )


def test_logout_clears_long_lived_cookie_and_revoked_token_is_rejected(
    client: TestClient, users: None
) -> None:
    browser = Browser(client.app)
    browser.login("eli")
    secret = browser.http.cookies.get("booksync_session")
    csrf = CSRF.search(browser.get("/web/books").text).group(1)
    out = browser.http.post("/web/logout", data={"csrf": csrf})
    cleared = _cookie_header(out, "booksync_session")
    assert cleared is not None and "Max-Age=0" in cleared
    assert len(out.headers.get_list("set-cookie")) >= 1
    stale = Browser(client.app)
    stale.http.cookies.set("booksync_session", secret, path="/web")
    rejected = stale.get("/web/books")
    assert rejected.headers["location"] == "/web/login"
    cleared = _cookie_header(rejected, "booksync_session")
    assert cleared is not None and "Max-Age=0" in cleared
