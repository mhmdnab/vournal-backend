"""Linking a work login to another vournal account (design 2026-12-12, "Accounts and
work profiles": Settings → Linked accounts).

Signed in on work.vournal.app as A, the person signs in with B and types the code
emailed to A: a session alone (a shared computer, a stolen cookie) can't move A's
workspaces or close A, only the person with A's inbox can. The work service learns of
it from the "linked" account event and moves A's work profiles onto B. If A was only
ever a work login (made on work.vournal.app and never used in the app or vournal life),
it is closed: nothing personal is in it.
"""

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app import oauth, security
from app.auth import _BAD_CODE, _issue_tokens, _spend_code, begin_email_challenge, delete_account, revoke_refresh_token
from app.db import db
from app.os.auth import CookieNames, VerifyBody, _challenge, set_session_cookies
from app.os.common.http import nest_error, nest_router
from app.rate_limit import limiter, rate_limited

LINK_PURPOSE = "work_link"
SELF_LINK = "That's the account you're signed in with."
BAD_SIGN_IN = "Invalid email or password"  # the login's own answer
UNCONFIRMED = "Finish signing up with that account first."


def is_work_only(user) -> bool:
    """A login made on work.vournal.app that never signed in to the app or vournal life."""
    return user.signupSource == "work" and user.personalUsedAt is None


def link_note(user, other) -> str:
    """What the code emailed to A does, said plainly before anyone types it."""
    closes = " and closes this work login" if is_work_only(user) else ""
    return (
        f"Entering this code moves this work login’s workspaces to the vournal account {other.email}{closes}. "
        "If you didn’t just ask for that on work.vournal.app, don’t enter it and change your password."
    )


class LinkStartBody(BaseModel):
    """B's sign-in: an email and password, or a provider's id token."""

    model_config = ConfigDict(extra="forbid")
    email: str | None = Field(default=None, min_length=1, max_length=320)
    password: str | None = Field(default=None, min_length=1, max_length=128)
    provider: Literal["apple", "google"] | None = None
    idToken: str | None = Field(default=None, min_length=1, max_length=8192)
    nonce: str | None = Field(default=None, min_length=1, max_length=256)

    @model_validator(mode="after")
    def one_way_in(self):
        password = [self.email, self.password]
        provider = [self.provider, self.idToken, self.nonce]
        given = lambda fields: all(value is not None for value in fields)  # noqa: E731
        absent = lambda fields: all(value is None for value in fields)  # noqa: E731
        if not ((given(password) and absent(provider)) or (given(provider) and absent(password))):
            raise ValueError("Send an email and password, or a provider, idToken and nonce")
        return self


async def _account_signed_in(body: LinkStartBody):
    """The account B's sign-in proves, checked as the login checks it: one 401 whatever
    was wrong."""
    if body.provider is None:
        email = body.email.strip().lower()
        if rate_limited("login", email, 5, 15 * 60):  # the login's own per-email limit
            raise nest_error(429, "Too many attempts. Please wait and try again.")
        other = await db.user.find_unique(where={"email": email})
        if other is None or not security.verify_password(body.password, other.passwordHash):
            raise nest_error(401, BAD_SIGN_IN)
        if other.emailConfirmRequired and other.emailVerifiedAt is None:
            # The login asks such an account for its code before any session; linking can't skip it.
            raise nest_error(403, UNCONFIRMED)
        return other
    if not oauth._audiences(body.provider):
        raise nest_error(503, "This sign-in option isn't available yet.")
    try:
        other, _ = await oauth.identity_user(body.provider, body.idToken, body.nonce)
    except HTTPException as exc:
        if exc.status_code == 401:
            raise nest_error(401, BAD_SIGN_IN)
        raise
    if other is None:  # a sign-in no account has: linking never makes or links one
        raise nest_error(401, BAD_SIGN_IN)
    return other


def make_link_router(cookies: CookieNames, current_user) -> APIRouter:
    """/link/start and /link/verify, for a router whose session lives in `cookies`."""
    router = nest_router("/link")

    @router.post("/start")
    @limiter.limit("10/15 minutes")  # per IP; each one checks a password and may send a code
    async def work_link_start(request: Request, body: LinkStartBody, user=Depends(current_user)):
        other = await _account_signed_in(body)
        if other.id == user.id:
            raise nest_error(400, SELF_LINK)
        # The code goes to A, the login being linked from: B is proven by its sign-in.
        return _challenge(
            await begin_email_challenge(user, LINK_PURPOSE, subject=other.id, note=link_note(user, other))
        )

    @router.post("/verify")
    @limiter.limit("20/15 minutes")
    async def work_link_verify(
        request: Request, body: VerifyBody, response: Response, user=Depends(current_user)
    ):
        token_hash = security.hash_refresh_token(body.challengeToken)

        def mine(client):
            # Only the login it was sent to: another one's try neither spends nor counts.
            return client.authchallenge.find_first(
                where={"tokenHash": token_hash, "purpose": LINK_PURPOSE, "userId": user.id}
            )

        # Under the lock on A's row, so two links from A can't both go through.
        challenge = await _spend_code(user.id, mine, body.code)
        other = None if challenge is None else await db.user.find_unique(where={"id": challenge.pendingSubject})
        if other is None or other.id == user.id:
            raise nest_error(400, _BAD_CODE)

        await db.accountevent.create(data={"kind": "linked", "userId": user.id, "otherUserId": other.id})
        raw = request.cookies.get(cookies.refresh)
        if raw:
            await revoke_refresh_token(raw)  # this browser's session moves to B
        current = await db.user.find_unique(where={"id": user.id})
        closed = current is not None and is_work_only(current)
        if closed:
            await delete_account(current)  # records "deleted", after "linked"
        tokens = await _issue_tokens(other.id, other.sessionGeneration, "work")
        set_session_cookies(response, tokens, cookies)
        return {"linkedTo": other.email, "closedOld": closed}

    return router
