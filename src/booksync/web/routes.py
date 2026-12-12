"""Web UI routes: cookie-authenticated HTML over the same service functions as REST."""

import hashlib
import secrets
from collections.abc import Callable, Coroutine
from datetime import UTC, datetime, timedelta
from itertools import groupby
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import urlencode
from uuid import UUID

from fastapi import APIRouter, Depends, Form, Header, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import RedirectResponse
from fastapi.routing import APIRoute
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.api.schemas.auth import DeviceInput, LoginInput
from booksync.api.schemas.credentials import DeviceRename, TokenCreate
from booksync.auth.dependencies import tenant_read_snapshot
from booksync.auth.login import login
from booksync.auth.management import (
    create_named_token,
    get_device,
    revoke_device,
    revoke_token,
)
from booksync.auth.rate_limit import client_ip
from booksync.db import get_session
from booksync.errors import ApiError
from booksync.library.annotations import edit_annotation
from booksync.library.books import SORT_DIRECTIONS, get_book, list_books
from booksync.library.download import download_book, download_cover
from booksync.library.edits import book_detail, edit_book
from booksync.library.upload import import_book, receive_upload
from booksync.models import Blob, Device, Token, User
from booksync.search.query import search
from booksync.storage import BlobStore, IncomingBlob
from booksync.sync.positions import book_positions
from booksync.sync.purge import purge_book
from booksync.team import book_team_positions, team_roster
from booksync.tenants import set_share_with_team
from booksync.web.reading import (
    annotation_counts,
    annotations,
    ink_color,
    library_reading_data,
    reading_order,
)
from booksync.web.session import (
    DEVICE_COOKIE,
    DEVICE_COOKIE_MAX_AGE,
    LOGIN_CSRF_COOKIE,
    SESSION_COOKIE,
    SESSION_COOKIE_MAX_AGE,
    Web,
    clear_cookie,
    csrf_matches,
    device_cookie_id,
    set_cookie,
)

HERE = Path(__file__).parent
templates = Jinja2Templates(directory=HERE / "templates")  # autoescape is on
# Cache-bust the stylesheet: browsers keep an old style.css across deploys otherwise.
templates.env.globals["static_version"] = hashlib.sha256(
    (HERE / "static" / "style.css").read_bytes()
).hexdigest()[:12]
SECURITY_HEADERS = {
    "Cache-Control": "no-store",
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; style-src 'self'; "
        "form-action 'self'; base-uri 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}
NOTICES = {
    "saved": "Saved.",
    "removed": "Book removed. You can restore it from the removed list.",
    "restored": "Book restored.",
    "purged": "Book permanently deleted.",
    "uploaded": "Book uploaded.",
    "duplicate": "That book is already in the library.",
    "deleted": "Deleted.",
    "revoked": "Revoked.",
    "shared": "Sharing preference updated.",
    "nochange": "Nothing to change.",
    "pagination_reset": (
        "That page no longer matches this view. Showing the first page."
    ),
}
AUTH_CODES = {"unauthenticated", "invalid_token", "token_revoked", "token_expired"}


def _filesize(value: int | None) -> str:
    if value is None:
        return ""
    size = float(value)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def _date(value: str | datetime | None) -> str:
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M")
    return value[:16].replace("T", " ")


def _percent(value: float | None) -> str:
    return "" if value is None else f"{value * 100:.0f}%"


def _relative(value: str | None) -> str:
    if not value:
        return ""
    seconds = max(
        0, (datetime.now(UTC) - datetime.fromisoformat(value)).total_seconds()
    )
    for unit, size in (("day", 86400), ("hour", 3600), ("minute", 60)):
        count = int(seconds // size)
        if count:
            return f"{count} {unit}{'s' if count != 1 else ''} ago"
    return "just now"


templates.env.filters.update(
    filesize=_filesize,
    date=_date,
    percent=_percent,
    relative=_relative,
    ink_color=ink_color,
)


def render(
    request: Request,
    name: str,
    ws: Any = None,
    status: int = 200,
    **context: Any,
) -> Response:
    notice = NOTICES.get(request.query_params.get("notice", ""))
    return templates.TemplateResponse(
        request,
        name,
        {"ws": ws, "csrf": ws.csrf if ws else "", "notice": notice, **context},
        status_code=status,
    )


def redirect(path: str, notice: str | None = None, **query: str) -> Response:
    if notice:
        query["notice"] = notice
    target = "/web" + path + (f"?{urlencode(query)}" if query else "")
    return RedirectResponse(target, status_code=303)


def error_response(request: Request, error: ApiError) -> Response:
    if error.status == 401 or error.code in AUTH_CODES | {"user_disabled"}:
        response = redirect("/login")
        clear_cookie(response, SESSION_COOKIE)
        return response
    detail = error.detail
    if error.status == 409:
        detail += " Reload the page and try again."
    return render(
        request, "error.html", status=error.status, error=error, detail=detail
    )


class WebRoute(APIRoute):
    """Render ApiError and validation failures as HTML pages, and harden headers."""

    def get_route_handler(
        self,
    ) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        original = super().get_route_handler()

        async def handler(request: Request) -> Response:
            try:
                response = await original(request)
            except ApiError as error:
                response = error_response(request, error)
            except RequestValidationError:
                response = error_response(
                    request,
                    ApiError(
                        422, "validation_failed", "Invalid input", "Invalid input."
                    ),
                )
            for key, value in SECURITY_HEADERS.items():
                response.headers.setdefault(key, value)
            return response

        return handler


router = APIRouter(prefix="/web", route_class=WebRoute, include_in_schema=False)
Db = Annotated[Session, Depends(get_session)]
Csrf = Annotated[str | None, Form()]
IfMatchRev = Annotated[int | None, Form()]


def if_match(rev: int | None) -> str | None:
    return None if rev is None else f'"{rev}"'


# "/" is explicit: Starlette's slash redirect builds an absolute URL, which
# says http:// behind a TLS proxy (we do not trust forwarded headers).
@router.get("")
@router.get("/")
def index() -> Response:
    return redirect("/books")


# --- login / logout ---------------------------------------------------------


@router.get("/login")
def login_page(request: Request) -> Response:
    token = secrets.token_urlsafe(24)
    response = render(request, "login.html", login_csrf=token)
    set_cookie(request, response, LOGIN_CSRF_COOKIE, token, max_age=3600)
    return response


@router.post("/login")
def login_submit(
    request: Request,
    session: Db,
    username: Annotated[str, Form()] = "",
    password: Annotated[str, Form()] = "",
    csrf: Csrf = None,
) -> Response:
    expected = request.cookies.get(LOGIN_CSRF_COOKIE, "")
    if not expected or not csrf_matches(expected, csrf):
        raise ApiError(
            403,
            "csrf_failed",
            "Forbidden",
            "The login form expired. Reload the page and try again.",
        )
    try:
        data = LoginInput(
            username=username,
            password=password,
            device=DeviceInput(
                id=device_cookie_id(request), name="Web browser", platform="web"
            ),
        )
        result = login(
            session,
            data,
            request.app.state.login_rate_limiter,
            client_ip(request),
            keep_device_name=True,  # the user may have renamed this browser
        )
    except (ApiError, ValidationError) as error:
        status = error.status if isinstance(error, ApiError) else 401
        message = (
            "Too many attempts. Wait a minute and try again."
            if status == 429
            else "Wrong username or password."
        )
        response = render(
            request,
            "login.html",
            status=status,
            login_csrf=expected,
            login_error=message,
            username=username,
        )
        if isinstance(error, ApiError) and error.headers:
            response.headers.update(error.headers)
        return response
    response = redirect("/books")
    set_cookie(
        request,
        response,
        SESSION_COOKIE,
        result.token,
        max_age=SESSION_COOKIE_MAX_AGE,
    )
    set_cookie(
        request,
        response,
        DEVICE_COOKIE,
        str(result.device_id),
        max_age=DEVICE_COOKIE_MAX_AGE,
    )
    clear_cookie(response, LOGIN_CSRF_COOKIE)
    return response


@router.post("/logout")
def logout(ws: Web, session: Db, csrf: Csrf = None) -> Response:
    ws.check_csrf(csrf)
    ws.principal.token.revoked_at = datetime.now(UTC)
    session.commit()
    response = redirect("/login")
    clear_cookie(response, SESSION_COOKIE)
    return response


# --- library ----------------------------------------------------------------


@router.get("/books")
def books_page(
    request: Request,
    ws: Web,
    session: Db,
    q: Annotated[str | None, Query(max_length=1024, pattern=r"^[^\x00]*$")] = None,
    removed: bool = False,
    sort: str = "added",
    direction: str | None = None,
    page_token: Annotated[str | None, Query(max_length=8192)] = None,
) -> Response:
    q = q.strip() if q else None
    sort = sort if sort in SORT_DIRECTIONS else "added"
    direction = direction if direction in ("asc", "desc") else SORT_DIRECTIONS[sort]
    with tenant_read_snapshot(session, ws.principal.user_id) as tenant_id:
        try:
            books = list_books(
                session,
                tenant_id=tenant_id,
                user_id=ws.principal.user_id,
                q=q or None,
                tag=None,
                removed=removed,
                sort=sort,
                direction=direction,
                limit=50,
                page_token=page_token,
            )
        except ApiError as error:
            if not page_token or error.status != 400:
                raise
            return redirect(
                "/books",
                "pagination_reset",
                q=q or "",
                removed=str(removed).lower(),
                sort=sort,
                direction=direction,
            )
        reading = library_reading_data(
            session,
            tenant_id,
            ws.principal.user_id,
            [UUID(book["id"]) for book in books["items"]],
        )
        hits = None
        if q and not page_token and not removed:
            hits = search(
                session,
                tenant_id=tenant_id,
                q=q,
                book_id=None,
                limit=20,
                page_token=None,
            )
    return render(
        request,
        "books.html",
        ws,
        books=books,
        q=q or "",
        removed=removed,
        sort=sort,
        direction=direction,
        sort_directions=SORT_DIRECTIONS,
        hits=hits,
        reading=reading,
    )


@router.post("/books/upload")
async def upload(request: Request, ws: Web, session: Db) -> Response:
    settings = request.app.state.settings
    device_id, user_id = ws.principal.device.id, ws.principal.user.id
    # End auth's read transaction before receiving the body.
    await run_in_threadpool(session.rollback)
    with IncomingBlob(settings.data_dir, settings.max_upload_mb * 1024**2) as incoming:
        upload_result = await receive_upload(
            request, incoming, check_csrf=ws.check_csrf
        )
        book, deduplicated = await run_in_threadpool(
            import_book,
            session,
            BlobStore(settings.data_dir),
            path=incoming.path,
            size=incoming.size,
            sha256=upload_result.sha256,
            filename=upload_result.filename,
            device_id=device_id,
            user_id=user_id,
            converter=request.app.state.converter,
            max_upload_bytes=settings.max_upload_mb * 1024**2,
        )
    return redirect(f"/books/{book['id']}", "duplicate" if deduplicated else "uploaded")


def _own_book(session: Session, ws: Web, book_id: UUID) -> dict:
    with tenant_read_snapshot(session, ws.principal.user_id) as tenant_id:
        return book_detail(
            session, get_book(session, tenant_id, book_id), ws.principal.user_id
        )


@router.get("/books/{book_id}")
def book_page(
    request: Request,
    ws: Web,
    session: Db,
    book_id: UUID,
    kind: Annotated[
        str | None, Query(pattern="^(highlight|note|bookmark|ink)$")
    ] = None,
) -> Response:
    with tenant_read_snapshot(session, ws.principal.user_id) as tenant_id:
        book = book_detail(
            session, get_book(session, tenant_id, book_id), ws.principal.user_id
        )
        counts = annotation_counts(session, tenant_id, ws.principal.user_id, book_id)
        result = annotations(
            session, tenant_id, ws.principal.user_id, book_id=book_id, kind=kind
        )
        ordered = sorted(result["items"], key=reading_order)
        groups = [
            (chapter, list(chapter_items))
            for chapter, chapter_items in groupby(
                ordered,
                key=lambda item: (
                    item["locator"].get("title") or item["locator"]["href"]
                ),
            )
        ]
        positions = book_positions(session, ws.principal.user_id, book_id)
        team_positions = book_team_positions(
            session, tenant_id, ws.principal.user_id, book_id
        )["positions"]
        owners = {
            member["id"]: member["username"]
            for member in team_roster(session, tenant_id, ws.principal.user_id)[
                "members"
            ]
        }
    return render(
        request,
        "book.html",
        ws,
        book=book,
        groups=groups,
        counts=counts,
        kind=kind,
        next_page_token=result["next_page_token"],
        next_page_query=urlencode(
            {
                key: value
                for key, value in {
                    "book": book_id,
                    "kind": kind,
                    "page_token": result["next_page_token"],
                }.items()
                if value is not None
            }
        ),
        positions=positions,
        team_positions=team_positions,
        owners=owners,
    )


@router.get("/books/{book_id}/file")
def book_file(
    request: Request,
    ws: Web,
    session: Db,
    book_id: UUID,
    range_header: Annotated[str | None, Header(alias="Range")] = None,
    if_range: Annotated[str | None, Header()] = None,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    with tenant_read_snapshot(session, ws.principal.user_id) as tenant_id:
        return download_book(
            BlobStore(request.app.state.settings.data_dir),
            get_book(session, tenant_id, book_id),
            range_header,
            if_range,
            if_none_match,
        )


@router.get("/books/{book_id}/cover")
def book_cover(
    request: Request,
    ws: Web,
    session: Db,
    book_id: UUID,
    if_none_match: Annotated[str | None, Header()] = None,
) -> Response:
    with tenant_read_snapshot(session, ws.principal.user_id) as tenant_id:
        book = get_book(session, tenant_id, book_id)
        cover = session.get(Blob, book.cover_sha256) if book.cover_sha256 else None
        return download_cover(
            BlobStore(request.app.state.settings.data_dir), cover, if_none_match
        )


def _lines(text: str) -> list[str]:
    parts = text.replace(",", "\n").splitlines()
    return list(dict.fromkeys(part.strip() for part in parts if part.strip()))


def _edit_fields(current: dict, form: dict[str, str]) -> dict:
    """Only the fields the form actually changed, in the REST PATCH's shape."""
    known = {author["name"]: author for author in current["authors"]}
    authors = [
        known.get(name, {"name": name}) for name in _lines(form.get("authors", ""))
    ]
    series_index = form.get("series_index", "").strip()
    wanted: dict[str, Any] = {
        "title": form.get("title", "").strip(),
        "authors": authors,
        "series": form.get("series", "").strip() or None,
        "series_index": float(series_index) if series_index else None,
        "tags": _lines(form.get("tags", "")),
        "language": form.get("language", "").strip() or None,
        "description": form.get("description", "").strip() or None,
        "favorite": form.get("favorite") == "on",
    }
    return {key: value for key, value in wanted.items() if current.get(key) != value}


@router.post("/books/{book_id}/edit")
async def book_edit(request: Request, ws: Web, session: Db, book_id: UUID) -> Response:
    form = {key: str(value) for key, value in (await request.form()).items()}
    ws.check_csrf(form.get("csrf"))
    try:
        rev = int(form["rev"])
        fields = _edit_fields(_own_book(session, ws, book_id), form)
    except (KeyError, ValueError) as error:
        raise ApiError(
            422, "validation_failed", "Invalid input", "Invalid book form."
        ) from error
    if not fields:
        return redirect(f"/books/{book_id}", "nochange")
    await run_in_threadpool(
        edit_book,
        session,
        book_id,
        ws.principal.user.id,
        ws.principal.device.id,
        fields,
        if_match(rev),
    )
    return redirect(f"/books/{book_id}", "saved")


@router.post("/books/{book_id}/remove")
def book_remove(
    ws: Web, session: Db, book_id: UUID, csrf: Csrf = None, rev: IfMatchRev = None
) -> Response:
    ws.check_csrf(csrf)
    edit_book(
        session,
        book_id,
        ws.principal.user.id,
        ws.principal.device.id,
        {"removed": True},
        if_match(rev),
    )
    return redirect("/books", "removed")


@router.post("/books/{book_id}/restore")
def book_restore(
    ws: Web, session: Db, book_id: UUID, csrf: Csrf = None, rev: IfMatchRev = None
) -> Response:
    ws.check_csrf(csrf)
    edit_book(
        session,
        book_id,
        ws.principal.user.id,
        ws.principal.device.id,
        {"removed": False},
        if_match(rev),
    )
    return redirect(f"/books/{book_id}", "restored")


@router.get("/books/{book_id}/purge")
def purge_page(request: Request, ws: Web, session: Db, book_id: UUID) -> Response:
    return render(request, "purge.html", ws, book=_own_book(session, ws, book_id))


@router.post("/books/{book_id}/purge")
def purge_submit(
    ws: Web, session: Db, book_id: UUID, csrf: Csrf = None, rev: IfMatchRev = None
) -> Response:
    ws.check_csrf(csrf)
    purge_book(session, ws.principal.user.id, book_id, if_match(rev))
    return redirect("/books", "purged")


# --- annotations and positions ---------------------------------------------


@router.get("/annotations")
def annotations_page(
    request: Request,
    ws: Web,
    session: Db,
    book: UUID | None = None,
    kind: Annotated[
        str | None, Query(pattern="^(highlight|note|bookmark|ink)$")
    ] = None,
    page_token: Annotated[str | None, Query(max_length=8192)] = None,
) -> Response:
    with tenant_read_snapshot(session, ws.principal.user_id) as tenant_id:
        result = annotations(
            session,
            tenant_id,
            ws.principal.user_id,
            book_id=book,
            kind=kind,
            limit=100,
            page_token=page_token,
        )
    groups: dict[str, list[dict]] = {}
    for item in result["items"]:
        groups.setdefault(item["book_id"], []).append(item)
    return render(
        request,
        "annotations.html",
        ws,
        groups=[
            (book_id, items[0]["book_title"], items)
            for book_id, items in groups.items()
        ],
        next_page_token=result["next_page_token"],
        next_page_query=urlencode(
            {
                key: value
                for key, value in {
                    "kind": kind,
                    "book": book,
                    "page_token": result["next_page_token"],
                }.items()
                if value is not None
            }
        ),
        kind=kind,
        book=book,
    )


@router.post("/annotations/{annotation_id}/delete")
def annotation_delete(
    ws: Web,
    session: Db,
    annotation_id: UUID,
    csrf: Csrf = None,
    rev: IfMatchRev = None,
) -> Response:
    ws.check_csrf(csrf)
    edit_annotation(
        session,
        ws.principal.user.id,
        ws.principal.device.id,
        annotation_id,
        {},
        if_match(rev),
        delete=True,
    )
    return redirect("/annotations", "deleted")


@router.get("/positions")
def positions_page(request: Request, ws: Web, session: Db) -> Response:
    rows = []
    with tenant_read_snapshot(session, ws.principal.user_id) as tenant_id:
        books = list_books(
            session,
            tenant_id=tenant_id,
            user_id=ws.principal.user_id,
            q=None,
            tag=None,
            removed=False,
            sort="recent",
            limit=500,
            page_token=None,
        )["items"]
        for book in books:
            positions = book_positions(session, ws.principal.user_id, UUID(book["id"]))
            if positions["position"] or positions["device_positions"]:
                rows.append((book, positions))
    return render(request, "positions.html", ws, rows=rows)


# --- devices and tokens -----------------------------------------------------


@router.get("/devices")
def devices_page(
    request: Request, ws: Web, session: Db, created: str | None = None
) -> Response:
    user_id = ws.principal.user.id
    devices = session.scalars(
        select(Device).where(Device.user_id == user_id).order_by(Device.created_at)
    ).all()
    tokens = session.scalars(
        select(Token).where(Token.user_id == user_id).order_by(Token.created_at)
    ).all()
    return render(
        request,
        "devices.html",
        ws,
        devices=devices,
        tokens=tokens,
        device_names={device.id: device.name for device in devices},
        current_device=ws.principal.device.id,
        current_token=ws.principal.token.id,
    )


@router.post("/devices/{device_id}/rename")
def device_rename(
    ws: Web,
    session: Db,
    device_id: UUID,
    name: Annotated[str, Form()] = "",
    csrf: Csrf = None,
) -> Response:
    ws.check_csrf(csrf)
    try:
        data = DeviceRename(name=name.strip())
    except ValidationError as error:
        raise ApiError(
            422, "validation_failed", "Invalid input", "Enter a device name."
        ) from error
    get_device(session, ws.principal.user.id, device_id).name = data.name
    session.commit()
    return redirect("/devices", "saved")


@router.post("/devices/{device_id}/delete")
def device_delete(ws: Web, session: Db, device_id: UUID, csrf: Csrf = None) -> Response:
    ws.check_csrf(csrf)
    revoke_device(session, ws.principal.user.id, device_id)
    session.commit()
    if device_id == ws.principal.device.id:
        response = redirect("/login")
        clear_cookie(response, SESSION_COOKIE)
        return response
    return redirect("/devices", "revoked")


@router.post("/tokens/{token_id}/revoke")
def token_revoke(ws: Web, session: Db, token_id: UUID, csrf: Csrf = None) -> Response:
    ws.check_csrf(csrf)
    revoke_token(session, ws.principal.user.id, token_id)
    session.commit()
    if token_id == ws.principal.token.id:
        response = redirect("/login")
        clear_cookie(response, SESSION_COOKIE)
        return response
    return redirect("/devices", "revoked")


@router.post("/tokens")
def token_create(
    request: Request,
    ws: Web,
    session: Db,
    name: Annotated[str, Form()] = "",
    scope_write: Annotated[bool, Form()] = False,
    kind: Annotated[Literal["api", "agent"], Form()] = "api",
    expires_days: Annotated[str, Form()] = "",
    csrf: Csrf = None,
) -> Response:
    ws.check_csrf(csrf)
    try:
        days = int(expires_days) if expires_days.strip() else None
        if days is not None and not 1 <= days <= 3650:
            raise ValueError
        data = TokenCreate(
            name=name.strip(),
            kind=kind,
            scopes=["read", "write"] if scope_write or kind == "agent" else ["read"],
            expires_at=datetime.now(UTC) + timedelta(days=days) if days else None,
        )
    except (ValueError, ValidationError) as error:
        raise ApiError(
            422,
            "validation_failed",
            "Invalid input",
            "Enter a name, and optionally an expiry of 1 to 3650 days.",
        ) from error
    if not set(data.scopes).issubset(ws.principal.scopes):
        raise ApiError(
            403,
            "insufficient_scope",
            "Forbidden",
            "Requested scopes exceed the caller's.",
        )
    secret, token = create_named_token(session, ws.principal.user.id, data)
    scopes, prefix = list(token.scopes), token.prefix
    session.commit()
    return render(
        request,
        "token_created.html",
        ws,
        secret=secret,
        token_name=data.name,
        scopes=scopes,
        prefix=prefix,
    )


# --- team -------------------------------------------------------------------


@router.get("/team")
def team_page(request: Request, ws: Web, session: Db) -> Response:
    with tenant_read_snapshot(session, ws.principal.user_id) as tenant_id:
        roster = team_roster(session, tenant_id, ws.principal.user_id)
        share = session.scalar(
            select(User.share_with_team).where(User.id == ws.principal.user_id)
        )
    return render(request, "team.html", ws, roster=roster, share=share)


@router.post("/team/share")
def team_share(
    ws: Web,
    session: Db,
    share_with_team: Annotated[str, Form()] = "",
    csrf: Csrf = None,
) -> Response:
    ws.check_csrf(csrf)
    set_share_with_team(session, ws.principal.user_id, share_with_team == "on")
    session.commit()
    return redirect("/team", "shared")
