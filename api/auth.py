"""Auth as a chain of FastAPI dependencies; a route declares the one it needs.

    verified_claims  token only, no database          401 / 503
    current_user     -> our users row (JIT), commits  403 suspended
    require_staff    -> current_user, staff only      403
    visible_ticket   -> the {ticket_id} in the path   404 missing or not yours

verified_claims is the first link. It reads the `Authorization: Bearer <token>`
header and checks the token offline against Clerk's public key (CLERK_JWT_KEY, a PEM):
RS256 only, the issuer, exp/nbf/iat with 5 s of clock leeway, and the `azp` claim
against AUTHORIZED_PARTIES (the page origins allowed to use the token). No call to
Clerk per request.

- No token, or a token that fails any check -> 401 with `WWW-Authenticate: Bearer`.
  The reason is logged, never sent to the client.
- A setting missing -> 503 for any request that carries a token (no token is still a
  401): auth fails closed, never skipped.

The settings are read once at import, like the rest of the API's environment.
"""

from __future__ import annotations

import logging
import os
import uuid

import jwt  # PyJWT
from fastapi import Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.orm import Session

from db.models import Ticket, User
from db.session import get_session
from db.store import get_or_create_user, get_ticket

CLERK_JWT_KEY = os.environ.get("CLERK_JWT_KEY", "")
CLERK_ISSUER = os.environ.get("CLERK_ISSUER", "")
AUTHORIZED_PARTIES = {
    p.strip()
    for p in os.environ.get("AUTHORIZED_PARTIES", "").split(",")
    if p.strip()  # drops empty pieces, so "" can never be an allowed party
}

# auto_error=False: FastAPI returns None instead of its own error, so WE choose the 401
bearer = HTTPBearer(auto_error=False)

logger = logging.getLogger(__name__)


def auth_error(code: int, message: str) -> HTTPException:
    """Log why auth failed and build the error to raise: 401 (with WWW-Authenticate)
    or 503. The client gets only the generic text, never `message`."""
    if code == 401:
        logger.warning(message)
        return HTTPException(
            status_code=401,
            detail="Unauthorized",
            headers={"WWW-Authenticate": "Bearer"},
        )
    logger.error(message)
    return HTTPException(
        status_code=503,
        detail="Service Unavailable",
    )


def verified_claims(
    creds: HTTPAuthorizationCredentials | None = Depends(bearer),
) -> dict:
    """The claims of a valid Clerk session token (see the module docstring)."""
    # 1. no creds -> 401
    if creds is None:
        raise auth_error(401, "Missing credentials")
    # 2. no key configured -> fail CLOSED (never skip the check) -> 503
    if not CLERK_JWT_KEY:
        raise auth_error(503, "Clerk auth is not configured: CLERK_JWT_KEY")
    if not CLERK_ISSUER:
        raise auth_error(503, "Clerk auth is not configured: CLERK_ISSUER")
    if not AUTHORIZED_PARTIES:
        raise auth_error(503, "Clerk auth is not configured: AUTHORIZED_PARTIES")
    # 3. jwt.decode(...) inside try/except jwt.InvalidTokenError -> 401
    try:
        claims = jwt.decode(
            creds.credentials,  # the token, without "Bearer "
            CLERK_JWT_KEY,
            # a fixed list; never trust the algorithm the token names itself
            algorithms=["RS256"],
            issuer=CLERK_ISSUER,
            # seconds of clock difference allowed for exp/nbf/iat
            leeway=5,
            options={"require": ["exp", "iat", "nbf", "iss", "sub"]},
        )
    except jwt.InvalidTokenError:
        raise auth_error(401, "Invalid token") from None
    # 4. azp check -> 401 if not allowed
    if claims.get("azp") not in AUTHORIZED_PARTIES:
        raise auth_error(401, "Unauthorized party")
    # 5. return the claims
    return claims


def current_user(
    claims: dict = Depends(verified_claims), session: Session = Depends(get_session)
) -> User:
    """The signed-in user's row, created on their first request (just in time).

    Commits, so a new user is saved even when the route itself only reads. Role and
    status come from our database, not the token. Suspended -> 403.
    """
    user_id = claims.get("sub")
    if not user_id:
        raise auth_error(401, "Missing sub claim in token")
    user = get_or_create_user(session, user_id)
    session.commit()  # commit the new user if created
    if user.status == "suspended":
        raise HTTPException(
            status_code=403,
            detail="Your account is suspended.",
        )
    return user


def require_staff(user: User = Depends(current_user)) -> User:
    """The current user, if they are staff; anyone else -> 403."""
    if user.role != "staff":
        raise HTTPException(
            status_code=403,
            detail="Staff only.",
        )
    return user


def visible_ticket(
    ticket_id: uuid.UUID,
    user: User = Depends(current_user),
    session: Session = Depends(get_session),
) -> Ticket:
    """The ticket in the URL path ({ticket_id}), loaded as the current user may see it.

    A user sees only their own tickets (no internal notes); staff see any. Missing and
    not yours are the same 404, so nobody can probe which ticket ids exist.
    """
    ticket = get_ticket(session, user, ticket_id)
    if ticket is None:
        raise HTTPException(
            status_code=404,
            detail="Ticket not found.",
        )
    return ticket
