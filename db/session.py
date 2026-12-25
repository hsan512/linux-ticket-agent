"""The app's one engine and its session factory.

Routes get a session per request through a `get_session` dependency; the worker opens
its own with `SessionLocal()`. Whoever opens a session commits it (the store never
does). expire_on_commit=False keeps loaded objects readable after the commit, e.g.
when a route builds its response from a ticket it just created.
"""

import os
from collections.abc import Iterator

from sqlalchemy import create_engine
from sqlalchemy.orm import Session, sessionmaker

engine = create_engine(os.environ["DATABASE_URL"])

# a sessionmaker(), also in the same scope as the engine
SessionLocal = sessionmaker(expire_on_commit=False, bind=engine)


def get_session() -> Iterator[Session]:
    """One session per request, as a FastAPI dependency.

    Closed after the response; anything not committed by then is rolled back. The
    route (or another dependency, such as current_user) commits. FastAPI caches it per
    request, so every dependency of one request shares this session.
    """
    with SessionLocal() as session:
        yield session
