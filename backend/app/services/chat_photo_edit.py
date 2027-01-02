import asyncio
import logging
from hashlib import sha256
from typing import Literal
from uuid import UUID

from arq import create_pool
from fastapi import HTTPException
from pydantic import ConfigDict, ValidationError, model_validator
from sqlalchemy import select

from app.models.chat import ChatEvent, EventKind
from app.models.considering import owned_item
from app.models.item import ClothingItem, ItemStatus
from app.models.user import User
from app.schemas.item import RemoveBackgroundRequest
from app.services import item_photo_edit as edits
from app.services import photo_redraw_service as photos
from app.services.chat_connection import BoundTool
from app.services.image_service import ImageService
from app.services.item_service import ItemService
from app.services.wear_service import WearService
from app.utils.photo_urls import image_url

logger = logging.getLogger(__name__)

KIND = "photo_edit"
CHANGED = "This has changed. Ask again."
CHOICES = {"show_photo": "original", "show_ai_picture": "redrawn"}
ROTATIONS = {"rotate_left": "ccw", "rotate_right": "cw"}


class PhotoEditOffer(RemoveBackgroundRequest):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID
    action: Literal[
        "rotate_left",
        "rotate_right",
        "remove_background",
        "restore_original",
        "show_photo",
        "show_ai_picture",
    ]

    @model_validator(mode="after")
    def color_only_for_background(self):
        if self.bg_color is not None and self.action != "remove_background":
            raise ValueError("Only background removal accepts a color")
        return self


def photo_hash(item):
    source = photos.active_photo_source(item.photo_redraw or {})
    edits.require_image(item)
    try:
        revision = ImageService().get_image_path(item.image_path).stat()
    except FileNotFoundError:
        raise HTTPException(400, edits.NO_IMAGE) from None
    # Some piece-page edits replace an image atomically at the same path.
    return sha256(
        f"{item.image_path}\0{source}\0{revision.st_ino}\0{revision.st_mtime_ns}".encode()
    ).hexdigest()


def check_photo_edit(item, action):
    edits.refuse_archived(item)
    edits.require_image(item)
    edits.refuse_during_image_job(item)
    edits.refuse_during_redraw(item)
    if action == "remove_background" and item.status == ItemStatus.processing:
        raise HTTPException(409, edits.IMAGE_JOB_BUSY)
    if action == "restore_original":
        edits.require_backup(item)
    if action in CHOICES:
        redraw = item.photo_redraw or {}
        choice = CHOICES[action]
        if not redraw.get(choice):
            raise HTTPException(400, photos.PHOTO_UNAVAILABLE)
        active = photos.active_photo_source(redraw)
        if active == ("photo" if choice == "original" else "drawing"):
            raise HTTPException(409, "That picture already shows")


def bind_photo_edit_tool(lookups, user_id, emit, seen, offered, card_limit, card_added):
    from app.services.chat_tools import TOOL_TIMEOUT, OfferRefused, failure, offer_refusal

    async def offer(arguments):
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = PhotoEditOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if not seen(str(args.item_id)):
            return offer_refusal(OfferRefused("piece_unavailable", [args.item_id]))
        if args.item_id in offered:
            return offer_refusal(OfferRefused("combine_actions", [args.item_id]))
        if emit is None:
            return failure("unavailable")
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                item = await ItemService(db).get_by_id(args.item_id, user_id)
                if item is None or item.is_archived:
                    return offer_refusal(OfferRefused("piece_unavailable", [args.item_id]))
                await asyncio.to_thread(check_photo_edit, item, args.action)
                card = {
                    "version": 1,
                    "kind": KIND,
                    **args.model_dump(mode="json", exclude_none=True),
                    "piece_name": item.name,
                    "piece_type": item.type,
                    "piece_image_url": image_url(item.image_path),
                    "expected_image_hash": await asyncio.to_thread(photo_hash, item),
                }
        except HTTPException as error:
            reason = {
                edits.NO_IMAGE: "no_photo",
                edits.NO_BACKUP: "no_original_photo",
                edits.IMAGE_JOB_BUSY: "image_job_running",
                edits.REDRAW_BUSY: "redraw_running",
                photos.PHOTO_UNAVAILABLE: "photo_unavailable",
                "That picture already shows": "photo_already_shown",
            }.get(error.detail, "piece_unavailable")
            return offer_refusal(OfferRefused(reason, [args.item_id]))
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat photo edit lookup failed")
            return failure("unavailable")
        await emit({"kind": EventKind.CARD, "card": card}, None)
        card_added()
        offered.add(args.item_id)
        return {
            "data": {
                "shown": True,
                "instruction": "The person must tap the card to edit the photo.",
            }
        }

    return BoundTool(
        "Offer one requested edit to the current piece photo. Find the piece with search_closet "
        "first, or use wishlist for a wishlist piece. Never say it happened before confirmation.",
        PhotoEditOffer,
        offer,
    )


async def lock_job_card(db, event_id, job_id):
    event = await db.scalar(
        select(ChatEvent)
        .where(ChatEvent.id == event_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if event is None:
        return None
    result = event.payload.get("result") or {}
    if (
        result.get("kind") == KIND
        and result.get("status") == "started"
        and result.get("job_id") == job_id
    ):
        return event
    return None


def save_result(event, result):
    event.payload = {**event.payload, "result": result}


def finish_job_card(event, status):
    if event is not None:
        result = {**event.payload["result"], "status": status}
        result.pop("job_id")
        save_result(event, result)


async def photo_edit_result(db, user_id, event, result):
    if not result or result["status"] != "started":
        return result or {"result": None}
    job_id = await db.scalar(
        select(ClothingItem.ai_job_id).where(
            ClothingItem.id == UUID(result["item_id"]), ClothingItem.user_id == user_id
        )
    )
    if job_id != result["job_id"]:
        payload = await db.scalar(select(ChatEvent.payload).where(ChatEvent.id == event.id))
        if payload and payload["result"]["status"] != "started":
            return payload["result"]
        return {**result, "status": "failed"}
    return result


async def start_background_removal(db, user_id, item, event, offer, result):
    item_id, event_id = item.id, event.id
    claim = await edits.claim_background_removal(db, item, user_id)
    started = {**result, "status": "started", "job_id": claim.job_id}
    save_result(event, started)
    try:
        await db.commit()
    except Exception:
        await db.rollback()
        committed = await lock_job_card(db, event_id, claim.job_id)
        await db.rollback()
        if committed is None:
            raise
    try:
        await edits.enqueue_background_removal(
            create_pool, item_id, offer.bg_color, claim, card_event_id=event_id
        )
    except HTTPException:
        failed = await lock_job_card(db, event_id, claim.job_id)
        if failed is not None:
            await ItemService(db).release_image_job_claim(item_id, claim)
            finish_job_card(failed, "not_started")
        await db.commit()
        payload = await db.scalar(select(ChatEvent.payload).where(ChatEvent.id == event_id))
        return payload["result"] if payload else {**result, "status": "not_started"}
    return started


async def apply_photo_edit_card(db, user, event, offer):
    previous = event.payload.get("result")
    if previous and previous["status"] != "not_started":
        return await photo_edit_result(db, user.id, event, previous)
    await WearService(db).begin(user)
    await db.scalar(select(User.id).where(User.id == user.id).with_for_update(key_share=True))
    item = await ItemService(db).get_by_id(offer.item_id, user.id)
    if item is None:
        raise HTTPException(404, "Item not found")
    item = await photos.lock_photo(db, item)
    if item.is_archived:
        raise HTTPException(409, CHANGED)
    try:
        current_hash = await asyncio.to_thread(photo_hash, item)
    except HTTPException:
        raise HTTPException(409, CHANGED) from None
    if current_hash != event.payload["card"].get("expected_image_hash"):
        raise HTTPException(409, CHANGED)
    check_photo_edit(item, offer.action)
    owned = await db.scalar(select(owned_item()).where(ClothingItem.id == item.id))
    result = {"kind": KIND, "status": "done", "item_id": str(item.id), "wishlist": not owned}
    if offer.action == "remove_background":
        return await start_background_removal(db, user.id, item, event, offer, result)
    save_result(event, result)
    if offer.action in ROTATIONS:
        await edits.rotate_photo(db, item, ROTATIONS[offer.action])
    elif offer.action == "restore_original":
        await edits.restore_photo(db, item, fresh_copy=True)
    else:
        await edits.choose_photo(db, item, CHOICES[offer.action])
    return result
