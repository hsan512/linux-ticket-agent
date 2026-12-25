"""HTTP API for the troubleshooting agent.

The graph and its dependencies are built once at startup and shared by all requests:
they are read-only, while each ticket's state lives only inside its own graph run.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal, get_args

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from prometheus_fastapi_instrumentator import Instrumentator
from pydantic import BaseModel, Field, StringConstraints
from slowapi import Limiter, _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.util import get_remote_address
from starlette.datastructures import State
from starlette.responses import Response

from agent.config import PROCESSED_DIR
from agent.graph import Features, build_graph, run_ticket
from agent.state import AgentContext, AgentState, EscalationKind, Status
from agent.tools.packages import CommandPackageLookup, load_command_packages
from agent.tools.retrieval import Retriever, cited_evidence
from agent.trace import summarize
from api.budget import DailyBudget
from api.handoff import base_record, handoff_record, save_handoff
from api.metrics import (
    BUDGET_SPENT,
    ESCALATIONS,
    REVISIONS,
    TICKET_COST,
    TICKET_DURATION,
    TICKETS,
)

# One line per ticket, keyed by ticket_id. Never the ticket text: it is user data, and
# the hand-off queue already keeps it for escalated tickets.
logger = logging.getLogger(__name__)

# USD; the agent's cost is about $0.013 per ticket, so this allows ~75 tickets/day
DAILY_BUDGET = 1.0

# the benchmark's limit (eval/make_benchmark.py): longer tickets were never measured
MAX_QUESTION_CHARS = 4000

HandoffKind = (
    EscalationKind | Literal["too_long"]
)  # too_long is decided here, before the agent runs
Outcome = Literal["answered", "escalated", "too_long", "budget_exhausted", "error"]

# shown to the asker instead of escalation_reason, which may hold internal details
PUBLIC_REASON: dict[HandoffKind, str] = {
    "unchecked": "The proposed answer could not be checked automatically.",
    "unsafe": "The proposed commands may be unsafe.",
    "not_confident": "The agent is not confident enough in its answer.",
    "too_long": "The question is too long to be processed automatically.",
}

# Create every label value up front so /metrics shows 0 instead of no series until
# the first ticket of that kind; dashboards and rate() handle 0 better than a missing
# series.
for kind in PUBLIC_REASON:
    ESCALATIONS.labels(kind=kind)
for outcome in get_args(Outcome):
    TICKETS.labels(outcome=outcome)


def client_ip(request: Request) -> str:
    """The rate-limit key: the viewer's IP from CloudFront-Viewer-Address ("ip:port",
    IPv6 without brackets, so the port is cut at the last colon). CloudFront sets
    this header itself and overwrites any value the client sends, while the leftmost
    X-Forwarded-For entry is written by the client and would let anyone pick a new
    IP per request. Without the header (local dev, tests) the socket address is
    used."""
    header = request.headers.get("CloudFront-Viewer-Address")
    if not header:
        return get_remote_address(request)
    host, sep, _ = header.rpartition(":")
    if not sep:
        return header.strip("[]")
    return host.strip("[]")


# Per client IP, so one sender cannot run up the OpenAI bill (a ticket costs about
# $0.013). Counts live in this process's memory: they reset on restart. Behind
# CloudFront the socket address is CloudFront's, so the key comes from client_ip; its
# header can be trusted only because verify_origin admits CloudFront traffic alone.
TICKET_RATE_LIMIT = "5/minute;30/day"
limiter = Limiter(key_func=client_ip)

# Shared with our CloudFront distribution, which adds it as X-Origin-Verify. The
# security group admits only CloudFront, but every CloudFront customer's distribution
# shares those addresses; the secret proves the request came through ours. Empty
# (local dev, CI) turns the check off.
ORIGIN_SECRET = os.environ.get("ORIGIN_SECRET", "")

# the configuration measured on test (eval/results/findings.md, item 31)
FEATURES = Features(
    grade_evidence=True, validate_revise=True, escalation_rule="confidence_not_high"
)


class Citation(BaseModel):
    """A passage the answer cites, with its source for attribution (Stack Exchange is CC
    BY-SA)."""

    id: str = Field(description="Citation ID as written in the answer, e.g. D1 or H2.")
    title: str
    url: str = Field(
        description="The man page, manual, or original Stack Exchange post."
    )
    authors: list[str] = Field(
        default=[],
        description="People to credit: the question and answer authors for Stack "
        "Exchange passages; empty otherwise.",
    )
    license: str | None = Field(
        default=None, description="License of the passage, if known."
    )


class TicketResponse(BaseModel):
    """The agent's result for one ticket: an answer with citations, or a hand-off to a
    human."""

    ticket_id: str = Field(
        description="Identifies the ticket in the human hand-off queue."
    )
    status: Status
    answer: str | None = Field(
        default=None,
        description="Set when answered; warnings about risky commands come first.",
    )
    citations: list[Citation] = Field(
        default=[], description="Passages the answer relies on; empty when escalated."
    )
    escalation_reason: str | None = Field(
        default=None,
        description="Why a human will take the ticket; set when escalated.",
    )


class TicketRequest(BaseModel):
    """The request body for one ticket: a title and the question text."""

    # hard limits (422): far beyond any real question; Stack Exchange's own limits are
    # 150 and 30,000. Surrounding whitespace is stripped first, so a blank title or
    # question ("" or only spaces) is a 422 too, and never reaches the paid agent.
    title: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)
    ] = Field(description="A one-line summary of the problem.")
    question_text: Annotated[
        str, StringConstraints(strip_whitespace=True, min_length=1, max_length=30_000)
    ] = Field(description="The full question: what was tried, what happened.")


@asynccontextmanager
async def lifespan_context(app: FastAPI) -> AsyncIterator[None]:
    """Build the graph and its dependencies once, when the server starts. Nothing needs
    closing at shutdown: the process exit frees them."""
    # uvicorn configures only its own loggers; without this, this module's INFO lines
    # are dropped
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    logging.getLogger("httpx").setLevel(
        logging.WARNING
    )  # else one line per OpenAI and Qdrant request
    command_packages = load_command_packages(PROCESSED_DIR / "command_packages.json")
    command_lookup = CommandPackageLookup(command_packages)
    app.state.context = AgentContext(
        retriever=Retriever(), command_lookup=command_lookup
    )
    app.state.graph = build_graph(FEATURES)
    app.state.daily_budget = DailyBudget(limit_usd=DAILY_BUDGET)
    BUDGET_SPENT.set_function(app.state.daily_budget.spent_today)
    logger.info("ready: %s", FEATURES.version)
    yield


app = FastAPI(
    title="Troubleshooting Agent API",
    version=FEATURES.version,
    lifespan=lifespan_context,
)
app.state.limiter = limiter  # slowapi looks for it here
app.add_exception_handler(
    RateLimitExceeded, _rate_limit_exceeded_handler
)  # over the limit -> 429
Instrumentator(excluded_handlers=["/metrics", "/health"]).instrument(app).expose(app)


@app.middleware("http")
async def verify_origin(request: Request, call_next) -> Response:
    """Let a request in only if it came through our CloudFront distribution, so nobody
    can skip the edge rules (such as the /metrics block) or fake the rate-limit header.
    Exceptions: /health (checked from the instance by deploy.sh), and /metrics from a
    private address (Prometheus on the compose network). The 403 is returned, not
    raised: FastAPI's exception handlers do not run for middleware."""
    header = request.headers.get("X-Origin-Verify", "")
    path = request.url.path
    if not ORIGIN_SECRET or path == "/health":
        response = await call_next(request)
        return response
    if path == "/metrics":
        if request.client:
            try:
                ip_address = ipaddress.ip_address(request.client.host)
            except ValueError:
                pass
            else:
                if ip_address.is_private:
                    response = await call_next(request)
                    return response
    # constant time, so response timing does not reveal how much of a guess is right;
    # bytes, because compare_digest rejects non-ASCII str with a TypeError (a 500)
    if hmac.compare_digest(header.encode(), ORIGIN_SECRET.encode()):
        response = await call_next(request)
        return response
    return JSONResponse({"detail": "Forbidden"}, status_code=403)


@app.get("/health")
async def health_check() -> dict[str, str]:
    """Liveness check: answering means startup finished (package table loaded, Qdrant
    collections found, graph built). It checks nothing again, so it does not prove
    Qdrant or OpenAI are reachable now."""
    return {"status": "ok", "version": FEATURES.version}


def log_ticket(ticket_id: str, state: AgentState, wall_s: float, summary: dict) -> None:
    """One INFO line per agent run: outcome, cost, and time. A check that could not run
    also gets a WARNING with the full error, which the hand-off record and the asker
    never see."""
    outcome = (
        f"escalated {state['escalation_kind']}"
        if state["status"] == "escalated"
        else state["status"]
    )
    logger.info(
        "ticket %s: %s, $%.4f, %.1fs, %d LLM calls, %d revisions",
        ticket_id,
        outcome,
        summary["cost_usd"],
        wall_s,
        summary["usage"]["llm_calls"],
        state.get("revise_attempts", 0),
    )
    if state.get("validation_error"):
        logger.warning(
            "ticket %s: validation could not run: %s",
            ticket_id,
            state["validation_error"],
        )


@app.post("/tickets", response_model=TicketResponse)
@limiter.limit(
    TICKET_RATE_LIMIT
)  # checked before the body runs, so a 429 is never caught below
def create_ticket(body: TicketRequest, request: Request) -> TicketResponse:
    """Run the agent on one ticket, or hand it to a human. Any failure becomes a 500
    with a generic message and the ticket ID to quote; the details go to the server log
    only."""
    ticket_id = uuid.uuid4().hex
    try:
        return handle_ticket(ticket_id, body, request.app.state)
    except HTTPException:
        raise  # deliberate answers such as 503, not failures
    except Exception:
        TICKETS.labels(outcome="error").inc()
        logger.exception("ticket %s: failed", ticket_id)  # with the stack trace
        raise HTTPException(
            status_code=500, detail=f"Internal error. Reference: {ticket_id}"
        ) from None


def handle_ticket(
    ticket_id: str, body: TicketRequest, app_state: State
) -> TicketResponse:
    """The work behind create_ticket. Title and question are joined as in the
    evaluation. A question longer than MAX_QUESTION_CHARS goes to a human without
    running the agent, since the agent was never measured on one."""
    ticket = f"{body.title}\n\n{body.question_text}"
    question_chars = len(body.question_text)
    if question_chars > MAX_QUESTION_CHARS:
        reason = (
            f"question has {question_chars} characters; "
            f"the agent was tested up to {MAX_QUESTION_CHARS}"
        )
        save_handoff(
            base_record(ticket_id, ticket, "too_long", reason, FEATURES.version)
        )
        ESCALATIONS.labels(kind="too_long").inc()
        TICKETS.labels(outcome="too_long").inc()
        logger.info(
            "ticket %s: escalated too_long, %d question chars, agent not run",
            ticket_id,
            question_chars,
        )
        return TicketResponse(
            ticket_id=ticket_id,
            status="escalated",
            escalation_reason=PUBLIC_REASON["too_long"],
        )
    start = time.perf_counter()
    if app_state.daily_budget.exhausted():
        TICKETS.labels(outcome="budget_exhausted").inc()
        logger.warning("ticket %s: daily budget reached", ticket_id)
        raise HTTPException(
            status_code=503, detail="Daily budget reached; try again tomorrow (UTC)."
        )
    state = run_ticket(app_state.graph, ticket, app_state.context)
    wall_s = time.perf_counter() - start
    summary = summarize(state, wall_s)
    log_ticket(ticket_id, state, wall_s, summary)
    app_state.daily_budget.add(summary["cost_usd"])
    TICKET_DURATION.observe(wall_s)
    TICKET_COST.observe(summary["cost_usd"])
    REVISIONS.inc(state.get("revise_attempts", 0))
    if state["status"] == "escalated":
        save_handoff(handoff_record(ticket_id, ticket, state, FEATURES.version))
        ESCALATIONS.labels(kind=state["escalation_kind"]).inc()
        TICKETS.labels(outcome="escalated").inc()
        return TicketResponse(
            ticket_id=ticket_id,
            status="escalated",
            escalation_reason=PUBLIC_REASON[state["escalation_kind"]],
        )
    cited = cited_evidence(state["draft"], state.get("evidence", []))
    citations = [
        Citation.model_validate(e, from_attributes=True) for e in cited
    ]  # convert Evidence -> Citation
    TICKETS.labels(outcome="answered").inc()
    return TicketResponse(
        ticket_id=ticket_id,
        status="answered",
        answer=state.get("final_answer"),
        citations=citations,
    )
