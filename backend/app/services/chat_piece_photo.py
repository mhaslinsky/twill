import asyncio
import json
import logging
from dataclasses import dataclass
from functools import partial
from hashlib import sha256
from typing import Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator
from sqlalchemy import Text, cast, or_, select, text

from app import database
from app.api.items import (
    DuplicateUpload,
    additional_image_position,
    create_additional_image,
    create_uploaded_row,
    enqueue_uploaded_item,
    set_primary_image,
)
from app.config import get_settings
from app.models.chat import ChatEvent, ChatPhoto, ConnectionKind, EventKind
from app.models.considering import ItemPurchase, owned_item
from app.models.item import ClothingItem, ItemImage
from app.models.user import User
from app.schemas.item import ItemCreate
from app.services.chat_connection import BoundTool
from app.services.chat_photo_access import chat_photo_data, chat_photo_fingerprint, owned_chat_photo
from app.services.image_service import ImageService
from app.services.item_delete_service import LOCK_TIMEOUT
from app.services.item_service import ItemService
from app.services.photo_redraw_service import active_photo_source, lock_photo
from app.services.preview_service import finish_before_cancel
from app.services.wear_service import WearService
from app.utils.garment_vocabulary import COLORS, TYPES, canonical_color
from app.utils.photo_urls import image_url

logger = logging.getLogger(__name__)


class PiecePhotoOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    photo_id: UUID
    name: str | None = Field(None, max_length=100)
    type: str | None = Field(None, max_length=50)
    color: str | None = Field(None, max_length=50)
    brand: str | None = Field(None, max_length=100)
    notes: str | None = None

    @field_validator("name", "type", "color", "brand", mode="before")
    @classmethod
    def strip_details(cls, value):
        return value.strip() if isinstance(value, str) else value


class ExistingPiecePhotoOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    photo_id: UUID
    item_id: UUID
    purpose: Literal["extra", "primary"]


def bind_piece_photo_tools(
    lookups, user_id, emit, chat_id, connection_kind, card_limit, card_added
):
    from app.services.chat_tools import TOOL_TIMEOUT, OfferRefused, failure, offer_refusal
    from app.services.chat_wishlist_photo import KIND as WISHLIST_KIND
    from app.services.chat_wishlist_photo import TOOL as WISHLIST_TOOL
    from app.services.chat_wishlist_photo import WishlistPhotoOffer

    if connection_kind != ConnectionKind.OWN_KEY:
        return {}
    offered = set()
    offered_existing = set()
    offered_primary = set()

    async def offer_new_piece(arguments, model, kind):
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = model.model_validate(arguments)
            ItemCreate(type=args.type or "unknown", primary_color=args.color)
        except ValidationError:
            return failure("invalid_arguments")
        if args.type and args.type not in TYPES:
            return {**offer_refusal(OfferRefused("invalid_piece_type", [])), "valid_types": TYPES}
        if args.color:
            args.color = canonical_color(args.color)
            if args.color not in COLORS:
                return {**offer_refusal(OfferRefused("invalid_color", [])), "valid_colors": COLORS}
        if args.photo_id in offered:
            return offer_refusal(OfferRefused("already_answered", []))
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                photo = await db.scalar(
                    owned_chat_photo(args.photo_id, user_id, chat_id, ChatPhoto.id)
                )
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat piece photo lookup failed")
            return failure("unavailable")
        if photo is None:
            return offer_refusal(OfferRefused("photo_unavailable", []))
        if emit is None:
            return failure("unavailable")
        card = {
            "version": 1,
            "kind": kind,
            **args.model_dump(mode="json", exclude_none=True),
        }
        from app.services.chat_store import MAX_EVENT_BYTES

        largest_result = {
            "kind": kind,
            "status": "wishlist_duplicate",
            "item_id": str(UUID(int=0)),
        }
        if (
            len(json.dumps({"card": card, "result": largest_result}, ensure_ascii=False).encode())
            > MAX_EVENT_BYTES
        ):
            return offer_refusal(OfferRefused("bad_text", []))
        await emit({"kind": EventKind.CARD, "card": card}, None)
        card_added()
        offered.add(args.photo_id)
        return {
            "data": {
                "shown": True,
                "instruction": "The piece is created only when the person taps the card.",
            }
        }

    async def offer_photo_for_piece(arguments):
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = ExistingPiecePhotoOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if (args.photo_id, args.purpose) in offered_existing or (
            args.purpose == "primary" and args.item_id in offered_primary
        ):
            return offer_refusal(OfferRefused("already_answered", []))
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                photo = await db.scalar(
                    owned_chat_photo(args.photo_id, user_id, chat_id, ChatPhoto.id)
                )
                piece = await db.scalar(
                    select(ClothingItem).where(
                        ClothingItem.id == args.item_id,
                        ClothingItem.user_id == user_id,
                        ClothingItem.is_archived.is_(False),
                        owned_item(),
                    )
                )
                if piece is not None:
                    piece_name, piece_type, image_path = piece.name, piece.type, piece.image_path
                    photo_source = active_photo_source(piece.photo_redraw or {})
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat piece photo lookup failed")
            return failure("unavailable")
        if photo is None:
            return offer_refusal(OfferRefused("photo_unavailable", []))
        if piece is None:
            return offer_refusal(OfferRefused("piece_unavailable", [args.item_id]))
        if emit is None:
            return failure("unavailable")
        card = {
            "version": 1,
            "kind": "piece_photo_attach",
            **args.model_dump(mode="json"),
            "piece_name": piece_name,
            "piece_type": piece_type,
            "piece_image_url": image_url(image_path),
            "piece_photo_source": photo_source,
        }
        if args.purpose == "primary":
            card["expected_image_hash"] = sha256(
                f"{image_path}\0{photo_source}".encode()
            ).hexdigest()
        await emit({"kind": EventKind.CARD, "card": card}, None)
        card_added()
        offered_existing.add((args.photo_id, args.purpose))
        if args.purpose == "primary":
            offered_primary.add(args.item_id)
        return {
            "data": {
                "shown": True,
                "instruction": "The photo is saved only when the person taps the card.",
            }
        }

    return {
        "offer_piece_from_photo": BoundTool(
            "Offer to add a chat photo as a new piece.",
            PiecePhotoOffer,
            partial(offer_new_piece, model=PiecePhotoOffer, kind="piece_photo_create"),
        ),
        WISHLIST_TOOL: BoundTool(
            "Offer to add a chat photo or screenshot to the wishlist with supplied shop details.",
            WishlistPhotoOffer,
            partial(offer_new_piece, model=WishlistPhotoOffer, kind=WISHLIST_KIND),
        ),
        "offer_photo_for_piece": BoundTool(
            "Only when asked, offer to add one chat photo to an existing piece or make it "
            "primary. Find the piece with search_closet first. Never say it is saved before "
            "the person taps the card.",
            ExistingPiecePhotoOffer,
            offer_photo_for_piece,
        ),
    }


async def recover_photo_commit(db, user_id, event_id, paths, result=None):
    try:
        await db.rollback()
    except Exception:
        logger.warning("Could not roll back chat photo transaction")
        return None
    if not paths:
        return None
    try:
        async with database.async_session_maker() as fresh:
            await fresh.execute(
                text("SELECT set_config('lock_timeout', :timeout, true)"), {"timeout": LOCK_TIMEOUT}
            )
            payload = await fresh.scalar(
                select(ChatEvent.payload).where(ChatEvent.id == event_id).with_for_update()
            )
            photo_paths = [value for key, value in paths.items() if key != "image_hash"]
            image_references = or_(
                ItemImage.image_path.in_(photo_paths),
                ItemImage.medium_path.in_(photo_paths),
                ItemImage.thumbnail_path.in_(photo_paths),
            )
            found = await fresh.scalar(
                select(ClothingItem.id)
                .where(
                    ClothingItem.user_id == user_id,
                    or_(
                        ClothingItem.image_path.in_(photo_paths),
                        ClothingItem.medium_path.in_(photo_paths),
                        ClothingItem.thumbnail_path.in_(photo_paths),
                        ClothingItem.original_image_path.in_(photo_paths),
                        *(
                            cast(ClothingItem.photo_redraw, Text).contains(path, autoescape=True)
                            for path in photo_paths
                        ),
                        ClothingItem.id.in_(select(ItemImage.item_id).where(image_references)),
                    ),
                )
                .limit(1)
            )
            if found is not None:
                return payload.get("result") if payload else result
            ImageService().delete_images({path: path for path in photo_paths})
    except Exception:
        logger.warning("Could not verify chat photo storage after a failed save")
    return None


@dataclass(frozen=True)
class PreparedPiecePhoto:
    data: bytes
    variants: tuple[str, dict[str, bytes]]
    prepared_fingerprint: str


async def prepare_piece_photo_card(db, user_id, event, offer):
    data = await chat_photo_data(db, user_id, event, offer.photo_id)
    fingerprint = (
        await chat_photo_fingerprint(db, user_id, event, offer.photo_id)
        if isinstance(offer, PiecePhotoOffer)
        else None
    )

    def prepare():
        images = ImageService()
        if not images.validate_image(data, "image/jpeg"):
            raise HTTPException(400, "Invalid image file")
        prepared_fingerprint, variants = images.prepare_variants(data, "chat.jpg")
        return PreparedPiecePhoto(
            data, (fingerprint or prepared_fingerprint, variants), prepared_fingerprint
        )

    return await asyncio.to_thread(prepare)


async def create_piece_photo_card(db, user, event, offer, prepared, *, purchase=None):
    user_id, event_id = user.id, event.id
    kind = event.payload["card"]["kind"]
    data = await chat_photo_data(db, user_id, event, offer.photo_id)
    if data != prepared.data:
        raise HTTPException(409, "Photo changed")
    await WearService(db).begin(user)
    await db.scalar(select(User).where(User.id == user_id).with_for_update(key_share=True))
    paths = {}
    result = None
    try:
        try:
            items = ItemService(db)
            original_fingerprint, _variants = prepared.variants
            existing = await items.find_duplicate_by_hash(user_id, original_fingerprint)
            if existing is None and prepared.prepared_fingerprint != original_fingerprint:
                existing = await items.find_duplicate_by_hash(
                    user_id, prepared.prepared_fingerprint
                )
            if existing:
                raise DuplicateUpload(existing.id)
            paths = await asyncio.to_thread(
                ImageService().store_variants, user_id, prepared.variants
            )
        except DuplicateUpload as duplicate:
            existing_purchase = await db.get(ItemPurchase, duplicate.item_id)
            result = {
                "kind": kind,
                "status": "wishlist_duplicate"
                if existing_purchase and existing_purchase.state in ("considering", "passed")
                else "duplicate",
                "item_id": str(duplicate.item_id),
            }
            event.payload = {**event.payload, "result": result}
            await db.commit()
            return result
        item_data = ItemCreate(
            type=offer.type or "unknown",
            name=offer.name,
            brand=offer.brand,
            notes=offer.notes,
            primary_color=offer.color,
            colors=[offer.color] if offer.color else None,
        )
        item = await create_uploaded_row(db, user, item_data, paths, purchase=purchase)
        if not get_settings().effective_ai_vision_enabled:
            item = await ItemService(db).mark_pending(item, set_ready=True)
        result = {"kind": kind, "status": "created", "item_id": str(item.id)}
        event.payload = {**event.payload, "result": result}
        await db.commit()
    except BaseException:
        recovered = await finish_before_cancel(
            recover_photo_commit(db, user_id, event_id, paths, result)
        )
        if recovered is None:
            raise
        if recovered["status"] == "created" and get_settings().effective_ai_vision_enabled:
            async with database.async_session_maker() as fresh:
                item = await fresh.get(ClothingItem, UUID(recovered["item_id"]))
                if item is not None:
                    await enqueue_uploaded_item(fresh, item, paths)
        return recovered
    if get_settings().effective_ai_vision_enabled:
        await enqueue_uploaded_item(db, item, paths)
    return result


async def attach_piece_photo_card(db, user, event, offer, prepared):
    user_id, event_id = user.id, event.id
    data = await chat_photo_data(db, user_id, event, offer.photo_id)
    if data != prepared.data:
        raise HTTPException(409, "Photo changed")
    await WearService(db).begin(user)
    await db.scalar(select(User).where(User.id == user_id).with_for_update(key_share=True))
    item = await ItemService(db).get_by_id(offer.item_id, user_id)
    if item is None:
        raise HTTPException(404, "Item not found")
    item = await lock_photo(db, item)
    eligible = await db.scalar(
        select(ClothingItem.id).where(
            ClothingItem.id == item.id,
            ClothingItem.user_id == user_id,
            ClothingItem.is_archived.is_(False),
            owned_item(),
        )
    )
    if eligible is None:
        raise HTTPException(409, "This has changed. Ask again.")
    current_source = active_photo_source(item.photo_redraw or {})
    current_photo_hash = sha256(f"{item.image_path}\0{current_source}".encode()).hexdigest()
    if offer.purpose == "primary" and current_photo_hash != event.payload["card"].get(
        "expected_image_hash"
    ):
        raise HTTPException(409, "This has changed. Ask again.")
    position = await additional_image_position(db, item.id)
    paths = {}
    result = {"kind": "piece_photo_attach", "purpose": offer.purpose, "item_id": str(item.id)}
    try:
        paths = await asyncio.to_thread(ImageService().store_variants, user_id, prepared.variants)
        added = await create_additional_image(db, item.id, paths, position)
        if offer.purpose == "primary":
            await set_primary_image(item.id, added.id, db, user)
        event.payload = {**event.payload, "result": result}
        await db.commit()
    except BaseException:
        recovered = await finish_before_cancel(
            recover_photo_commit(db, user_id, event_id, paths, result)
        )
        if recovered is None:
            raise
        return recovered
    return result
