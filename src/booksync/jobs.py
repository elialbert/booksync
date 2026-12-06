"""Periodic, in-process async jobs. Register jobs before the app starts."""

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from sqlalchemy import Engine, delete
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from booksync.config import Settings
from booksync.models import Upload
from booksync.search.indexer import index_pending
from booksync.storage import upload_path
from booksync.sync.prune import prune

logger = logging.getLogger(__name__)
EXPIRE_UPLOADS_INTERVAL = 900.0


@dataclass(frozen=True)
class Job:
    name: str
    interval: float
    func: Callable[[], Awaitable[None]]


_registry: dict[str, Job] = {}


def register(name: str, interval: float, func: Callable[[], Awaitable[None]]) -> None:
    if name in _registry:
        raise ValueError(f"Job already registered: {name}")
    if not math.isfinite(interval) or interval <= 0:
        raise ValueError("Job interval must be finite and positive")
    _registry[name] = Job(name, interval, func)


def expire_uploads(
    engine: Engine, data_dir: Path, *, now: datetime | None = None
) -> int:
    cutoff = now if now is not None else datetime.now(UTC)
    with Session(engine) as session:
        expired_ids = list(
            session.scalars(
                delete(Upload).where(Upload.expires_at <= cutoff).returning(Upload.id)
            )
        )
        session.commit()
    for upload_id in expired_ids:
        upload_path(data_dir, upload_id).unlink(missing_ok=True)
    return len(expired_ids)


async def _run(job: Job) -> None:
    while True:
        try:
            await job.func()
        except Exception:
            logger.exception("Background job %s failed", job.name)
        await asyncio.sleep(job.interval)


@asynccontextmanager
async def lifespan(
    enabled: bool = True,
    *,
    engine: Engine | None = None,
    settings: Settings | None = None,
) -> AsyncIterator[None]:
    """Run each job immediately, then wait its interval between invocations."""
    registry = dict(_registry)
    if engine is not None and settings is not None:

        def prune_sync() -> None:
            with Session(engine) as session:
                prune(session, settings)

        async def daily_prune() -> None:
            await run_in_threadpool(prune_sync)

        def index_sync() -> None:
            with Session(engine) as session:
                index_pending(session, settings)

        async def index_books() -> None:
            await run_in_threadpool(index_sync)

        registry["search-index"] = Job("search-index", 5, index_books)
        registry["sync-prune"] = Job("sync-prune", 24 * 60 * 60, daily_prune)

        async def expire_uploads_job() -> None:
            await run_in_threadpool(expire_uploads, engine, settings.data_dir)

        registry["expire-uploads"] = Job(
            "expire-uploads", EXPIRE_UPLOADS_INTERVAL, expire_uploads_job
        )
    tasks = (
        [asyncio.create_task(_run(job), name=job.name) for job in registry.values()]
        if enabled
        else []
    )
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
