import asyncio
import logging
import threading

import pytest
from fastapi.testclient import TestClient

from booksync import jobs
from booksync.config import Settings
from booksync.main import create_app


@pytest.fixture(autouse=True)
def isolated_registry(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "_registry", {})


def test_job_retries_and_stops(caplog: pytest.LogCaptureFixture) -> None:
    async def exercise() -> None:
        calls = 0
        retried = asyncio.Event()
        stopped = asyncio.Event()

        async def dummy() -> None:
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("temporary job failure")
            retried.set()
            try:
                await asyncio.Event().wait()
            finally:
                stopped.set()

        jobs.register("dummy", 0.001, dummy)
        async with jobs.lifespan():
            await asyncio.wait_for(retried.wait(), timeout=2)
        assert calls == 2
        assert stopped.is_set()
        assert not any(task.get_name() == "dummy" for task in asyncio.all_tasks())

    with caplog.at_level(logging.ERROR, logger="booksync.jobs"):
        asyncio.run(exercise())
    assert "Background job dummy failed" in caplog.text
    assert "temporary job failure" in caplog.text


def test_one_task_per_job_and_interval() -> None:
    async def exercise() -> None:
        repeats = asyncio.Event()
        other_ran = asyncio.Event()
        times: list[float] = []

        async def periodic() -> None:
            times.append(asyncio.get_running_loop().time())
            if len(times) >= 2:
                repeats.set()

        async def other() -> None:
            other_ran.set()

        jobs.register("periodic", 0.01, periodic)
        jobs.register("other", 10, other)
        async with jobs.lifespan():
            await asyncio.wait_for(repeats.wait(), timeout=2)
            await asyncio.wait_for(other_ran.wait(), timeout=2)
            tasks = asyncio.all_tasks()
            assert sum(task.get_name() == "periodic" for task in tasks) == 1
            assert sum(task.get_name() == "other" for task in tasks) == 1
        assert times[1] - times[0] >= 0.01
        assert not any(
            task.get_name() in {"periodic", "other"} for task in asyncio.all_tasks()
        )

    asyncio.run(exercise())


@pytest.mark.parametrize("enabled", [False, True])
def test_app_manages_jobs(enabled: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    # This test exercises task lifecycle without opening a database.
    monkeypatch.setattr(jobs, "prune", lambda session, settings: None)
    monkeypatch.setattr(jobs, "expire_uploads", lambda engine, data_dir: 0)
    monkeypatch.setattr(jobs, "index_pending", lambda session, settings: None)
    ran = threading.Event()
    stopped = threading.Event()

    async def dummy() -> None:
        ran.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    jobs.register("dummy", 1, dummy)
    app = create_app(Settings(jobs_enabled=enabled))
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        if enabled:
            assert ran.wait(timeout=2)
        else:
            assert not ran.is_set()
        assert not stopped.is_set()
    assert stopped.is_set() == enabled


@pytest.mark.parametrize("interval", [0, -1, float("inf"), float("nan")])
def test_invalid_interval(interval: float) -> None:
    async def dummy() -> None:
        pass

    with pytest.raises(ValueError, match="interval"):
        jobs.register("dummy", interval, dummy)


def test_duplicate_name() -> None:
    async def dummy() -> None:
        pass

    jobs.register("dummy", 1, dummy)
    with pytest.raises(ValueError, match="already registered"):
        jobs.register("dummy", 2, dummy)
