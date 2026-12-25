"""The database schema as SQLAlchemy models. Alembic generates migrations from these."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKeyConstraint,
    Identity,
    Index,
    Integer,
    Numeric,
    Text,
    UniqueConstraint,
    desc,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB, REAL, UUID
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint("role IN ('user', 'staff')", name="users_role_check"),
        UniqueConstraint("clerk_user_id", name="users_clerk_user_id_key"),
        CheckConstraint(
            "status IN ('active', 'suspended', 'deleted')", name="users_status_check"
        ),
        CheckConstraint(
            "daily_ticket_limit >= 0", name="users_daily_ticket_limit_check"
        ),
        CheckConstraint(
            "(status = 'deleted') = (deleted_at IS NOT NULL)",
            name="users_deleted_at_check",
        ),
        CheckConstraint(
            "status = 'deleted' OR clerk_user_id IS NOT NULL",
            name="users_clerk_user_id_check",
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    clerk_user_id: Mapped[str | None] = mapped_column(Text)
    role: Mapped[str] = mapped_column(Text, server_default="user")
    status: Mapped[str] = mapped_column(Text, server_default="active")
    daily_ticket_limit: Mapped[int] = mapped_column(Integer, server_default=text("10"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    deleted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    requested_tickets: Mapped[list[Ticket]] = relationship(
        foreign_keys="[Ticket.requester_id]", back_populates="requester", lazy="raise"
    )
    assigned_tickets: Mapped[list[Ticket]] = relationship(
        foreign_keys="[Ticket.assignee_id]", back_populates="assignee", lazy="raise"
    )
    messages: Mapped[list[Message]] = relationship(
        foreign_keys="[Message.author_id]", back_populates="author", lazy="raise"
    )
    feedbacks: Mapped[list[Feedback]] = relationship(
        foreign_keys="[Feedback.user_id]", back_populates="user", lazy="raise"
    )


class Ticket(Base):
    __tablename__ = "tickets"
    __table_args__ = (
        ForeignKeyConstraint(
            ["requester_id"], ["users.id"], name="tickets_requester_id_fkey"
        ),
        ForeignKeyConstraint(
            ["assignee_id"], ["users.id"], name="tickets_assignee_id_fkey"
        ),
        CheckConstraint(
            "status IN ('open', 'answered', 'escalated', 'solved', 'closed')",
            name="tickets_status_check",
        ),
        CheckConstraint(
            "solved_by IN ('asker', 'staff')", name="tickets_solved_by_check"
        ),
        CheckConstraint(
            "(status = 'solved') = (solved_by IS NOT NULL)", name="tickets_solved_check"
        ),
        CheckConstraint(
            "title ~ '[^[:space:]]'", name="tickets_title_check"
        ),  # not blank: at least one non-whitespace character
        Index("tickets_requester_created_idx", "requester_id", desc("created_at")),
        Index(
            "tickets_escalated_idx",
            "created_at",
            postgresql_where=text("status = 'escalated'"),
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(
        UUID, primary_key=True, server_default=func.gen_random_uuid()
    )
    requester_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    assignee_id: Mapped[int | None] = mapped_column(BigInteger)
    requester: Mapped[User] = relationship(
        foreign_keys=[requester_id], back_populates="requested_tickets"
    )
    assignee: Mapped[User | None] = relationship(
        foreign_keys=[assignee_id], back_populates="assigned_tickets"
    )
    title: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="open")
    solved_by: Mapped[str | None] = mapped_column(Text)
    category: Mapped[str | None] = mapped_column(Text)
    risk_level: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    reuse_indexed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    agent_runs: Mapped[list[AgentRun]] = relationship(
        foreign_keys="[AgentRun.ticket_id]",
        back_populates="ticket",
        lazy="raise",
        order_by="[AgentRun.created_at, AgentRun.id]",
    )
    messages: Mapped[list[Message]] = relationship(
        foreign_keys="[Message.ticket_id]",
        back_populates="ticket",
        lazy="raise",
        order_by="[Message.created_at, Message.id]",
    )
    feedbacks: Mapped[list[Feedback]] = relationship(
        foreign_keys="[Feedback.ticket_id]", back_populates="ticket", lazy="raise"
    )


class AgentRun(Base):
    __tablename__ = "agent_runs"
    __table_args__ = (
        ForeignKeyConstraint(
            ["ticket_id"], ["tickets.id"], name="agent_runs_ticket_id_fkey"
        ),
        CheckConstraint(
            "status IN ('queued', 'running', 'done', 'error')",
            name="agent_runs_status_check",
        ),
        CheckConstraint(
            "outcome IN ('answered', 'escalated')", name="agent_runs_outcome_check"
        ),
        CheckConstraint(
            "(status = 'done') = (outcome IS NOT NULL)",
            name="agent_runs_outcome_done_check",
        ),
        Index("agent_runs_ticket_created_idx", "ticket_id", desc("created_at")),
        Index(
            "agent_runs_unfinished_idx",
            "status",
            postgresql_where=text("status IN ('queued', 'running')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    ticket_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    ticket: Mapped[Ticket] = relationship(
        foreign_keys=[ticket_id], back_populates="agent_runs"
    )
    status: Mapped[str] = mapped_column(Text, nullable=False, server_default="queued")
    outcome: Mapped[str | None] = mapped_column(Text)
    escalation_kind: Mapped[str | None] = mapped_column(Text)
    escalation_reason: Mapped[str | None] = mapped_column(Text)
    version: Mapped[str] = mapped_column(Text, nullable=False)
    model: Mapped[str | None] = mapped_column(Text)
    prompt_tokens: Mapped[int | None] = mapped_column(Integer)
    completion_tokens: Mapped[int | None] = mapped_column(Integer)
    steps: Mapped[int | None] = mapped_column(Integer)
    cost_usd: Mapped[Decimal] = mapped_column(
        Numeric(10, 6), nullable=False, server_default=text("0")
    )
    duration_s: Mapped[float | None] = mapped_column(REAL)
    error: Mapped[str | None] = mapped_column(Text)
    trace: Mapped[dict | None] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    messages: Mapped[list[Message]] = relationship(
        foreign_keys="[Message.run_id]",
        back_populates="run",
        lazy="raise",
        order_by="[Message.created_at, Message.id]",
    )


class Message(Base):
    __tablename__ = "messages"
    __table_args__ = (
        ForeignKeyConstraint(
            ["ticket_id"], ["tickets.id"], name="messages_ticket_id_fkey"
        ),
        ForeignKeyConstraint(
            ["author_id"], ["users.id"], name="messages_author_id_fkey"
        ),
        ForeignKeyConstraint(
            ["run_id"], ["agent_runs.id"], name="messages_run_id_fkey"
        ),
        CheckConstraint(
            "role IN ('user', 'agent', 'human', 'system')", name="messages_role_check"
        ),
        CheckConstraint(
            "(role = 'agent') = (run_id IS NOT NULL)", name="messages_agent_check"
        ),
        CheckConstraint(
            "(role IN ('agent', 'system')) = (author_id IS NULL)",
            name="messages_author_check",
        ),
        CheckConstraint(
            "NOT is_internal OR role = 'human'", name="messages_internal_check"
        ),
        CheckConstraint(
            "body ~ '[^[:space:]]'", name="messages_body_check"
        ),  # not blank: at least one non-whitespace character
        Index("messages_ticket_created_idx", "ticket_id", "created_at"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    ticket_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    ticket: Mapped[Ticket] = relationship(
        foreign_keys=[ticket_id], back_populates="messages"
    )
    role: Mapped[str] = mapped_column(Text, nullable=False)
    author_id: Mapped[int | None] = mapped_column(BigInteger)
    author: Mapped[User | None] = relationship(
        foreign_keys=[author_id], back_populates="messages"
    )
    run_id: Mapped[int | None] = mapped_column(BigInteger)
    run: Mapped[AgentRun | None] = relationship(
        foreign_keys=[run_id], back_populates="messages"
    )
    body: Mapped[str] = mapped_column(Text, nullable=False)
    citations: Mapped[list] = mapped_column(
        JSONB, nullable=False, server_default=text("'[]'")
    )
    is_internal: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
    feedbacks: Mapped[list[Feedback]] = relationship(
        foreign_keys="[Feedback.message_id]", back_populates="message", lazy="raise"
    )


class Feedback(Base):
    __tablename__ = "feedback"
    __table_args__ = (
        ForeignKeyConstraint(
            ["ticket_id"], ["tickets.id"], name="feedback_ticket_id_fkey"
        ),
        ForeignKeyConstraint(
            ["message_id"], ["messages.id"], name="feedback_message_id_fkey"
        ),
        ForeignKeyConstraint(["user_id"], ["users.id"], name="feedback_user_id_fkey"),
        UniqueConstraint("message_id", "user_id", name="feedback_message_user_key"),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(always=True), primary_key=True)
    ticket_id: Mapped[uuid.UUID] = mapped_column(UUID, nullable=False)
    message_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    user_id: Mapped[int] = mapped_column(BigInteger, nullable=False)
    ticket: Mapped[Ticket] = relationship(
        foreign_keys=[ticket_id], back_populates="feedbacks"
    )
    message: Mapped[Message] = relationship(
        foreign_keys=[message_id], back_populates="feedbacks"
    )
    user: Mapped[User] = relationship(
        foreign_keys=[user_id], back_populates="feedbacks"
    )
    helpful: Mapped[bool] = mapped_column(Boolean, nullable=False)
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )
