import logging
from datetime import UTC, datetime
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select

from app.models.chat import Chat, ChatEvent, ChatPhoto, ChatTurn, EventKind
from app.services.inspiration_service import InspirationService
from app.services.photo_redraw_service import stale_claim
from app.utils.rate_limit import rate_limit_by_user

logger = logging.getLogger(__name__)


class InspirationAddOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    photo_id: UUID


class InspirationDeleteOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    import_id: UUID


async def delete_inspiration_card(db, user, offer, card):
    from app.api.inspiration import prepare_inspiration_delete

    look = card.get("look")
    revision = card.get("revision")
    if not isinstance(look, dict) or not isinstance(revision, str):
        raise HTTPException(404, "Card not found")
    path, kept = await prepare_inspiration_delete(offer.import_id, db, user, (look, revision))
    db.info["chat_inspiration_image"] = path
    return {"kind": "inspiration_delete", "kept_outfit": kept}, None


async def chat_photo_data(db, user_id, event, photo_id):
    card_chat = select(ChatTurn.chat_id).where(ChatTurn.id == event.turn_id).scalar_subquery()
    data = await db.scalar(
        select(ChatPhoto.data)
        .join(ChatTurn, ChatTurn.id == ChatPhoto.turn_id)
        .join(Chat, Chat.id == ChatTurn.chat_id)
        .where(ChatPhoto.id == photo_id, Chat.user_id == user_id, Chat.id == card_chat)
    )
    if data is None:
        raise HTTPException(404, "Photo not found")
    return data


def inspiration_result(result):
    if result.get("status") == "running" and stale_claim(result):
        return {**result, "status": "failed"}
    return result


async def add_inspiration_card(db, user, event, offer):
    data = await chat_photo_data(db, user.id, event, offer.photo_id)
    await rate_limit_by_user(str(user.id), "inspiration", max_requests=5, window_seconds=60)
    event.payload = {
        **event.payload,
        "result": {
            "kind": "inspiration_add",
            "status": "running",
            "started_at": datetime.now(UTC).isoformat(),
        },
    }
    await db.commit()
    try:
        await InspirationService(db).create(user, data, card_event=event)
        return event.payload["result"]
    except Exception as error:
        from app.api.inspiration import inspiration_error

        logger.warning("Chat inspiration analysis failed")
        event_id = event.id
        await db.rollback()
        current = await db.get(ChatEvent, event_id, with_for_update=True)
        if current is None:
            raise HTTPException(404, "Card not found") from None
        mapped = inspiration_error(error)
        result = {
            "kind": "inspiration_add",
            "status": "failed",
            "error_status": mapped.status_code if mapped else 502,
        }
        current.payload = {**current.payload, "result": result}
        await db.commit()
        return result


def bind_inspiration_tools(
    lookups, user_id, emit, chat_id, connection_kind, card_limit, card_added
):
    from pydantic import ValidationError

    from app.models.chat import ConnectionKind
    from app.services.chat_connection import BoundTool
    from app.services.chat_tools import (
        MAX_RESULT_BYTES,
        PAGE_LIMIT,
        OfferRefused,
        OffsetQuery,
        encoded_size,
        failure,
        offer_refusal,
    )

    tools = {}
    offered_photos: set[UUID] = set()
    offered_inspirations: set[UUID] = set()

    async def chat_photos(arguments: dict) -> dict:
        try:
            args = OffsetQuery.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if connection_kind != ConnectionKind.OWN_KEY or chat_id is None:
            return {"error": "photos_unsupported"}
        async with lookups.read() as db:
            rows = (
                await db.execute(
                    select(ChatPhoto.id, ChatPhoto.turn_id, ChatPhoto.position)
                    .join(ChatTurn, ChatTurn.id == ChatPhoto.turn_id)
                    .join(Chat, Chat.id == ChatTurn.chat_id)
                    .where(Chat.id == chat_id, Chat.user_id == user_id)
                    .order_by(ChatTurn.created_at, ChatPhoto.position)
                    .offset(args.offset)
                    .limit(PAGE_LIMIT + 1)
                )
            ).all()
        data = {
            "photos": [
                {"id": str(row.id), "turn_id": str(row.turn_id), "position": row.position + 1}
                for row in rows[:PAGE_LIMIT]
            ]
        }
        if len(rows) > PAGE_LIMIT:
            data["next_offset"] = args.offset + PAGE_LIMIT
        return {"data": data}

    async def inspiration_looks(arguments: dict) -> dict:
        try:
            args = OffsetQuery.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        async with lookups.read() as db:
            looks = await InspirationService(db).list_looks(user_id)
        page = looks[args.offset : args.offset + PAGE_LIMIT]
        data = {"looks": [{"id": look["id"], "untrusted_text": look["slots"]} for look in page]}
        if args.offset + len(page) < len(looks):
            data["next_offset"] = args.offset + len(page)
        return (
            {"data": data}
            if encoded_size({"data": data}) <= MAX_RESULT_BYTES
            else failure("result_too_large")
        )

    async def offer_inspiration_add(arguments: dict) -> dict:
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = InspirationAddOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if connection_kind != ConnectionKind.OWN_KEY or chat_id is None:
            return {"error": "photos_unsupported"}
        async with lookups.read() as db:
            photo = await db.scalar(
                select(ChatPhoto.id)
                .join(ChatTurn)
                .join(Chat)
                .where(ChatPhoto.id == args.photo_id, Chat.id == chat_id, Chat.user_id == user_id)
            )
        if photo is None:
            return offer_refusal(OfferRefused("photo_unavailable", []))
        if args.photo_id in offered_photos:
            return offer_refusal(OfferRefused("already_answered", []))
        if emit is None:
            return failure("unavailable")
        await emit(
            {
                "kind": EventKind.CARD,
                "card": {"version": 1, "kind": "inspiration_add", "photo_id": str(args.photo_id)},
            },
            None,
        )
        card_added()
        offered_photos.add(args.photo_id)
        return {
            "data": {
                "shown": True,
                "instruction": "The photo is analyzed only when the person taps the card.",
            }
        }

    async def offer_inspiration_delete(arguments: dict) -> dict:
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = InspirationDeleteOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if args.import_id in offered_inspirations:
            return offer_refusal(OfferRefused("already_answered", []))
        async with lookups.read() as db:
            snapshot = await InspirationService(db).snapshot(user_id, args.import_id)
        if snapshot is None:
            return offer_refusal(OfferRefused("inspiration_unavailable", []))
        look, revision = snapshot
        if emit is None:
            return failure("unavailable")
        await emit(
            {
                "kind": EventKind.CARD,
                "card": {
                    "version": 1,
                    "kind": "inspiration_delete",
                    "import_id": str(args.import_id),
                    "look": look,
                    "revision": revision,
                },
            },
            None,
        )
        card_added()
        offered_inspirations.add(args.import_id)
        return {
            "data": {
                "shown": True,
                "instruction": "The look is deleted only when the person taps the card.",
            }
        }

    tools["chat_photos"] = BoundTool("List photos sent in this chat.", OffsetQuery, chat_photos)
    tools["inspiration_looks"] = BoundTool(
        "List saved inspiration looks.", OffsetQuery, inspiration_looks
    )
    tools["offer_inspiration_add"] = BoundTool(
        "Offer to analyze a chat photo as inspiration.", InspirationAddOffer, offer_inspiration_add
    )
    tools["offer_inspiration_delete"] = BoundTool(
        "Offer to delete an inspiration look.", InspirationDeleteOffer, offer_inspiration_delete
    )
    return tools
