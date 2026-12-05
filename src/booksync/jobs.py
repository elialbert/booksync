"""Periodic, in-process async jobs. Register jobs before the app starts."""

import asyncio
import logging
import math
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass

logger = logging.getLogger(__name__)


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


async def _run(job: Job) -> None:
    while True:
        try:
            await job.func()
        except Exception:
            logger.exception("Background job %s failed", job.name)
        await asyncio.sleep(job.interval)


@asynccontextmanager
async def lifespan(enabled: bool = True) -> AsyncIterator[None]:
    """Run each job immediately, then wait its interval between invocations."""
    tasks = (
        [asyncio.create_task(_run(job), name=job.name) for job in _registry.values()]
        if enabled
        else []
    )
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
