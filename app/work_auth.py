"""Sign-in for work.vournal.app (vournal work, design 2026-12-12).

The same vournal accounts and the same routes as vournal life's (app/os/auth.py), in
cookies of their own: work_at, and work_rt sent only to /api/work-auth. Refresh tokens
issued here are for the "work" audience, so a work-only login never counts as using
the app or vournal life. POST /api/work-auth/token trades that session (or the app's
bearer token) for a short work token the work service checks with the public key.
"""

from fastapi import Depends

from app.os.auth import CookieNames, make_web_auth_router
from app.os.common.deps import cookie_user, csrf_check
from app.os.common.http import nest_router
from app.work_link import make_link_router
from app.work_tokens import create_work_token

WORK_COOKIES = CookieNames("work_at", "work_rt", "/api/work-auth")

work_user = cookie_user(WORK_COOKIES.access, accept_work=True)  # and the app's own (personal) token

auth_router = make_web_auth_router("/work-auth", WORK_COOKIES, "work", "work")


@auth_router.post("/token")
async def work_token(user=Depends(work_user)):
    token, expires_at = create_work_token(user)
    return {"token": token, "expiresAt": expires_at}


# Settings → Linked accounts: /api/work-auth/link/start and /link/verify (app/work_link.py)
auth_router.include_router(make_link_router(WORK_COOKIES, work_user))

router = nest_router("/api", dependencies=[Depends(csrf_check)])
router.include_router(auth_router)
