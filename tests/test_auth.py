"""api/auth.py: the auth dependencies, verified_claims -> current_user ->
require_staff / visible_ticket.

Tokens are signed here with an RSA key made for the test run, standing in for Clerk's:
no Clerk, no network, no real secret. The settings auth.py reads at import are patched
per test. Tests that need users or tickets run against the Postgres test database (see
conftest.py) and are skipped without it; the token tests need no database.
"""

import base64
import hashlib
import hmac
import json
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import Depends, FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from fastapi.testclient import TestClient
from sqlalchemy import func, select, update

from api import auth
from db import store
from db.models import Message, Ticket, User
from db.session import get_session

ISSUER = "https://clerk.example.test"
PAGE = "http://localhost:8080"  # an allowed page origin (azp)


def new_private_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


def public_pem(key: rsa.RSAPrivateKey) -> str:
    return (
        key.public_key()
        .public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        .decode()
    )


@pytest.fixture(scope="module")
def clerk_key() -> rsa.RSAPrivateKey:
    """Stands in for Clerk's signing key; auth.py gets only its public half."""
    return new_private_key()


@pytest.fixture(autouse=True)
def settings(monkeypatch, clerk_key):
    monkeypatch.setattr(auth, "CLERK_JWT_KEY", public_pem(clerk_key))
    monkeypatch.setattr(auth, "CLERK_ISSUER", ISSUER)
    monkeypatch.setattr(auth, "AUTHORIZED_PARTIES", {PAGE})


def claims_now(**overrides) -> dict:
    """The claims of a fresh Clerk session token; a value of None drops that claim."""
    now = int(time.time())
    claims = {
        "sub": "user_a",
        "iss": ISSUER,
        "azp": PAGE,
        "iat": now,
        "nbf": now,
        "exp": now + 60,
    } | overrides
    return {k: v for k, v in claims.items() if v is not None}


def token(clerk_key, *, key=None, **overrides) -> str:
    return jwt.encode(claims_now(**overrides), key or clerk_key, algorithm="RS256")


def unsigned_token(header: dict, claims: dict, secret: bytes | None = None) -> str:
    """A JWT built by hand, for algorithms PyJWT refuses to sign with (none, or HS256
    with an RSA public key as the secret)."""

    def b64(data: bytes) -> bytes:
        return base64.urlsafe_b64encode(data).rstrip(b"=")

    signing_input = (
        b64(json.dumps(header).encode()) + b"." + b64(json.dumps(claims).encode())
    )
    signature = b""
    if secret is not None:
        signature = b64(hmac.new(secret, signing_input, hashlib.sha256).digest())
    return (signing_input + b"." + signature).decode()


def bearer(value: str) -> HTTPAuthorizationCredentials:
    return HTTPAuthorizationCredentials(scheme="Bearer", credentials=value)


def status_of(call) -> int:
    with pytest.raises(HTTPException) as caught:
        call()
    return caught.value.status_code


# --- verified_claims, called directly -------------------------------------------------


def test_verified_claims_returns_the_claims_of_a_valid_token(clerk_key):
    claims = auth.verified_claims(bearer(token(clerk_key)))

    assert (claims["sub"], claims["azp"], claims["iss"]) == ("user_a", PAGE, ISSUER)


def test_verified_claims_rejects_a_missing_token_with_401():
    with pytest.raises(HTTPException) as caught:
        auth.verified_claims(None)

    assert caught.value.status_code == 401
    assert caught.value.headers == {"WWW-Authenticate": "Bearer"}


def test_verified_claims_rejects_a_token_signed_with_another_key(clerk_key):
    forged = token(clerk_key, key=new_private_key())

    assert status_of(lambda: auth.verified_claims(bearer(forged))) == 401


@pytest.mark.parametrize("value", ["not-a-jwt", "a.b.c", ""])
def test_verified_claims_rejects_garbage(value):
    assert status_of(lambda: auth.verified_claims(bearer(value))) == 401


def test_verified_claims_rejects_an_expired_token(clerk_key):
    expired = token(clerk_key, exp=int(time.time()) - 30)

    assert status_of(lambda: auth.verified_claims(bearer(expired))) == 401


def test_verified_claims_allows_a_few_seconds_of_clock_difference(clerk_key):
    """5 s of leeway: the server's clock and Clerk's are never exactly equal."""
    just_expired = token(clerk_key, exp=int(time.time()) - 2)

    assert auth.verified_claims(bearer(just_expired))["sub"] == "user_a"


def test_verified_claims_rejects_a_token_not_valid_yet(clerk_key):
    early = token(clerk_key, nbf=int(time.time()) + 60)

    assert status_of(lambda: auth.verified_claims(bearer(early))) == 401


def test_verified_claims_rejects_another_issuer(clerk_key):
    other = token(clerk_key, iss="https://someone-else.example.test")

    assert status_of(lambda: auth.verified_claims(bearer(other))) == 401


@pytest.mark.parametrize("azp", ["https://evil.example.test", None])
def test_verified_claims_rejects_a_page_that_is_not_allowed(clerk_key, azp):
    """azp says which page the token was issued to; None = the claim is missing."""
    other = token(clerk_key, azp=azp)

    assert status_of(lambda: auth.verified_claims(bearer(other))) == 401


@pytest.mark.parametrize("claim", ["exp", "iat", "nbf", "iss", "sub"])
def test_verified_claims_rejects_a_token_missing_a_required_claim(clerk_key, claim):
    incomplete = token(clerk_key, **{claim: None})

    assert status_of(lambda: auth.verified_claims(bearer(incomplete))) == 401


def test_verified_claims_rejects_an_unsigned_token():
    """alg "none": a token with no signature at all."""
    unsigned = unsigned_token({"alg": "none", "typ": "JWT"}, claims_now())

    assert status_of(lambda: auth.verified_claims(bearer(unsigned))) == 401


def test_verified_claims_rejects_hs256_signed_with_the_public_key(clerk_key):
    """Algorithm confusion: the public key is public, so if the server let the token
    pick HS256, anyone could sign with it as an HMAC secret. The algorithm list is
    fixed to RS256."""
    forged = unsigned_token(
        {"alg": "HS256", "typ": "JWT"},
        claims_now(),
        secret=public_pem(clerk_key).encode(),
    )

    assert status_of(lambda: auth.verified_claims(bearer(forged))) == 401


@pytest.mark.parametrize(
    "setting, empty",
    [("CLERK_JWT_KEY", ""), ("CLERK_ISSUER", ""), ("AUTHORIZED_PARTIES", set())],
)
def test_verified_claims_fails_closed_without_a_setting(
    monkeypatch, clerk_key, setting, empty
):
    """A missing setting never means "skip the check": every token gets a 503."""
    monkeypatch.setattr(auth, setting, empty)

    assert status_of(lambda: auth.verified_claims(bearer(token(clerk_key)))) == 503


def test_verified_claims_still_says_401_without_a_token_when_unconfigured(
    monkeypatch,
):
    monkeypatch.setattr(auth, "CLERK_JWT_KEY", "")

    assert status_of(lambda: auth.verified_claims(None)) == 401


def test_verified_claims_logs_the_reason(clerk_key, caplog):
    expired = token(clerk_key, exp=int(time.time()) - 30)

    with caplog.at_level("WARNING", logger="api.auth"):
        status_of(lambda: auth.verified_claims(bearer(expired)))

    assert "Invalid token" in caplog.text


# --- over HTTP ------------------------------------------------------------------------
# A small app with one route per dependency, so the tests see what a client sees:
# headers, status codes and bodies. Routes get the test session instead of the app's.


def make_app(session=None) -> FastAPI:
    app = FastAPI()

    @app.get("/claims")
    def claims_route(claims: dict = Depends(auth.verified_claims)) -> dict:
        return {"sub": claims["sub"]}

    @app.get("/me")
    def me_route(user: User = Depends(auth.current_user)) -> dict:
        return {"id": user.id, "role": user.role}

    @app.get("/staff")
    def staff_route(user: User = Depends(auth.require_staff)) -> dict:
        return {"id": user.id}

    @app.get("/tickets/{ticket_id}")
    def ticket_route(ticket: Ticket = Depends(auth.visible_ticket)) -> dict:
        return {"id": str(ticket.id), "messages": len(ticket.messages)}

    if session is not None:
        app.dependency_overrides[get_session] = lambda: session
    return app


def auth_header(value: str) -> dict:
    return {"Authorization": f"Bearer {value}"}


def test_no_authorization_header_gets_401_with_www_authenticate():
    response = TestClient(make_app()).get("/claims")

    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_a_non_bearer_scheme_gets_401(clerk_key):
    response = TestClient(make_app()).get(
        "/claims", headers={"Authorization": f"Basic {token(clerk_key)}"}
    )

    assert response.status_code == 401


def test_a_valid_token_reaches_the_route(clerk_key):
    response = TestClient(make_app()).get(
        "/claims", headers=auth_header(token(clerk_key))
    )

    assert response.status_code == 200
    assert response.json() == {"sub": "user_a"}


def test_the_client_never_learns_why_a_token_failed(clerk_key):
    expired = token(clerk_key, exp=int(time.time()) - 30)

    response = TestClient(make_app()).get("/claims", headers=auth_header(expired))

    assert response.status_code == 401
    assert response.json() == {"detail": "Unauthorized"}


def test_the_client_never_learns_which_setting_is_missing(monkeypatch, clerk_key):
    monkeypatch.setattr(auth, "CLERK_ISSUER", "")

    response = TestClient(make_app()).get(
        "/claims", headers=auth_header(token(clerk_key))
    )

    assert response.status_code == 503
    assert response.json() == {"detail": "Service Unavailable"}


# --- current_user ---------------------------------------------------------------------


def count_users(s) -> int:
    return s.scalar(select(func.count()).select_from(User))


@pytest.fixture
def client(session) -> TestClient:
    """Overrides conftest's API client: here, the small auth app on the test session."""
    return TestClient(make_app(session))


def test_current_user_creates_the_user_on_their_first_request(
    client, session, clerk_key
):
    response = client.get("/me", headers=auth_header(token(clerk_key, sub="user_new")))

    assert response.status_code == 200
    user = session.scalars(select(User).filter_by(clerk_user_id="user_new")).one()
    assert response.json() == {"id": user.id, "role": "user"}


def test_current_user_finds_the_same_user_the_next_time(client, session, clerk_key):
    first = client.get("/me", headers=auth_header(token(clerk_key)))
    second = client.get("/me", headers=auth_header(token(clerk_key)))

    assert first.json()["id"] == second.json()["id"]
    assert count_users(session) == 1


def test_current_user_commits_so_a_read_only_request_keeps_the_new_user(
    client, session, clerk_key
):
    """The route here only reads. Without current_user's commit, the new row would
    be rolled back when the request's session closes."""
    client.get("/me", headers=auth_header(token(clerk_key)))

    session.rollback()  # throws away anything flushed but not committed

    assert count_users(session) == 1


def test_current_user_does_not_touch_the_database_without_a_valid_token(
    client, session
):
    response = client.get("/me")

    assert response.status_code == 401
    assert count_users(session) == 0


def test_current_user_turns_away_a_suspended_user(client, session, clerk_key):
    session.add(User(clerk_user_id="user_s", status="suspended"))
    session.flush()

    response = client.get("/me", headers=auth_header(token(clerk_key, sub="user_s")))

    assert response.status_code == 403
    assert response.json() == {"detail": "Your account is suspended."}


def test_current_user_takes_the_role_from_the_database_not_the_token(client, clerk_key):
    """A token cannot make anyone staff, whatever claims it carries."""
    response = client.get("/staff", headers=auth_header(token(clerk_key, role="staff")))

    assert response.status_code == 403


# --- require_staff --------------------------------------------------------------------


def make_staff(s, clerk_user_id: str, **fields) -> User:
    user = store.get_or_create_user(s, clerk_user_id)
    s.execute(update(User).where(User.id == user.id).values(role="staff", **fields))
    s.expunge_all()
    return user


def test_require_staff_turns_away_a_normal_user(client, clerk_key):
    response = client.get("/staff", headers=auth_header(token(clerk_key)))

    assert response.status_code == 403
    assert response.json() == {"detail": "Staff only."}


def test_require_staff_lets_staff_in(client, session, clerk_key):
    staff = make_staff(session, "staff_a")

    response = client.get(
        "/staff", headers=auth_header(token(clerk_key, sub="staff_a"))
    )

    assert response.status_code == 200
    assert response.json() == {"id": staff.id}


def test_require_staff_turns_away_suspended_staff(client, session, clerk_key):
    make_staff(session, "staff_s", status="suspended")

    response = client.get(
        "/staff", headers=auth_header(token(clerk_key, sub="staff_s"))
    )

    assert response.status_code == 403
    assert response.json() == {"detail": "Your account is suspended."}


def test_require_staff_needs_a_token(client):
    assert client.get("/staff").status_code == 401


# --- visible_ticket -------------------------------------------------------------------


@pytest.fixture
def owned_ticket(session) -> Ticket:
    """A ticket of user_a's, with an internal staff note after the question."""
    owner = store.get_or_create_user(session, "user_a")
    ticket, _ = store.create_ticket(session, owner.id, "disk full", "help", "v4")
    staff = make_staff(session, "staff_a")
    session.add(
        Message(
            ticket_id=ticket.id,
            role="human",
            author_id=staff.id,
            body="internal note",
            is_internal=True,
        )
    )
    session.flush()
    session.expunge_all()
    return ticket


def test_visible_ticket_gives_the_owner_their_ticket(client, owned_ticket, clerk_key):
    response = client.get(
        f"/tickets/{owned_ticket.id}", headers=auth_header(token(clerk_key))
    )

    assert response.status_code == 200
    # the question only: the internal note is hidden from the asker
    assert response.json() == {"id": str(owned_ticket.id), "messages": 1}


def test_visible_ticket_lets_staff_open_any_ticket(client, owned_ticket, clerk_key):
    response = client.get(
        f"/tickets/{owned_ticket.id}",
        headers=auth_header(token(clerk_key, sub="staff_a")),
    )

    assert response.status_code == 200
    assert response.json()["messages"] == 2  # staff see the internal note too


def test_visible_ticket_hides_someone_elses_ticket_as_not_found(
    client, owned_ticket, clerk_key
):
    """Not yours and missing get the same answer, so ticket ids cannot be probed."""
    other_users = client.get(
        f"/tickets/{owned_ticket.id}",
        headers=auth_header(token(clerk_key, sub="user_b")),
    )
    missing = client.get(
        f"/tickets/{uuid.uuid4()}", headers=auth_header(token(clerk_key))
    )

    assert other_users.status_code == missing.status_code == 404
    assert other_users.json() == missing.json() == {"detail": "Ticket not found."}


def test_visible_ticket_rejects_an_id_that_is_not_a_uuid(client, clerk_key):
    response = client.get("/tickets/123", headers=auth_header(token(clerk_key)))

    assert response.status_code == 422


def test_visible_ticket_needs_a_token(client, owned_ticket):
    assert client.get(f"/tickets/{owned_ticket.id}").status_code == 401
