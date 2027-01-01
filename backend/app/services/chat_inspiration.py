import asyncio
import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import cast, select, update
from sqlalchemy.dialects.postgresql import JSONB

from app.config import get_settings
from app.models.chat import Chat, ChatEvent, ChatPhoto, ChatTurn, EventKind
from app.services.inspiration_service import InspirationService
from app.utils.rate_limit import rate_limit_by_user

logger = logging.getLogger(__name__)
INSPIRATION_OTHER_STEPS_SECONDS = 60
INSPIRATION_FINISH_GRACE_SECONDS = 10


def look_hash(look):
    return hashlib.sha256(json.dumps(look, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def card_look(look, text_limit):
    def shorten(value):
        if isinstance(value, str) and len(value) > text_limit:
            return value[:text_limit] + "…"
        return value

    return {
        **{key: look[key] for key in ("id", "outfit_id", "image_url")},
        "slots": [
            {
                key: shorten(slot[key]) if key in ("type", "color", "fit", "pattern") else slot[key]
                for key in (
                    "type",
                    "color",
                    "fit",
                    "pattern",
                    "item_id",
                    "match_strength",
                    "no_match",
                )
            }
            for slot in look["slots"]
        ],
        "items": [
            {"id": item["id"], "name": shorten(item["name"]), "image_url": item["image_url"]}
            for item in look["items"]
        ],
    }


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
    kept = card.get("kept_outfit")
    if not isinstance(look, dict) or not isinstance(revision, str):
        raise HTTPException(404, "Card not found")
    if not isinstance(kept, bool):
        raise HTTPException(409, "This has changed. Ask again.")
    digest = card.get("look_hash") or look_hash(look)
    path, kept = await prepare_inspiration_delete(
        offer.import_id, db, user, (digest, revision, kept)
    )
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
    started = datetime.fromisoformat(result["started_at"]) if result.get("started_at") else None
    deadline = result.get("deadline_at")
    if deadline:
        deadline = datetime.fromisoformat(deadline)
    elif started:
        deadline = started + timedelta(
            seconds=inspiration_timeout() + INSPIRATION_FINISH_GRACE_SECONDS
        )
    if result.get("status") == "running" and (deadline is None or datetime.now(UTC) >= deadline):
        return {**result, "status": "failed"}
    return result


def inspiration_timeout():
    return 2 * get_settings().ai_timeout + INSPIRATION_OTHER_STEPS_SECONDS


async def add_inspiration_card(db, user, event, offer):
    data = await chat_photo_data(db, user.id, event, offer.photo_id)
    await rate_limit_by_user(str(user.id), "inspiration", max_requests=5, window_seconds=60)
    event_id = event.id
    started = datetime.now(UTC)
    timeout = inspiration_timeout()
    work_deadline = asyncio.get_running_loop().time() + timeout
    event.payload = {
        **event.payload,
        "result": {
            "kind": "inspiration_add",
            "status": "running",
            "started_at": started.isoformat(),
            "deadline_at": (
                started + timedelta(seconds=timeout + INSPIRATION_FINISH_GRACE_SECONDS)
            ).isoformat(),
        },
    }
    await db.commit()
    try:
        async with asyncio.timeout_at(work_deadline) as deadline:
            return await InspirationService(db).create(
                user, data, card_event_id=event_id, timeout=deadline
            )
    except Exception as error:
        from app.api.inspiration import inspiration_error

        logger.warning("Chat inspiration analysis failed")
        await db.rollback()
        mapped = inspiration_error(error)
        result = {
            "kind": "inspiration_add",
            "status": "failed",
            "error_status": mapped.status_code if mapped else 502,
        }
        updated = await db.execute(
            update(ChatEvent)
            .where(
                ChatEvent.id == event_id, ChatEvent.payload["result"]["status"].astext == "running"
            )
            .values(payload=ChatEvent.payload.op("||")(cast({"result": result}, JSONB)))
            .returning(ChatEvent.payload)
        )
        if updated.first() is None:
            payload = await db.scalar(select(ChatEvent.payload).where(ChatEvent.id == event_id))
            if payload and payload.get("result"):
                result = payload["result"]
        await db.commit()
        return result


def bind_inspiration_tools(
    lookups, user_id, emit, chat_id, connection_kind, card_limit, card_added
):
    from pydantic import ValidationError

    from app.models.chat import ConnectionKind
    from app.services.chat_connection import BoundTool
    from app.services.chat_tools import (
        PAGE_LIMIT,
        TOOL_TIMEOUT,
        OfferRefused,
        OffsetQuery,
        PagedResult,
        failure,
        fit_result,
        offer_refusal,
    )

    tools = {}
    offered_photos: set[UUID] = set()
    offered_inspirations: set[UUID] = set()

    class InspirationPage(PagedResult):
        rows_field = "looks"
        looks: list[dict]

    async def read_query(query):
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                return await query(db), None
        except TimeoutError:
            return None, failure("timed_out")
        except Exception:
            logger.warning("Chat inspiration lookup failed")
            return None, failure("unavailable")

    async def chat_photos(arguments: dict) -> dict:
        try:
            args = OffsetQuery.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if connection_kind != ConnectionKind.OWN_KEY or chat_id is None:
            return {"error": "photos_unsupported"}

        async def query(db):
            return (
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

        rows, error = await read_query(query)
        if error:
            return error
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

        async def query(db):
            return await InspirationService(db).list_looks(user_id)

        looks, error = await read_query(query)
        if error:
            return error
        page = looks[args.offset : args.offset + PAGE_LIMIT]
        rows = [{"id": look["id"], "untrusted_text": list(look["slots"])} for look in page]
        while True:
            result = fit_result(InspirationPage(offset=args.offset, total=len(looks), looks=rows))
            if "data" in result or not rows or not rows[0]["untrusted_text"]:
                return result
            rows[0]["untrusted_text"].pop()
            rows[0]["left_out"] = rows[0].get("left_out", 0) + 1

    async def offer_inspiration_add(arguments: dict) -> dict:
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = InspirationAddOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if connection_kind != ConnectionKind.OWN_KEY or chat_id is None:
            return {"error": "photos_unsupported"}

        async def query(db):
            return await db.scalar(
                select(ChatPhoto.id)
                .join(ChatTurn)
                .join(Chat)
                .where(ChatPhoto.id == args.photo_id, Chat.id == chat_id, Chat.user_id == user_id)
            )

        photo, error = await read_query(query)
        if error:
            return error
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

        async def query(db):
            return await InspirationService(db).snapshot(user_id, args.import_id)

        snapshot, error = await read_query(query)
        if error:
            return error
        if snapshot is None:
            return offer_refusal(OfferRefused("inspiration_unavailable", []))
        look, revision, kept = snapshot
        if emit is None:
            return failure("unavailable")
        from app.services.chat_runner import event_size
        from app.services.chat_store import MAX_EVENT_BYTES

        card = {
            "version": 1,
            "kind": "inspiration_delete",
            "import_id": str(args.import_id),
            "look": None,
            "look_hash": look_hash(look),
            "revision": revision,
            "kept_outfit": kept,
        }
        for text_limit in (100, 50, 25, 0):
            card["look"] = card_look(look, text_limit)
            if event_size({"card": card}) <= MAX_EVENT_BYTES:
                break
        else:
            return failure("unavailable")
        await emit({"kind": EventKind.CARD, "card": card}, None)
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
