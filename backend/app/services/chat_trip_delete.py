import asyncio
import logging
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select

from app.models.user import User
from app.services.trip_delete_preview import preview_trip_delete, trip_snapshot
from app.services.trip_service import TripService
from app.services.wear_service import WearService

logger = logging.getLogger(__name__)


class TripDeleteOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    trip_id: UUID


async def apply_trip_delete_card(db, user, offer, card):
    await WearService(db).begin(user)
    await db.scalar(select(User).where(User.id == user.id).with_for_update(key_share=True))
    snapshot = await trip_snapshot(db, user.id, offer.trip_id, lock=True)
    if snapshot is None:
        raise HTTPException(404, "Trip not found")
    _trip, revision = snapshot
    if revision != card.get("revision"):
        raise HTTPException(409, "This has changed. Ask again.")
    preview = await preview_trip_delete(db, user, offer.trip_id)
    if preview is None or any(card.get(key) != value for key, value in preview.items()):
        raise HTTPException(409, "This has changed. Ask again.")
    service = TripService(db)
    if not await service.delete(user, offer.trip_id, commit=False):
        raise HTTPException(404, "Trip not found")
    db.info["chat_trip_delete"] = service
    return {"kind": "trip_delete"}, None


def bind_trip_delete_tools(tools, lookups, sessions, user_id, emit, card_limit, card_added):
    from app.models.chat import EventKind
    from app.services.chat_connection import BoundTool
    from app.services.chat_tools import (
        TOOL_TIMEOUT,
        OfferRefused,
        failure,
        offer_refusal,
        untrusted,
    )

    seen: set[str] = set()
    offered = False
    original = tools["find_trips"]

    async def remember(arguments):
        result = await original.run(arguments)
        seen.update(trip["id"] for trip in result.get("data", {}).get("trips", []))
        return result

    async def offer(arguments):
        nonlocal offered
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = TripDeleteOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if offered:
            return offer_refusal(OfferRefused("delete_limit", []))
        if str(args.trip_id) not in seen:
            return offer_refusal(OfferRefused("trip_unavailable", []))
        if emit is None:
            return failure("unavailable")
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), sessions() as db:
                user = await lookups.user(db)
                await WearService(db).begin(user)
                await db.scalar(
                    select(User).where(User.id == user_id).with_for_update(key_share=True)
                )
                snapshot = await trip_snapshot(db, user_id, args.trip_id, lock=True)
                if snapshot is None:
                    return offer_refusal(OfferRefused("trip_unavailable", []))
                trip, revision = snapshot
                card = {
                    "version": 1,
                    "kind": "trip_delete",
                    "trip_id": str(trip.id),
                    "destination": untrusted(trip.destination),
                    "start_date": str(trip.start_date),
                    "end_date": str(trip.end_date),
                    "planned_days": len(trip.days),
                    "revision": revision,
                }
                preview = await preview_trip_delete(db, user, args.trip_id)
                if preview is None:
                    return offer_refusal(OfferRefused("trip_unavailable", []))
                card.update(preview)
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat trip deletion offer failed")
            return failure("unavailable")
        await emit({"kind": EventKind.CARD, "card": card}, None)
        card_added()
        offered = True
        return {
            "data": {
                "shown": True,
                "instruction": "The trip is deleted only when the person taps the card.",
            }
        }

    return {
        "find_trips": BoundTool(original.description, original.arguments, remember),
        "offer_trip_delete": BoundTool(
            "Offer to delete the requested trip.", TripDeleteOffer, offer
        ),
    }
