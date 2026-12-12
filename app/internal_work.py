"""What the work service reads from the accounts backend, server to server.

GET /internal/work/account-events is the ordered feed of account events ("linked",
"deleted"): the work service polls it from the last id it applied, so it moves work
profiles onto a linked account and cuts off a deleted one. It takes the shared key in
WORK_INTERNAL_KEY; with no key set it answers 503, so a missing setting is never open.
"""

import hmac
import os

from fastapi import APIRouter, Depends, Header, HTTPException, Query

from app.db import db

router = APIRouter(prefix="/internal/work", tags=["internal"], include_in_schema=False)


async def internal_key(authorization: str | None = Header(default=None)) -> None:
    expected = os.environ.get("WORK_INTERNAL_KEY", "")
    if not expected:
        raise HTTPException(503, "Not available")
    given = authorization[len("bearer ") :].strip() if authorization and authorization.lower().startswith("bearer ") else ""
    if not given or not hmac.compare_digest(given.encode(), expected.encode()):
        raise HTTPException(401, "Not authenticated")


@router.get("/account-events", dependencies=[Depends(internal_key)])
async def account_events(after: int = Query(0, ge=0), limit: int = Query(200, ge=1, le=500)):
    rows = await db.accountevent.find_many(where={"id": {"gt": after}}, order={"id": "asc"}, take=limit)
    return {
        "events": [
            {"id": e.id, "kind": e.kind, "userId": e.userId, "otherUserId": e.otherUserId, "createdAt": e.createdAt}
            for e in rows
        ],
        "next": rows[-1].id if rows else after,
    }
