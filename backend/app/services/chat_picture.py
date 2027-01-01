import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import HTTPException
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    ValidationError,
    model_validator,
)
from sqlalchemy import cast, select, update
from sqlalchemy.dialects.postgresql import JSONB

from app.models.chat import ChatEvent, EventKind
from app.models.considering import owned_item, owned_outfit
from app.models.item import ClothingItem, ItemStatus
from app.models.outfit import Outfit
from app.models.preview import OutfitPreview, PreviewRequest
from app.services.chat_connection import BoundTool
from app.services.image_service import ImageService
from app.services.outfit_repoint import redirected_outfit_id
from app.services.outfit_tries import lock_user_and_outfit, only_try
from app.services.outfit_try_service import TRY_KEPT_FOR, OutfitTryService
from app.services.photo_redraw_service import photo_redraw_enabled
from app.services.preview_refusal import PreviewRefused
from app.services.preview_service import (
    CLAIM_LIFETIME,
    DrawPlan,
    PreviewService,
    finish_before_cancel,
    urls,
)
from app.services.studio_service import ItemOwnershipError
from app.services.suggestion_service import SuggestionService
from app.services.wear_service import WearService

logger = logging.getLogger(__name__)
KIND = "picture"
MAX_DRAWINGS = 4
DRAWING_SECONDS = 10 * 60
MAX_PICTURE_PIECES = 20
PictureReason = Literal[
    "no_photo",
    "pieces_changed",
    "already_drawing",
    "too_many",
    "outfit_deleted",
    "refused",
    "failed",
    "interrupted",
]
Wish = Annotated[
    str, StringConstraints(strip_whitespace=True, max_length=500, pattern=r"^[^\x00]*$")
]
PieceIds = Annotated[list[UUID], Field(min_length=1, max_length=MAX_PICTURE_PIECES)]


class PictureOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    piece_ids: PieceIds | None = None
    outfit_id: UUID | None = None
    wish: Wish | None = None

    @model_validator(mode="after")
    def one_outfit(self):
        if (self.piece_ids is None) == (self.outfit_id is None):
            raise ValueError("Supply either piece_ids or outfit_id")
        if self.piece_ids and len(self.piece_ids) != len(set(self.piece_ids)):
            raise ValueError("Each piece must be distinct")
        return self


class PictureCard(BaseModel):
    piece_ids: PieceIds
    outfit_id: UUID | None = None
    wish: Wish | None = None
    try_pieces: bool = False
    small_pieces_differ: bool = False
    preview_revision: str | None = None
    cached_revision: str | None = None
    cached_image_path: str | None = None


class PictureDeclined(Exception):
    def __init__(self, reason: PictureReason):
        self.reason = reason


def picture_failure(reason: PictureReason, may_have_paid: bool) -> dict:
    return {
        "kind": KIND,
        "status": "failed",
        "reason": reason,
        "may_have_paid": may_have_paid,
    }


def picture_revision(preview: OutfitPreview) -> str:
    body = json.dumps([preview.created_at.isoformat(), preview.paths], sort_keys=True)
    return hashlib.sha256(body.encode()).hexdigest()


async def available_pieces(db, user_id, piece_ids) -> bool:
    paths = (
        await db.execute(
            select(ClothingItem.image_path, ClothingItem.medium_path).where(
                ClothingItem.id.in_(piece_ids),
                ClothingItem.user_id == user_id,
                ClothingItem.status == ItemStatus.ready,
                ClothingItem.is_archived.is_(False),
                owned_item(),
            )
        )
    ).all()
    images = ImageService()
    return len(paths) == len(piece_ids) and all(
        full and images.get_image_path(medium or full).is_file() for full, medium in paths
    )


async def current_outfit(db, user_id, outfit_id):
    return await db.scalar(
        select(Outfit.id).where(Outfit.id == outfit_id, Outfit.user_id == user_id)
    ) or await redirected_outfit_id(db, user_id, outfit_id)


async def has_front_photo(service, user_id) -> bool:
    try:
        reference = await service.reference(user_id)
    except HTTPException as error:
        if error.detail == "NO_PREVIEW_PHOTO":
            return False
        raise
    front = reference.paths["front"].get("image_path")
    return bool(front and ImageService().get_image_path(front).is_file())


def bind_picture_tool(lookups, user_id, emit, seen_outfits, card_limit, card_added):
    from app.services.chat_tools import TOOL_TIMEOUT, OfferRefused, failure, offer_refusal

    offered = set()

    async def offer(arguments):
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = PictureOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        requested = args.piece_ids or []
        if args.outfit_id and str(args.outfit_id) not in seen_outfits:
            return offer_refusal(OfferRefused("outfit_unavailable", []))
        if emit is None:
            return failure("unavailable")
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                service = PreviewService(db)
                if not photo_redraw_enabled():
                    return offer_refusal(OfferRefused("drawing_unavailable", requested))
                if not await has_front_photo(service, user_id):
                    return offer_refusal(OfferRefused("no_photo", requested))
                if requested and not await available_pieces(db, user_id, requested):
                    return offer_refusal(OfferRefused("piece_unavailable", requested))
                suggestions = SuggestionService(db)
                key = (
                    await suggestions.identity_key_for_items(user_id, requested, uuid4())
                    if requested
                    else None
                )
                match = await suggestions.find_keyed_outfit(user_id, key) if key else None
                outfit_id = args.outfit_id or (match.id if match else None)
                outfit = await service.outfit(outfit_id, user_id) if outfit_id else None
                if outfit and not await db.scalar(
                    select(Outfit.id).where(Outfit.id == outfit.id, owned_outfit())
                ):
                    return offer_refusal(OfferRefused("outfit_unavailable", requested))
                tried = bool(outfit and await only_try(db, outfit.id))
                actual = (
                    [link.item_id for link in sorted(outfit.items, key=lambda link: link.position)]
                    if outfit
                    else []
                )
                try_pieces = bool(requested and (outfit is None or tried))
                piece_ids = requested if try_pieces else actual
                if (
                    not piece_ids
                    or len(piece_ids) > MAX_PICTURE_PIECES
                    or (
                        set(piece_ids) != set(requested)
                        and not await available_pieces(db, user_id, piece_ids)
                    )
                ):
                    return offer_refusal(OfferRefused("piece_unavailable", piece_ids))
                identity = outfit_id or key
                if identity in offered:
                    return offer_refusal(OfferRefused("already_answered", piece_ids))
                card = PictureCard(
                    outfit_id=outfit_id,
                    piece_ids=piece_ids,
                    wish=args.wish or None,
                    try_pieces=try_pieces,
                    small_pieces_differ=bool(requested and set(requested) != set(piece_ids)),
                )
                if outfit:
                    stored = await db.get(OutfitPreview, outfit.id)
                    if stored and stored.paths:
                        card.preview_revision = picture_revision(stored)
                        if not card.wish and set(piece_ids) == set(actual):
                            saved = await service.saved(outfit.id, user_id, piece_ids)
                            if not saved["stale"]:
                                card.cached_revision = card.preview_revision
                                card.cached_image_path = stored.paths.get("image_path")
        except TimeoutError:
            return failure("timed_out")
        except HTTPException as error:
            if error.status_code == 404:
                return offer_refusal(OfferRefused("outfit_unavailable", requested))
            return failure("unavailable")
        except Exception:
            logger.warning("Chat picture lookup failed")
            return failure("unavailable")
        await emit(
            {
                "kind": EventKind.CARD,
                "card": {
                    "version": 1,
                    "kind": KIND,
                    **card.model_dump(mode="json", exclude_none=True),
                },
            },
            None,
        )
        offered.add(identity)
        card_added()
        instruction = (
            "The existing picture is shown on the card."
            if card.cached_revision
            else "Drawing starts only when the person taps the card."
        )
        if card.small_pieces_differ:
            instruction += " The saved outfit has other small pieces; the card shows these IDs."
        return {
            "data": {
                "shown": True,
                **(
                    {"small_pieces_differ": True, "piece_ids": [str(piece) for piece in piece_ids]}
                    if card.small_pieces_differ
                    else {}
                ),
                "instruction": instruction,
            }
        }

    return BoundTool("Offer the requested outfit picture in the chat.", PictureOffer, offer)


def ready_picture(preview: OutfitPreview, *, paid: bool, request_id=None) -> dict:
    return {
        "kind": KIND,
        "status": "ready",
        "may_have_paid": paid,
        "outfit_id": str(preview.outfit_id),
        "revision": picture_revision(preview),
        "image_path": preview.paths["image_path"],
        **({"request_id": str(request_id)} if request_id else {}),
    }


async def picture_result(db, user_id, card: PictureCard, result) -> dict:
    if result is None:
        if card.cached_revision is None:
            return {"result": None, "day_logged": False}
        result = {
            "kind": KIND,
            "status": "ready",
            "may_have_paid": False,
            "outfit_id": str(card.outfit_id),
            "revision": card.cached_revision,
            "image_path": card.cached_image_path,
        }
    if result["status"] == "failed":
        return result
    outfit_id = UUID(result["outfit_id"])
    request_id = result.get("request_id")
    if request_id:
        row = await db.get(PreviewRequest, (UUID(request_id), user_id))
        if row:
            outfit_id = row.outfit_id
            if result["status"] == "running" and (
                row.status in ("failed", "refused")
                or row.started_at <= datetime.now(UTC) - CLAIM_LIFETIME
            ):
                reason = "refused" if row.status == "refused" else "interrupted"
                return picture_failure(reason, result["may_have_paid"])
        elif result["status"] == "running":
            existing = await current_outfit(db, user_id, outfit_id)
            reason = "failed" if existing else "outfit_deleted"
            return picture_failure(reason, True)
    if result["status"] == "running":
        return result
    outfit_id = await redirected_outfit_id(db, user_id, outfit_id) or outfit_id
    preview = await db.get(OutfitPreview, outfit_id)
    if preview is None and result.get("image_path"):
        preview = await db.scalar(
            select(OutfitPreview).where(
                OutfitPreview.user_id == user_id,
                OutfitPreview.paths["image_path"].astext == result["image_path"],
            )
        )
        if preview is not None:
            outfit_id = preview.outfit_id
    paths = preview.paths if preview and preview.user_id == user_id else {}
    current = {
        "kind": KIND,
        "status": "ready",
        "may_have_paid": result["may_have_paid"],
        "outfit_id": str(outfit_id),
    }
    images = ImageService()
    image_path = paths.get("image_path")
    if not image_path or not images.get_image_path(image_path).is_file():
        return {**current, "status": "deleted"}
    if picture_revision(preview) != result["revision"]:
        return {**current, "status": "redrawn"}
    if await only_try(db, outfit_id):
        current["keep_days"] = TRY_KEPT_FOR.days
    return {
        **current,
        **urls(
            {name: path for name, path in paths.items() if images.get_image_path(path).is_file()}
        ),
    }


async def end_picture(db, event_id, result):
    await db.execute(
        update(ChatEvent)
        .where(ChatEvent.id == event_id, ChatEvent.payload["result"]["status"].astext == "running")
        .values(payload=ChatEvent.payload.op("||")(cast({"result": result}, JSONB)))
    )


async def interrupt_pictures(db):
    await db.execute(
        update(ChatEvent)
        .where(
            ChatEvent.kind == EventKind.CARD,
            ChatEvent.payload["card"]["kind"].astext == KIND,
            ChatEvent.payload["result"]["status"].astext == "running",
        )
        .values(
            payload=ChatEvent.payload.op("||")(
                cast({"result": picture_failure("interrupted", True)}, JSONB)
            )
        )
    )


def failure_reason(error) -> PictureReason:
    if isinstance(error, PictureDeclined):
        return error.reason
    if isinstance(error, (asyncio.CancelledError, TimeoutError)):
        return "interrupted"
    if isinstance(error, PreviewRefused):
        return "refused"
    if isinstance(error, ItemOwnershipError):
        return "pieces_changed"
    if isinstance(error, HTTPException):
        if error.status_code == 429:
            return "too_many"
        match error.detail:
            case "PREVIEW_PIECES_CHANGED" | "Outfit photos required":
                return "pieces_changed"
            case "NO_PREVIEW_PHOTO":
                return "no_photo"
            case "PREVIEW_IN_PROGRESS":
                return "already_drawing"
            case "Outfit not found":
                return "outfit_deleted"
    return "failed"


class PictureRunner:
    def __init__(self, sessions):
        self.sessions = sessions
        self.accepting = True
        self.admission = asyncio.Lock()
        self.tasks: dict[int, asyncio.Task] = {}
        self.preparing: set[int] = set()

    async def close(self):
        from app.services.chat_runner import SHUTDOWN_TIMEOUT

        self.accepting = False
        try:
            async with asyncio.timeout(SHUTDOWN_TIMEOUT):
                async with self.admission:
                    tasks = tuple(self.tasks.values())
                    for task in tasks:
                        task.cancel()
                if tasks:
                    await asyncio.wait(tasks)
        except TimeoutError:
            logger.error("Chat picture shutdown timed out")

    async def launch(self, db, savepoint, event_id, request_id, plan):
        async with self.admission:
            if not self.accepting:
                raise PictureDeclined("interrupted")
            await savepoint.commit()
            await db.commit()
            started = asyncio.Event()
            task = asyncio.create_task(self.draw(event_id, request_id, plan, started))
            self.tasks[event_id] = task
            task.add_done_callback(lambda _task: self.tasks.pop(event_id))
            await started.wait()

    async def draw(self, event_id, request_id, plan, started):
        started.set()
        async with self.sessions() as db:
            service = PreviewService(db)

            async def ready(preview):
                await end_picture(
                    db, event_id, ready_picture(preview, paid=True, request_id=request_id)
                )

            try:
                async with asyncio.timeout(DRAWING_SECONDS):
                    output = await service.run(plan, one_off=True)
                    await finish_before_cancel(
                        service.settle(plan, output, request_id, card_ready=ready)
                    )
            except (Exception, asyncio.CancelledError) as error:
                logger.warning(
                    "Chat picture failed: %s status=%s",
                    type(error).__name__,
                    getattr(getattr(error, "response", None), "status_code", None),
                )
                outcome = failure_reason(error)
                check_outfit = outcome == "outfit_deleted" or (
                    isinstance(error, HTTPException) and error.detail == "Preview changed"
                )

                async def failed():
                    reason = outcome
                    if check_outfit:
                        present = await current_outfit(db, plan.user_id, plan.outfit_id)
                        reason = "failed" if present else "outfit_deleted"
                    await end_picture(db, event_id, picture_failure(reason, True))

                try:
                    await finish_before_cancel(
                        service.fail(
                            plan.user_id, request_id, plan.claim_id, error, card_failed=failed
                        )
                    )
                except Exception:
                    logger.error("Could not settle chat picture")
                if isinstance(error, asyncio.CancelledError):
                    raise


async def prepare_picture(db, user, card):
    from app.api.outfits import _check_studio_kill_switch, _default_occasion

    user_id, outfit_id = user.id, card.outfit_id
    service = PreviewService(db)
    if not photo_redraw_enabled():
        raise PictureDeclined("failed")
    await WearService(db).begin(user)
    if outfit_id:
        await lock_user_and_outfit(db, user_id, outfit_id)
        await service.outfit(outfit_id, user_id)
        if card.try_pieces and not await only_try(db, outfit_id):
            raise PictureDeclined("pieces_changed")
    else:
        await service.lock_user(user_id, key_share=True)
    if not await has_front_photo(service, user_id):
        raise PictureDeclined("no_photo")
    if not await available_pieces(db, user_id, card.piece_ids):
        raise PictureDeclined("pieces_changed")
    if card.try_pieces:
        _check_studio_kill_switch()
        tried = await OutfitTryService(db).try_on(user, card.piece_ids, _default_occasion(user))
        if tried.small_pieces_differ or (outfit_id is not None and tried.outfit.id != outfit_id):
            raise PictureDeclined("pieces_changed")
        if outfit_id is None and not tried.only_try:
            raise PictureDeclined("pieces_changed")
        outfit_id = tried.outfit.id
    if outfit_id is None:
        raise PictureDeclined("outfit_deleted")
    prepared = await service.start(
        outfit_id, user_id, bool(card.wish), note=card.wish, item_ids=card.piece_ids
    )
    preview = await db.get(OutfitPreview, outfit_id)
    if isinstance(prepared, DrawPlan):
        revision = picture_revision(preview) if preview and preview.paths else None
        if revision != card.preview_revision:
            raise PictureDeclined("failed")
        return prepared
    return preview


async def start_picture_card(db, user, event, card, runner):
    user_id = user.id
    event_id = event.id
    result = event.payload.get("result")
    if result or card.cached_revision:
        return await picture_result(db, user_id, card, result)
    if runner is None or not runner.accepting:
        result = picture_failure("interrupted", False)
    elif len(runner.preparing.union(runner.tasks)) >= MAX_DRAWINGS:
        result = picture_failure("too_many", False)
    else:
        runner.preparing.add(event_id)
        try:
            savepoint = await db.begin_nested()
            prepared = await prepare_picture(db, user, card)
            if isinstance(prepared, DrawPlan):
                request_id = uuid4()
                db.add(
                    PreviewRequest(
                        id=request_id,
                        user_id=user_id,
                        outfit_id=prepared.outfit_id,
                        original_outfit_id=prepared.outfit_id,
                        status="running",
                    )
                )
                result = {
                    "kind": KIND,
                    "status": "running",
                    "may_have_paid": True,
                    "outfit_id": str(prepared.outfit_id),
                    "request_id": str(request_id),
                }
                event.payload = {**event.payload, "result": result}
                await finish_before_cancel(
                    runner.launch(db, savepoint, event_id, request_id, prepared)
                )
                return result
            if not runner.accepting:
                raise PictureDeclined("interrupted")
            await savepoint.commit()
            result = ready_picture(prepared, paid=False)
        except (HTTPException, ItemOwnershipError, OSError, PictureDeclined) as error:
            await savepoint.rollback()
            await db.refresh(event)
            result = picture_failure(failure_reason(error), False)
        finally:
            runner.preparing.remove(event_id)
    event.payload = {**event.payload, "result": result}
    await finish_before_cancel(db.commit())
    return await picture_result(db, user_id, card, result)
