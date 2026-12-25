"""Fixtures shared by the tests: the API app (test_api.py, test_metrics.py) and a
throwaway Postgres database built by Alembic (test_db_schema.py, test_store.py).

The database is TEST_DATABASE_URL, else .env's DATABASE_URL with "_test" appended to
the name; it is dropped and recreated each run, and only a name ending in "_test" is
accepted. Without a reachable Postgres the database tests are skipped."""

import os
from pathlib import Path

# db.session builds the app's engine from DATABASE_URL when it is imported (api.auth
# imports it). Tests never use that engine: routes get the test session through
# dependency_overrides. So it points at a port nothing listens on, and an accidental
# use fails loudly instead of touching a real database. Set before the imports below.
os.environ["DATABASE_URL"] = "postgresql+psycopg://unused@127.0.0.1:1/unused"

import pytest  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import api.main  # noqa: E402
from api.budget import DailyBudget  # noqa: E402
from api.handoff import save_handoff  # noqa: E402
from api.main import app  # noqa: E402


@pytest.fixture
def queue(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Redirect the hand-off queue to a temporary file, so tests never write into the
    real one. Patching HANDOFF_PATH would not work: save_handoff's default was fixed
    when it was defined."""
    path = tmp_path / "handoff.jsonl"
    monkeypatch.setattr(
        api.main, "save_handoff", lambda record: save_handoff(record, path)
    )
    return path


@pytest.fixture
def client(queue: Path) -> TestClient:
    # no `with`: the lifespan does not run, so the real graph is never built
    api.main.limiter.reset()  # every test request comes from the same address
    app.state.daily_budget = DailyBudget(
        limit_usd=1.0
    )  # set by the lifespan, which tests skip
    return TestClient(app)


# --- Postgres -------------------------------------------------------------------------
# Database tests run against a real, throwaway Postgres database built by Alembic, so
# the schema under test is exactly what production gets (not Base.metadata.create_all).
#
# The URL comes from TEST_DATABASE_URL, or else from DATABASE_URL in .env with "_test"
# added to the database name (only that one key is read from .env). Without either,
# the database tests are skipped. The database is dropped and recreated on every run, so
# the name must end in "_test".

ROOT = Path(__file__).resolve().parents[1]


def _test_database_url() -> str | None:
    import os

    from dotenv import dotenv_values
    from sqlalchemy.engine import make_url

    if url := os.environ.get("TEST_DATABASE_URL"):
        return url
    base = dotenv_values(ROOT / ".env").get("DATABASE_URL")
    if not base:
        return None
    parsed = make_url(base)
    return parsed.set(database=f"{parsed.database}_test").render_as_string(
        hide_password=False
    )


def _recreate_database(url: str) -> None:
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url

    name = make_url(url).database
    if not name or not name.endswith("_test"):
        raise RuntimeError(f"refusing to drop a database not named *_test: {name!r}")
    admin = create_engine(
        make_url(url).set(database="postgres"), isolation_level="AUTOCOMMIT"
    )
    with admin.connect() as conn:  # CREATE/DROP DATABASE cannot run in a transaction
        conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        conn.execute(text(f'CREATE DATABASE "{name}"'))
    admin.dispose()


def alembic_config(url: str):
    """An Alembic config without alembic.ini: env.py then skips fileConfig(), which
    would otherwise reset the logging setup of the whole test session."""
    from alembic.config import Config

    cfg = Config()
    cfg.set_main_option("script_location", str(ROOT / "db" / "alembic"))
    return cfg


def run_alembic(url: str, command_name: str, revision: str) -> None:
    """Run `alembic upgrade|downgrade <revision>` against url. env.py reads the URL
    from DATABASE_URL, so it is pointed at the test database while the command runs."""
    from unittest import mock

    from alembic import command

    with mock.patch.dict("os.environ", {"DATABASE_URL": url}):
        getattr(command, command_name)(alembic_config(url), revision)


@pytest.fixture(scope="session")
def db_url() -> str:
    url = _test_database_url()
    if url is None:
        pytest.skip("no TEST_DATABASE_URL and no DATABASE_URL in .env")
    try:
        _recreate_database(url)
    except Exception as exc:  # Postgres not running: skip instead of failing
        if "refusing" in str(exc):
            raise
        pytest.skip(f"Postgres is not reachable: {type(exc).__name__}")
    run_alembic(url, "upgrade", "head")
    return url


@pytest.fixture(scope="session")
def db_engine(db_url: str):
    from sqlalchemy import create_engine

    engine = create_engine(db_url)
    yield engine
    engine.dispose()


@pytest.fixture
def session(db_engine):
    """A Session inside an outer transaction that is rolled back after the test, so
    every test starts from empty tables. Store code calling session.commit() only
    releases a savepoint (join_transaction_mode="create_savepoint")."""
    from sqlalchemy.orm import Session

    with db_engine.connect() as conn:
        outer = conn.begin()
        s = Session(
            bind=conn, join_transaction_mode="create_savepoint", expire_on_commit=False
        )
        try:
            yield s
        finally:
            s.close()
            outer.rollback()
