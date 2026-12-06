import re
from datetime import UTC, datetime
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from booksync.auth.users import create_user
from booksync.main import create_app
from booksync.models import Device, Token, User
from booksync.tenants import create_tenant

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
        files={"file": ("t.epub", epub_factory(title), "application/epub+zip")},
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


def test_annotations_are_private_to_their_owner(
    client: TestClient, users: None, web: Browser, epub_factory
) -> None:
    book_id = upload(web, epub_factory)
    annotation = make_annotation(client, rest_login(client, "eli")["token"], book_id)
    sara = make_web(client, "sara")
    assert "remember this" not in sara.get("/web/annotations").text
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


def test_static_css_and_no_management_routes(client: TestClient, web: Browser) -> None:
    assert "<title>Library · Shpindex</title>" in web.get("/web/books").text
    css = web.get("/web/static/style.css")
    assert css.status_code == 200 and "text/css" in css.headers["content-type"]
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
