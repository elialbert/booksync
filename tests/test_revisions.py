import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from booksync.models import SyncState, Tenant, User
from booksync.sync.revisions import allocate_rev


def test_two_users_revisions_block_and_commit_in_order(db_engine):
    with Session(db_engine) as session:
        tenant = Tenant(name="household", team_reseed_epoch=1)
        session.add(tenant)
        session.flush()
        users = [
            User(username=name, password_hash="unused", tenant_id=tenant.id)
            for name in ("first", "second")
        ]
        session.add_all(users)
        session.commit()
        first_id, second_id = (user.id for user in users)
    started = Event()
    second_pid = []

    def second_transaction():
        with Session(db_engine) as session:
            assert session.get(User, second_id) is not None
            second_pid.append(session.scalar(text("SELECT pg_backend_pid()")))
            started.set()
            rev = allocate_rev(session)
            session.commit()
            return rev

    with Session(db_engine) as first, ThreadPoolExecutor(max_workers=1) as pool:
        assert first.get(User, first_id) is not None
        assert allocate_rev(first) == 1
        future = pool.submit(second_transaction)
        try:
            assert started.wait(5)
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with db_engine.connect() as connection:
                    waiting = connection.scalar(
                        text(
                            "SELECT wait_event_type FROM pg_stat_activity "
                            "WHERE pid = :pid"
                        ),
                        {"pid": second_pid[0]},
                    )
                    visible_rev = connection.scalar(select(SyncState.head_rev))
                if waiting == "Lock":
                    break
                time.sleep(0.01)
            assert waiting == "Lock", "Second revision writer did not block on Postgres"
            assert not future.done()
            assert visible_rev == 0  # Nobody can see either uncommitted revision.
        finally:
            first.commit()  # Also release the worker if an assertion fails.
        assert future.result(timeout=5) == 2
    with Session(db_engine) as session:
        assert session.get(SyncState, 1).head_rev == 2


def test_revision_rollback_and_singleton_constraint(db_engine):
    with Session(db_engine) as session:
        assert allocate_rev(session) == 1
        session.rollback()
        assert allocate_rev(session) == 1
        session.commit()
        session.add(SyncState(id=2))
        with pytest.raises(IntegrityError):
            session.flush()
