import asyncio
import logging
from functools import partial
from typing import Literal

from pydantic import ConfigDict, Field, ValidationError
from sqlalchemy.orm import selectinload

from app.config import get_settings
from app.models.chat import EventKind
from app.models.user import User
from app.services.ai_service import AIDisabledError
from app.services.chat_connection import BoundTool
from app.services.chat_paid_card import (
    OTHER_STEPS_SECONDS,
    end_paid_card,
    mark_paid_attempt,
    paid_card_is_running,
    paid_card_result,
    paid_failure,
    start_paid_card,
)
from app.services.day_options import GenerationAttempt
from app.services.preview_service import finish_before_cancel
from app.services.recommendation_service import EmptyOutfitError, InsufficientWardrobeError
from app.services.trip_service import (
    MAX_TRIP_DAYS,
    DestinationNotFound,
    TripDateError,
    TripOccasion,
    TripOverlapError,
    TripRequest,
    TripService,
    TripWardrobeError,
    TripWeatherUnavailable,
)
from app.utils.garment_vocabulary import OCCASIONS
from app.utils.preference_defaults import DEFAULT_OCCASION

logger = logging.getLogger(__name__)
KIND = "trip_plan"


class TripPlanOffer(TripRequest):
    model_config = ConfigDict(extra="forbid")
    occasions: list[TripOccasion] | None = Field(
        default=None, min_length=1, max_length=MAX_TRIP_DAYS
    )


def trip_plan_timeout(card: TripRequest) -> int:
    return card.day_count * get_settings().ai_timeout + OTHER_STEPS_SECONDS


def trip_plan_result(card: TripRequest, result):
    return paid_card_result(KIND, result, trip_plan_timeout(card))


def bind_trip_plan_tool(lookups, user_id, emit, card_limit, card_added):
    from app.services.chat_tools import TOOL_TIMEOUT, OfferRefused, failure, offer_refusal

    offered = []

    async def offer(arguments):
        if card_limit():
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = TripPlanOffer.model_validate(arguments)
        except ValidationError:
            return offer_refusal(OfferRefused("invalid_trip", []))
        if any(start <= args.end_date and args.start_date <= end for start, end in offered):
            return offer_refusal(OfferRefused("already_answered", []))
        if emit is None:
            return failure("unavailable")
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                user = await db.get(User, user_id, options=[selectinload(User.preferences)])
                if user is None:
                    return failure("unavailable")
                await TripService(db).check_plan(user, args)
                default = user.preferences.default_occasion if user.preferences else None
                occasions = args.occasions or [
                    default if default in OCCASIONS else DEFAULT_OCCASION
                ]
        except AIDisabledError:
            return offer_refusal(OfferRefused("ai_off", []))
        except TripDateError:
            return offer_refusal(OfferRefused("day_out_of_range", []))
        except TripOverlapError:
            return offer_refusal(OfferRefused("trip_overlap", []))
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat trip offer lookup failed")
            return failure("unavailable")
        card = {**args.model_dump(mode="json"), "occasions": occasions}
        await emit({"kind": EventKind.CARD, "card": {"version": 1, "kind": KIND, **card}}, None)
        offered.append((args.start_date, args.end_date))
        card_added()
        return {
            "data": {"shown": True},
            "instruction": "Trip planning starts only if the person taps the card.",
        }

    return BoundTool("Offer to plan a requested trip.", TripPlanOffer, offer)


TripFailure = Literal[
    "ai_off",
    "day_out_of_range",
    "trip_overlap",
    "destination_not_found",
    "wardrobe_incomplete",
    "weather_unavailable",
    "interrupted",
    "failed",
]


def failure_reason(error: Exception | asyncio.CancelledError) -> TripFailure:
    match error:
        case AIDisabledError():
            return "ai_off"
        case TripDateError():
            return "day_out_of_range"
        case TripOverlapError():
            return "trip_overlap"
        case DestinationNotFound():
            return "destination_not_found"
        case TripWardrobeError() | InsufficientWardrobeError() | EmptyOutfitError():
            return "wardrobe_incomplete"
        case TripWeatherUnavailable():
            return "weather_unavailable"
        case asyncio.CancelledError() | TimeoutError():
            return "interrupted"
        case _:
            return "failed"


async def run_trip_plan(sessions, event_id, user_id, card, started):
    started.set()

    async def before_request():
        if generation.ai_sent:
            async with sessions() as db:
                running = await paid_card_is_running(db, event_id)
        else:
            async with sessions.begin() as db:
                running = await mark_paid_attempt(db, event_id)
        if not running:
            raise asyncio.CancelledError

    generation = GenerationAttempt(before_request=before_request)
    committed = False
    try:
        async with asyncio.timeout(trip_plan_timeout(card)), sessions() as db:
            user = await db.get(User, user_id, options=[selectinload(User.preferences)])
            if user is None:
                raise RuntimeError("Trip account unavailable")
            trip = await TripService(db).plan(user, card, commit=False, generation=generation)
            result = {
                "kind": KIND,
                "status": "ready",
                "days": [
                    {"date": day["date"], "outfit_id": day.get("outfit_id")} for day in trip.days
                ],
            }

            async def settle():
                nonlocal committed
                if await end_paid_card(db, event_id, result):
                    await db.commit()
                    committed = True

            await finish_before_cancel(settle())
    except (Exception, asyncio.CancelledError) as error:
        if not committed:
            logger.warning(
                "Chat trip planning failed: %s status=%s",
                type(error).__name__,
                generation.provider_status,
            )
            try:
                async with sessions.begin() as db:
                    await end_paid_card(
                        db, event_id, paid_failure(KIND, failure_reason(error), generation.ai_sent)
                    )
            except Exception:
                pass
        if isinstance(error, asyncio.CancelledError):
            raise


async def start_trip_plan_card(db, user, event, card, runner):
    if result := event.payload.get("result"):
        return trip_plan_result(card, result)
    run = partial(run_trip_plan, runner.sessions) if runner is not None else None
    return await start_paid_card(db, user, event, card, runner, run, KIND, may_have_paid=False)
