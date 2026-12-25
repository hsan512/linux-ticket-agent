"""Every database read and write the API and the worker make, as small functions.

Rules shared by all of them:
- They take a Session and never commit: the caller (a route or the worker) decides when
  a unit of work is done, so several store calls can succeed or fail together.
- Ownership is checked here only where the query needs it (get_ticket, list_tickets);
  who may call what (auth, daily limit) is the caller's job.
- Run state changes are guarded UPDATEs (`WHERE status = ...`), so two workers, a late
  failure report or a restart can never move a run backwards or finish it twice.
"""

import uuid
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import Literal

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, selectinload

from db.models import AgentRun, Message, Ticket, User

STALE_RUN_ERROR = "interrupted by server restart"
"""The error recover_stale_runs writes on runs a dead process left unfinished."""


def get_or_create_user(s: Session, clerk_user_id: str) -> User:
    """Return the user for a Clerk id, creating the row on first sight (just in time).

    Safe when two first requests from one person race: the INSERT skips on a conflict
    and the row the other request inserted is read instead. An existing row is returned
    as it is; its role and status are not changed here.
    """
    user = s.scalar(select(User).filter_by(clerk_user_id=clerk_user_id))
    if user is None:
        user = s.execute(
            insert(User)
            .values(clerk_user_id=clerk_user_id)
            .on_conflict_do_nothing()
            .returning(User)
        ).scalar_one_or_none()
        if user is None:
            user = s.scalars(select(User).filter_by(clerk_user_id=clerk_user_id)).one()
    return user


def count_tickets_today(s: Session, user_id: int) -> int:
    """How many tickets this user created in the last 24 hours (rolling, any status).

    Compared with users.daily_ticket_limit before create_ticket; staff never create
    tickets, so they are never limited.
    """
    yesterday = func.now() - timedelta(hours=24)

    count = s.scalar(
        select(func.count(Ticket.id))
        .select_from(Ticket)
        .where(Ticket.requester_id == user_id, Ticket.created_at >= yesterday)
    )

    return count


def create_ticket(
    s: Session, user_id: int, title: str, body: str, version: str
) -> tuple[Ticket, AgentRun]:
    """Open a ticket: the ticket, the question as its first message, and a queued run.

    Flushed, not committed, so the returned objects already have their ids; the
    caller commits and then hands the run id to the worker. `version` is the agent
    configuration the run will use.
    """
    ticket = Ticket(
        requester_id=user_id,
        title=title,
    )
    agent_run = AgentRun(
        version=version,
    )
    message = Message(
        role="user",
        author_id=user_id,
        body=body,
    )
    ticket.agent_runs.append(agent_run)
    ticket.messages.append(message)
    s.add(ticket)
    s.flush()
    return ticket, agent_run


def create_escalated_ticket(
    s: Session, user_id: int, title: str, body: str, notice: str
) -> Ticket:
    """Open a ticket that goes straight to a person: escalated, with the question and
    a system notice, and no run (the agent is never started).

    For a question longer than the agent was tested on, or when the daily budget is
    spent. `notice` is the asker-facing text, chosen by the caller. The question is
    added first so it shows first (both rows share created_at; the id breaks the tie).
    Flushed, not committed: the caller commits.
    """
    ticket = Ticket(
        requester_id=user_id,
        title=title,
        status="escalated",
    )
    user_message = Message(
        role="user",
        author_id=user_id,
        body=body,
    )
    system_message = Message(
        role="system",
        body=notice,
    )
    ticket.messages.append(user_message)
    ticket.messages.append(system_message)
    s.add(ticket)
    s.flush()
    return ticket


def get_ticket(s: Session, user: User, ticket_id: uuid.UUID) -> Ticket | None:
    """One ticket with its messages and runs loaded, as `user` may see it.

    A user gets only their own ticket, without internal notes; staff get any ticket
    with everything. None when the ticket does not exist or the user may not see it,
    so a route cannot tell "missing" from "not yours" (both are a 404).
    """
    if user.role == "user":
        stmt = (
            select(Ticket)
            .where(
                Ticket.id == ticket_id,
                Ticket.requester_id == user.id,
            )
            .options(
                selectinload(Ticket.messages.and_(Message.is_internal.is_(False))),
                selectinload(Ticket.agent_runs),
            )
        )
    elif user.role == "staff":
        stmt = (
            select(Ticket)
            .where(Ticket.id == ticket_id)
            .options(selectinload(Ticket.messages), selectinload(Ticket.agent_runs))
        )
    ticket = s.scalar(stmt)
    return ticket


def list_tickets(
    s: Session,
    user_id: int,
    sort: Literal["newest", "oldest", "updated", "title_asc", "title_desc"] = "newest",
    limit: int = 20,
    offset: int = 0,
) -> list[Ticket]:
    """One page of a user's own tickets, without their conversations.

    Offset paging over a fixed set of sorts; each sort ends with the id so ties keep a
    stable order between pages. Title sorts use the title_upper_first collation
    (A, a, B, b). An unknown sort raises ValueError.
    """
    if sort == "newest":
        order_by = (Ticket.created_at.desc(), Ticket.id.desc())
    elif sort == "oldest":
        order_by = (Ticket.created_at.asc(), Ticket.id.asc())
    elif sort == "updated":
        order_by = (Ticket.updated_at.desc(), Ticket.id.desc())
    elif sort == "title_asc":
        order_by = (Ticket.title.collate("title_upper_first").asc(), Ticket.id.asc())
    elif sort == "title_desc":
        order_by = (Ticket.title.collate("title_upper_first").desc(), Ticket.id.desc())
    else:
        raise ValueError(f"unknown sort: {sort!r}")
    stmt = (
        select(Ticket)
        .where(Ticket.requester_id == user_id)
        .order_by(*order_by)
        .limit(limit)
        .offset(offset)
    )
    return s.scalars(stmt).all()


def start_run(s: Session, run_id: int) -> bool:
    """Claim a queued run for the worker: queued -> running, started_at = now.

    False when the run is unknown or no longer queued (another worker claimed it, or
    it was recovered); the worker must then not run the agent.
    """
    stmt = (
        update(AgentRun)
        .where(AgentRun.id == run_id, AgentRun.status == "queued")
        .values(status="running", started_at=func.now())
    )
    return s.execute(stmt).rowcount == 1


@dataclass(frozen=True)
class RunResult:
    """What the worker hands to finish_run after the agent ran to an outcome."""

    outcome: Literal["answered", "escalated"]
    body: str  # the message the asker sees: the answer, or the escalation notice
    citations: list[dict]  # [] when escalated
    escalation_kind: str | None  # "unsafe" | "unchecked" | "not_confident"
    escalation_reason: str | None  # internal detail, staff only
    model: str
    prompt_tokens: int  # summary["usage"]["input_tokens"]
    completion_tokens: int  # summary["usage"]["output_tokens"]
    steps: int  # summary["usage"]["llm_calls"]
    cost_usd: Decimal
    duration_s: float
    trace: dict  # the summarize() dict


def _write_message(
    s: Session,
    ticket_id: uuid.UUID,
    role: str,
    body: str,
    *,
    run_id: int | None = None,
    author_id: int | None = None,
    citations: list[dict] | None = None,
    is_internal: bool = False,
) -> Message:
    """Add one message to a ticket (not flushed). The messages CHECK constraints
    decide which combinations of role, run_id, author_id and is_internal are valid."""
    message = Message(
        ticket_id=ticket_id,
        role=role,
        body=body,
        run_id=run_id,
        author_id=author_id,
        citations=citations or [],
        is_internal=is_internal,
    )
    s.add(message)
    return message


def finish_run(s: Session, run_id: int, result: RunResult) -> bool:
    """Record a run that reached an outcome, and show it to the asker.

    running -> done with the result's numbers and trace. Answered: an `agent` message
    with citations, ticket -> answered. Escalated: a `system` notice (no run, no
    author), ticket -> escalated. False, writing nothing, when the run is unknown or
    not running (it was recovered or already finished).
    """
    stmt = (
        update(AgentRun)
        .where(AgentRun.id == run_id, AgentRun.status == "running")
        .values(
            status="done",
            outcome=result.outcome,
            finished_at=func.now(),
            escalation_kind=result.escalation_kind,
            escalation_reason=result.escalation_reason,
            model=result.model,
            prompt_tokens=result.prompt_tokens,
            completion_tokens=result.completion_tokens,
            steps=result.steps,
            cost_usd=result.cost_usd,
            duration_s=result.duration_s,
            trace=result.trace,
        )
        .returning(AgentRun.ticket_id)
    )
    ticket_id = s.scalars(stmt).one_or_none()
    if ticket_id is None:
        return False
    if result.outcome == "answered":
        _write_message(
            s,
            ticket_id=ticket_id,
            role="agent",
            body=result.body,
            run_id=run_id,
            citations=result.citations,
        )
    else:
        _write_message(s, ticket_id=ticket_id, role="system", body=result.body)
    return (
        s.execute(
            update(Ticket)
            .where(Ticket.id == ticket_id)
            .values(status="answered" if result.outcome == "answered" else "escalated")
        ).rowcount
        == 1
    )


def fail_run(s: Session, run_id: int, error: str) -> bool:
    """Record a run that crashed: running -> error, with the error text (staff only).

    The ticket is not touched (it is still open) and the asker gets no message. False
    when the run is unknown or not running, so a late report changes nothing.
    """
    stmt = (
        update(AgentRun)
        .where(AgentRun.id == run_id, AgentRun.status == "running")
        .values(status="error", finished_at=func.now(), error=error)
    )
    return s.execute(stmt).rowcount == 1


def recover_stale_runs(s: Session) -> int:
    """At API startup, mark every queued or running run as an error; return how many.

    The worker lives in the API process, so any unfinished run at startup belongs to a
    process that died. Runs are not retried (no surprise spending, no crash loop);
    tickets stay open. Only safe with a single API process: with two, one starting up
    would fail the other's live runs.
    """
    stmt = (
        update(AgentRun)
        .where(
            or_(AgentRun.status == "running", AgentRun.status == "queued"),
        )
        .values(status="error", finished_at=func.now(), error=STALE_RUN_ERROR)
    )
    return s.execute(stmt).rowcount


def assign_ticket(s: Session, ticket_id: uuid.UUID, staff_id: int) -> bool:
    """Claim an unassigned escalated ticket for `staff_id` (staff pull from the queue).

    Guarded on `assignee_id IS NULL`, so when two staff claim at once only one wins.
    False, changing nothing, when the ticket does not exist, is not escalated, or is
    already assigned. The caller makes sure `staff_id` is staff. No message is written.
    """
    stmt = (
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.status == "escalated",
            Ticket.assignee_id.is_(None),
        )
        .values(assignee_id=staff_id)
    )
    return s.execute(stmt).rowcount == 1


def reassign_ticket(
    s: Session, ticket_id: uuid.UUID, by_staff_id: int, to_staff_id: int, reason: str
) -> bool:
    """Hand an assigned escalated ticket from one staff member to another.

    `reason` is required (ValueError if blank). On success writes two messages: an
    internal note by `by_staff_id` with the reason (staff only), and a public system
    notice for the asker, without the reason. False, writing nothing, when the ticket
    does not exist, is not escalated, or is unassigned. The caller makes sure
    `to_staff_id` is staff. The ticket's status does not change.
    """
    if not reason.strip():
        raise ValueError("reason must not be empty")
    stmt = (
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.assignee_id.is_not(None),
            Ticket.status == "escalated",
        )
        .values(assignee_id=to_staff_id)
    )
    if s.execute(stmt).rowcount == 1:
        _write_message(
            s,
            ticket_id=ticket_id,
            role="human",
            # who reassigned is author_id; the target id keeps the hand-over history
            body=f"Reassigned to staff {to_staff_id}: {reason}",
            author_id=by_staff_id,
            is_internal=True,
        )
        _write_message(
            s,
            ticket_id=ticket_id,
            role="system",
            body="Ticket has been reassigned to a different staff member.",
        )
        return True
    return False
