"""FastAPI application entrypoint.

Routes for entries, todos, and (Phase 4) insights, on top of the Prisma client
lifecycle and a health check.
"""

import asyncio
import logging
import os
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, List, Literal, Optional

from dotenv import load_dotenv
from prisma import Json
from fastapi import (
    BackgroundTasks,
    Depends,
    FastAPI,
    File,
    Form,
    HTTPException,
    UploadFile,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded
from slowapi.middleware import SlowAPIMiddleware

from app import db as database
from app.auth import get_current_user, router as auth_router
from app.billing_apple import router as billing_apple_router
from app.billing_paddle import router as billing_paddle_router
from app.oauth import config_problems as oauth_config_problems, router as oauth_router
from app.entities import (
    ambiguous_norm_sets,
    known_names,
    link_person,
    link_place,
    link_topic,
)
from app.threads import router as threads_router
from app.extraction import extract
from app.extraction_merged import extract_merged
from app.quota import (
    release_entry_quota,
    check_global_daily_cap,
    reject_if_recording_too_long,
    reserve_entry_quota,
)
from app.os import include_os_routers
from app.review_routes import entry_out, router as review_router
from app.ask_routes import router as ask_router
from app.push_devices import router as push_devices_router
from app.nudge_routes import router as nudge_router
from app.review import IN_JOURNAL
from app.os.common.http import EmptyJsonBody, TrailingSlash, install_nest_errors
from app.rate_limit import limiter
from app.work_auth import router as work_auth_router
from app.internal_work import router as internal_work_router
from app.storage import (
    create_signed_url,
    delete_audio,
    resolve_audio_path,
    save_audio,
)
from app.transcription import MAX_BYTES, SUPPORTED_FORMATS, looks_like_audio, transcribe
from app import todo_rules
from app.todo_rules import _compose_start_at, _parse_due, _user_tz  # shared with the web's app-todos
from app.schemas import (
    CreateEntryRequest,
    EntityChip,
    EntryOut,
    InsightsOut,
    Mood,
    MoodTrendPoint,
    NameCount,
    TodoListItem,
    TodoOut,
    UpdateTodoRequest,
    TaskDetailsRequest,
)
from app.task_intelligence import (
    first_occurrence_day,
    known_place_spelling,
    metadata_out,
    normalize_metadata,
    verified_day,
)

# Load environment variables from a local .env file if present.
load_dotenv()

log = logging.getLogger("vournal")

db = database.db

# What to include when loading an Entry so we can assemble the full response.
_ENTRY_INCLUDE = {
    "todos": True,
    "topics": {"include": {"topic": True}},
    "people": {"include": {"person": True}},
    "places": {"include": {"place": True}},
}


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Connect the Prisma client on startup, disconnect on shutdown."""
    for problem in oauth_config_problems():
        log.error("Sign in with Apple setup: %s", problem)
    await database.connect()
    # Reap orphaned jobs: extraction runs in in-process BackgroundTasks, which do
    # NOT survive a restart/deploy. Any entry still PENDING/PROCESSING at boot
    # belongs to a dead process — fail it so the user can retry, instead of it
    # hanging forever. (A real queue is the proper fix; this is the safety net.)
    try:
        reaped = await db.entry.update_many(
            where={"status": {"in": ["PENDING", "PROCESSING"]}},
            data={
                "status": "FAILED",
                "error": "Processing was interrupted (the server restarted). Please try again.",
                "processedAt": _now(),
            },
        )
        if reaped:
            log.warning(
                "Reaped %d orphaned PENDING/PROCESSING entries on boot.", reaped
            )
    except Exception:  # noqa: BLE001 — never block startup on the reaper
        log.exception("Orphan reaper failed on boot")
    # vournal OS: load market rates in the background; startup never waits for the network
    from app.os import jobs, market_rates

    warm_up = asyncio.ensure_future(market_rates.warm_up())
    scheduled = jobs.start()  # vournal OS scheduled jobs (VOURNAL_OS_JOBS=0 switches them off)
    try:
        yield
    finally:
        warm_up.cancel()  # still waiting on the network at shutdown: drop it
        if scheduled:
            scheduled.cancel()
        await database.disconnect()


# API reference is OFF by default (don't expose the schema in prod). Enable in dev
# with ENABLE_DOCS=1.
_DOCS_ON = (os.environ.get("ENABLE_DOCS", "") or "").strip().lower() in {
    "1",
    "true",
    "yes",
}
app = FastAPI(
    title="Vournal Backend",
    lifespan=lifespan,
    docs_url="/docs" if _DOCS_ON else None,
    redoc_url="/redoc" if _DOCS_ON else None,
    openapi_url="/openapi.json" if _DOCS_ON else None,
)


# Cap request bodies. 30 MB covers a 25 MB audio upload plus multipart overhead;
# JSON routes are tiny, so this mainly bounds a hostile oversized body early.
_MAX_REQUEST_BYTES = 30 * 1024 * 1024


@app.middleware("http")
async def _limit_body_size(request, call_next):
    content_length = request.headers.get("content-length")
    if content_length is not None:
        try:
            if int(content_length) > _MAX_REQUEST_BYTES:
                if request.url.path.startswith("/api/"):  # vournal OS: NestJS's answer (multer)
                    return JSONResponse(
                        status_code=413,
                        content={"statusCode": 413, "message": "File too large", "error": "Payload Too Large"},
                    )
                return JSONResponse(
                    status_code=413, content={"detail": "Request body too large."}
                )
        except ValueError:
            pass
    return await call_next(request)


@app.middleware("http")
async def _security_headers(request, call_next):
    """Baseline hardening headers on every API response."""
    resp = await call_next(request)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault(
        "Strict-Transport-Security", "max-age=63072000; includeSubDomains"
    )
    return resp


# Rate limiting (Step 11): per-IP, in-memory. The default ceiling applies to every
# route via the middleware; auth routes add tighter per-route limits.
app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)
app.add_middleware(SlowAPIMiddleware)

# The web frontend runs on a different origin, so the browser needs CORS. Origins
# come from CORS_ORIGINS (comma-separated) so the deployed web domain is set at
# deploy time without a code change; falls back to the dev localhost origins.
_CORS_ORIGINS = [
    o.strip() for o in os.environ.get("CORS_ORIGINS", "").split(",") if o.strip()
] or ["http://localhost:3000", "http://127.0.0.1:3000"]
app.add_middleware(
    CORSMiddleware,
    allow_origins=_CORS_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],  # includes Authorization, which the bearer token needs
)

# /auth/register, /login, /refresh, /logout, /me
app.include_router(auth_router)
app.include_router(oauth_router)
app.include_router(threads_router)
app.include_router(review_router)  # before /entries/{entry_id}: it owns /entries/actions/recent
app.include_router(ask_router)  # Ask vournal (design 2026-11-17)
app.include_router(push_devices_router)  # notifications that nudge (design 2026-11-18)
app.include_router(nudge_router)
app.include_router(billing_apple_router)
app.include_router(billing_paddle_router)

# vournal OS (the web dashboard): everything under /api, answering in NestJS's
# shape there only. Root routes above keep FastAPI's handlers.
install_nest_errors(app)
app.add_middleware(EmptyJsonBody)  # /api writes only: a missing body is {}, as in Express
app.add_middleware(TrailingSlash)  # /api only: "/api/tasks/" is "/api/tasks", as in Express
app.include_router(include_os_routers())
app.include_router(work_auth_router)  # work.vournal.app's sign-in, /api/work-auth (9u)
app.include_router(internal_work_router)  # the work service reads account events here


@app.get("/health")
async def health():
    return {"ok": True}


# ---- Helpers -----------------------------------------------------------------


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _load_entry(entry_id: str):
    """Load one entry with all relations needed to assemble the response."""
    return await db.entry.find_unique(where={"id": entry_id}, include=_ENTRY_INCLUDE)


async def _owned_entry_or_404(entry_id: str, user_id: str):
    """Load an entry only if it belongs to this user; else 404.

    404 (not 403) on purpose: a user must not be able to tell whether someone
    else's entry id exists.
    """
    entry = await _load_entry(entry_id)
    if entry is None or entry.userId != user_id:
        raise HTTPException(status_code=404, detail="Entry not found")
    return entry


def _chips(links, attr: str, kind: str, ambiguous: set[str]) -> list[EntityChip]:
    """Turn included join rows into tappable chips. A chip is ambiguous when its
    entity's normalized name is shared by 2+ entities of the kind (`ambiguous`)."""
    out: list[EntityChip] = []
    for link in links or []:
        ent = getattr(link, attr, None)
        if ent is None:
            continue
        out.append(
            EntityChip(
                id=ent.id,
                kind=kind,
                name=ent.name,
                ambiguous=ent.normalizedName in ambiguous,
            )
        )
    return out


def _to_entry_out(entry: Any, ambiguous: dict[str, set[str]] | None = None) -> EntryOut:
    """Assemble an EntryOut from a Prisma entry (with relations included).

    `ambiguous` (from entities.ambiguous_norm_sets) marks chips whose surface form
    is shared by 2+ entities; pass it on the endpoints that render chips (detail,
    create) and omit it where they aren't shown (the timeline list)."""
    amb = ambiguous or {}
    todos = [
        TodoOut(
            id=t.id,
            text=t.text,
            dueDate=t.dueDate,
            startAt=t.startAt,
            done=t.done,
            **metadata_out(t),
        )
        for t in (entry.todos or [])
    ]
    return EntryOut(
        id=entry.id,
        userId=entry.userId,
        source=entry.source,
        status=entry.status,
        summary=entry.summary,
        mood=Mood(
            score=entry.moodScore if entry.moodScore is not None else 3,
            label=entry.moodLabel,
            emotions=entry.emotions or [],
        ),
        todos=todos,
        topics=_chips(entry.topics, "topic", "topics", amb.get("topics", set())),
        people=_chips(entry.people, "person", "people", amb.get("people", set())),
        places=_chips(entry.places, "place", "places", amb.get("places", set())),
        audioUrl=entry.audioUrl,
        durationSec=entry.durationSec,
        rawTranscript=entry.rawTranscript,
        processedAt=entry.processedAt,
        error=entry.error,
        createdAt=entry.createdAt,
        reviewState=entry.reviewState,
        inJournal=entry.inJournal,
    )


# ---- Shared processing pipeline ----------------------------------------------


async def process_transcript(
    entry_id: str, transcript: str, use_merged: bool = False, review: bool = False, ask: bool = False
) -> None:
    """Run extraction on a transcript and persist the results onto an entry.

    Shared by the text endpoint (synchronous) and the audio background task.
    Sets the entry to DONE on success, or FAILED + stored error on any failure,
    so an entry is never left stuck mid-processing. Idempotent enough for our
    needs: it's called once per entry. DONE is written last, once everything the
    entry shows exists, so a poller never sees DONE with its to-dos still missing.

    `use_merged` selects the extraction path (Step 10):
      - False (text): plain extraction on Haiku. Typed words have no speech-to-text
        errors, so there's nothing to repair — keep it cheap.
      - True (audio): the MERGED path — one Sonnet call that silently corrects
        dialect mistranscriptions (جدّد->جدة) AND extracts, replacing the old
        two-call repair->extract. rawTranscript is still stored exactly as heard;
        the correction happens only inside extraction.

    `review` (the app's review card, design 2026-11-06): nothing is created yet. What
    extraction found is kept as the entry's proposal until the user saves it, and a Plus
    entry's AI actions are proposed alongside (app.entry_actions).
    """
    entry = await db.entry.find_unique(where={"id": entry_id})
    if entry is None:
        return
    user_id = entry.userId

    # Resolve times against the user's own clock: extraction gets their local
    # "now" (so "tonight"/"in an hour" are right), and the spoken clock time is
    # composed into a UTC instant in their timezone below.
    user = await db.user.find_unique(where={"id": user_id})
    tz = _user_tz(user.timezone if user else None)

    # Feed the user's existing people/topics to the model (Step 17, Layer 2) so it
    # reuses an existing record for the same person/theme — including across scripts
    # (بلال -> Bilal) — instead of minting a near-duplicate.
    known = await known_names(db, user_id)
    if review and user is not None:
        # What's already on their list (open tasks, nearby events), when the AI actions step can
        # change it: a to-do they finish, move or only mention again is that item, not a new one.
        from app import entry_actions

        try:
            known["onList"] = await entry_actions.on_their_list(user)
        except Exception:  # noqa: BLE001 — extraction runs without it
            log.exception("Reading the list failed for entry %s", entry_id)

    extract_fn = extract_merged if use_merged else extract
    now = datetime.now(tz)
    try:
        result, usage = await extract_fn(transcript, now=now, known=known)
    except (
        Exception
    ) as exc:  # noqa: BLE001 — record any failure, never crash the caller
        log.warning("Extraction failed for entry %s: %r", entry_id, exc)
        await db.entry.update(
            where={"id": entry_id},
            data={
                "status": "FAILED",
                # A plain sentence for the app; the technical detail goes to the log.
                "error": getattr(exc, "user_message", "vournal couldn’t organise this entry. Please try again."),
                "processedAt": _now(),
            },
        )
        return

    # Store the extracted summary/mood on the entry, plus the LLM tokens it cost.
    await db.entry.update(
        where={"id": entry_id},
        data={
            "summary": result["summary"],
            "moodScore": result["mood"]["score"],
            "moodLabel": result["mood"]["label"],
            "emotions": result["mood"]["emotions"],
            "llmInTokens": usage["inTokens"] if usage else None,
            "llmOutTokens": usage["outTokens"] if usage else None,
        },
    )

    if review:
        proposal = {
            "result": result,
            "now": now.isoformat(),
            "useMerged": use_merged,
            "journalSuggested": result.get("journalSuggested", True) is not False,
        }
        if ask:
            proposal["askable"] = True  # the app can hand a question to the chat
        await db.entry.update(
            where={"id": entry_id},
            data={"proposal": Json(proposal), "reviewState": "needs_review"},
        )
        from app import entry_actions

        if hasattr(entry_actions, "after_extraction"):
            try:
                await entry_actions.after_extraction(entry_id)
            except Exception:  # noqa: BLE001 — the entry and its to-dos still reach the card
                log.exception("AI actions step failed for entry %s", entry_id)
    else:
        try:
            await apply_extraction(entry_id, result, transcript, use_merged=use_merged, now=now)
        except Exception:  # noqa: BLE001 — what was made stays; the entry is never left processing
            log.exception("Saving extracted items failed for entry %s", entry_id)

    await db.entry.update(
        where={"id": entry_id}, data={"status": "DONE", "processedAt": _now()}
    )


async def apply_extraction(
    entry_id: str,
    result: dict,
    transcript: str,
    *,
    use_merged: bool,
    now: datetime,
    keep: dict | None = None,
) -> dict[int, str]:
    """Create an entry's to-dos and its topic/person/place links from extraction.

    `keep` (the review card's Save) limits it to what the user kept:
    {"todos": {index: edited text or None}, "people": {index...}, "topics": ..., "places": ...};
    None keeps everything. Returns {person index: person id} for the people it linked.
    """
    entry = await db.entry.find_unique(where={"id": entry_id})
    user_id = entry.userId
    tz = now.tzinfo or timezone.utc
    known = await known_names(db, user_id) if use_merged else {}

    def kept(kind: str, index: int) -> bool:
        return keep is None or index in keep.get(kind, ())

    # Persist todos. startAt is composed from dueDate + a spoken time (if any);
    # untimed todos keep startAt = null.
    for index, todo in enumerate(result["todos"]):
        if not kept("todos", index):
            continue
        edited = keep["todos"].get(index) if keep is not None else None
        if isinstance(edited, str) and edited.strip():
            todo = {**todo, "text": edited.strip()}
        due, time = verified_day(todo, transcript, now.date())
        try:
            meta = normalize_metadata(todo, transcript, tz)
        except Exception:  # noqa: BLE001 — one odd to-do must not lose the rest
            log.exception("Task metadata fell back to defaults for entry %s", entry_id)
            meta = normalize_metadata({"text": todo["text"]}, transcript, tz)
        if use_merged:  # only speech gets a name wrong
            meta["location"] = known_place_spelling(meta["location"], known.get("places"))
        if not due:  # "every day", "every Monday and Thursday": the repeat says when
            first = first_occurrence_day(
                meta["recurrence"], meta["recurrenceWeekdays"], now.date()
            )
            due = first.isoformat() if first else None
        await db.todo.create(
            data={
                "entryId": entry_id,
                "userId": user_id,
                "text": todo["text"],
                "dueDate": _parse_due(due),
                "startAt": _compose_start_at(due, time, tz),
                **meta,
            }
        )

    # Upsert topics/people by their NORMALIZED key (Step 17, Layer 1) and link them
    # to this entry. Normalization folds case/whitespace/Arabic variants so the same
    # surface form can't fragment into two rows.
    for index, name in enumerate(result["topics"]):
        if kept("topics", index):
            await link_topic(db, user_id, entry_id, name)

    people: dict[int, str] = {}
    for index, name in enumerate(result["people"]):
        if kept("people", index):
            person_id = await link_person(db, user_id, entry_id, name)
            if person_id:
                people[index] = person_id

    for index, name in enumerate(result.get("places", [])):
        if kept("places", index):
            await link_place(db, user_id, entry_id, name)
    return people


async def process_audio_entry(entry_id: str, review: bool = False, ask: bool = False) -> None:
    """Background task: transcribe a saved audio file, then run the pipeline.

    PENDING -> PROCESSING -> transcribe -> save transcript -> process_transcript
    -> DONE (or FAILED + error). A failed transcription never leaves the entry
    stuck in PROCESSING.

    NOTE: this runs via FastAPI BackgroundTasks (in-process). For production this
    is where a real queue/worker (Celery/RQ/Arq + a separate worker process)
    would pick up the job instead.
    """
    entry = await db.entry.find_unique(where={"id": entry_id})
    if entry is None:
        return
    if not entry.audioUrl:
        await db.entry.update(
            where={"id": entry_id},
            data={"status": "FAILED", "error": "no audio file", "processedAt": _now()},
        )
        return

    await db.entry.update(where={"id": entry_id}, data={"status": "PROCESSING"})

    # Download the object to a temp file (transcribe() opens a file), then always
    # clean it up — cloud storage is the source of truth, the temp is scratch.
    try:
        audio_path = await resolve_audio_path(entry.audioUrl)
        try:
            result = await transcribe(audio_path)
        finally:
            try:
                os.remove(audio_path)
            except OSError:
                pass
    except Exception as exc:  # noqa: BLE001
        await db.entry.update(
            where={"id": entry_id},
            data={
                "status": "FAILED",
                "error": f"transcription failed: {exc}",
                "processedAt": _now(),
            },
        )
        return

    transcript = result["text"]
    update: dict[str, Any] = {"rawTranscript": transcript}
    # Fill duration from the transcription if the client didn't provide it.
    if entry.durationSec is None and result.get("durationSec"):
        update["durationSec"] = int(round(result["durationSec"]))
    # Record the audio seconds actually sent to STT (unit-economics, Step 11).
    if result.get("durationSec") is not None:
        update["sttSeconds"] = float(result["durationSec"])
    await db.entry.update(where={"id": entry_id}, data=update)

    # Silence: there's nothing to organise, and a blank entry isn't an entry. The row
    # stays so the waiting screen can read why, but it costs nothing and isn't listed.
    if not transcript.strip():
        await delete_audio(entry.audioUrl)
        await db.entry.update(
            where={"id": entry_id},
            data={
                "status": "FAILED",
                "error": "We didn’t catch any words. Try recording again.",
                "audioUrl": None,
                "processedAt": _now(),
            },
        )
        await release_entry_quota(db, entry.userId)
        return

    # Audio takes the MERGED path (Step 10): extraction itself silently corrects
    # dialect mistranscriptions (e.g. Melia hears جدّد "renew" as جدة "Jeddah")
    # and extracts in one call — replacing the old two-call repair->extract. The
    # stored rawTranscript above is untouched: the record stays exactly as heard,
    # and only the derived structure benefits from the correction.
    await process_transcript(entry_id, transcript, use_merged=True, review=review, ask=ask)


# ---- Entries -----------------------------------------------------------------


@app.post("/entries", response_model=EntryOut)
async def create_entry(body: CreateEntryRequest, background: BackgroundTasks, current=Depends(get_current_user)):
    # Meter against the monthly limit (text entries cost an extraction call too).
    await reserve_entry_quota(db, current)
    # Owner is the authenticated user — never client-supplied.
    entry = await db.entry.create(
        data={
            "userId": current.id,
            "rawTranscript": body.transcript,
            "source": body.source or "TEXT",
            "audioUrl": body.audioUrl,
            "durationSec": body.durationSec,
            "status": "PROCESSING",
        }
    )

    # NOTE: the text path runs extraction synchronously for easy testing. The
    # audio path (POST /entries/audio) runs it in the background instead, and so does
    # a review-mode entry: a Plus entry's AI actions step can take a while, so the app
    # polls for it as it does for a recording.
    if body.review:
        background.add_task(process_transcript, entry.id, body.transcript, review=True, ask=body.ask)
    else:
        await process_transcript(entry.id, body.transcript)

    return await entry_out(entry.id, current.id)


@app.post("/entries/audio", response_model=EntryOut)
async def create_audio_entry(
    background: BackgroundTasks,
    file: UploadFile = File(...),
    durationSec: Optional[float] = Form(None),
    review: bool = Form(False),
    ask: bool = Form(False),
    current=Depends(get_current_user),
):
    """Ingest an audio recording. Returns a PENDING entry immediately; the
    transcript + extraction fill in via a background task. Poll GET /entries/{id}
    until status is DONE (or FAILED)."""
    user_id = current.id

    ext = os.path.splitext(file.filename or "")[1].lstrip(".").lower()
    if ext not in SUPPORTED_FORMATS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported audio format '.{ext}'. Supported: {sorted(SUPPORTED_FORMATS)}",
        )

    # Cost protection — ALL before any upload/STT, keyed off the user's effective
    # plan. Order: cheapest check first (length, from the client-provided
    # duration), then the whole-app kill switch, then the per-user monthly cap.
    reject_if_recording_too_long(durationSec, current)

    data = await file.read()
    if not data:
        raise HTTPException(status_code=400, detail="Empty audio file")
    if len(data) > MAX_BYTES:
        raise HTTPException(
            status_code=413,
            detail=f"Audio file over the {MAX_BYTES // 1_048_576} MB limit.",
        )
    # Don't trust the declared extension/type — sniff the actual bytes.
    if not looks_like_audio(data):
        raise HTTPException(status_code=400, detail="Uploaded file is not valid audio.")

    await check_global_daily_cap(db)  # kill switch (whole app)
    await reserve_entry_quota(db, current)  # per-user monthly limit

    # Create the PENDING entry first so we have an id to name the file by.
    entry = await db.entry.create(
        data={
            "userId": user_id,
            "rawTranscript": "",
            "source": "VOICE",
            "durationSec": int(durationSec) if durationSec else None,
            "status": "PENDING",
        }
    )

    audio_url = await save_audio(entry.id, ext, data)
    await db.entry.update(where={"id": entry.id}, data={"audioUrl": audio_url})

    # Schedule transcription + extraction; return the PENDING entry immediately.
    background.add_task(process_audio_entry, entry.id, review, ask)

    return _to_entry_out(await _load_entry(entry.id))


@app.get("/entries", response_model=List[EntryOut])
async def list_entries(
    limit: int = 20,
    review: Optional[Literal["pending"]] = None,
    current=Depends(get_current_user),
):
    """The journal, newest first. `?review=pending`: the entries waiting on the review card."""
    if review == "pending":
        from app.ask_routes import release_stale_asks

        await release_stale_asks(current.id)  # a question cut off by a restart waits here again
    entries = await db.entry.find_many(
        where={
            "userId": current.id,
            # Silence (see process_audio_entry): a real failure keeps its audio.
            "NOT": {"status": "FAILED", "rawTranscript": "", "audioUrl": None},
            # waiting on the card once its reading is done (a save cut off part-way included)
            **({"reviewState": {"in": ["needs_review", "saving"]}, "status": "DONE"} if review == "pending" else IN_JOURNAL),
        },
        order={"createdAt": "desc"},
        take=limit,
        include=_ENTRY_INCLUDE,
    )
    return [_to_entry_out(e) for e in entries]


@app.get("/entries/{entry_id}", response_model=EntryOut)
async def get_entry(entry_id: str, current=Depends(get_current_user)):
    entry = await _owned_entry_or_404(entry_id, current.id)
    return await entry_out(entry.id, current.id)


@app.delete("/entries/{entry_id}", status_code=204)
async def delete_entry(entry_id: str, current=Depends(get_current_user)):
    """Delete an entry, its recording, and its todos/topic-and-person links.

    The DB delete cascades Todo + EntryTopic + EntryPerson (schema onDelete).
    The shared Topic/Person rows are user-level and may still be used by other
    entries, so they're deliberately left — orphans are harmless.
    """
    entry = await _owned_entry_or_404(entry_id, current.id)
    # Remove the recording first (best-effort — a missing file is fine).
    if entry.audioUrl:
        await delete_audio(entry.audioUrl)
    await db.entry.delete(where={"id": entry_id})


@app.get("/entries/{entry_id}/audio")
async def get_entry_audio(entry_id: str, current=Depends(get_current_user)):
    """Mint a short-lived signed URL for an entry's recording.

    Authenticated and ownership-checked (404 for non-owners — a user must not be
    able to tell whether someone else's entry exists). Returns {"url": ...}; the
    CLIENT fetches the audio bytes directly from Supabase Storage with that URL,
    so we never proxy (and never pay egress for) the audio.

    This closes the old auth gap: the previous route streamed bytes with no token
    because <audio> can't send an Authorization header. Now an authenticated call
    mints the URL and the media element loads *that*.
    """
    entry = await _owned_entry_or_404(entry_id, current.id)
    if not entry.audioUrl:
        raise HTTPException(status_code=404, detail="Entry has no audio")

    url = await create_signed_url(entry.audioUrl)
    if url is None:
        raise HTTPException(status_code=404, detail="Audio is unavailable")
    return {"url": url}


@app.delete("/entries/{entry_id}/audio", response_model=EntryOut)
async def delete_entry_audio(entry_id: str, current=Depends(get_current_user)):
    """Remove just the recording, keeping the written entry.

    A real privacy affordance for a voice product: you can strip the audio and
    keep the journal text. Returns the updated entry (audioUrl now null).
    """
    entry = await _owned_entry_or_404(entry_id, current.id)
    if entry.audioUrl:
        await delete_audio(entry.audioUrl)
        await db.entry.update(where={"id": entry_id}, data={"audioUrl": None})
    return _to_entry_out(
        await _load_entry(entry_id), await ambiguous_norm_sets(db, current.id)
    )


# ---- Todos -------------------------------------------------------------------


def _todo_sort_key(todo) -> tuple:
    """Order todos soonest-first. A todo's "when" is its startAt (timed) or its
    dueDate (day-only); dated todos come first in chronological order, undated
    ones last (ordered by when they were captured)."""
    when = todo.startAt or todo.dueDate
    if when is not None:
        return (0, when, todo.createdAt)
    return (1, todo.createdAt)


@app.get("/todos", response_model=List[TodoListItem])
async def list_todos(done: Optional[bool] = None, current=Depends(get_current_user)):
    """The user's todos across every entry, soonest-first.

    `?done=true|false` filters by completion; omit it for everything. Timed items
    (startAt) and dated items (dueDate) come first in chronological order, then
    undated ones. Each carries its source entryId so the client can link back.
    """
    where: dict[str, Any] = {"userId": current.id}
    if done is not None:
        where["done"] = done
    todos = await db.todo.find_many(where=where)
    todos.sort(key=_todo_sort_key)
    return [
        TodoListItem(
            id=t.id,
            text=t.text,
            dueDate=t.dueDate,
            startAt=t.startAt,
            done=t.done,
            entryId=t.entryId,
            **metadata_out(t),
        )
        for t in todos
    ]


@app.patch("/todos/{todo_id}", response_model=TodoOut)
async def update_todo(
    todo_id: str, body: UpdateTodoRequest, current=Depends(get_current_user)
):
    todo = await todo_rules.set_done(current, todo_id, body.done, body.advance)
    return TodoOut(**todo_rules.todo_fields(todo))


@app.patch("/todos/{todo_id}/details", response_model=TodoOut)
async def update_task_details(
    todo_id: str, body: TaskDetailsRequest, current=Depends(get_current_user)
):
    task = await todo_rules.update_details(current, todo_id, body)
    return TodoOut(**todo_rules.todo_fields(task))


@app.delete("/todos/{todo_id}", status_code=204)
async def delete_todo(todo_id: str, current=Depends(get_current_user)):
    await todo_rules.delete(current, todo_id)


# ---- Insights ----------------------------------------------------------------


@app.get("/insights", response_model=InsightsOut)
async def insights(days: int = 14, current=Depends(get_current_user)):
    user_id = current.id
    since = _now() - timedelta(days=days)

    entries = await db.entry.find_many(
        where={"userId": user_id, "createdAt": {"gte": since}, **IN_JOURNAL},
        include={
            "topics": {"include": {"topic": True}},
            "people": {"include": {"person": True}},
        },
        order={"createdAt": "asc"},
    )

    # moodTrend: average moodScore per day in the user's LOCAL timezone, over
    # entries that have a score — so a late-night entry lands on the day it felt
    # like, not the next UTC day.
    tz = _user_tz(current.timezone)
    day_scores: dict[str, list[int]] = defaultdict(list)
    for e in entries:
        if e.moodScore is not None:
            local_day = e.createdAt.astimezone(tz).date().isoformat()
            day_scores[local_day].append(e.moodScore)
    mood_trend = [
        MoodTrendPoint(
            date=day,
            avgScore=round(sum(scores) / len(scores), 2),
            count=len(scores),
        )
        for day, scores in sorted(day_scores.items())
    ]

    # topTopics / topPeople: occurrence counts across the window, sorted desc.
    topic_counts: dict[str, int] = defaultdict(int)
    people_counts: dict[str, int] = defaultdict(int)
    for e in entries:
        for et in e.topics or []:
            if et.topic:
                topic_counts[et.topic.name] += 1
        for ep in e.people or []:
            if ep.person:
                people_counts[ep.person.name] += 1

    def _ranked(counts: dict[str, int]) -> list[NameCount]:
        # Sort by count desc, then name asc for stable ties.
        ordered = sorted(counts.items(), key=lambda kv: (-kv[1], kv[0]))
        return [NameCount(name=name, count=count) for name, count in ordered]

    # openTodos: all of the user's incomplete todos (not limited to the window).
    open_todos = await db.todo.count(where={"userId": user_id, "done": False})

    return InsightsOut(
        userId=user_id,
        days=days,
        entryCount=len(entries),
        moodTrend=mood_trend,
        topTopics=_ranked(topic_counts),
        topPeople=_ranked(people_counts),
        openTodos=open_todos,
    )
