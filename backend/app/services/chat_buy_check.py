import asyncio
import logging
from functools import partial
from itertools import zip_longest
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select

from app.models.chat import EventKind
from app.models.considering import ItemPurchase
from app.models.user import User
from app.services.buy_check_service import (
    PROVIDER_TIMEOUT,
    BuyCheckAttempt,
    get_buy_check,
    limit_buy_check,
)
from app.services.chat_connection import BoundTool
from app.services.chat_paid_card import (
    OTHER_STEPS_SECONDS,
    SETTLEMENT_GRACE,
    end_paid_card,
    mark_paid_attempt,
    paid_card_result,
    paid_failure,
    start_paid_card,
)
from app.services.fit_evidence_service import considering_evidence_item
from app.services.preview_service import finish_before_cancel
from app.services.wear_service import WearService

logger = logging.getLogger(__name__)
KIND = "buy_check"
TIMEOUT = 2 * PROVIDER_TIMEOUT + OTHER_STEPS_SECONDS
REASON_GROUPS = ("pluses", "minuses", "unknowns")
QUOTE_PREVIEW_LENGTH = 160


class BuyCheckOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    item_id: UUID


def bind_buy_check_tool(lookups, user_id, emit, card_limit, card_added):
    from app.services.chat_tools import TOOL_TIMEOUT, OfferRefused, failure, offer_refusal

    offered = set()

    async def offer(arguments):
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = BuyCheckOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if args.item_id in offered:
            return offer_refusal(OfferRefused("already_answered", [args.item_id]))
        if emit is None:
            return failure("unavailable")
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                item = await db.scalar(considering_evidence_item(user_id, args.item_id))
                if item is None:
                    return offer_refusal(OfferRefused("piece_unavailable", [args.item_id]))
                card = {
                    "version": 1,
                    "kind": KIND,
                    **args.model_dump(mode="json"),
                    "name": item.name,
                    "type": item.type,
                }
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat buy check lookup failed")
            return failure("unavailable")
        await emit({"kind": EventKind.CARD, "card": card}, None)
        offered.add(args.item_id)
        card_added()
        return {
            "data": {"shown": True, "instruction": "The check starts only on the person's tap."}
        }

    return BoundTool(
        "When asked whether to buy a considering piece, find it with wishlist and offer a buy check.",
        BuyCheckOffer,
        offer,
    )


def buy_check_result(result):
    return paid_card_result(KIND, result, TIMEOUT)


def buy_check_history(result):
    saved = buy_check_result(result)
    if saved.get("status") != "ready":
        return {"status": saved.get("reason", saved.get("status", "offered"))}
    answer = saved["answer"]
    return {
        "status": answer["error"] or answer["status"],
        "percentage": answer["percentage"],
        **{
            group: list(dict.fromkeys(row["kind"] for row in answer[group]))
            for group in REASON_GROUPS
        },
    }


def card_answer(card, answer, sent):
    from app.services.chat_runner import event_size
    from app.services.chat_store import MAX_EVENT_BYTES

    visible = {key: answer[key] for key in ("status", "percentage", "error", "near_duplicate")}
    result = {"kind": KIND, "status": "ready", "may_have_paid": sent, "answer": visible}
    for group in REASON_GROUPS:
        visible[group] = [
            {"kind": kind, "citations": []}
            for kind in dict.fromkeys(row["kind"] for row in answer[group])
        ]
    groups = (group_citations(answer[group], visible[group]) for group in REASON_GROUPS)
    remaining = MAX_EVENT_BYTES - event_size({"card": card, "result": result})
    for round_citations in zip_longest(*groups):
        for entry in round_citations:
            if entry is None:
                continue
            citations, citation = entry
            size = event_size(citation) + (2 if citations else 0)
            if size <= remaining:
                citations.append(citation)
                remaining -= size
    return result


def group_citations(rows, visible):
    by_kind = {row["kind"]: row["citations"] for row in visible}
    seen = set()
    for row in rows:
        kind = row["kind"]
        for source in row["citations"]:
            quote = source.get("quote")
            if quote and len(quote) > QUOTE_PREVIEW_LENGTH:
                quote = quote[: QUOTE_PREVIEW_LENGTH - 1] + "…"
            item_id, value = source.get("item_id"), source.get("value")
            key = (kind, item_id, quote, value)
            if key not in seen:
                seen.add(key)
                yield by_kind[kind], {"item_id": item_id, "quote": quote, "value": value}


async def run_buy_check(sessions, event_id, user_id, card, started):
    started.set()

    async def before_send():
        async with sessions.begin() as db:
            if not await mark_paid_attempt(db, event_id):
                raise asyncio.CancelledError

    attempt = BuyCheckAttempt(before_send)
    try:
        async with asyncio.timeout(TIMEOUT), sessions() as db:
            await limit_buy_check(user_id)
            answer = await get_buy_check(db, user_id, UUID(card["item_id"]), attempt=attempt)
            result = card_answer(card, answer, attempt.sent)
            if answer["error"] == "unavailable":
                logger.warning(
                    "Chat buy check failed: %s status=%s",
                    attempt.provider_error,
                    attempt.provider_status,
                )
    except HTTPException as error:
        reason = {404: "piece_unavailable", 429: "busy"}.get(error.status_code, "failed")
        result = paid_failure(KIND, reason, attempt.sent)
    except (Exception, asyncio.CancelledError) as error:
        logger.warning(
            "Chat buy check failed: %s status=%s", type(error).__name__, attempt.provider_status
        )
        interrupted = isinstance(error, (TimeoutError, asyncio.CancelledError))
        result = paid_failure(KIND, "interrupted" if interrupted else "failed", attempt.sent)
        if isinstance(error, asyncio.CancelledError):
            await settle_buy_check(sessions, event_id, result)
            raise
    await finish_before_cancel(settle_buy_check(sessions, event_id, result))


async def settle_buy_check(sessions, event_id, result):
    try:
        async with (
            asyncio.timeout(SETTLEMENT_GRACE.total_seconds()),
            sessions.begin() as db,
        ):
            await end_paid_card(db, event_id, result)
    except Exception as error:
        logger.warning("Chat buy check result could not be saved: %s", type(error).__name__)


async def start_buy_check_card(db, user, event, offer, runner):
    if result := event.payload.get("result"):
        return buy_check_result(result)
    card = event.payload["card"]

    async def refusal():
        await WearService(db).begin(user)
        await db.scalar(select(User.id).where(User.id == user.id).with_for_update(key_share=True))
        item = await db.scalar(
            considering_evidence_item(user.id, offer.item_id).with_for_update(of=ItemPurchase)
        )
        if item is None or (item.name or item.type) != (card["name"] or card["type"]):
            return "piece_unavailable"
        return None

    return await start_paid_card(
        db,
        user,
        event,
        card,
        runner,
        partial(run_buy_check, runner.sessions) if runner else None,
        KIND,
        may_have_paid=False,
        refusal=refusal,
    )
