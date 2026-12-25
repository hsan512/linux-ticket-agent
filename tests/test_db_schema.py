"""The database schema as Alembic builds it: the migrations, the constraints that guard
the data, the defaults, and the updated_at trigger. Runs against a throwaway Postgres
database (see the Postgres fixtures in conftest.py); skipped when none is configured."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from db.models import AgentRun, Base, Feedback, Message, Ticket, User
from tests.conftest import run_alembic

# --- helpers --------------------------------------------------------------------------


def add_user(s: Session, clerk_user_id: str = "user_a", **kw) -> User:
    user = User(clerk_user_id=clerk_user_id, **kw)
    s.add(user)
    s.flush()
    return user


def add_ticket(s: Session, user: User, **kw) -> Ticket:
    ticket = Ticket(requester_id=user.id, title="disk full", **kw)
    s.add(ticket)
    s.flush()
    return ticket


def add_run(s: Session, ticket: Ticket, **kw) -> AgentRun:
    run = AgentRun(ticket_id=ticket.id, version="v4", **kw)
    s.add(run)
    s.flush()
    return run


def rejected(s: Session, obj, constraint: str) -> None:
    """Inserting obj must fail on the named constraint. The savepoint keeps the test's
    outer transaction usable after the error."""
    with pytest.raises(IntegrityError) as err:
        with s.begin_nested():
            s.add(obj)
            s.flush()
    assert constraint in str(err.value)


# --- migrations -----------------------------------------------------------------------


def test_models_match_the_migrations(db_engine):
    """The same check as `alembic check`: models.py and the migrations agree, so nobody
    changed a model without generating a migration."""
    from alembic.autogenerate import compare_metadata
    from alembic.migration import MigrationContext

    with db_engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []


def test_downgrade_to_base_and_upgrade_again(db_url, db_engine):
    run_alembic(db_url, "downgrade", "base")
    with db_engine.connect() as conn:
        tables = conn.scalar(
            text("SELECT count(*) FROM pg_tables WHERE schemaname = 'public'")
        )
        functions = conn.scalar(
            text("SELECT count(*) FROM pg_proc WHERE proname = 'set_updated_at'")
        )
    assert tables == 1  # only alembic_version is left
    assert functions == 0

    run_alembic(db_url, "upgrade", "head")
    with db_engine.connect() as conn:
        names = set(
            conn.scalars(
                text("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
            )
        )
    assert names == {
        "alembic_version",
        "users",
        "tickets",
        "agent_runs",
        "messages",
        "feedback",
    }


# --- defaults -------------------------------------------------------------------------


def test_defaults_come_from_the_database(session):
    user = add_user(session)
    ticket = add_ticket(session, user)
    run = add_run(session, ticket)
    msg = Message(ticket_id=ticket.id, role="user", author_id=user.id, body="help")
    session.add(msg)
    session.flush()
    session.refresh(user)
    session.refresh(ticket)
    session.refresh(run)
    session.refresh(msg)

    assert (user.role, user.status, user.daily_ticket_limit) == ("user", "active", 10)
    assert user.created_at is not None and user.created_at.tzinfo is not None
    assert isinstance(ticket.id, uuid.UUID)
    assert ticket.status == "open"
    assert run.status == "queued" and run.cost_usd == 0
    assert msg.citations == [] and msg.is_internal is False


# --- users ----------------------------------------------------------------------------


def test_clerk_user_id_is_unique(session):
    add_user(session, "user_a")
    rejected(session, User(clerk_user_id="user_a"), "users_clerk_user_id_key")


def test_only_a_deleted_user_may_lack_a_clerk_id(session):
    rejected(session, User(clerk_user_id=None), "users_clerk_user_id_check")
    now = datetime.now(UTC)
    # several deleted users may all have NULL: UNIQUE allows any number of NULLs
    add_user(session, None, status="deleted", deleted_at=now)
    add_user(session, None, status="deleted", deleted_at=now)


@pytest.mark.parametrize(
    "fields",
    [{"status": "deleted"}, {"deleted_at": datetime(2026, 1, 1, tzinfo=UTC)}],
    ids=["deleted-without-date", "date-without-deleted"],
)
def test_deleted_iff_deleted_at(session, fields):
    rejected(session, User(clerk_user_id="user_b", **fields), "users_deleted_at_check")


@pytest.mark.parametrize(
    ("fields", "constraint"),
    [
        ({"role": "admin"}, "users_role_check"),
        ({"status": "banned"}, "users_status_check"),
        ({"daily_ticket_limit": -1}, "users_daily_ticket_limit_check"),
    ],
)
def test_user_value_checks(session, fields, constraint):
    rejected(session, User(clerk_user_id="user_b", **fields), constraint)


# --- tickets --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "constraint"),
    [
        ({"status": "pending"}, "tickets_status_check"),
        ({"status": "solved"}, "tickets_solved_check"),  # solved, but by nobody
        ({"solved_by": "asker"}, "tickets_solved_check"),  # solved_by on an open ticket
        ({"status": "solved", "solved_by": "bot"}, "tickets_solved_by_check"),
    ],
)
def test_ticket_checks(session, fields, constraint):
    user = add_user(session)
    rejected(session, Ticket(requester_id=user.id, title="t", **fields), constraint)


BLANKS = ["", "   ", "\n\t "]


@pytest.mark.parametrize("title", BLANKS, ids=["empty", "spaces", "tab-newline"])
def test_ticket_title_must_not_be_blank(session, title):
    user = add_user(session)
    rejected(session, Ticket(requester_id=user.id, title=title), "tickets_title_check")


def test_ticket_title_may_have_surrounding_whitespace(session):
    """Only an all-blank title is refused; trimming is the API's job."""
    user = add_user(session)
    ticket = Ticket(requester_id=user.id, title=" disk full\n")
    session.add(ticket)
    session.flush()
    assert ticket.id is not None


def test_ticket_needs_an_existing_requester(session):
    rejected(
        session, Ticket(requester_id=999_999, title="t"), "tickets_requester_id_fkey"
    )


def test_solved_ticket_is_accepted(session):
    user = add_user(session)
    add_ticket(session, user, status="solved", solved_by="staff")


def test_updated_at_is_set_by_the_trigger_on_update(session):
    user = add_user(session)
    old = datetime(2026, 1, 1, tzinfo=UTC)
    ticket = add_ticket(session, user, created_at=old, updated_at=old)

    ticket.title = "disk still full"  # no store code touches updated_at
    session.flush()
    session.refresh(ticket)

    # now() is the start time of the current transaction
    assert ticket.updated_at == session.scalar(select(func.now()))
    assert ticket.updated_at > old + timedelta(days=1)
    assert ticket.created_at == old


# --- agent runs -----------------------------------------------------------------------


@pytest.mark.parametrize(
    ("fields", "constraint"),
    [
        ({"status": "paused"}, "agent_runs_status_check"),
        ({"status": "done"}, "agent_runs_outcome_done_check"),  # done without outcome
        ({"outcome": "answered"}, "agent_runs_outcome_done_check"),  # outcome, queued
        ({"status": "done", "outcome": "maybe"}, "agent_runs_outcome_check"),
    ],
)
def test_run_checks(session, fields, constraint):
    ticket = add_ticket(session, add_user(session))
    rejected(session, AgentRun(ticket_id=ticket.id, version="v4", **fields), constraint)


# --- messages -------------------------------------------------------------------------


@pytest.fixture
def ticket_with_run(session):
    user = add_user(session)
    ticket = add_ticket(session, user)
    return user, ticket, add_run(session, ticket)


def test_valid_messages_are_accepted(session, ticket_with_run):
    user, ticket, run = ticket_with_run
    staff = add_user(session, "staff_a", role="staff")
    session.add_all(
        [
            Message(ticket_id=ticket.id, role="user", author_id=user.id, body="q"),
            Message(ticket_id=ticket.id, role="agent", run_id=run.id, body="a"),
            Message(
                ticket_id=ticket.id,
                role="human",
                author_id=staff.id,
                body="note",
                is_internal=True,
            ),
            Message(ticket_id=ticket.id, role="system", body="passed to a person"),
        ]
    )
    session.flush()


@pytest.mark.parametrize(
    ("fields", "constraint"),
    [
        ({"role": "bot", "author": True}, "messages_role_check"),
        ({"role": "agent"}, "messages_agent_check"),  # agent message without a run
        ({"role": "user", "author": True, "run": True}, "messages_agent_check"),
        ({"role": "agent", "run": True, "author": True}, "messages_author_check"),
        ({"role": "user"}, "messages_author_check"),  # a person's message, no author
        (
            {"role": "user", "author": True, "is_internal": True},
            "messages_internal_check",
        ),
        # system notices: nobody wrote them, no run produced them, never internal
        ({"role": "system", "author": True}, "messages_author_check"),
        ({"role": "system", "run": True}, "messages_agent_check"),
        ({"role": "system", "is_internal": True}, "messages_internal_check"),
    ],
)
def test_message_checks(session, ticket_with_run, fields, constraint):
    user, ticket, run = ticket_with_run
    fields = dict(fields)
    msg = Message(
        ticket_id=ticket.id,
        role=fields.pop("role"),
        author_id=user.id if fields.pop("author", False) else None,
        run_id=run.id if fields.pop("run", False) else None,
        body="x",
        **fields,
    )
    rejected(session, msg, constraint)


@pytest.mark.parametrize("body", BLANKS, ids=["empty", "spaces", "tab-newline"])
@pytest.mark.parametrize("role", ["user", "system"])
def test_message_body_must_not_be_blank(session, ticket_with_run, role, body):
    user, ticket, _ = ticket_with_run
    msg = Message(
        ticket_id=ticket.id,
        role=role,
        author_id=user.id if role == "user" else None,
        body=body,
    )
    rejected(session, msg, "messages_body_check")


# --- feedback -------------------------------------------------------------------------


def test_one_vote_per_message_per_user(session, ticket_with_run):
    user, ticket, run = ticket_with_run
    answer = Message(ticket_id=ticket.id, role="agent", run_id=run.id, body="a")
    session.add(answer)
    session.flush()
    vote = dict(ticket_id=ticket.id, message_id=answer.id, user_id=user.id)
    session.add(Feedback(**vote, helpful=True))
    session.flush()
    rejected(session, Feedback(**vote, helpful=False), "feedback_message_user_key")
