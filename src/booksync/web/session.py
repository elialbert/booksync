"""Cookie sessions for the web UI (§20): a `device` token held in an HttpOnly cookie."""

import hashlib
import hmac
from dataclasses import dataclass
from ipaddress import ip_address
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request, Response
from sqlalchemy.orm import Session

from booksync.auth.dependencies import Principal, principal_for_secret
from booksync.auth.tokens import auth_error
from booksync.db import get_session
from booksync.errors import ApiError

SESSION_COOKIE = "booksync_session"
DEVICE_COOKIE = "booksync_device"
LOGIN_CSRF_COOKIE = "booksync_login_csrf"
WEB_PATH = "/web"
DEVICE_COOKIE_MAX_AGE = 400 * 24 * 3600
SESSION_COOKIE_MAX_AGE = 365 * 24 * 3600


def is_https(request: Request) -> bool:
    if request.url.scheme == "https":
        return True
    # Behind a trusted reverse proxy the app itself sees plain HTTP.
    try:
        peer = ip_address(request.client.host) if request.client else None
    except ValueError:
        return False
    trusted = request.app.state.settings.trusted_proxies
    return (
        peer is not None
        and any(peer in network for network in trusted)
        # The last hop is the one our trusted proxy appended; earlier ones can
        # be client-supplied.
        and ",".join(request.headers.getlist("x-forwarded-proto"))
        .rsplit(",", 1)[-1]
        .strip()
        .lower()
        == "https"
    )


def set_cookie(
    request: Request,
    response: Response,
    name: str,
    value: str,
    max_age: int | None = None,
) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path=WEB_PATH,
        httponly=True,
        samesite="lax",
        secure=is_https(request),
    )


def clear_cookie(response: Response, name: str) -> None:
    response.delete_cookie(name, path=WEB_PATH)


def session_csrf(token_hash: bytes) -> str:
    """Per-session CSRF token, derived from the server-side token digest.

    The digest never leaves the server (the cookie holds the secret), so a page
    from another origin cannot compute it. It changes with every login.
    """
    return hmac.new(token_hash, b"booksync-web-csrf", hashlib.sha256).hexdigest()


def csrf_matches(expected: str, supplied: str | None) -> bool:
    # compare_digest(str, str) rejects non-ASCII with TypeError. Malformed form
    # tokens must fail authentication, including before receiving upload bytes.
    return (
        bool(supplied)
        and supplied.isascii()
        and hmac.compare_digest(expected, supplied)
    )


def device_cookie_id(request: Request) -> UUID | None:
    try:
        return UUID(request.cookies.get(DEVICE_COOKIE, ""))
    except ValueError:
        return None


@dataclass(frozen=True)
class WebSession:
    principal: Principal
    csrf: str
    username: str

    def check_csrf(self, supplied: str | None) -> None:
        if not csrf_matches(self.csrf, supplied):
            raise ApiError(
                403,
                "csrf_failed",
                "Forbidden",
                "The form's security token was missing or stale. "
                "Go back, reload the page and try again.",
            )


def web_session(
    request: Request, session: Annotated[Session, Depends(get_session)]
) -> WebSession:
    secret = request.cookies.get(SESSION_COOKIE)
    if not secret:
        raise auth_error("unauthenticated")
    principal = principal_for_secret(session, secret)
    # Only sessions this UI created: a pasted app or API token is not a login.
    if principal.token_kind != "device" or principal.device.platform != "web":
        raise auth_error("invalid_token")
    # Sliding renewal: renew_session_cookie re-sets the cookie on the response.
    request.state.renew_session = secret
    return WebSession(
        principal=principal,
        csrf=session_csrf(bytes(principal.token.token_hash)),
        username=principal.user.username,
    )


Web = Annotated[WebSession, Depends(web_session)]


async def renew_session_cookie(request: Request, call_next) -> Response:
    """Re-set the session cookie after each authenticated web request.

    The year then counts from last use. No database work: the token itself
    never expires. Responses that already set or clear the cookie are left
    alone, so logout and rejected sessions still end it.
    """
    response = await call_next(request)
    secret = getattr(request.state, "renew_session", None)
    if secret and not any(
        value.startswith(f"{SESSION_COOKIE}=")
        for value in response.headers.getlist("set-cookie")
    ):
        set_cookie(
            request, response, SESSION_COOKIE, secret, max_age=SESSION_COOKIE_MAX_AGE
        )
    return response
