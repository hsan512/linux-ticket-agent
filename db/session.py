"""The app's one engine and its session factory.

Routes get a session per request through a `get_session` dependency; the worker opens
its own with `SessionLocal()`. Whoever opens a session commits it (the store never
does). expire_on_commit=False keeps loaded objects readable after the commit, e.g.
when a route builds its response from a ticket it just created.
"""

import os

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

engine = create_engine(os.environ.get("DATABASE_URL"))

# a sessionmaker(), also in the same scope as the engine
SessionLocal = sessionmaker(expire_on_commit=False, bind=engine)
