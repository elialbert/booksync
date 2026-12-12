import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi_swagger import patch_fastapi
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from booksync import jobs
from booksync.api import router
from booksync.auth.rate_limit import LoginRateLimiter
from booksync.auth.request_budgets import budget_middleware
from booksync.body_limit import BodyLimitMiddleware
from booksync.config import Settings
from booksync.converter import SocketConverter
from booksync.db import create_db_engine, get_session
from booksync.errors import install_error_handlers
from booksync.web import router as web_router
from booksync.web.routes import HERE as WEB_DIR
from booksync.web.session import renew_session_cookie

logger = logging.getLogger(__name__)


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings if settings is not None else Settings()
    # Uvicorn supports TRACE (5), below Python's built-in DEBUG level.
    log_level = 5 if settings.log_level == "trace" else settings.log_level.upper()
    logging.basicConfig(level=log_level)
    logging.getLogger().setLevel(log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.engine = create_db_engine(settings)
        try:
            async with jobs.lifespan(
                enabled=settings.jobs_enabled,
                engine=app.state.engine,
                settings=settings,
            ):
                yield
        finally:
            app.state.engine.dispose()

    app = FastAPI(
        title="Shpindex",
        lifespan=lifespan,
        openapi_url="/v1/openapi.json",
        docs_url=None,
        swagger_ui_oauth2_redirect_url=None,
        redoc_url=None,
    )
    app.state.settings = settings
    app.state.converter = SocketConverter(settings)
    app.state.login_rate_limiter = LoginRateLimiter()
    app.add_middleware(BodyLimitMiddleware, max_bytes=settings.max_request_body_bytes)
    # Budget reservation stays outside body buffering, before reading any bytes.
    app.middleware("http")(budget_middleware)
    app.middleware("http")(renew_session_cookie)
    install_error_handlers(app)
    app.include_router(router)
    app.include_router(web_router)
    app.mount(
        "/web/static", StaticFiles(directory=WEB_DIR / "static"), name="web-static"
    )
    patch_fastapi(
        app,
        docs_url="/v1/docs",
        redirect_from_root_to_docs=False,
        swagger_js_url="/v1/docs/swagger-ui-bundle.js",
        swagger_css_url="/v1/docs/swagger-ui.css",
        swagger_favicon_url="/web/static/spool-32.png",
        # Swagger's remote validator must also stay off for self-hosted use.
        swagger_ui_parameters={"validatorUrl": None},
    )

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/readyz", responses={503: {"description": "Database unavailable"}})
    def readyz(session: Annotated[Session, Depends(get_session)]) -> JSONResponse:
        try:
            session.execute(text("SELECT 1"))
        except SQLAlchemyError as exc:
            logger.warning("Database readiness check failed: %s", exc)
            return JSONResponse(status_code=503, content={"status": "unavailable"})
        return JSONResponse(content={"status": "ready"})

    return app
