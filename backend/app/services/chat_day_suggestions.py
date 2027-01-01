import asyncio
import logging
from datetime import UTC, date, datetime, timedelta

from pydantic import BaseModel, ConfigDict, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.models.chat import EventKind
from app.models.user import User
from app.services.ai_service import AIDisabledError, require_internal_ai
from app.services.chat_connection import BoundTool
from app.services.chat_paid_card import (
    MAX_RUNNING_CARDS,
    PaidCardRunner,
    end_paid_card,
    paid_failure,
)
from app.services.day_options import (
    DayGeneration,
    DayMode,
    has_location,
    in_suggestion_range,
    options_revision,
)
from app.services.preview_service import finish_before_cancel
from app.services.recommendation_service import RecommendationService
from app.services.suggestion_cache import clear_suggestions

logger = logging.getLogger(__name__)
KIND = "day_suggestions"
OTHER_STEPS_SECONDS = 60
SETTLEMENT_GRACE = timedelta(minutes=1)


class DaySuggestionsOffer(BaseModel):
    model_config = ConfigDict(extra="forbid")
    day: date
    mode: DayMode


class DaySuggestionsCard(DaySuggestionsOffer):
    replace_count: int = 0
    revision: str | None = None


def day_suggestions_timeout() -> int:
    return 2 * get_settings().ai_timeout + OTHER_STEPS_SECONDS


def day_suggestions_result(result):
    if result and result["status"] == "running":
        started_at = (
            datetime.fromisoformat(result["started_at"]) if "started_at" in result else None
        )
        if started_at is None or datetime.now(UTC) - started_at > (
            timedelta(seconds=day_suggestions_timeout()) + SETTLEMENT_GRACE
        ):
            return paid_failure(KIND, "interrupted", True)
    return result or {"result": None, "day_logged": False}


def bind_day_suggestions_tool(lookups, user_id, emit, card_limit, card_added):
    from app.services.chat_tools import TOOL_TIMEOUT, OfferRefused, failure, offer_refusal

    offered = set()

    async def offer(arguments):
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = DaySuggestionsOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if args.day in offered:
            return offer_refusal(OfferRefused("already_answered", []))
        if emit is None:
            return failure("unavailable")
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                user = await db.get(User, user_id, options=[selectinload(User.preferences)])
                if user is None:
                    return failure("unavailable")
                if not in_suggestion_range(user, args.day):
                    return offer_refusal(OfferRefused("day_out_of_range", []))
                service = RecommendationService(db)
                if await service.day_logged(user, args.day):
                    return offer_refusal(OfferRefused("logged", []))
                if not has_location(user):
                    return offer_refusal(OfferRefused("no_location", []))
                require_internal_ai("text")
                card = DaySuggestionsCard(day=args.day, mode=args.mode)
                if args.mode == "new":
                    rows = await service.replaceable_options(user, args.day)
                    card.replace_count = len(rows)
                    card.revision = options_revision(rows)
                else:
                    existing = await service._day_suggestions(user.id, args.day)
                    if await service.day_room(user, args.day, user.preferences, existing) <= 0:
                        return offer_refusal(OfferRefused("full", []))
        except AIDisabledError:
            return offer_refusal(OfferRefused("ai_off", []))
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat day suggestions lookup failed")
            return failure("unavailable")
        await emit(
            {
                "kind": EventKind.CARD,
                "card": {"version": 1, "kind": KIND, **card.model_dump(mode="json")},
            },
            None,
        )
        offered.add(args.day)
        card_added()
        return {
            "data": {"shown": True},
            "instruction": "Suggestions start only if the person taps the card.",
        }

    return BoundTool(
        "Offer new or more outfit suggestions for a requested day.", DaySuggestionsOffer, offer
    )


class DaySuggestionsRunner(PaidCardRunner):
    async def generate(self, event_id, user_id, card, started):
        started.set()
        generation = DayGeneration(card.revision)
        committed = False
        try:
            async with asyncio.timeout(day_suggestions_timeout()), self.sessions() as db:
                user = await db.scalar(
                    select(User).where(User.id == user_id).options(selectinload(User.preferences))
                )
                if user is None:
                    return
                top_up = await RecommendationService(db).top_up_day(
                    user, card.day, None, generation=generation
                )
                result = (
                    paid_failure(KIND, top_up.reason, top_up.ai_sent)
                    if top_up.reason is not None
                    else {
                        "kind": KIND,
                        "status": "ready",
                        "may_have_paid": top_up.ai_sent,
                        "suggestion_ids": [str(suggestion_id) for suggestion_id in top_up.new_ids],
                    }
                )

                async def settle():
                    nonlocal committed
                    if await end_paid_card(db, event_id, result):
                        await db.commit()
                        committed = True
                        for occasion in top_up.skipped_occasions:
                            await clear_suggestions(user_id, occasion)

                await finish_before_cancel(settle())
        except (Exception, asyncio.CancelledError) as error:
            if committed:
                if isinstance(error, asyncio.CancelledError):
                    raise
                return
            logger.warning(
                "Chat suggestions failed: %s status=%s",
                type(error).__name__,
                generation.provider_status,
            )
            interrupted = isinstance(error, (asyncio.CancelledError, TimeoutError))
            try:
                async with self.sessions.begin() as db:
                    await end_paid_card(
                        db,
                        event_id,
                        paid_failure(
                            KIND, "interrupted" if interrupted else "failed", generation.ai_sent
                        ),
                    )
            except Exception:
                pass  # The stored start time lets the card end even if settlement is unavailable.
            if isinstance(error, asyncio.CancelledError):
                raise


async def start_day_suggestions_card(db, user, event, card, runner):
    if event.payload.get("result"):
        return day_suggestions_result(event.payload["result"])
    if runner is None:
        result = paid_failure(KIND, "interrupted", False)
        event.payload = {**event.payload, "result": result}
        await finish_before_cancel(db.commit())
        return result

    async def launch():
        async with runner.admission:
            if not runner.accepting:
                result = paid_failure(KIND, "interrupted", False)
            elif len(runner.tasks) >= MAX_RUNNING_CARDS:
                result = paid_failure(KIND, "busy", False)
            else:
                result = {
                    "kind": KIND,
                    "status": "running",
                    "may_have_paid": True,
                    "started_at": datetime.now(UTC).isoformat(),
                }
            user_id, event_id = user.id, event.id
            event.payload = {**event.payload, "result": result}
            await db.commit()
            if result["status"] == "running":
                await runner.start_task(event_id, runner.generate, user_id, card)
            return result

    return await finish_before_cancel(launch())
