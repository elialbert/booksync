"""Database-backed UTC-minute budgets, shared by all server processes."""

import hashlib
import logging
import re
import time
from collections.abc import Awaitable, Callable
from uuid import UUID

from fastapi import Request, Response
from sqlalchemy import Engine, delete, text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from booksync.auth.tokens import resolve_token
from booksync.errors import ApiError, problem_response
from booksync.models import Device, RequestBudget, Token, User

logger = logging.getLogger(__name__)

# Explicit existing account-data routes allowed to agent credentials. New routes
# must opt in here; scope alone never grants new administrative permissions.
AGENT_ROUTES = {
    ("POST", "/v1/auth/logout"),
    ("GET", "/v1/me"),
    *((method, "/v1/collections") for method in ("GET", "POST")),
    *(
        (method, "/v1/collections/{collection_id}")
        for method in ("GET", "PATCH", "DELETE")
    ),
    ("POST", "/v1/collections/{collection_id}/members/ops"),
    ("PUT", "/v1/collections/{collection_id}/members"),
    ("PATCH", "/v1/me"),
    ("GET", "/v1/devices"),
    ("GET", "/v1/search"),
    ("GET", "/v1/sync/changes"),
    ("POST", "/v1/sync/push"),
    ("GET", "/v1/team"),
    ("GET", "/v1/team/changes"),
    ("POST", "/v1/books"),
    ("GET", "/v1/books"),
    ("GET", "/v1/books/{book_id}"),
    ("PATCH", "/v1/books/{book_id}"),
    ("DELETE", "/v1/books/{book_id}"),
    *(
        ("GET", f"/v1/books/{{book_id}}/{suffix}")
        for suffix in (
            "file",
            "cover",
            "positions",
            "team/positions",
            "team/annotations",
            "annotations",
        )
    ),
    ("POST", "/v1/books/{book_id}/annotations"),
    ("GET", "/v1/annotations"),
    *(
        (method, "/v1/annotations/{annotation_id}")
        for method in ("GET", "PATCH", "DELETE")
    ),
    ("POST", "/v1/uploads"),
    *((method, "/v1/uploads/{upload_id}") for method in ("HEAD", "PATCH", "DELETE")),
    *(
        ("GET", f"/v1/devices/{{device_id}}/library{suffix}")
        for suffix in ("", "/desired", "/activity")
    ),
    *(
        ("POST", f"/v1/devices/{{device_id}}/library{suffix}")
        for suffix in ("/desired", "/report")
    ),
}


def user_lock_key(user_id: UUID) -> int:
    """Signed 63-bit advisory-lock key for one user's budget reservations."""
    # Namespaced so it cannot collide with other advisory locks in this app.
    digest = hashlib.sha256(f"budget:{user_id}".encode()).digest()
    return int.from_bytes(digest[:8], "big") >> 1


def enforce_budgets(
    engine: Engine,
    *,
    token_id: UUID,
    user_id: UUID,
    agent: bool,
    library: bool,
    mutation: bool,
) -> None:
    budgets = []
    if agent:
        budgets.extend(
            ((f"agent:token:{token_id}", 120), (f"agent:user:{user_id}", 600))
        )
        if mutation:
            budgets.extend(
                ((f"mutation:token:{token_id}", 30), (f"mutation:user:{user_id}", 120))
            )
    if library:
        budgets.extend(
            ((f"library:token:{token_id}", 120), (f"library:user:{user_id}", 600))
        )
    if not budgets:
        return
    now = int(time.time())
    window = now // 60
    with Session(engine) as session:
        # One short, independent transaction serializes this user's reservations.
        # The lock is per user (token budgets belong to one user), so users never
        # queue behind each other. Separate from sync_state; never hold it while
        # doing work.
        session.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": user_lock_key(user_id)},
        )
        # Our own stale rows are covered by our lock; everyone else's are pruned
        # opportunistically, skipping rows another pruner already holds.
        session.execute(
            delete(RequestBudget).where(
                RequestBudget.window < window,
                RequestBudget.key.in_([key for key, _ in budgets]),
            )
        )
        session.execute(
            text(
                "DELETE FROM request_budgets WHERE key IN (SELECT key FROM "
                'request_budgets WHERE "window" < :window FOR UPDATE SKIP LOCKED)'
            ),
            {"window": window},
        )
        for key, limit in sorted(budgets):
            row = session.get(RequestBudget, key)
            if row is not None and row.count >= limit:
                raise ApiError(
                    429,
                    "rate_limited",
                    "Too many requests",
                    "Request budget exhausted.",
                    headers={"Retry-After": str(60 - now % 60)},
                )
        for key, _ in sorted(budgets):
            statement = insert(RequestBudget).values(key=key, window=window, count=1)
            session.execute(
                statement.on_conflict_do_update(
                    index_elements=["key"], set_={"count": RequestBudget.count + 1}
                )
            )
        session.commit()


async def budget_middleware(
    request: Request, call_next: Callable[[Request], Awaitable[Response]]
) -> Response:
    """Reserve before FastAPI eagerly reads JSON, forms or multipart bodies."""
    path = request.scope["path"]
    public = {"/v1/server", "/v1/auth/login", "/v1/openapi.json"}
    scheme, _, secret = request.headers.get("authorization", "").partition(" ")
    if (
        path.startswith("/v1/")
        and path not in public
        and not path.startswith("/v1/docs")
        and scheme.lower() == "bearer"
        and secret
    ):

        def reserve() -> tuple[User, Device, Token]:
            with Session(request.app.state.engine) as session:
                user, device, token = resolve_token(session, secret)
                token_id, user_id, agent = token.id, user.id, token.kind == "agent"
            # Authentication's read connection has been released before the
            # independent reservation transaction, including under concurrency.
            library = bool(
                re.fullmatch(
                    r"/v1/devices/[^/]+/library(?:/desired|/report|/activity)?", path
                )
            )
            enforce_budgets(
                request.app.state.engine,
                token_id=token_id,
                user_id=user_id,
                agent=agent,
                library=library,
                mutation=request.method not in {"GET", "HEAD", "OPTIONS"},
            )
            return user, device, token

        try:
            request.state.resolved_auth = await run_in_threadpool(reserve)
        except ApiError as exc:
            return problem_response(exc)
    try:
        return await call_next(request)
    except ClientDisconnect:
        # The client went away mid-body (e.g. a cancelled upload). Handlers'
        # context managers have already cleaned up; nobody is left to answer,
        # so log one line instead of letting uvicorn print a traceback.
        logger.info(
            "Client disconnected mid-request: %s %s", request.method, request.url.path
        )
        return Response(status_code=499)
