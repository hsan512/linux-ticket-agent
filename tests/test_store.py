"""db/store.py against a real Postgres database (see the Postgres fixtures in
conftest.py); skipped when none is configured. Store functions never commit: each test
runs inside a transaction that the session fixture rolls back."""

import dataclasses
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import event, func, select, update
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.orm import Session

from db import store
from db.models import AgentRun, Message, Ticket, User


def count_users(s: Session) -> int:
    return s.scalar(select(func.count()).select_from(User))


# --- get_or_create_user ---------------------------------------------------------------


def test_get_or_create_user_creates_a_row_with_the_defaults(session):
    user = store.get_or_create_user(session, "user_a")

    assert user.id is not None  # really inserted, not just a Python object
    assert user in session  # a session-tracked row the caller can keep using
    assert user.clerk_user_id == "user_a"
    assert (user.role, user.status, user.daily_ticket_limit) == ("user", "active", 10)
    assert count_users(session) == 1


def test_get_or_create_user_returns_the_same_row_the_second_time(session):
    first = store.get_or_create_user(session, "user_a")
    second = store.get_or_create_user(session, "user_a")

    assert second.id == first.id
    assert count_users(session) == 1


def test_get_or_create_user_keeps_different_people_apart(session):
    a = store.get_or_create_user(session, "user_a")
    b = store.get_or_create_user(session, "user_b")

    assert a.id != b.id
    assert count_users(session) == 2


def test_get_or_create_user_keeps_an_existing_staff_role(session):
    created = store.get_or_create_user(session, "staff_a")
    session.execute(update(User).where(User.id == created.id).values(role="staff"))
    session.expunge_all()  # forget loaded objects: the next call must read the row

    again = store.get_or_create_user(session, "staff_a")

    assert again.id == created.id
    assert again.role == "staff"


def test_get_or_create_user_returns_a_suspended_user_as_is(session):
    """Deciding what a suspended user may do is current_user's job, not the store's."""
    session.add(User(clerk_user_id="user_s", status="suspended"))
    session.flush()
    session.expunge_all()

    user = store.get_or_create_user(session, "user_s")

    assert user.status == "suspended"
    assert count_users(session) == 1


# --- count_tickets_today --------------------------------------------------------------
# "Today" is a rolling 24 hours. now() is fixed within the test's transaction, so ticket
# ages are set relative to it.


def add_ticket(
    s: Session, user: User, hours_ago: float = 0, title: str = "disk full", **kw
) -> Ticket:
    ticket = Ticket(
        requester_id=user.id,
        title=title,
        created_at=func.now() - timedelta(hours=hours_ago),
        **kw,
    )
    s.add(ticket)
    s.flush()
    return ticket


def test_count_tickets_today_is_zero_for_a_new_user(session):
    user = store.get_or_create_user(session, "user_a")

    assert store.count_tickets_today(session, user.id) == 0


def test_count_tickets_today_counts_only_this_users_tickets(session):
    a = store.get_or_create_user(session, "user_a")
    b = store.get_or_create_user(session, "user_b")
    add_ticket(session, a)
    add_ticket(session, a)
    add_ticket(session, b)

    assert store.count_tickets_today(session, a.id) == 2
    assert store.count_tickets_today(session, b.id) == 1


def test_count_tickets_today_is_a_rolling_24_hours(session):
    user = store.get_or_create_user(session, "user_a")
    add_ticket(session, user, hours_ago=1)
    add_ticket(session, user, hours_ago=23)  # yesterday by the calendar, still counts
    add_ticket(session, user, hours_ago=25)  # too old

    assert store.count_tickets_today(session, user.id) == 2


def test_count_tickets_today_counts_tickets_in_any_status(session):
    """The limit is on how many tickets someone created, not how many are still open:
    otherwise ask, mark solved, ask again would never hit it."""
    user = store.get_or_create_user(session, "user_a")
    add_ticket(session, user)
    add_ticket(session, user, status="solved", solved_by="asker")
    add_ticket(session, user, status="closed")

    assert store.count_tickets_today(session, user.id) == 3


# --- create_ticket --------------------------------------------------------------------


def test_create_ticket_returns_a_flushed_ticket_and_run(session):
    user = store.get_or_create_user(session, "user_a")

    ticket, run = store.create_ticket(session, user.id, "disk full", "help", "v4")

    # real ids from Postgres: the rows were inserted (flushed), not just built
    assert isinstance(ticket.id, uuid.UUID)
    assert run.id is not None
    assert run.ticket_id == ticket.id


def test_create_ticket_writes_the_ticket_its_question_and_a_queued_run(session):
    user = store.get_or_create_user(session, "user_a")
    ticket, run = store.create_ticket(
        session, user.id, "disk full", "df says 100%", "v4"
    )
    ticket_id, run_id = ticket.id, run.id
    session.expunge_all()  # read back what is in the database, not the Python objects

    saved = session.get(Ticket, ticket_id)
    assert (saved.requester_id, saved.title, saved.status) == (
        user.id,
        "disk full",
        "open",
    )
    assert saved.assignee_id is None and saved.solved_by is None

    messages = session.scalars(
        select(Message).where(Message.ticket_id == ticket_id)
    ).all()
    assert len(messages) == 1
    question = messages[0]
    assert (question.role, question.author_id, question.body) == (
        "user",
        user.id,
        "df says 100%",
    )
    assert question.run_id is None and question.is_internal is False

    runs = session.scalars(
        select(AgentRun).where(AgentRun.ticket_id == ticket_id)
    ).all()
    assert [r.id for r in runs] == [run_id]
    assert (runs[0].status, runs[0].version) == ("queued", "v4")
    assert runs[0].started_at is None and runs[0].outcome is None


def test_create_ticket_returns_linked_objects_usable_without_a_query(session):
    """The caller (POST /tickets) reads these straight away; lazy="raise" would fail
    if they needed loading."""
    user = store.get_or_create_user(session, "user_a")

    ticket, run = store.create_ticket(session, user.id, "disk full", "help", "v4")

    assert run.ticket is ticket
    assert ticket.agent_runs == [run]
    assert [m.body for m in ticket.messages] == ["help"]


def test_create_ticket_keeps_tickets_apart(session):
    user = store.get_or_create_user(session, "user_a")
    first, first_run = store.create_ticket(session, user.id, "one", "q1", "v4")
    second, second_run = store.create_ticket(session, user.id, "two", "q2", "v4")

    assert first.id != second.id
    assert first_run.id != second_run.id
    bodies = dict(
        session.execute(
            select(Message.ticket_id, Message.body).where(
                Message.ticket_id.in_([first.id, second.id])
            )
        ).all()
    )
    assert bodies == {first.id: "q1", second.id: "q2"}


def test_create_ticket_does_not_commit(session):
    """The caller owns the transaction: after a rollback nothing is left."""
    user = store.get_or_create_user(session, "user_a")
    savepoint = session.begin_nested()

    store.create_ticket(session, user.id, "disk full", "help", "v4")
    savepoint.rollback()

    assert session.scalar(select(func.count()).select_from(Ticket)) == 0
    assert session.scalar(select(func.count()).select_from(AgentRun)) == 0


# --- create_escalated_ticket ----------------------------------------------------------
# A question too long for the agent, or one sent when the daily budget is spent, goes
# straight to a person: the ticket starts escalated, with the question and a system
# notice, and no run (the agent is never started).

NOTICE = "Your question has been passed to a person."


def test_create_escalated_ticket_returns_a_flushed_escalated_ticket(session):
    user = store.get_or_create_user(session, "user_a")

    ticket = store.create_escalated_ticket(session, user.id, "disk full", "q", NOTICE)

    assert isinstance(ticket, Ticket)  # just the ticket: there is no run to return
    assert isinstance(ticket.id, uuid.UUID)  # flushed: Postgres gave it an id
    assert ticket in session


def test_create_escalated_ticket_writes_the_question_then_the_notice(session):
    user = store.get_or_create_user(session, "user_a")
    ticket = store.create_escalated_ticket(
        session, user.id, "disk full", "df says 100%", NOTICE
    )
    ticket_id = ticket.id
    session.expunge_all()  # read back what is in the database, not the Python objects

    saved = session.get(Ticket, ticket_id)
    assert (saved.requester_id, saved.title, saved.status) == (
        user.id,
        "disk full",
        "escalated",
    )
    assert saved.assignee_id is None and saved.solved_by is None

    # the order the page shows: Ticket.messages is ordered by (created_at, id)
    messages = session.scalars(
        select(Message)
        .where(Message.ticket_id == ticket_id)
        .order_by(Message.created_at, Message.id)
    ).all()
    assert [(m.role, m.author_id, m.body) for m in messages] == [
        ("user", user.id, "df says 100%"),
        ("system", None, NOTICE),
    ]
    assert all(m.run_id is None for m in messages)
    assert all(m.is_internal is False for m in messages)  # the asker sees both


def test_create_escalated_ticket_starts_no_run(session):
    user = store.get_or_create_user(session, "user_a")

    ticket = store.create_escalated_ticket(session, user.id, "disk full", "q", NOTICE)

    runs = session.scalar(
        select(func.count())
        .select_from(AgentRun)
        .where(AgentRun.ticket_id == ticket.id)
    )
    assert runs == 0


def test_create_escalated_ticket_shows_the_asker_both_messages(session):
    """Through the same read the ticket page uses."""
    user = store.get_or_create_user(session, "user_a")
    ticket = store.create_escalated_ticket(
        session, user.id, "disk full", "df says 100%", NOTICE
    )
    session.expunge_all()

    seen = store.get_ticket(session, user=user, ticket_id=ticket.id)

    assert seen.status == "escalated"
    assert [(m.role, m.body) for m in seen.messages] == [
        ("user", "df says 100%"),
        ("system", NOTICE),
    ]
    assert seen.agent_runs == []


def test_create_escalated_ticket_keeps_tickets_apart(session):
    user = store.get_or_create_user(session, "user_a")
    other, _ = store.create_ticket(session, user.id, "normal", "q1", "v4")

    escalated = store.create_escalated_ticket(session, user.id, "long", "q2", NOTICE)

    assert escalated.id != other.id
    assert ticket_status(session, other.id) == "open"
    other_roles = session.scalars(
        select(Message.role).where(Message.ticket_id == other.id)
    ).all()
    assert other_roles == ["user"]


def test_create_escalated_ticket_does_not_commit(session):
    """The caller owns the transaction: after a rollback nothing is left."""
    user = store.get_or_create_user(session, "user_a")
    savepoint = session.begin_nested()

    store.create_escalated_ticket(session, user.id, "disk full", "q", NOTICE)
    savepoint.rollback()

    assert session.scalar(select(func.count()).select_from(Ticket)) == 0
    assert session.scalar(select(func.count()).select_from(Message)) == 0


# --- get_ticket -----------------------------------------------------------------------
# Called with keyword arguments: the contract is about names, not parameter order.


@pytest.fixture
def ticket_with_conversation(session):
    """user_a's ticket: question, agent answer, internal staff note, staff reply."""
    asker = store.get_or_create_user(session, "user_a")
    staff = User(clerk_user_id="staff_a", role="staff")
    session.add(staff)
    session.flush()
    ticket, run = store.create_ticket(session, asker.id, "disk full", "help", "v4")
    session.add_all(
        [
            Message(ticket_id=ticket.id, role="agent", run_id=run.id, body="answer"),
            Message(
                ticket_id=ticket.id,
                role="human",
                author_id=staff.id,
                body="internal note",
                is_internal=True,
            ),
            Message(
                ticket_id=ticket.id, role="human", author_id=staff.id, body="reply"
            ),
        ]
    )
    session.flush()
    ticket_id, run_id = ticket.id, run.id
    session.expunge_all()  # get_ticket must load everything itself
    return asker, staff, ticket_id, run_id


def test_get_ticket_gives_the_owner_their_ticket_with_messages_in_order(
    session, ticket_with_conversation
):
    asker, _, ticket_id, run_id = ticket_with_conversation

    ticket = store.get_ticket(session, ticket_id=ticket_id, user=asker)

    assert ticket is not None and ticket.id == ticket_id
    assert [m.body for m in ticket.messages] == ["help", "answer", "reply"]
    assert [r.id for r in ticket.agent_runs] == [run_id]


def test_get_ticket_hides_internal_notes_from_the_owner(
    session, ticket_with_conversation
):
    asker, _, ticket_id, _ = ticket_with_conversation

    ticket = store.get_ticket(session, ticket_id=ticket_id, user=asker)

    assert all(not m.is_internal for m in ticket.messages)


def test_get_ticket_lets_staff_open_any_ticket_with_internal_notes(
    session, ticket_with_conversation
):
    _, staff, ticket_id, _ = ticket_with_conversation

    ticket = store.get_ticket(session, ticket_id=ticket_id, user=staff)

    assert ticket is not None
    assert [m.body for m in ticket.messages] == [
        "help",
        "answer",
        "internal note",
        "reply",
    ]


def test_get_ticket_returns_none_for_someone_elses_ticket(
    session, ticket_with_conversation
):
    _, _, ticket_id, _ = ticket_with_conversation
    other = store.get_or_create_user(session, "user_b")

    assert store.get_ticket(session, ticket_id=ticket_id, user=other) is None


def test_get_ticket_returns_none_for_a_missing_ticket(session):
    user = store.get_or_create_user(session, "user_a")

    assert store.get_ticket(session, ticket_id=uuid.uuid4(), user=user) is None


def test_get_ticket_loads_everything_the_page_reads_in_three_queries(
    session, ticket_with_conversation
):
    """messages and agent_runs are lazy="raise": reading them must not need a query.
    Counting statements proves the loads happened inside get_ticket, up front."""
    asker, _, ticket_id, _ = ticket_with_conversation
    statements = []
    listen = lambda *args: statements.append(args[2])  # noqa: E731
    event.listen(session.bind, "before_cursor_execute", listen)
    try:
        ticket = store.get_ticket(session, ticket_id=ticket_id, user=asker)
        loaded = len(statements)
        ticket.messages, ticket.agent_runs  # would raise if not loaded
    finally:
        event.remove(session.bind, "before_cursor_execute", listen)

    assert loaded == 3  # the ticket, its messages, its runs
    assert len(statements) == loaded  # reading them afterwards ran nothing


# --- list_tickets ---------------------------------------------------------------------
# Offset paging. The sort is one of a fixed set of names, never a column name taken
# from the request.


def titles(tickets: list[Ticket]) -> list[str]:
    return [t.title for t in tickets]


@pytest.fixture
def three_tickets(session):
    user = store.get_or_create_user(session, "user_a")
    for title, created in [("b middle", 2), ("a oldest", 3), ("c newest", 1)]:
        # updated_at = created_at, as for a ticket nobody has touched since; set at
        # insert because the BEFORE UPDATE trigger would overwrite it on an UPDATE
        add_ticket(
            session,
            user,
            hours_ago=created,
            title=title,
            updated_at=func.now() - timedelta(hours=created),
        )
    return user


def test_list_tickets_is_empty_for_a_new_user(session):
    user = store.get_or_create_user(session, "user_a")

    assert store.list_tickets(session, user_id=user.id) == []


def test_list_tickets_shows_only_this_users_tickets(session, three_tickets):
    other = store.get_or_create_user(session, "user_b")
    add_ticket(session, other, title="not mine")

    assert "not mine" not in titles(
        store.list_tickets(session, user_id=three_tickets.id)
    )


def test_list_tickets_defaults_to_newest_first(session, three_tickets):
    result = store.list_tickets(session, user_id=three_tickets.id)

    assert titles(result) == ["c newest", "b middle", "a oldest"]


def test_list_tickets_oldest_first(session, three_tickets):
    result = store.list_tickets(session, user_id=three_tickets.id, sort="oldest")

    assert titles(result) == ["a oldest", "b middle", "c newest"]


def test_list_tickets_recently_updated_first(session, three_tickets):
    """Activity on the oldest ticket moves it to the top: the trigger sets its
    updated_at to now(), later than the other tickets' (1-3 hours ago)."""
    oldest = session.scalars(select(Ticket).where(Ticket.title == "a oldest")).one()
    oldest.status = "answered"
    session.flush()

    result = store.list_tickets(session, user_id=three_tickets.id, sort="updated")

    assert titles(result)[0] == "a oldest"


def test_list_tickets_sorts_titles_like_a_person_would(session):
    """Case-insensitive, accents next to their letter. Plain ORDER BY on this Alpine
    image compares bytes: every capital before every lowercase letter, "É" last."""
    user = store.get_or_create_user(session, "user_a")
    for title in ["zebra", "Écran", "apple", "Banana"]:
        add_ticket(session, user, title=title)

    a_to_z = titles(store.list_tickets(session, user_id=user.id, sort="title_asc"))
    z_to_a = titles(store.list_tickets(session, user_id=user.id, sort="title_desc"))

    assert a_to_z == ["apple", "Banana", "Écran", "zebra"]
    assert z_to_a == ["zebra", "Écran", "Banana", "apple"]


def test_list_tickets_pages_with_limit_and_offset(session):
    user = store.get_or_create_user(session, "user_a")
    for i in range(5):
        add_ticket(session, user, hours_ago=i, title=f"t{i}")  # t0 is the newest

    page1 = store.list_tickets(session, user_id=user.id, limit=2, offset=0)
    page2 = store.list_tickets(session, user_id=user.id, limit=2, offset=2)
    page3 = store.list_tickets(session, user_id=user.id, limit=2, offset=4)

    assert (titles(page1), titles(page2), titles(page3)) == (
        ["t0", "t1"],
        ["t2", "t3"],
        ["t4"],
    )


def test_list_tickets_pages_are_stable_when_timestamps_tie(session):
    """Tickets created in one transaction share created_at; the id tie-breaker keeps
    the order identical across requests, so no ticket shows on two pages."""
    user = store.get_or_create_user(session, "user_a")
    for i in range(6):
        add_ticket(session, user, title=f"same time {i}")

    seen = []
    for offset in (0, 2, 4):
        seen += titles(
            store.list_tickets(session, user_id=user.id, limit=2, offset=offset)
        )

    assert sorted(seen) == sorted(f"same time {i}" for i in range(6))


def test_list_tickets_does_not_load_conversations(session, three_tickets):
    """A list view shows no messages; touching them must fail, not query."""
    ticket = store.list_tickets(session, user_id=three_tickets.id)[0]

    with pytest.raises(InvalidRequestError, match="lazy='raise'"):
        ticket.messages


def test_list_tickets_puts_capitals_first_when_letters_tie(session):
    """title_upper_first (migration 0fd86f60d404): A before a, a before B."""
    user = store.get_or_create_user(session, "user_a")
    for title in ["banana", "apple", "Banana", "Apple"]:
        add_ticket(session, user, title=title)

    result = titles(store.list_tickets(session, user_id=user.id, sort="title_asc"))

    assert result == ["Apple", "apple", "Banana", "banana"]


# --- start_run ------------------------------------------------------------------------


@pytest.fixture
def queued_run(session):
    user = store.get_or_create_user(session, "user_a")
    _, run = store.create_ticket(session, user.id, "disk full", "help", "v4")
    return run


def run_row(s: Session, run_id: int) -> tuple:
    """(status, started_at) straight from the database."""
    return s.execute(
        select(AgentRun.status, AgentRun.started_at).where(AgentRun.id == run_id)
    ).one()


def test_start_run_claims_a_queued_run(session, queued_run):
    assert store.start_run(session, queued_run.id) is True

    status, started_at = run_row(session, queued_run.id)
    assert status == "running"
    assert started_at == session.scalar(select(func.now()))


def test_start_run_twice_claims_it_only_once(session, queued_run):
    """Two workers (or a retry) must not both run the agent for one run."""
    assert store.start_run(session, queued_run.id) is True
    first = run_row(session, queued_run.id)

    assert store.start_run(session, queued_run.id) is False
    assert run_row(session, queued_run.id) == first


@pytest.mark.parametrize(
    "fields",
    [{"status": "done", "outcome": "answered"}, {"status": "error"}],
    ids=["done", "error"],
)
def test_start_run_leaves_a_finished_run_alone(session, queued_run, fields):
    session.execute(
        update(AgentRun).where(AgentRun.id == queued_run.id).values(**fields)
    )

    assert store.start_run(session, queued_run.id) is False
    assert run_row(session, queued_run.id) == (fields["status"], None)


def test_start_run_returns_false_for_an_unknown_run(session):
    assert store.start_run(session, 999_999) is False


def test_start_run_touches_only_that_run(session, queued_run):
    user = store.get_or_create_user(session, "user_b")
    _, other = store.create_ticket(session, user.id, "other", "q", "v4")

    store.start_run(session, queued_run.id)

    assert run_row(session, other.id) == ("queued", None)


# --- finish_run -----------------------------------------------------------------------


def run_result(**overrides) -> store.RunResult:
    fields = dict(
        outcome="answered",
        body="run du -sh /var/*",
        citations=[{"source": "man du", "url": "https://example.org/du"}],
        escalation_kind=None,
        escalation_reason=None,
        model="gpt-5.4-mini",
        prompt_tokens=1200,
        completion_tokens=300,
        steps=4,
        cost_usd=Decimal("0.012500"),
        duration_s=7.5,
        trace={"usage": {"llm_calls": 4}},
    )
    return store.RunResult(**(fields | overrides))


ESCALATED = dict(
    outcome="escalated",
    body="The proposed commands may be unsafe. A person will take your ticket.",
    citations=[],
    escalation_kind="unsafe",
    escalation_reason="rm -rf with an unquoted variable",
)


@pytest.fixture
def running_run(session, queued_run):
    assert store.start_run(session, queued_run.id)
    return queued_run


def agent_messages(s: Session, ticket_id) -> list[Message]:
    return list(
        s.scalars(
            select(Message).where(
                Message.ticket_id == ticket_id, Message.role == "agent"
            )
        )
    )


def ticket_status(s: Session, ticket_id) -> str:
    return s.scalar(select(Ticket.status).where(Ticket.id == ticket_id))


def test_run_result_is_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        run_result().outcome = "escalated"


def test_finish_run_records_an_answer(session, running_run):
    result = run_result()

    assert store.finish_run(session, running_run.id, result) is True

    session.expunge_all()
    run = session.get(AgentRun, running_run.id)
    assert (run.status, run.outcome) == ("done", "answered")
    assert run.finished_at == session.scalar(select(func.now()))
    assert (run.model, run.prompt_tokens, run.completion_tokens, run.steps) == (
        "gpt-5.4-mini",
        1200,
        300,
        4,
    )
    assert run.cost_usd == Decimal("0.012500") and run.duration_s == 7.5
    assert run.trace == {"usage": {"llm_calls": 4}}
    assert run.escalation_kind is None and run.escalation_reason is None

    [msg] = agent_messages(session, run.ticket_id)
    assert (msg.run_id, msg.author_id, msg.body) == (run.id, None, result.body)
    assert msg.citations == result.citations and msg.is_internal is False
    assert ticket_status(session, run.ticket_id) == "answered"


def test_finish_run_records_an_escalation_with_a_system_notice(session, running_run):
    assert store.finish_run(session, running_run.id, run_result(**ESCALATED)) is True

    session.expunge_all()
    run = session.get(AgentRun, running_run.id)
    assert (run.status, run.outcome) == ("done", "escalated")
    assert (run.escalation_kind, run.escalation_reason) == (
        "unsafe",
        "rm -rf with an unquoted variable",  # internal: on the run, not the message
    )
    # the asker-facing notice is a system message: no run, no author, no citations
    assert agent_messages(session, run.ticket_id) == []
    [notice] = session.scalars(
        select(Message).where(
            Message.ticket_id == run.ticket_id, Message.role == "system"
        )
    ).all()
    assert (notice.body, notice.run_id, notice.author_id) == (
        ESCALATED["body"],
        None,
        None,
    )
    assert notice.citations == [] and notice.is_internal is False
    assert ticket_status(session, run.ticket_id) == "escalated"


@pytest.mark.parametrize("status", ["queued", "done", "error"])
def test_finish_run_writes_nothing_unless_the_run_is_running(
    session, queued_run, status
):
    """A run recovered as error after a restart must not get a late answer."""
    if status != "queued":
        values = {"status": status} | (
            {"outcome": "answered"} if status == "done" else {}
        )
        session.execute(
            update(AgentRun).where(AgentRun.id == queued_run.id).values(**values)
        )

    assert store.finish_run(session, queued_run.id, run_result()) is False

    messages = session.scalars(
        select(Message.role).where(Message.ticket_id == queued_run.ticket_id)
    ).all()
    assert messages == ["user"]  # only the question: no answer, no notice
    assert ticket_status(session, queued_run.ticket_id) == "open"
    assert (
        session.scalar(select(AgentRun.status).where(AgentRun.id == queued_run.id))
        == status
    )


def test_finish_run_returns_false_for_an_unknown_run(session):
    assert store.finish_run(session, 999_999, run_result()) is False


def test_finish_run_touches_only_its_own_ticket(session, running_run):
    user = store.get_or_create_user(session, "user_b")
    other_ticket, other_run = store.create_ticket(session, user.id, "other", "q", "v4")
    store.start_run(session, other_run.id)

    store.finish_run(session, running_run.id, run_result())

    assert ticket_status(session, other_ticket.id) == "open"
    assert agent_messages(session, other_ticket.id) == []
    assert (
        session.scalar(select(AgentRun.status).where(AgentRun.id == other_run.id))
        == "running"
    )


# --- fail_run -------------------------------------------------------------------------


def test_fail_run_records_the_error(session, running_run):
    assert store.fail_run(session, running_run.id, "TimeoutError: no reply") is True

    session.expunge_all()
    run = session.get(AgentRun, running_run.id)
    assert (run.status, run.error) == ("error", "TimeoutError: no reply")
    assert run.finished_at == session.scalar(select(func.now()))
    assert run.outcome is None  # outcome is only for runs that finished (done)


def test_fail_run_leaves_the_ticket_open_with_only_the_question(session, running_run):
    """The asker sees nothing new: no answer, no notice; the ticket is still open."""
    store.fail_run(session, running_run.id, "RuntimeError: boom")

    roles = session.scalars(
        select(Message.role).where(Message.ticket_id == running_run.ticket_id)
    ).all()
    assert roles == ["user"]
    assert ticket_status(session, running_run.ticket_id) == "open"


@pytest.mark.parametrize("status", ["queued", "done", "error"])
def test_fail_run_changes_nothing_unless_the_run_is_running(
    session, queued_run, status
):
    """A late failure report must not overwrite a run that was recovered or
    finished in the meantime."""
    if status != "queued":
        values = {"status": status, "error": "earlier"} | (
            {"outcome": "answered", "error": None} if status == "done" else {}
        )
        session.execute(
            update(AgentRun).where(AgentRun.id == queued_run.id).values(**values)
        )
    before = session.execute(
        select(AgentRun.status, AgentRun.error, AgentRun.finished_at).where(
            AgentRun.id == queued_run.id
        )
    ).one()

    assert store.fail_run(session, queued_run.id, "late failure") is False

    after = session.execute(
        select(AgentRun.status, AgentRun.error, AgentRun.finished_at).where(
            AgentRun.id == queued_run.id
        )
    ).one()
    assert after == before


def test_fail_run_returns_false_for_an_unknown_run(session):
    assert store.fail_run(session, 999_999, "boom") is False


def test_fail_run_touches_only_that_run(session, running_run):
    user = store.get_or_create_user(session, "user_b")
    _, other = store.create_ticket(session, user.id, "other", "q", "v4")
    store.start_run(session, other.id)

    store.fail_run(session, running_run.id, "boom")

    assert run_row(session, other.id)[0] == "running"


# --- recover_stale_runs ---------------------------------------------------------------
# Runs once at API startup, before any worker starts: every queued or running run left
# in the database belongs to a process that died, so it becomes an error. Tickets stay
# as they are (open), the same as after fail_run.


def runs_in_each_status(s: Session) -> dict[str, AgentRun]:
    """One run per status, each on its own ticket."""
    user = store.get_or_create_user(s, "user_a")
    runs = {}
    for status in ["queued", "running", "done", "error"]:
        _, runs[status] = store.create_ticket(s, user.id, status, "q", "v4")
    store.start_run(s, runs["running"].id)
    s.execute(
        update(AgentRun)
        .where(AgentRun.id == runs["done"].id)
        .values(status="done", outcome="answered", finished_at=func.now())
    )
    s.execute(
        update(AgentRun)
        .where(AgentRun.id == runs["error"].id)
        .values(status="error", error="earlier", finished_at=func.now())
    )
    return runs


def run_state(s: Session, run_id: int) -> tuple:
    """(status, outcome, error, finished_at) straight from the database."""
    return s.execute(
        select(
            AgentRun.status, AgentRun.outcome, AgentRun.error, AgentRun.finished_at
        ).where(AgentRun.id == run_id)
    ).one()


def test_recover_stale_runs_returns_zero_when_there_is_nothing_to_recover(session):
    assert store.recover_stale_runs(session) == 0


@pytest.mark.parametrize("status", ["queued", "running"])
def test_recover_stale_runs_marks_an_unfinished_run_as_an_error(session, status):
    runs = runs_in_each_status(session)

    store.recover_stale_runs(session)

    now = session.scalar(select(func.now()))
    assert run_state(session, runs[status].id) == (
        "error",
        None,  # outcome is only for runs that finished (done)
        store.STALE_RUN_ERROR,
        now,
    )


def test_recover_stale_runs_counts_the_runs_it_recovered(session):
    runs_in_each_status(session)

    assert store.recover_stale_runs(session) == 2  # the queued and the running one


@pytest.mark.parametrize("status", ["done", "error"])
def test_recover_stale_runs_leaves_finished_runs_alone(session, status):
    runs = runs_in_each_status(session)
    before = run_state(session, runs[status].id)

    store.recover_stale_runs(session)

    assert run_state(session, runs[status].id) == before


def test_recover_stale_runs_a_second_time_finds_nothing(session):
    runs_in_each_status(session)
    store.recover_stale_runs(session)

    assert store.recover_stale_runs(session) == 0


def test_recover_stale_runs_leaves_tickets_open_with_only_the_question(session):
    runs = runs_in_each_status(session)

    store.recover_stale_runs(session)

    for status in ["queued", "running"]:
        ticket_id = runs[status].ticket_id
        roles = session.scalars(
            select(Message.role).where(Message.ticket_id == ticket_id)
        ).all()
        assert roles == ["user"]
        assert ticket_status(session, ticket_id) == "open"


def test_stale_run_error_is_a_non_empty_string():
    assert isinstance(store.STALE_RUN_ERROR, str)
    assert store.STALE_RUN_ERROR.strip()


# --- assign_ticket / reassign_ticket --------------------------------------------------
# Pull model: an escalated ticket starts unassigned and a staff member claims it. A
# reassignment needs a reason, which only staff see (an internal note); the asker gets a
# fixed public notice. Checking that the target is staff is the caller's job.


def make_staff(s: Session, clerk_user_id: str) -> User:
    user = store.get_or_create_user(s, clerk_user_id)
    s.execute(update(User).where(User.id == user.id).values(role="staff"))
    return user


@pytest.fixture
def escalated(session):
    """An escalated, unassigned ticket of user_a's, and two staff members."""
    asker = store.get_or_create_user(session, "user_a")
    ticket = store.create_escalated_ticket(session, asker.id, "long", "q", NOTICE)
    return asker, ticket, make_staff(session, "staff_a"), make_staff(session, "staff_b")


def assignee(s: Session, ticket_id) -> int | None:
    return s.scalar(select(Ticket.assignee_id).where(Ticket.id == ticket_id))


def all_messages(s: Session, ticket_id) -> list[Message]:
    return list(
        s.scalars(
            select(Message)
            .where(Message.ticket_id == ticket_id)
            .order_by(Message.created_at, Message.id)
        )
    )


def test_assign_ticket_claims_an_unassigned_escalated_ticket(session, escalated):
    _, ticket, staff_a, _ = escalated

    assert store.assign_ticket(session, ticket.id, staff_a.id) is True

    assert assignee(session, ticket.id) == staff_a.id
    assert ticket_status(session, ticket.id) == "escalated"  # status unchanged
    assert len(all_messages(session, ticket.id)) == 2  # question + notice, nothing new


def test_assign_ticket_lets_only_the_first_claim_win(session, escalated):
    """Two staff pressing "take it" at once: the second gets False."""
    _, ticket, staff_a, staff_b = escalated
    assert store.assign_ticket(session, ticket.id, staff_a.id) is True

    assert store.assign_ticket(session, ticket.id, staff_b.id) is False
    assert assignee(session, ticket.id) == staff_a.id


@pytest.mark.parametrize(
    "fields",
    [
        {"status": "open"},
        {"status": "solved", "solved_by": "staff"},
        {"status": "closed"},
    ],
    ids=["open", "solved", "closed"],
)
def test_assign_ticket_only_claims_escalated_tickets(session, escalated, fields):
    _, ticket, staff_a, _ = escalated
    session.execute(update(Ticket).where(Ticket.id == ticket.id).values(**fields))

    assert store.assign_ticket(session, ticket.id, staff_a.id) is False
    assert assignee(session, ticket.id) is None


def test_assign_ticket_returns_false_for_an_unknown_ticket(session, escalated):
    _, _, staff_a, _ = escalated

    assert store.assign_ticket(session, uuid.uuid4(), staff_a.id) is False


def test_assign_ticket_touches_only_that_ticket(session, escalated):
    asker, ticket, staff_a, _ = escalated
    other = store.create_escalated_ticket(session, asker.id, "other", "q2", NOTICE)

    store.assign_ticket(session, ticket.id, staff_a.id)

    assert assignee(session, other.id) is None


def test_reassign_ticket_hands_the_ticket_over_with_a_note_and_a_notice(
    session, escalated
):
    _, ticket, staff_a, staff_b = escalated
    store.assign_ticket(session, ticket.id, staff_a.id)

    assert (
        store.reassign_ticket(session, ticket.id, staff_a.id, staff_b.id, "needs LVM")
        is True
    )

    assert assignee(session, ticket.id) == staff_b.id
    assert ticket_status(session, ticket.id) == "escalated"
    note, notice = all_messages(session, ticket.id)[2:]  # after question + notice
    # for staff: who (author) and why (the reason), hidden from the asker
    assert (note.role, note.author_id, note.is_internal) == ("human", staff_a.id, True)
    assert "needs LVM" in note.body
    # for the asker: that it happened, without the reason
    assert (notice.role, notice.author_id, notice.is_internal) == (
        "system",
        None,
        False,
    )
    assert "needs LVM" not in notice.body


def test_reassign_ticket_shows_the_asker_only_the_notice(session, escalated):
    asker, ticket, staff_a, staff_b = escalated
    store.assign_ticket(session, ticket.id, staff_a.id)
    store.reassign_ticket(session, ticket.id, staff_a.id, staff_b.id, "A is on leave")
    session.flush()  # the messages are only pending; a route's commit would flush them
    session.expunge_all()

    seen = store.get_ticket(session, user=asker, ticket_id=ticket.id)

    assert [m.role for m in seen.messages] == ["user", "system", "system"]
    assert all("on leave" not in m.body for m in seen.messages)


@pytest.mark.parametrize("reason", ["", "   ", "\n\t"], ids=["empty", "spaces", "tab"])
def test_reassign_ticket_requires_a_reason(session, escalated, reason):
    _, ticket, staff_a, staff_b = escalated
    store.assign_ticket(session, ticket.id, staff_a.id)

    with pytest.raises(ValueError):
        store.reassign_ticket(session, ticket.id, staff_a.id, staff_b.id, reason)

    assert assignee(session, ticket.id) == staff_a.id
    assert len(all_messages(session, ticket.id)) == 2


def test_reassign_ticket_needs_an_assigned_ticket(session, escalated):
    """An unassigned ticket is claimed (assign_ticket), not reassigned."""
    _, ticket, staff_a, staff_b = escalated

    assert (
        store.reassign_ticket(session, ticket.id, staff_a.id, staff_b.id, "why")
        is False
    )
    assert assignee(session, ticket.id) is None
    assert len(all_messages(session, ticket.id)) == 2  # no note, no notice


@pytest.mark.parametrize(
    "fields",
    [{"status": "solved", "solved_by": "staff"}, {"status": "closed"}],
    ids=["solved", "closed"],
)
def test_reassign_ticket_leaves_finished_tickets_alone(session, escalated, fields):
    _, ticket, staff_a, staff_b = escalated
    store.assign_ticket(session, ticket.id, staff_a.id)
    session.execute(update(Ticket).where(Ticket.id == ticket.id).values(**fields))

    assert (
        store.reassign_ticket(session, ticket.id, staff_a.id, staff_b.id, "why")
        is False
    )
    assert assignee(session, ticket.id) == staff_a.id
    assert len(all_messages(session, ticket.id)) == 2


def test_reassign_ticket_returns_false_for_an_unknown_ticket(session, escalated):
    _, _, staff_a, staff_b = escalated

    assert (
        store.reassign_ticket(session, uuid.uuid4(), staff_a.id, staff_b.id, "why")
        is False
    )
    assert session.scalar(select(func.count()).select_from(Message)) == 2


def test_reassign_ticket_writes_rows_that_pass_the_constraints(session, escalated):
    """The messages CHECKs run at flush; reassign_ticket itself does not flush."""
    _, ticket, staff_a, staff_b = escalated
    store.assign_ticket(session, ticket.id, staff_a.id)
    store.reassign_ticket(session, ticket.id, staff_a.id, staff_b.id, "needs LVM")

    session.flush()  # raises IntegrityError if a message breaks a CHECK
