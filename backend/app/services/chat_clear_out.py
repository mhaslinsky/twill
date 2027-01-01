from datetime import datetime
from uuid import UUID

from fastapi import HTTPException
from pydantic import ConfigDict
from sqlalchemy import select

from app.models.considering import owned_item
from app.models.item import ClothingItem
from app.models.item_review import ItemReview
from app.models.user import User
from app.schemas.clear_out import ClearOutAnswer
from app.services.clear_out_service import ClearOutService, answerable
from app.services.wear_service import WearService


class ClearOutOffer(ClearOutAnswer):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID


def answer_snapshot(review):
    if review is None:
        return None
    return {
        "outcome": review.outcome,
        "reason": review.reason,
        "answered_at": review.answered_at.isoformat(),
    }


async def offer_snapshot(db, user_id, item_id):
    item = await db.scalar(
        select(ClothingItem).where(
            ClothingItem.id == item_id, ClothingItem.user_id == user_id, owned_item()
        )
    )
    if item is None:
        return False, None
    review = await db.get(ItemReview, item_id)
    if not answerable(item, review.answered_at if review else None):
        return False, None
    return True, answer_snapshot(review)


async def lock_answer(db, user, item_id):
    await WearService(db).begin(user)
    await db.scalar(select(User).where(User.id == user.id).with_for_update(key_share=True))
    service = ClearOutService(db)
    await service._locked(user, item_id)
    review = await db.get(ItemReview, item_id, populate_existing=True)
    return service, review


async def apply_clear_out_card(db, user, offer, card):
    service, current = await lock_answer(db, user, offer.item_id)
    if answer_snapshot(current) != card.get("old_answer"):
        raise HTTPException(409, "This has changed. Ask again.")
    answer = await service.answer(user, offer.item_id, offer.outcome, offer.reason)
    return {
        "kind": "clear_out",
        "item_id": str(offer.item_id),
        "answered_at": answer.answered_at.isoformat(),
    }, None


async def undo_clear_out_card(db, user, offer, result):
    service, _current = await lock_answer(db, user, offer.item_id)
    try:
        answered_at = datetime.fromisoformat(result["answered_at"])
    except (KeyError, TypeError, ValueError):
        raise HTTPException(409, "This has changed. Ask again.") from None
    await service.undo(user, offer.item_id, expected_answered_at=answered_at)
    return {**result, "undone": True}


async def clear_out_result(db, user_id, result):
    if result.get("undone"):
        return result
    review = await db.get(ItemReview, UUID(result["item_id"]), populate_existing=True)
    if review is None:
        item = await db.get(ClothingItem, UUID(result["item_id"]))
        return (
            {**result, "undone": True}
            if item and item.user_id == user_id
            else {**result, "changed": True}
        )
    if review.user_id != user_id or review.answered_at.isoformat() != result["answered_at"]:
        return {**result, "changed": True}
    return result
