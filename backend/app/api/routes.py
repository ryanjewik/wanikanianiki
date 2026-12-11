"""HTTP surface.

Paths match what the React Native client already calls in `src/data/api.ts`.

Every route works with or without a database. With one, reads are served from
Postgres and WaniKani is only touched by the sync worker; without one, reads
fall through to WaniKani directly. That means a bare token and no infrastructure
is enough to run the whole read side locally.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date, datetime, timedelta, timezone

from fastapi import (
    APIRouter,
    Depends,
    File,
    Form,
    HTTPException,
    Query,
    UploadFile,
    status,
)
from sqlalchemy import update as sql_update
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.deps import db_session, optional_db_session, settings_dep, wanikani_client
from app.config import Settings
from app.db import repository as repo
from app.db.models import User
from app.db.models import VocabFolder as VocabFolderRow
from app.db.models import VocabSet as VocabSetRow
from app.schemas import (
    AgentContext,
    AnswerEventBatch,
    AnswerEventsAccepted,
    Assignment,
    CatalogQuestion,
    ConfirmImportRequest,
    DashboardSummary,
    DayActivitySummary,
    Flashcard,
    FlashcardAnswer,
    FlashcardOutcome,
    GenerationRunDetail,
    GenerationRunList,
    GenerationRunSummary,
    GrammarEnrichment,
    GrammarEntry,
    GrammarEntryCreate,
    GrammarEntryUpdate,
    QuestionAnswer,
    QuestionOutcome,
    ReviewRequest,
    ReviewResult,
    SetStudy,
    Subject,
    SyncResult,
    VocabFolder,
    VocabFolderWrite,
    VocabItem,
    VocabSet,
    VocabSetCreate,
    VocabSetMerge,
    VocabSetUpdate,
    VocabSourceResult,
)
from app.schemas import JlptCoverage as JlptCoverageOut
from app.schemas import JlptTier as JlptTierOut
from app.schemas import LessonBundle as LessonBundleOut
from app.schemas import LessonQueue as LessonQueueOut
from app.schemas import Question as QuestionOut
from app.services import events, jlpt, srs
from app.services import grammar as grammar_service
from app.services import ocr as ocr_service
from app.services import sync as sync_service
from app.services.dates import timezone_name, today_in
from app.wanikani.client import WaniKaniClient, WaniKaniError, WaniKaniValidationError
from app.wanikani.mapping import (
    build_level_progress,
    build_stage_spread,
    build_streak,
    count_available_now,
    next_available_at,
    parse_assignment,
    parse_subject,
    parse_user,
)

logger = logging.getLogger(__name__)
router = APIRouter()


async def _require_user(session: AsyncSession) -> User:
    """The account, or a 409 saying how to create one.

    409 rather than 404: the request is fine, the server just has no account on
    record yet, and the fix is a sync rather than a different URL. Same answer
    `POST /api/vocab-sets` gives for the same reason.
    """
    user = await repo.get_default_user(session)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "No user on record yet",
                "hint": "Run POST /api/sync once so the account is known.",
            },
        )
    return user


@router.get("/health", tags=["ops"])
async def health(
    settings: Settings = Depends(settings_dep),
    session: AsyncSession | None = Depends(optional_db_session),
) -> dict:
    """Liveness plus enough detail to tell *why* something is degraded."""
    payload: dict = {
        "status": "ok",
        "environment": settings.environment,
        "database": "configured" if settings.has_database else "absent",
        "wanikani_revision": settings.wanikani_revision,
    }
    if session is not None:
        try:
            payload["counts"] = await repo.table_counts(session)
        except Exception as exc:  # pragma: no cover - surfaced, not raised
            payload["status"] = "degraded"
            payload["database_error"] = str(exc)
    return payload


# -- reads -----------------------------------------------------------------


@router.get("/api/dashboard", response_model=DashboardSummary, tags=["read"])
async def get_dashboard(
    tz: str | None = Query(
        None,
        description="IANA zone name from the device, e.g. America/Los_Angeles.",
    ),
    client: WaniKaniClient = Depends(wanikani_client),
    session: AsyncSession | None = Depends(optional_db_session),
) -> DashboardSummary:
    """Everything the home screen needs, in one payload.

    Lesson and review counts come from `/summary` rather than by paging
    `/assignments` — it is one request and it is precomputed upstream.

    `tz` decides where the study day starts. The phone reports it rather than
    the user configuring it anywhere, because the phone already knows and a
    settings screen nobody visits is a setting that stays wrong. An unrecognised
    or absent value leaves whatever the account already had.
    """
    # The three WaniKani reads do not depend on each other, so they go out
    # together: one round trip's wait instead of three, on the request the
    # home screen is blocked on.
    summary, raw_user, level_progressions = await asyncio.gather(
        client.get_summary(),
        client.get_user(),
        client.get_level_progressions(),
    )
    user_summary = parse_user(raw_user)

    lesson_count = count_available_now(summary.get("lessons", []))
    review_count = count_available_now(summary.get("reviews", []))
    next_reviews = next_available_at(summary.get("reviews", []))

    # Two different scopes here, and conflating them is a trap:
    #   * `assignments` must be EVERY assignment on the account — the stage
    #     spread charts all active items, and most of them belong to levels
    #     the user has already passed.
    #   * `level_subjects` must be every subject the *current* level contains,
    #     including still-locked ones, because that is the denominator in
    #     "9 / 18 kanji".
    if session is not None and (user := await repo.get_default_user(session)) is not None:
        zone = await repo.adopt_timezone(session, user, tz)

        assignments = await repo.get_assignments(session, user.id)
        level_subjects = await repo.get_subjects_by_level(session, user_summary.level)
        # Both sides of the union share one zone, and the streak counts back
        # from that same calendar's today.
        review_days = await repo.get_review_days(session, zone)
        review_days |= await repo.get_vocab_review_days(session, zone)
        last_synced_at = await repo.get_last_synced_at(session)

        # The cache only holds this level's content once a backfill has run.
        if not level_subjects:
            level_subjects = [
                parse_subject(r)
                for r in await client.get_subjects(levels=[user_summary.level])
            ]
    else:
        assignments = [parse_assignment(r) for r in await client.get_assignments()]
        level_subjects = [
            parse_subject(r) for r in await client.get_subjects(levels=[user_summary.level])
        ]
        # Without a database there is no review log, so no streak to derive.
        review_days = set()
        last_synced_at = None
        zone = timezone_name(tz)

    return DashboardSummary(
        user=user_summary,
        lesson_count=lesson_count,
        review_count=review_count,
        streak=build_streak(review_days, today_in(zone)),
        level_progress=build_level_progress(
            user_summary.level, assignments, level_subjects, level_progressions
        ),
        stage_spread=build_stage_spread(assignments),
        last_synced_at=last_synced_at,
        next_reviews_at=next_reviews,
    )


@router.get("/api/assignments", response_model=list[Assignment], tags=["read"])
async def get_assignments(
    updated_after: datetime | None = Query(None, alias="updated_after"),
    immediately_available_for_lessons: bool = False,
    immediately_available_for_review: bool = False,
    fresh: bool = False,
    client: WaniKaniClient = Depends(wanikani_client),
    session: AsyncSession | None = Depends(optional_db_session),
) -> list[Assignment]:
    """Assignments, optionally filtered.

    `updated_after` is what makes the client's poll a cheap diff. When it is
    supplied the request always goes upstream, since the cache cannot answer
    "what changed since X" for records it has not seen yet.

    `fresh` asks for every assignment, straight from WaniKani: the phone's
    full refresh, which is how a copy that missed a change -- a lesson done on
    the website, a review done elsewhere -- gets put right. Diffs alone never
    recover from a change they missed once. What comes back also refreshes
    the server's own copy.
    """
    wants_live = (
        fresh
        or updated_after is not None
        or immediately_available_for_lessons
        or immediately_available_for_review
    )

    if session is not None and not wants_live:
        user = await repo.get_default_user(session)
        if user is not None:
            return await repo.get_assignments(session, user.id)

    raw = await client.get_assignments(
        updated_after=updated_after.isoformat() if updated_after else None,
        immediately_available_for_lessons=immediately_available_for_lessons or None,
        immediately_available_for_review=immediately_available_for_review or None,
    )
    assignments = [parse_assignment(r) for r in raw]

    if fresh and session is not None and (user := await repo.get_default_user(session)):
        await sync_service.ensure_subjects(
            session, client, [a.subject_id for a in assignments]
        )
        await repo.upsert_assignments(session, user.id, assignments)
    return assignments


@router.get("/api/subjects", response_model=list[Subject], tags=["read"])
async def get_subjects(
    ids: str | None = Query(None, description="Comma-separated subject ids"),
    level: int | None = Query(None, ge=1, le=60),
    client: WaniKaniClient = Depends(wanikani_client),
    session: AsyncSession | None = Depends(optional_db_session),
) -> list[Subject]:
    """Subject content.

    Served from cache whenever possible — this content essentially never
    changes, so a cache miss is the only reason to spend a WaniKani request.
    """
    id_list = _parse_ids(ids)

    if session is not None:
        if id_list:
            cached = await repo.get_subjects_by_ids(session, id_list)
            if len(cached) == len(set(id_list)):
                return cached
        elif level is not None:
            cached = await repo.get_subjects_by_level(session, level)
            if cached:
                return cached

    raw = await client.get_subjects(
        ids=id_list or None, levels=[level] if level is not None else None
    )
    return [parse_subject(r) for r in raw]


# -- writes ----------------------------------------------------------------
# The only two calls that change anything on WaniKani's side.


@router.put(
    "/api/assignments/{assignment_id}/start",
    response_model=Assignment,
    tags=["write"],
)
async def start_assignment(
    assignment_id: int,
    client: WaniKaniClient = Depends(wanikani_client),
    session: AsyncSession | None = Depends(optional_db_session),
) -> Assignment:
    """Finish a lesson: move the item into the SRS at stage 1.

    A 422 here almost always means the client's queue was stale — the item was
    already started, or sits above the subscription's level ceiling.
    """
    try:
        raw = await client.start_assignment(assignment_id)
    except WaniKaniValidationError as exc:
        # Logged: a refused lesson is otherwise invisible -- the phone sets it
        # aside and the only symptom is progress that never sticks.
        logger.warning("WaniKani refused start of assignment %s: %s", assignment_id, exc.body)
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "WaniKani refused to start this assignment",
                "hint": "It may already be started, or be above your subscription level.",
                "wanikani": exc.body,
            },
        ) from exc

    assignment = parse_assignment({"id": assignment_id, "data": raw})

    # WaniKani has already accepted the lesson by here. A failure saving it
    # locally would turn that success into an error the phone retries.
    if session is not None and (user := await repo.get_default_user(session)) is not None:
        await sync_service.ensure_subjects(session, client, [assignment.subject_id])
        await repo.upsert_assignments(session, user.id, [assignment])

    return assignment


@router.post("/api/reviews", response_model=ReviewResult, tags=["write"])
async def submit_review(
    payload: ReviewRequest,
    client: WaniKaniClient = Depends(wanikani_client),
    session: AsyncSession | None = Depends(optional_db_session),
) -> ReviewResult:
    """Submit one answered review.

    Only incorrect counts go up — WaniKani derives the new SRS stage itself.
    The response carries `resources_updated.assignment`, which is the single
    authoritative source for the recomputed stage and the real next-review
    time; the client should replace its optimistic guess with it.
    """
    review = payload.review

    try:
        raw = await client.create_review(
            assignment_id=review.assignment_id,
            incorrect_meaning_answers=review.incorrect_meaning_answers,
            incorrect_reading_answers=review.incorrect_reading_answers,
            created_at=review.created_at.isoformat() if review.created_at else None,
        )
    except WaniKaniValidationError as exc:
        logger.warning(
            "WaniKani refused review of assignment %s: %s", review.assignment_id, exc.body
        )
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "WaniKani rejected this review",
                "hint": (
                    "The item is probably not due yet, or created_at predates "
                    "the assignment's available_at."
                ),
                "wanikani": exc.body,
            },
        ) from exc

    review_data = raw["data"]
    updated = raw.get("resources_updated") or {}
    raw_assignment = updated.get("assignment")

    if raw_assignment is None:  # pragma: no cover - WaniKani always sends it
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="WaniKani accepted the review but returned no updated assignment",
        )

    assignment = parse_assignment(raw_assignment)

    if session is not None and (user := await repo.get_default_user(session)) is not None:
        await sync_service.ensure_subjects(session, client, [assignment.subject_id])
        await repo.upsert_assignments(session, user.id, [assignment])

        # WaniKani no longer persists reviews (its response returns id 0), so
        # this log is the only durable record — and the streak depends on it.
        progress = await repo.get_progress_by_assignment(
            session, user.id, assignment.id
        )
        if progress is not None:
            await repo.log_review(
                session,
                study_progress_id=progress.id,
                incorrect_meaning=review.incorrect_meaning_answers,
                incorrect_reading=review.incorrect_reading_answers,
                starting_srs_stage=review_data.get("starting_srs_stage"),
                ending_srs_stage=review_data.get("ending_srs_stage"),
                created_at=review.created_at,
            )

    return ReviewResult(
        assignment=assignment,
        starting_srs_stage=review_data.get("starting_srs_stage", 0),
        ending_srs_stage=review_data.get("ending_srs_stage", 0),
    )


# -- sync ------------------------------------------------------------------


# -- photo import ----------------------------------------------------------
# One request: the photo goes in, the model reads it, the rows come back. The
# phone holds them while the user reviews, and sends back what it keeps on
# confirm — so nothing about the page, image or draft, outlives the request.


@router.post(
    "/api/vocab-sources",
    response_model=VocabSourceResult,
    tags=["import"],
)
async def upload_vocab_source(
    image: UploadFile = File(...),
    jlpt_level: int | None = Form(None),
    label: str | None = Form(None),
    set_id: int | None = Form(None),
    position: int = Form(0),
    settings: Settings = Depends(settings_dep),
    session: AsyncSession = Depends(db_session),
) -> VocabSourceResult:
    """Read a page photo and return its rows for review.

    Holds the connection while the model reads, usually tens of seconds and at
    most `VISION_TIMEOUT_SECONDS`; the Lambda's own timeout sits above that. A
    page the model cannot read comes back as `status: failed` with a `detail`
    to show, not as an HTTP error — the source row still records the attempt.

    Nothing is written to the deck here. That waits for confirm.
    """
    if not settings.has_vision:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={
                "message": "Photo import is not configured",
                "hint": "Set ANTHROPIC_API_KEY to enable page extraction.",
            },
        )

    data = await image.read()
    if not data:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="The uploaded file was empty"
        )

    try:
        media_type = ocr_service.check_media_type(image.content_type or "")
    except ocr_service.UnsupportedImageType as exc:
        raise HTTPException(
            status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE, detail=str(exc)
        ) from exc

    user = await repo.get_default_user(session)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "No user on record yet",
                "hint": "Run POST /api/sync once so the account is known.",
            },
        )

    if set_id is not None and await repo.get_vocab_set(session, set_id) is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown set"
        )

    source = await repo.create_vocab_source(
        session,
        user_id=user.id,
        jlpt_level=jlpt_level,
        label=label,
        set_id=set_id,
        position=position,
    )
    items, failure = await ocr_service.read_source(session, source, data, media_type)

    return VocabSourceResult(
        source_id=source.id,
        status=source.status,
        items=items,
        detail=failure,
    )


@router.post(
    "/api/vocab-sources/{source_id}/confirm",
    response_model=list[VocabItem],
    tags=["import"],
)
async def confirm_vocab_source(
    source_id: int,
    payload: ConfirmImportRequest,
    session: AsyncSession = Depends(db_session),
) -> list[VocabItem]:
    """Commit the rows the user kept.

    The client sends back the corrected rows rather than a list of ids, because
    the user may have fixed a reading or picked between ambiguous ones — the
    edited text is the point, not the original extraction.
    """
    source = await repo.get_vocab_source(session, source_id)
    if source is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown source")

    user = await repo.get_default_user(session)
    keep = [item for item in payload.items if item.selected and item.status != "duplicate"]

    # Checked before anything is written, so a stale id from the phone fails
    # the whole confirm instead of landing the words somewhere unexpected.
    if payload.set_id is not None:
        _, chosen = await _owned_set(session, payload.set_id)
        source.set_id = chosen.id
    elif payload.folder_id is not None:
        await _owned_folder(session, payload.folder_id)

    # Every import lands in a group. A page photographed into a set already
    # has one, as does a page the user pointed at an existing set; otherwise it
    # gets its own -- named by the user, or after its label or the day -- and
    # tagged with the JLPT tier the page was imported as. Made here rather
    # than at upload so an upload that is never confirmed leaves no empty
    # group behind.
    if keep and source.set_id is None:
        stamp = source.uploaded_at.astimezone(timezone.utc) if source.uploaded_at else None
        base = (payload.set_name or "").strip() or source.label or (
            f"Import {stamp:%b} {stamp.day}" if stamp else "Imported words"
        )
        group = await repo.create_vocab_set(
            session,
            user_id=user.id,
            name=await repo.unique_set_name(session, user_id=user.id, name=base),
        )
        group.jlpt_level = source.jlpt_level
        group.folder_id = payload.folder_id
        source.set_id = group.id
        await session.flush()

    created = await repo.create_flashcards(
        session,
        keep,
        user_id=user.id,
        source_image_id=source_id,
        # Words inherit the set the page was photographed into, so a five-page
        # import lands as one named group without the user tagging anything.
        set_id=source.set_id,
    )

    if created:
        # Committed first: the lesson worker reads in its own transaction and
        # must see the words this event announces.
        await session.commit()
        await events.publish(
            events.VOCAB_CONFIRMED,
            {"userId": user.id, "sourceId": source_id, "words": len(created)},
        )
    return created


# -- sets ------------------------------------------------------------------


@router.post(
    "/api/vocab-sets",
    response_model=VocabSet,
    status_code=status.HTTP_201_CREATED,
    tags=["import"],
)
async def create_vocab_set(
    payload: VocabSetCreate,
    session: AsyncSession = Depends(db_session),
) -> VocabSet:
    """Name a group before photographing into it."""
    user = await repo.get_default_user(session)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "No user on record yet",
                "hint": "Run POST /api/sync once so the account is known.",
            },
        )

    if await repo.get_vocab_set_by_name(session, user_id=user.id, name=payload.name):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"A set called {payload.name!r} already exists",
        )

    row = await repo.create_vocab_set(
        session, user_id=user.id, name=payload.name, description=payload.description
    )
    return VocabSet(
        id=row.id,
        name=row.name,
        description=row.description,
        created_at=row.created_at,
    )


@router.get("/api/vocab-sets", response_model=list[VocabSet], tags=["import"])
async def list_vocab_sets(
    session: AsyncSession = Depends(db_session),
) -> list[VocabSet]:
    """Sets with their word and page counts.

    The page counts are what make a multi-page import legible while it runs —
    "5 pages, 2 still reading" — and they come from the sources' own statuses
    rather than a progress field that could drift out of step.
    """
    user = await repo.get_default_user(session)
    if user is None:
        return []
    return await repo.list_vocab_sets(session, user.id)


@router.get(
    "/api/vocab-sets/{set_id}/items",
    response_model=list[VocabItem],
    tags=["import"],
)
async def list_vocab_set_items(
    set_id: int,
    session: AsyncSession = Depends(db_session),
) -> list[VocabItem]:
    """The words in one set.

    Separate from the set list on purpose: that endpoint answers "what decks do
    I have" and carries counts only, so browsing one deck does not make listing
    all of them proportional to the size of the whole collection.

    Returns the words themselves rather than cards. A word is one row here and
    two `srs_state` rows, and a deck browser shows words; `/api/flashcards/due`
    is the endpoint that deals in cards.
    """
    user = await repo.get_default_user(session)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown set"
        )

    vocab_set = await repo.get_vocab_set(session, set_id)
    # A set belonging to someone else is reported as missing rather than
    # forbidden: which ids exist is not this caller's business either way.
    if vocab_set is None or vocab_set.user_id != user.id:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown set"
        )

    return await repo.list_vocab_set_items(session, set_id)


async def _owned_set(session: AsyncSession, set_id: int) -> tuple[User, VocabSetRow]:
    """The set and its owner, or a 404 -- someone else's set is reported as
    missing, as elsewhere."""
    user = await repo.get_default_user(session)
    row = await repo.get_vocab_set(session, set_id) if user else None
    if user is None or row is None or row.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown set")
    return user, row


async def _set_out(session: AsyncSession, user: User, set_id: int) -> VocabSet:
    return next(s for s in await repo.list_vocab_sets(session, user.id) if s.id == set_id)


@router.patch("/api/vocab-sets/{set_id}", response_model=VocabSet, tags=["import"])
async def update_vocab_set(
    set_id: int,
    payload: VocabSetUpdate,
    session: AsyncSession = Depends(db_session),
) -> VocabSet:
    """Rename a set, file it in a folder (or unfile it), or tag its JLPT tier.

    Only the fields sent are touched, and a field sent as null is cleared --
    so moving a set between folders never has to resend its name.
    """
    user, row = await _owned_set(session, set_id)
    fields = payload.model_fields_set

    if "name" in fields and payload.name and payload.name != row.name:
        if await repo.get_vocab_set_by_name(session, user_id=user.id, name=payload.name):
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=f"A set called {payload.name!r} already exists",
            )
    if "folder_id" in fields and payload.folder_id is not None:
        folder = await repo.get_vocab_folder(session, payload.folder_id)
        if folder is None or folder.user_id != user.id:
            raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown folder")

    await repo.update_vocab_set(
        session,
        row,
        name=payload.name,
        folder_id=payload.folder_id,
        jlpt_level=payload.jlpt_level,
        fields=fields,
    )
    return await _set_out(session, user, set_id)


@router.post("/api/vocab-sets/{set_id}/merge", response_model=VocabSet, tags=["import"])
async def merge_vocab_set(
    set_id: int,
    payload: VocabSetMerge,
    session: AsyncSession = Depends(db_session),
) -> VocabSet:
    """Fold one set into another. Its words and pages move; the set is deleted.

    Words keep their schedules -- membership moves, the cards do not change --
    and a word already in the target is not duplicated.
    """
    if payload.into_set_id == set_id:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
            detail="A set cannot be merged into itself",
        )
    user, source = await _owned_set(session, set_id)
    _, target = await _owned_set(session, payload.into_set_id)
    await repo.merge_vocab_sets(session, source, target)
    return await _set_out(session, user, target.id)


@router.post("/api/answer-events", response_model=AnswerEventsAccepted, tags=["study"])
async def record_answer_events(
    payload: AnswerEventBatch,
    session: AsyncSession = Depends(db_session),
) -> AnswerEventsAccepted:
    """Store answer events from the phone, enriched with what the server knows.

    Recording only: grading and scheduling still happen in the study routes.
    Safe to resend -- events already stored are skipped.
    """
    user = await repo.get_default_user(session)
    if user is None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="No user synced yet")
    accepted = await repo.insert_answer_events(session, user.id, payload.events)
    return AnswerEventsAccepted(accepted=accepted, received=len(payload.events))


@router.get("/api/vocab-sets/{set_id}/study", response_model=SetStudy, tags=["study"])
async def study_vocab_set(set_id: int, session: AsyncSession = Depends(db_session)) -> SetStudy:
    """The set's flashcards you do not know yet, shuffled, with its progress."""
    user, row = await _owned_set(session, set_id)
    total, known, cards = await repo.get_set_study(session, user.id, row)
    return SetStudy(set_id=row.id, name=row.name, card_count=total, known_count=known, cards=cards)


@router.post("/api/vocab-sets/{set_id}/reset", response_model=VocabSet, tags=["study"])
async def reset_vocab_set(set_id: int, session: AsyncSession = Depends(db_session)) -> VocabSet:
    """Forget which of the set's cards are known, to study it from the top."""
    user, row = await _owned_set(session, set_id)
    await repo.reset_set_progress(session, row.id)
    await session.flush()
    return await _set_out(session, user, row.id)


@router.get("/api/vocab-folders", response_model=list[VocabFolder], tags=["import"])
async def list_vocab_folders(session: AsyncSession = Depends(db_session)) -> list[VocabFolder]:
    """Folders, alphabetical, with how many sets each holds."""
    user = await repo.get_default_user(session)
    if user is None:
        return []
    return await repo.list_vocab_folders(session, user.id)


@router.post(
    "/api/vocab-folders",
    response_model=VocabFolder,
    status_code=status.HTTP_201_CREATED,
    tags=["import"],
)
async def create_vocab_folder(
    payload: VocabFolderWrite, session: AsyncSession = Depends(db_session)
) -> VocabFolder:
    user = await repo.get_default_user(session)
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={
                "message": "No user on record yet",
                "hint": "Run POST /api/sync once so the account is known.",
            },
        )
    name = payload.name.strip()
    if await repo.get_vocab_folder_by_name(session, user_id=user.id, name=name):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"A folder called {name!r} already exists"
        )
    row = await repo.create_vocab_folder(session, user_id=user.id, name=name)
    return VocabFolder(id=row.id, name=row.name, created_at=row.created_at, set_count=0)


async def _owned_folder(session: AsyncSession, folder_id: int) -> tuple[User, VocabFolderRow]:
    user = await repo.get_default_user(session)
    row = await repo.get_vocab_folder(session, folder_id) if user else None
    if user is None or row is None or row.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown folder")
    return user, row


@router.patch("/api/vocab-folders/{folder_id}", response_model=VocabFolder, tags=["import"])
async def rename_vocab_folder(
    folder_id: int, payload: VocabFolderWrite, session: AsyncSession = Depends(db_session)
) -> VocabFolder:
    user, row = await _owned_folder(session, folder_id)
    name = payload.name.strip()
    if name != row.name and await repo.get_vocab_folder_by_name(
        session, user_id=user.id, name=name
    ):
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT, detail=f"A folder called {name!r} already exists"
        )
    row.name = name
    await session.flush()
    return next(f for f in await repo.list_vocab_folders(session, user.id) if f.id == folder_id)


@router.delete(
    "/api/vocab-folders/{folder_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["import"],
)
async def delete_vocab_folder(folder_id: int, session: AsyncSession = Depends(db_session)) -> None:
    """Remove a folder. Its sets are unfiled, never deleted -- a folder is an
    arrangement, and throwing it away must not throw away words."""
    _, row = await _owned_folder(session, folder_id)
    await session.execute(
        sql_update(VocabSetRow).where(VocabSetRow.folder_id == folder_id).values(folder_id=None)
    )
    await session.delete(row)


# -- studying --------------------------------------------------------------


@router.get("/api/flashcards/due", response_model=list[Flashcard], tags=["study"])
async def get_due_flashcards(
    limit: int = Query(100, ge=1, le=500),
    set_id: int | None = Query(None, description="Only cards from this set."),
    folder_id: int | None = Query(None, description="Only cards from sets in this folder."),
    jlpt: int | None = Query(None, ge=1, le=5, description="Only cards of this JLPT tier."),
    session: AsyncSession = Depends(db_session),
) -> list[Flashcard]:
    """Imported vocabulary due now — never WaniKani items.

    The two decks stay separate tracks: WaniKani's queue comes from
    `/api/assignments` and is scheduled by WaniKani. Blending them would mean
    one of the two schedulers overruling the other.
    """
    user = await repo.get_default_user(session)
    if user is None:
        return []
    return await repo.get_due_flashcards(
        session, user.id, limit=limit, set_id=set_id, folder_id=folder_id, jlpt_level=jlpt
    )


@router.post(
    "/api/flashcards/{srs_state_id}/answer",
    response_model=FlashcardOutcome,
    tags=["study"],
)
async def answer_flashcard(
    srs_state_id: int,
    payload: FlashcardAnswer,
    session: AsyncSession = Depends(db_session),
) -> FlashcardOutcome:
    """Grade an answer and advance the schedule.

    Grading happens here rather than on the device even though the card ships
    with its answers: the phone grades to show a result instantly, and the
    server grades to decide what actually gets written. If they ever disagree,
    the server's answer is the one in the deck.
    """
    state = await repo.get_srs_state(session, srs_state_id)
    if state is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown card")

    kinds = ("written", "reading") if state.skill_type == "production" else ("meaning",)
    accepted = await repo.get_accepted_answers(session, state.vocab_item_id, kinds)

    if payload.answer_given is not None:
        correct = srs.matches(payload.answer_given, accepted)
    elif payload.correct is not None:
        correct = payload.correct
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Send either answerGiven or correct",
        )

    grade = payload.grade if payload.grade is not None else srs.grade_for(correct)

    # Studied as part of a set: right means known there until the set is reset.
    # A set that is gone, or never held this word, is ignored rather than
    # refused -- the answer itself still counts, and an outbox replaying it
    # after a merge must not be stuck on it.
    if correct and payload.set_id is not None:
        set_row = await repo.get_vocab_set(session, payload.set_id)
        if (
            set_row is not None
            and set_row.user_id == state.user_id
            and await repo.card_in_set(session, set_id=set_row.id, state=state)
        ):
            await repo.mark_card_known(session, set_id=set_row.id, srs_state_id=state.id)

    schedule = srs.next_schedule(
        ease_factor=state.ease_factor,
        interval_days=state.interval_days,
        repetitions=state.repetitions,
        lapses=state.lapses,
        grade=grade,
    )
    await repo.record_vocab_review(
        session,
        state,
        correct=correct,
        grade=grade,
        answer_given=payload.answer_given,
        schedule=schedule,
    )

    return FlashcardOutcome(
        correct=correct,
        grade=grade,
        accepted_answers=accepted,
        due_at=schedule.due_at,
        interval_days=schedule.interval_days,
        repetitions=schedule.repetitions,
        lapses=schedule.lapses,
        ease_factor=schedule.ease_factor,
    )


# -- grammar ---------------------------------------------------------------


@router.post(
    "/api/grammar-entries",
    response_model=GrammarEntry,
    status_code=status.HTTP_201_CREATED,
    tags=["grammar"],
)
async def create_grammar_entry(
    payload: GrammarEntryCreate,
    session: AsyncSession = Depends(db_session),
) -> GrammarEntry:
    """Log a grammar point.

    The pattern is all that is required — `～てからでないと` is enough for a model
    to know the point, and asking for a meaning you would have to look up defeats
    the purpose of logging it in the first place. Everything else is either your
    own context or enrichment output.

    Logging is not studying: this puts a mark on the calendar and never touches
    the streak.
    """
    user = await _require_user(session)
    row = await repo.create_grammar_entry(session, user_id=user.id, payload=payload)
    return GrammarEntry.model_validate(row)


@router.get(
    "/api/grammar-entries", response_model=list[GrammarEntry], tags=["grammar"]
)
async def list_grammar_entries(
    since: date | None = Query(None, description="Inclusive lower bound on learnedOn."),
    until: date | None = Query(None, description="Inclusive upper bound on learnedOn."),
    session: AsyncSession = Depends(db_session),
) -> list[GrammarEntry]:
    """Points you have logged, newest first, optionally within a window."""
    user = await repo.get_default_user(session)
    if user is None:
        return []
    rows = await repo.list_grammar_entries(session, user.id, since=since, until=until)
    return [GrammarEntry.model_validate(row) for row in rows]


@router.get(
    "/api/grammar-entries/{entry_id}", response_model=GrammarEntry, tags=["grammar"]
)
async def get_grammar_entry(
    entry_id: int,
    session: AsyncSession = Depends(db_session),
) -> GrammarEntry:
    user = await _require_user(session)
    row = await repo.get_grammar_entry(session, entry_id, user.id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown grammar entry"
        )
    return GrammarEntry.model_validate(row)


@router.patch(
    "/api/grammar-entries/{entry_id}", response_model=GrammarEntry, tags=["grammar"]
)
async def update_grammar_entry(
    entry_id: int,
    payload: GrammarEntryUpdate,
    session: AsyncSession = Depends(db_session),
) -> GrammarEntry:
    """Correct an entry, or accept what the enrichment produced.

    PATCH rather than PUT because the two uses are the same shape: absent fields
    stay as they are, so confirming an enrichment does not require echoing back
    every column you did not touch.
    """
    user = await _require_user(session)
    row = await repo.get_grammar_entry(session, entry_id, user.id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown grammar entry"
        )
    updated = await repo.update_grammar_entry(session, row, payload)
    return GrammarEntry.model_validate(updated)


@router.delete(
    "/api/grammar-entries/{entry_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    tags=["grammar"],
)
async def delete_grammar_entry(
    entry_id: int,
    session: AsyncSession = Depends(db_session),
) -> None:
    user = await _require_user(session)
    row = await repo.get_grammar_entry(session, entry_id, user.id)
    if row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown grammar entry"
        )
    await repo.delete_grammar_entry(session, row)


@router.post(
    "/api/grammar-entries/{entry_id}/enrich",
    response_model=GrammarEnrichment,
    tags=["grammar"],
)
async def enrich_grammar_entry(
    entry_id: int,
    session: AsyncSession = Depends(db_session),
) -> GrammarEnrichment:
    """Fill in what a model knows about the pattern, for a human to confirm.

    Writes the meaning, formation, register, level and example sentences onto
    the row and leaves `enriched` false — accepting them is the PATCH that sets
    it. Two answers write nothing and come back as questions instead: a pattern
    that was not recognised, and one with several senses where none was named.
    Half an explanation on the row would be shown as though it were an answer.

    Held open rather than polled. This is one short structured call, not a
    vision read of a photograph — see `services/grammar.py`.
    """
    user = await _require_user(session)
    entry = await repo.get_grammar_entry(session, entry_id, user.id)
    if entry is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown grammar entry"
        )

    own = next((e for e in entry.examples if e.is_user_supplied), None)

    try:
        result = await grammar_service.enrich(
            entry.pattern,
            sense_label=entry.sense_label,
            source=entry.source,
            note=entry.note,
            user_example=own.japanese if own else None,
        )
    except grammar_service.EnrichmentUnavailable as exc:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc)
        ) from exc
    except grammar_service.EnrichmentFailed as exc:
        # 502, not 500: the failure is upstream, and the message was written to
        # be shown to the person who pressed the button.
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    applied = repo.apply_grammar_enrichment(entry, result)
    if applied:
        entry = await repo.reload_grammar_entry(session, entry)

    return GrammarEnrichment(
        entry=GrammarEntry.model_validate(entry),
        applied=applied,
        unrecognised=result.unrecognised,
        other_senses=result.other_senses,
    )


@router.get(
    "/api/activity", response_model=list[DayActivitySummary], tags=["read"]
)
async def get_activity(
    since: date | None = Query(None, description="Inclusive lower bound."),
    tz: str | None = Query(None, description="IANA zone name from the device."),
    session: AsyncSession = Depends(db_session),
) -> list[DayActivitySummary]:
    """What happened on each day — the calendar's source.

    Deliberately richer than the streak. The streak needs one bit per day and
    gets it from the review logs; the calendar wants to show that you logged
    ～てからでないと on a day you answered nothing, without that day counting.
    Keeping them separate here is what stops a logged day quietly becoming a
    studied one later.

    Review days are bucketed in the user's zone; grammar days are not, because
    `learned_on` is already the date the device chose.
    """
    user = await repo.get_default_user(session)
    if user is None:
        return []

    zone = await repo.adopt_timezone(session, user, tz)
    reviews = await repo.count_reviews_by_day(session, zone, since=since)
    vocab_reviews = await repo.count_vocab_reviews_by_day(session, zone, since=since)
    grammar_days = await repo.get_grammar_days(session, user.id, since=since)

    days = set(reviews) | set(vocab_reviews) | set(grammar_days)

    return [
        DayActivitySummary(
            day=day,
            # Real counts, which is what lets the calendar shade a heavy day
            # darker than a light one rather than drawing every day the same.
            reviews=reviews.get(day, 0),
            vocab_reviews=vocab_reviews.get(day, 0),
            grammar_logged=grammar_days.get(day, 0),
        )
        for day in sorted(days)
    ]


@router.post("/api/sync", response_model=SyncResult, tags=["ops"])
async def trigger_sync(
    client: WaniKaniClient = Depends(wanikani_client),
    session: AsyncSession = Depends(db_session),
) -> SyncResult:
    """Run a sync pass now.

    The same code the scheduled worker runs. Exposed so the client's
    pull-to-refresh can force a pass on app open, which is when staleness is
    actually visible.
    """
    try:
        return await sync_service.sync_all(session, client)
    except WaniKaniError as exc:
        logger.exception("Sync failed")
        return SyncResult(
            ok=False,
            assignments_updated=0,
            subjects_updated=0,
            last_synced_at=await repo.get_last_synced_at(session),
            detail=str(exc),
        )


@router.post("/api/sync/backfill", response_model=SyncResult, tags=["ops"])
async def backfill(
    client: WaniKaniClient = Depends(wanikani_client),
    session: AsyncSession = Depends(db_session),
) -> SyncResult:
    """One-time content pull for every level the account can see.

    Run once at setup so lessons and reviews work offline from first launch.
    Capped at `subscription.max_level_granted`; on a free account that is 3.
    """
    user_summary = parse_user(await client.get_user())
    max_level = min(user_summary.max_level_granted, 60)

    written = await sync_service.backfill_subjects_for_level_range(
        session, client, max_level=max_level
    )
    return SyncResult(
        ok=True,
        assignments_updated=0,
        subjects_updated=written,
        last_synced_at=datetime.now(timezone.utc),
        detail=f"Backfilled levels 1–{max_level}",
    )


def _parse_ids(raw: str | None) -> list[int]:
    if not raw:
        return []
    out: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(int(part))
        except ValueError as exc:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Invalid subject id: {part!r}",
            ) from exc
    return out


# -- generated lessons -----------------------------------------------------


@router.get("/api/jlpt/coverage", response_model=JlptCoverageOut, tags=["read"])
async def get_jlpt_coverage(
    session: AsyncSession = Depends(db_session),
) -> JlptCoverageOut:
    """Kanji coverage per JLPT tier.

    Coverage, not readiness. The exam tests grammar and listening as well, and
    neither is visible from here, so nothing in this response or the UI that
    draws it claims to predict a pass.

    Denominators come from the vendored reference list rather than from
    `subjects`, which holds only what this user has synced — counting against
    our own table would make every tier read as complete.
    """
    user = await repo.get_default_user(session)
    if user is None:
        return JlptCoverageOut(tracked=False)

    tiers = await jlpt.coverage(session, user.id)
    return JlptCoverageOut(
        tiers=[JlptTierOut(**tier) for tier in tiers],
        tracked=True,
    )


@router.get(
    "/api/lesson-bundles/waiting",
    response_model=LessonQueueOut,
    tags=["study"],
)
async def get_lesson_queue(
    session: AsyncSession = Depends(db_session),
) -> LessonQueueOut:
    """How much generated practice is waiting. **Does not consume anything.**

    The sibling route below hands out a bundle and marks it spent, which makes
    it useless for drawing a count — asking in order to display "2 sets
    waiting" would spend one of them. Hence a separate, read-only route.

    Zero is a normal answer: the cron tops the queue up twice a day, and a user
    who has worked through everything is simply early.
    """
    user = await repo.get_default_user(session)
    if user is None:
        return LessonQueueOut()

    bundles, questions = await repo.count_waiting_practice(session, user.id)
    return LessonQueueOut(bundles=bundles, questions=questions)


@router.get(
    "/api/lesson-bundles/next",
    response_model=LessonBundleOut | None,
    tags=["study"],
)
async def get_next_lesson_bundle(
    session: AsyncSession = Depends(db_session),
) -> LessonBundleOut | None:
    """The next pregenerated session, or null when the queue is empty.

    Null is a normal answer, not an error: each claim nudges the lesson worker
    to top the queue up, but generation takes a minute or two, and a user who
    has just worked through everything is simply early. The client shows
    "nothing generated yet" rather than a failure.

    **Asking consumes it.** The bundle is marked spent on the way out, so a
    client that drops the response does not get the same lesson again. That is
    the deliberate trade — showing a lesson twice is worse than losing one,
    because the second showing is indistinguishable from the generator having
    repeated itself.
    """
    user = await repo.get_default_user(session)
    if user is None:
        return None

    claimed = await repo.claim_next_bundle(session, user.id)
    if claimed is None:
        return None

    bundle, questions = claimed

    # The claim may have taken the queue below the low-water mark, and the
    # worker decides that by counting — so it has to count after this commits,
    # or it sees the bundle still waiting and tops up nothing.
    await session.commit()
    await events.publish(
        events.LESSON_BUNDLE_CLAIMED, {"userId": user.id, "bundleId": bundle.id}
    )

    return LessonBundleOut(
        id=bundle.id,
        generated_at=bundle.generated_at,
        questions=[
            QuestionOut(
                id=q.id,
                type=q.type,
                payload=q.payload,
                vocab_item_ids=[i.vocab_item_id for i in q.items],
                grammar_entry_id=q.grammar_entry_id,
            )
            for q in questions
        ],
    )


# How long a run may sit at `running` before the catalog calls it stalled. The
# lesson Lambda's own timeout is fifteen minutes; anything past that was killed.
RUN_STALL_AFTER = timedelta(minutes=20)


def _run_summary(run, counts: dict[str, int] | None = None) -> GenerationRunSummary:
    status_ = run.status
    if status_ == "running" and datetime.now(timezone.utc) - run.started_at > RUN_STALL_AFTER:
        status_ = "stalled"
    counts = counts or {}
    return GenerationRunSummary(
        id=run.id,
        trigger=run.trigger,
        status=status_,
        reason=run.reason,
        started_at=run.started_at,
        finished_at=run.finished_at,
        bundles_waiting=run.bundles_waiting,
        drafted=run.drafted,
        rejected=run.rejected,
        bundles_created=run.bundles_created,
        verified=counts.get("verified", 0),
        served=counts.get("served", 0),
    )


@router.get("/api/generation-runs", response_model=GenerationRunList, tags=["study"])
async def list_generation_runs(
    limit: int = Query(50, ge=1, le=200),
    session: AsyncSession = Depends(db_session),
) -> GenerationRunList:
    """The lesson worker's recent runs, newest first — the question catalog.

    Runs that found the queue stocked and did nothing are counted rather than
    listed; there is one of those per claimed bundle.
    """
    user = await repo.get_default_user(session)
    if user is None:
        return GenerationRunList(runs=[])

    rows = await repo.list_generation_runs(session, user.id, limit=limit)
    last = await repo.last_generation_run(session, user.id)
    skipped = await repo.count_skipped_runs(
        session, user.id, since=datetime.now(timezone.utc) - timedelta(days=7)
    )
    return GenerationRunList(
        runs=[_run_summary(run, counts) for run, counts in rows],
        skipped_last_week=skipped,
        last_run_at=last.started_at if last else None,
        last_run_status=_run_summary(last).status if last else None,
    )


@router.get(
    "/api/generation-runs/{run_id}", response_model=GenerationRunDetail, tags=["study"]
)
async def get_generation_run(
    run_id: int,
    session: AsyncSession = Depends(db_session),
) -> GenerationRunDetail:
    """Every question one run wrote, rejected ones included, with where each stands.

    Read-only, and it serves rejected questions with their verifier notes —
    that is the point of a catalog for monitoring. None of them can be
    answered from here; `answer_question` still refuses anything unverified.
    """
    user = await repo.get_default_user(session)
    found = await repo.get_generation_run(session, user.id, run_id) if user else None
    if found is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Unknown run")

    run, questions = found
    served = sum(1 for _, standing in questions if standing == "served")
    verified = sum(1 for q, _ in questions if q.verified)
    return GenerationRunDetail(
        run=_run_summary(run, {"verified": verified, "served": served}),
        questions=[
            CatalogQuestion(
                id=q.id,
                type=q.type,
                payload=q.payload,
                verified=q.verified,
                verifier_note=q.verifier_note,
                standing=standing,
                created_at=q.created_at,
                vocab_item_ids=[link.vocab_item_id for link in q.items],
            )
            for q, standing in questions
        ],
    )


@router.get(
    "/api/agent-context/newly-learned",
    response_model=AgentContext,
    tags=["read"],
)
async def get_agent_context(
    session: AsyncSession = Depends(db_session),
) -> AgentContext:
    """What the generator is allowed to see.

    A narrow, read-only projection rather than access to `study_progress` and
    `subjects` themselves — the generator needs what was recently learned and
    what is due, not years of burned items, and a prompt is a bad place to
    discover you handed over the whole table.

    Exposed as a route mainly so the feed can be inspected: the scheduled run
    calls the repository directly rather than looping back through HTTP.
    """
    user = await repo.get_default_user(session)
    if user is None:
        return AgentContext()

    pools = await repo.get_generation_pools(session, user.id)
    grammar = await repo.list_confirmed_grammar(session, user.id)

    return AgentContext(
        review=[VocabItem.model_validate(i) for i in pools["review"]],
        new=[VocabItem.model_validate(i) for i in pools["new"]],
        continuing=[VocabItem.model_validate(i) for i in pools["continuing"]],
        grammar=[GrammarEntry.model_validate(e) for e in grammar],
    )


@router.post(
    "/api/lesson-bundles/questions/{question_id}/answer",
    response_model=QuestionOutcome,
    tags=["study"],
)
async def answer_question(
    question_id: int,
    payload: QuestionAnswer,
    session: AsyncSession = Depends(db_session),
) -> QuestionOutcome:
    """Grade a generated question and advance the words it tested.

    Graded here, not on the device, for the same reason flashcards are: the
    phone grades to show a result instantly, the server grades to decide what
    is written, and where they disagree the server wins.

    **Every word the question tested advances**, which is what makes a
    generated lesson count as practice rather than a quiz. One question about
    three words moves three schedules — the question is the exercise, the words
    are what is being learned.

    **A WaniKani-sourced word advances nothing.** Its schedule belongs to
    WaniKani and is moved only by a real WaniKani review; writing local SM-2 for
    it would be reimplementing the scheduling the design refuses to reimplement,
    and would leave two systems disagreeing about when the word is next due.
    Such a word can still be asked about — that is practice, and the response
    counts it as `practiceOnlyWords` so the app can say so plainly instead of
    reporting a no-op as progress.
    """
    question = await repo.get_question(session, question_id)
    if question is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Unknown question"
        )

    # A question that never passed the verifier must not be answerable — it was
    # stored for the drift signal in its rejection note, not to be served.
    if not question.verified:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="That question was never verified and cannot be answered",
        )

    expected = str(question.payload.get("answer", ""))
    correct = srs.matches(payload.answer_given, [expected]) if expected else False

    grade = srs.grade_for(correct)
    advanced = 0
    practice_only = 0

    for link in question.items:
        states, unscheduled = await repo.schedulable_states(
            session, question.user_id, link.vocab_item_id
        )
        if unscheduled:
            # A WaniKani word, or one never confirmed into the deck. Answering
            # is still practice; it just moves nothing here, and the response
            # says so rather than reporting a silent no-op as success.
            practice_only += 1
            continue

        for state in states:
            schedule = srs.next_schedule(
                ease_factor=state.ease_factor,
                interval_days=state.interval_days,
                repetitions=state.repetitions,
                lapses=state.lapses,
                grade=grade,
            )
            await repo.record_vocab_review(
                session,
                state,
                correct=correct,
                grade=grade,
                answer_given=payload.answer_given,
                schedule=schedule,
            )
            advanced += 1

    return QuestionOutcome(
        correct=correct,
        grade=grade,
        expected_answer=expected,
        schedules_advanced=advanced,
        practice_only_words=practice_only,
    )
