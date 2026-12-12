"""Subscription entitlements — the single source of truth for what a user is
entitled to RIGHT NOW (Step 14a).

Nothing reads `User.plan` directly. Everything goes through `effective_plan()`,
which returns the granted plan ONLY while the entitlement is live (no expiry, or
a future expiry) and otherwise falls back to `free`. That fail-safe is the whole
point: whatever grants a plan later (Paddle in Step 14b, or the dev tool) can't
leave access stuck-granted — it lapses to `free` the moment the entitlement
expires, rather than sticking forever.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone

# The tiers. Keep in lockstep with the Prisma `Plan` enum.
#   free — $0, the default for everyone
#   plus — ~$4/mo: the single paid plan (longer recordings, higher caps, and the
#          premium AI features when they land)
FREE = "free"
PLUS = "plus"
PLANS = (FREE, PLUS)

# The paid tier (lifts the free caps).
PAID_PLANS = (PLUS,)


def _plan_str(value) -> str:
    """Coerce a Prisma `Plan` enum member (a StrEnum) or a raw string to a plain
    lowercase plan string. Unknown/None → free."""
    if value is None:
        return FREE
    return str(getattr(value, "value", value))


def effective_plan(user) -> str:
    """The user's entitlement right now — the ONLY function that decides access.

    Returns the stored plan while it's live (`planExpiresAt` is null, i.e. no
    expiry, or is in the future); otherwise `free`. Fail-safe by design: access
    lapses to `free` when the entitlement expires instead of staying granted.
    """
    plan = _plan_str(getattr(user, "plan", None))
    if plan not in PAID_PLANS:
        return FREE  # free, or any unexpected value → free

    expires = getattr(user, "planExpiresAt", None)
    if expires is None:
        return plan  # granted without an expiry (e.g. a lifetime/manual grant)

    # Compare in aware UTC (DB datetimes may come back naive).
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    return plan if expires > datetime.now(timezone.utc) else FREE


def is_paid(user) -> bool:
    """True if the user's live entitlement is any paid tier."""
    return effective_plan(user) in PAID_PLANS


def plan_details(user) -> dict:
    """What the Plus pages show: which grant they're on, until when, the free months'
    end, and (for a web subscription) where to manage it. Empty while on free."""
    live = is_paid(user)
    source = user.planSource if live else None
    manage = os.environ.get("PADDLE_MANAGE_URL", "").strip() or None
    return {
        "planSource": source,
        "planExpiresAt": user.planExpiresAt if live else None,
        "trialEndsAt": getattr(user, "trialEndsAt", None),
        "paddleManageUrl": manage if source == "paddle" else None,
    }


# ---- Writes (build 5 billing) -------------------------------------------------
# The ONLY code that writes plan / planExpiresAt. Apple purchases, App Store Server
# Notifications and Paddle webhooks all come through here, so two sources can't
# fight: the later expiry always wins, and a source can only end its own grant.

SOURCES = ("apple", "paddle", "manual", "trial")
# Paid sources: a purchase always takes over from the free months (spec 2026-11-09).
_PAID_SOURCES = ("apple", "paddle")


def _aware(value: datetime | None) -> datetime | None:
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


async def grant_plus(
    db,
    user_id: str,
    expires_at: datetime,
    source: str,
    external_id: str | None,
    purchased_at: datetime | None = None,
) -> None:
    """Grant Plus until `expires_at` — unless a live grant already runs longer.

    A lifetime grant (paid, no expiry) is never shortened. An Apple purchase made
    before the user's last refund/revocation is ignored, so a stale signed
    transaction (replayed by the device, or retried late by Apple) can't undo a
    refund. Apple reuses one original transaction id per Apple ID, so it moves to
    the account that bought most recently.
    """
    if source not in SOURCES:
        raise ValueError(f"Unknown entitlement source: {source}")
    user = await db.user.find_unique(where={"id": user_id})
    if user is None:
        return
    revoked = _aware(getattr(user, "appleRevokedAt", None))
    if source == "apple" and revoked and purchased_at and _aware(purchased_at) <= revoked:
        return
    expires_at = _aware(expires_at)
    lifetime = is_paid(user) and user.planExpiresAt is None
    current = _aware(user.planExpiresAt) if is_paid(user) else None
    # A purchase replaces the free months even when it ends sooner: billing starts the
    # day they subscribe, and planSource must say what they're on.
    # (Only a live one: an old transaction replayed after it ended changes nothing.)
    replaces_trial = (
        user.planSource == "trial" and source in _PAID_SOURCES and expires_at > datetime.now(timezone.utc)
    )
    governs = not lifetime and (current is None or expires_at > current or replaces_trial)
    data: dict = {}
    if governs:
        data.update(plan=PLUS, planExpiresAt=expires_at, planSource=source)
    if external_id and source == "apple":
        await db.user.update_many(
            where={"appleOriginalTransactionId": external_id, "id": {"not": user_id}},
            data={"appleOriginalTransactionId": None},
        )
        data["appleOriginalTransactionId"] = external_id
    if external_id and source == "paddle" and (governs or not user.paddleSubscriptionId):
        data["paddleSubscriptionId"] = external_id
    if data:
        await db.user.update(where={"id": user_id}, data=data)


async def revoke_plus(
    db,
    user_id: str,
    source: str,
    external_id: str | None = None,
    refunded: bool = False,
) -> None:
    """End `source`'s grant now (refund, revoke, expiry, cancellation).

    Only the subscription named by `external_id` is ended: a cancelled duplicate
    or an old subscription leaves the current one alone, and a grant from another
    source that set the current expiry is left alone. `refunded` records the
    moment, so older Apple purchases can't grant Plus again.
    """
    user = await db.user.find_unique(where={"id": user_id})
    if user is None:
        return
    now = datetime.now(timezone.utc)
    if refunded and source == "apple":
        await db.user.update(where={"id": user_id}, data={"appleRevokedAt": now})
    stored = {
        "apple": user.appleOriginalTransactionId,
        "paddle": user.paddleSubscriptionId,
    }.get(source)
    if external_id and stored and external_id != stored:
        return
    if user.planSource != source or user.planExpiresAt is None:
        return
    await db.user.update(where={"id": user_id}, data={"planExpiresAt": now})


async def account_token_for(db, user_id: str) -> str:
    """The user's App Store appAccountToken (a UUID4), created once."""
    import uuid

    user = await db.user.find_unique(where={"id": user_id})
    if user.appAccountToken:
        return user.appAccountToken
    # Only set it if still unset, so two first calls can't overwrite a token a
    # purchase already carries; then read back whichever won.
    await db.user.update_many(
        where={"id": user_id, "appAccountToken": None},
        data={"appAccountToken": str(uuid.uuid4())},
    )
    return (await db.user.find_unique(where={"id": user_id})).appAccountToken


async def apply_pending_grants(db, user) -> None:
    """Grant any web purchase made with this email before the account existed."""
    now = datetime.now(timezone.utc)
    pending = await db.pendinggrant.find_many(
        where={"email": user.email.lower(), "appliedAt": None, "expiresAt": {"gt": now}}
    )
    for grant in pending:
        await grant_plus(db, user.id, grant.expiresAt, grant.source, grant.externalId)
        await db.pendinggrant.update(where={"id": grant.id}, data={"appliedAt": now})


# ---- The free months (spec 2026-11-09-web-signup-paddle-trial) ---------------
# Every account created after PLUS_TRIAL_FROM gets a free month of Plus (TRIAL_DAYS) once its email
# is confirmed. Once per person: the email (Gmail dots and +tags ignored) and each
# linked sign-in identity are kept as keyed hashes in TrialClaim, which outlives the
# account. Unset PLUS_TRIAL_FROM means no trials at all.

TRIAL_DAYS = 30  # one free month (owner, 2026-11-10; was 60)
_GMAIL = ("gmail.com", "googlemail.com")


def normalise_email(email: str) -> str:
    """Lowercase; for Gmail, without dots and +tags (they reach the same inbox)."""
    local, _, domain = email.strip().lower().partition("@")
    if domain in _GMAIL:
        local = local.split("+", 1)[0].replace(".", "")
    return f"{local}@{domain}"


def _trial_from() -> datetime | None:
    raw = os.environ.get("PLUS_TRIAL_FROM", "").strip()
    if not raw:
        return None
    try:
        return _aware(datetime.fromisoformat(raw.replace("Z", "+00:00")))
    except ValueError:
        return None


def trial_days_offered() -> int | None:
    """TRIAL_DAYS while the free months are switched on, else None (for sign-up copy)."""
    return TRIAL_DAYS if _trial_from() is not None else None


async def trial_claims(db, user) -> list[tuple[str, str]]:
    """(kind, hash) for the account's email and every linked sign-in identity."""
    from app.mfa import digest

    claims = [("email", digest(normalise_email(user.email), "trial-claim"))]
    for identity in await db.externalidentity.find_many(where={"userId": user.id}):
        claims.append(("provider", digest(f"{identity.issuer}|{identity.subject}", "trial-claim")))
    return claims


async def start_trial(db, user) -> bool:
    """Start the free months if this person can have them; True when they started.

    Nothing happens while trials are off, for accounts from before they were switched
    on, for anyone who had them (on this account or a deleted one), or for an account
    already on Plus (a lifetime grant or a purchase isn't overwritten, and the free
    months aren't spent on it)."""
    from prisma.errors import UniqueViolationError

    since = _trial_from()
    if since is None or user.trialEndsAt is not None or is_paid(user):
        return False
    if _aware(user.createdAt) < since:
        return False
    claims = await trial_claims(db, user)
    if await db.trialclaim.count(where={"hash": {"in": [h for _, h in claims]}}):
        return False
    ends = datetime.now(timezone.utc) + timedelta(days=TRIAL_DAYS)
    try:
        async with db.tx() as tx:
            started = await tx.user.update_many(
                where={"id": user.id, "trialEndsAt": None}, data={"trialEndsAt": ends}
            )
            if not started:
                return False
            for kind, hashed in claims:
                await tx.trialclaim.create(data={"kind": kind, "hash": hashed})
            await grant_plus(tx, user.id, ends, "trial", None)
    except UniqueViolationError:
        return False  # claimed at the same moment by another account of theirs
    return True


async def confirm_email(db, user, *, start_free_months: bool = True):
    """This address is proven theirs: mark it, and give them what was bought with it,
    or else the free months. The only place pending grants apply, so claiming an email
    can't claim a purchase. A work sign-in passes start_free_months=False: the free
    months are vournal Plus's, and a work login must not spend the one claim."""
    if user.emailVerifiedAt is None:
        user = await db.user.update(
            where={"id": user.id}, data={"emailVerifiedAt": datetime.now(timezone.utc)}
        )
    await apply_pending_grants(db, user)
    if start_free_months:
        await start_trial(db, await db.user.find_unique(where={"id": user.id}))
    return await db.user.find_unique(where={"id": user.id})
