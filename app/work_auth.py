"""Sign-in for work.vournal.app (vournal work, design 2026-12-12).

The same vournal accounts and the same routes as vournal life's (app/os/auth.py), in
cookies of their own: work_at, and work_rt sent only to /api/work-auth. Refresh tokens
issued here are for the "work" audience, so a work-only login never counts as using
the app or vournal life. POST /api/work-auth/token trades that session (or the app's
bearer token) for a short work token the work service checks with the public key.
"""

from fastapi import Depends, Request

from app.auth import _BAD_CODE, _spend_code, begin_email_challenge
from app.db import db
from app.entitlements import confirm_email
from app.os.auth import CookieNames, make_web_auth_router, work_user_out
from app.os.common.deps import cookie_user, csrf_check
from app.os.common.http import nest_error, nest_router
from app.rate_limit import limiter, rate_limited
from app.schemas import ConfirmEmailRequest
from app.work_link import make_link_router
from app.work_tokens import create_work_token

WORK_COOKIES = CookieNames("work_at", "work_rt", "/api/work-auth")

work_user = cookie_user(WORK_COOKIES.access, accept_work=True)  # and the app's own (personal) token

auth_router = make_web_auth_router("/work-auth", WORK_COOKIES, "work", "work")


@auth_router.post("/token")
async def work_token(user=Depends(work_user)):
    token, expires_at = create_work_token(user)
    return {"token": token, "expiresAt": expires_at}


@auth_router.post("/email/send-code")
async def work_send_confirmation_code(user=Depends(work_user)):
    """Accounts from app builds before the code step sign in with no code and were never
    confirmed; work needs a confirmed email to create or join. The app's /auth/email/send-code
    for the work session, with the same limit (shared with it)."""
    if user.emailVerifiedAt is not None:
        return {"ok": True, "alreadyConfirmed": True}
    if rate_limited("confirm-email", user.id, 3, 3600):
        raise nest_error(429, "Too many codes. Please wait and try again.")
    await begin_email_challenge(user)
    return {"ok": True, "alreadyConfirmed": False}


@auth_router.post("/email/confirm")
@limiter.limit("20/15 minutes")  # its own slowapi name: not shared with the app's /auth/email/confirm
async def work_confirm_email_code(request: Request, body: ConfirmEmailRequest, user=Depends(work_user)):
    challenge = await _spend_code(
        user.id,
        lambda tx: tx.authchallenge.find_first(
            where={"userId": user.id, "purpose": "verify_email", "usedAt": None},
            order={"createdAt": "desc"},
        ),
        body.code.strip(),
    )
    if challenge is None:
        raise nest_error(400, _BAD_CODE)
    # Proven, but not a vournal life sign-in: no Plus free months, and personalUsedAt stays unset.
    return {"user": work_user_out(await confirm_email(db, user, start_free_months=False))}


# Settings → Linked accounts: /api/work-auth/link/start and /link/verify (app/work_link.py)
auth_router.include_router(make_link_router(WORK_COOKIES, work_user))

router = nest_router("/api", dependencies=[Depends(csrf_check)])
router.include_router(auth_router)
