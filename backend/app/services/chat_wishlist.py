import asyncio
import json
import logging
from contextlib import nullcontext
from copy import deepcopy
from hashlib import sha256
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, ValidationError, create_model, model_validator
from sqlalchemy import literal_column, select

from app.models.considering import ItemPurchase
from app.models.item import ClothingItem
from app.models.user import User
from app.schemas.considering import ConsideringEdit, PassRequest
from app.services.considering_service import ConsideringService
from app.services.outfit_regroup_service import RegroupBusy, busy_if_locked, combined_outfits
from app.services.wear_service import WearService

logger = logging.getLogger(__name__)


class WishlistChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


WishlistEdits = create_model(
    "WishlistEdits",
    __base__=WishlistChange,
    **{
        name: (
            ConsideringEdit.model_fields[name].annotation,
            deepcopy(ConsideringEdit.model_fields[name]),
        )
        for name in ("name", "notes", "price", "currency", "planned_size")
    },
)


class EditWishlist(WishlistChange):
    kind: Literal["edit"]
    piece_id: UUID
    changes: WishlistEdits

    @model_validator(mode="after")
    def require_changes(self):
        if not self.changes.model_fields_set:
            raise ValueError("Choose a field to change")
        return self


class MoveWishlist(WishlistChange):
    kind: Literal["bought", "restore"]
    piece_id: UUID


class PassWishlist(WishlistChange):
    kind: Literal["passed"]
    piece_id: UUID
    reason: str = deepcopy(PassRequest.model_fields["reason"])


class WishlistOffer(WishlistChange):
    action: Annotated[EditWishlist | MoveWishlist | PassWishlist, Field(discriminator="kind")]


async def wishlist_snapshot(db, user_id, piece_id, *, lock=False):
    query = (
        select(
            ItemPurchase,
            ClothingItem,
            literal_column("item_purchases.xmin::text"),
            literal_column("clothing_items.xmin::text"),
        )
        .join(ClothingItem, ClothingItem.id == ItemPurchase.item_id)
        .where(ItemPurchase.item_id == piece_id, ClothingItem.user_id == user_id)
    )
    if lock:
        query = query.with_for_update(of=(ItemPurchase, ClothingItem)).execution_options(
            populate_existing=True
        )
    return (await db.execute(query)).one_or_none()


def wishlist_hash(purchase, item):
    values = [
        {column.name: getattr(row, column.name) for column in row.__table__.columns}
        for row in (purchase, item)
    ]
    return sha256(json.dumps(values, sort_keys=True, default=str).encode()).hexdigest()


async def apply_wishlist_card(db, user, offer, card):
    try:
        async with busy_if_locked(db) if offer.action.kind == "bought" else nullcontext():
            return await _apply_wishlist_card(db, user, offer, card)
    except RegroupBusy:
        from app.api.considering import purchase_busy_error

        await db.rollback()
        raise purchase_busy_error() from None


async def _apply_wishlist_card(db, user, offer, card):
    action = offer.action
    await WearService(db).begin(user)
    await db.scalar(select(User).where(User.id == user.id).with_for_update(key_share=True))
    snapshot = await wishlist_snapshot(db, user.id, action.piece_id, lock=True)
    if snapshot is None:
        raise HTTPException(404, "Shelf item not found")
    purchase, item, purchase_revision, item_revision = snapshot
    if [purchase_revision, item_revision] != card.get("revisions") or wishlist_hash(
        purchase, item
    ) != card.get("state_hash"):
        raise HTTPException(409, "This has changed. Ask again.")
    service = ConsideringService(db)
    result = {"kind": "wishlist_action", "action": action.kind}
    if action.kind == "edit":
        await service.edit(
            user.id, action.piece_id, action.changes.model_dump(exclude_unset=True, mode="json")
        )
    elif action.kind == "bought":
        _purchase, regrouped = await service.buy(user, action.piece_id)
        result["combined"] = sum(
            1 + len(group["from_ids"]) for group in combined_outfits(regrouped.plan)
        )
        db.info["chat_purchase_relearn"] = (user.id, regrouped.pairs)
    elif action.kind == "passed":
        await service.transition(user.id, action.piece_id, "passed", action.reason)
    else:
        await service.transition(user.id, action.piece_id, "considering")
    return result, None


def bind_wishlist_tools(tools, lookups, user_id, emit, card_limit, card_added):
    from app.models.chat import EventKind
    from app.services.chat_connection import BoundTool
    from app.services.chat_piece_actions import bounded_values
    from app.services.chat_runner import event_size
    from app.services.chat_store import MAX_EVENT_BYTES
    from app.services.chat_tools import (
        TOOL_TIMEOUT,
        OfferRefused,
        failure,
        offer_refusal,
        untrusted,
    )

    seen: set[str] = set()
    offered: set[UUID] = set()
    original = tools["wishlist"]

    async def remember(arguments: dict) -> dict:
        result = await original.run(arguments)
        seen.update(piece["id"] for piece in result.get("data", {}).get("pieces", []))
        return result

    async def offer(arguments: dict) -> dict:
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = WishlistOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        action = args.action
        if str(action.piece_id) not in seen:
            return offer_refusal(OfferRefused("piece_unavailable", [action.piece_id]))
        if action.piece_id in offered:
            return offer_refusal(OfferRefused("combine_actions", [action.piece_id]))
        if emit is None:
            return failure("unavailable")
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                snapshot = await wishlist_snapshot(db, user_id, action.piece_id)
                if snapshot is None:
                    return offer_refusal(OfferRefused("piece_unavailable", [action.piece_id]))
                purchase, item, purchase_revision, item_revision = snapshot
                if (
                    (action.kind in ("bought", "passed") and purchase.state != "considering")
                    or (action.kind == "restore" and purchase.state != "passed")
                    or (action.kind == "edit" and purchase.state == "bought")
                ):
                    return offer_refusal(OfferRefused("piece_unavailable", [action.piece_id]))
                old_values = {}
                if action.kind == "edit":
                    for name in action.changes.model_fields_set:
                        value = getattr(item if name in ("name", "notes") else purchase, name)
                        old_values[name] = (
                            str(value) if name == "price" and value is not None else value
                        )
                old_values, _hashes = bounded_values(old_values)
                card = {
                    "version": 1,
                    "kind": "wishlist_action",
                    **args.model_dump(mode="json", exclude_unset=True),
                    "piece_name": untrusted(item.name or item.type),
                    "old_values": old_values,
                    "revisions": [purchase_revision, item_revision],
                    "state_hash": wishlist_hash(purchase, item),
                }
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat wishlist offer validation failed")
            return failure("unavailable")
        if event_size({"card": card}) > MAX_EVENT_BYTES:
            return offer_refusal(OfferRefused("bad_text", [action.piece_id]))
        await emit({"kind": EventKind.CARD, "card": card}, None)
        card_added()
        offered.add(action.piece_id)
        return {
            "data": {
                "shown": True,
                "instruction": "The action is only done when the person taps the card.",
            }
        }

    return {
        "wishlist": BoundTool(original.description, original.arguments, remember),
        "offer_wishlist_action": BoundTool(
            "Offer the requested wishlist action for confirmation. If no reason was given, ask the person for one before passing a piece.",
            WishlistOffer,
            offer,
        ),
    }
