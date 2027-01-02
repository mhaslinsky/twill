import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, ClassVar, Generic, Literal, TypeVar
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.api.users import UserProfileUpdate
from app.models.chat import ConnectionKind, EventKind
from app.models.considering import ItemPurchase, owned_item, owned_outfit
from app.models.item import ClothingItem, ItemHistory, ItemStatus
from app.models.outfit import Outfit, OutfitItem, UserFeedback
from app.models.outfit_record import OutfitSuggestion, OutfitWear
from app.models.trip import Trip
from app.models.user import User
from app.schemas.color import AvoidScope
from app.schemas.item import ItemFilter
from app.services.chat_buy_check import bind_buy_check_tool
from app.services.chat_clear_out import ClearOutOffer, offer_snapshot
from app.services.chat_connection import BoundTool, Tools
from app.services.chat_day_suggestions import bind_day_suggestions_tool
from app.services.chat_inspiration import bind_inspiration_tools
from app.services.chat_photo_edit import bind_photo_edit_tool
from app.services.chat_picture import bind_picture_tool
from app.services.chat_piece_actions import (
    PieceActionOffer,
    action_values,
    bounded_values,
    edit_effects,
    edit_fields_available,
    manual_piece_wash,
    prepare_color_edit,
    prepare_type_edit,
)
from app.services.chat_piece_photo import bind_piece_photo_tools
from app.services.chat_preferences import (
    PreferenceOffer,
    color_conflict,
    current_value,
    manual_wash,
    normalized_value,
    preference_update,
)
from app.services.chat_trip_delete import bind_trip_delete_tools
from app.services.chat_trip_plan import bind_trip_plan_tool
from app.services.chat_wishlist import bind_wishlist_tools
from app.services.clear_out_service import ClearOutService
from app.services.color_preferences import avoid_colors_on, avoid_scopes
from app.services.item_delete_preview import deletion_summary
from app.services.item_rule_service import ItemRuleService, first_clash, rules_in_force
from app.services.item_service import (
    ItemService,
    available_for_suggestion,
    in_wash,
    suggestion_restriction,
)
from app.services.outfit_rating_service import OutfitRatingService
from app.services.outfit_read_service import OutfitReadService
from app.services.outfit_references import trip_day_ids
from app.services.outfit_service import OutfitListFilters, OutfitService
from app.services.preference_service import PreferenceService
from app.services.suggestion_service import (
    OPEN_STATUSES,
    PLAN_AHEAD_DAYS,
    SuggestionService,
    proposed_ids,
)
from app.services.trip_service import DestinationNotFound, TripService, TripWeather
from app.services.wear_list_service import WearListService
from app.services.wear_service import AlreadyThis, WearService
from app.services.weather_service import GeocodingServiceError, WeatherService
from app.utils.clothing import deduplicate_by_body_slot, repair_top_layers, worn_parts
from app.utils.garment_vocabulary import ITEM_ROLE, SEASONS, TYPES, is_suggestion_type
from app.utils.item_search import GROUPS
from app.utils.piece_rules import NEVER, WITH, PieceRule
from app.utils.tag_validation import normalize_tag_edits
from app.utils.timezone import get_user_today
from app.utils.washing import never_washed

logger = logging.getLogger(__name__)
TOOL_TIMEOUT = 20
MAX_CARDS_PER_TURN = 4
MAX_RESULT_BYTES = 8 * 1024
TEXT_LIMIT = 300
PAGE_LIMIT = 30
NEVER_LIMIT = 30
MANUAL_WASH_INSTRUCTION = "This type uses Mark manually. Offer Count wears first."
RESULT_ENCODER = json.JSONEncoder(ensure_ascii=False, allow_nan=False)

ToolError = Literal[
    "invalid_arguments",
    "not_found",
    "no_home_place",
    "timed_out",
    "result_too_large",
    "unavailable",
]

OfferReason = Literal[
    "day_out_of_range",
    "repeated_piece",
    "bad_text",
    "piece_unavailable",
    "indoor_only",
    "excluded_piece",
    "incomplete_outfit",
    "avoided_color",
    "pieces_clash",
    "never_outfit",
    "already_answered",
    "card_limit",
    "nothing_to_wash",
    "outfit_unavailable",
    "suggestion_unavailable",
    "plan_changed",
    "combine_actions",
    "color_conflict",
    "manual_wash",
    "location_unavailable",
    "photo_unavailable",
    "no_original_photo",
    "image_job_running",
    "redraw_running",
    "photo_already_shown",
    "inspiration_unavailable",
    "drawing_unavailable",
    "no_photo",
    "rule_exists",
    "rule_conflict",
    "rule_on_itself",
    "invalid_tag_value",
    "never_washed",
    "field_unavailable",
    "already_archived",
    "not_archived",
    "invalid_piece_type",
    "invalid_color",
    "archive_only_worn",
    "archive_only_rated",
    "delete_limit",
    "trip_unavailable",
    "invalid_trip",
    "trip_overlap",
    "full",
    "logged",
    "no_location",
    "ai_off",
]


@dataclass(frozen=True)
class OfferAccepted:
    kind: Literal["accepted"] = "accepted"


@dataclass(frozen=True)
class OfferRefused:
    reason: OfferReason
    piece_ids: list[UUID]
    kind: Literal["refused"] = "refused"


def offer_refusal(refusal: OfferRefused) -> dict:
    result = {
        "error": "outfit_refused",
        "reason": refusal.reason,
        "piece_ids": [str(item_id) for item_id in refusal.piece_ids],
    }
    if refusal.reason == "card_limit":
        result["instruction"] = "Stop offering outfits for this turn."
    return result


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class OffsetQuery(Arguments):
    offset: int = Field(
        default=0,
        strict=True,
        ge=0,
        le=2**63 - 1,
        description="Skip this many rows. Start at zero, then pass next_offset from the last result.",
    )


class ClosetSearch(OffsetQuery):
    words: str | None = Field(default=None, max_length=TEXT_LIMIT)
    type: str | None = Field(default=None, min_length=1, max_length=50)
    group: Literal[GROUPS] | None = Field(
        default=None,
        description="A closet section, such as layers, tops, bottoms, shoes or extras.",
    )
    season: Literal[SEASONS] | None = None
    wash: Literal["clean", "in_wash"] | None = Field(
        default=None,
        description="Clean means a copy can be worn. In wash means at least one copy needs washing.",
    )
    archived: bool = False


class PieceRulesQuery(Arguments):
    piece_id: UUID


class WeatherQuery(Arguments):
    place: str | None = Field(
        default=None,
        min_length=1,
        max_length=80,
        description="Defaults to the person's saved home.",
    )
    start_date: date | None = Field(
        default=None, description="First day in YYYY-MM-DD. Defaults to today."
    )
    days: int = Field(default=1, strict=True, ge=1, le=14)


class RecentWears(OffsetQuery):
    wear_id: UUID | None = None


class DaySuggestions(Arguments):
    day: date | None = None
    suggestion_id: UUID | None = None


class OutfitSearch(OffsetQuery):
    name: str | None = Field(default=None, max_length=50)


class OutfitOffer(Arguments):
    day: date
    piece_ids: list[UUID] = Field(min_length=1, max_length=20)
    name: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=1, max_length=300)


class WashOffer(Arguments):
    piece_ids: list[UUID] = Field(min_length=1, max_length=20)


class WearOffer(WashOffer):
    day: date


class RateAction(Arguments):
    kind: Literal["rate"]
    outfit_id: UUID
    rating: int = Field(strict=True, ge=1, le=5)
    wear_id: UUID | None = Field(
        default=None, description="The wear ID when rating a particular day."
    )


class NoteAction(Arguments):
    kind: Literal["note"]
    outfit_id: UUID
    wear_id: UUID | None = Field(
        default=None,
        description="Required when the note is about a particular day. Use the wear ID from recent_wears.",
    )
    text: str = Field(min_length=1, max_length=1000)


class NotTodayAction(Arguments):
    kind: Literal["not_today"]
    suggestion_id: UUID
    day: date


class NeverAction(Arguments):
    kind: Literal["never"]
    suggestion_id: UUID


class RemovePlanAction(Arguments):
    kind: Literal["remove_plan"]
    suggestion_id: UUID
    day: date


class SaveAction(Arguments):
    kind: Literal["save"]
    outfit_id: UUID
    name: str | None = Field(default=None, min_length=1, max_length=100)


class RenameAction(Arguments):
    kind: Literal["rename"]
    outfit_id: UUID
    name: str = Field(min_length=1, max_length=100)


class ChangePiecesAction(Arguments):
    kind: Literal["change_pieces"]
    outfit_id: UUID
    piece_ids: list[UUID] = Field(min_length=1, max_length=20)
    name: str | None = Field(default=None, min_length=1, max_length=100)


class DeleteAction(Arguments):
    kind: Literal["delete"]
    outfit_id: UUID


OutfitAction = Annotated[
    RateAction
    | NoteAction
    | NotTodayAction
    | NeverAction
    | RemovePlanAction
    | SaveAction
    | RenameAction
    | ChangePiecesAction
    | DeleteAction,
    Field(discriminator="kind"),
]


class OutfitActionOffer(Arguments):
    action: OutfitAction


class TripsQuery(Arguments):
    trip_id: UUID | None = None


ShortText = Annotated[str, StringConstraints(max_length=TEXT_LIMIT)]


def untrusted(value: str | None) -> str | None:
    return value.replace("\x00", "")[:TEXT_LIMIT] if value is not None else None


class PieceText(BaseModel):
    name: ShortText | None


class ClosetText(PieceText):
    brand: ShortText | None


class Piece(BaseModel):
    id: UUID
    type: str
    color: str | None
    untrusted_text: PieceText | None


class OutfitPiece(Piece):
    archived: bool


class ClosetPiece(Piece):
    colors: list[str] | None
    pattern: str | None
    material: str | None
    formality: str | None
    seasons: list[str] | None
    needs_wash: bool
    in_wash: bool
    indoor_only: bool
    excluded: bool
    untrusted_text: ClosetText | None


class PagedResult(BaseModel):
    rows_field: ClassVar[str]
    offset: int = Field(exclude=True)
    total: int
    next_offset: int | None = None


class TrimmedResult(BaseModel):
    trimmable_fields: ClassVar[tuple[str, ...]]
    left_out: int = 0


class ClosetResult(PagedResult):
    rows_field = "pieces"
    pieces: list[ClosetPiece]


class WishlistPiece(BaseModel):
    id: UUID
    type: str
    state: Literal["considering", "passed"]
    price: str | None
    currency: str
    untrusted_text: ClosetText


class WishlistResult(PagedResult):
    rows_field = "pieces"
    pieces: list[WishlistPiece]


class ListedPieceRule(BaseModel):
    id: UUID
    kind: str
    piece_id: UUID
    target_piece_id: UUID | None
    target_type: str | None


class PieceRulesResult(TrimmedResult):
    trimmable_fields = ("rules",)
    rules: list[ListedPieceRule]


class ClearOutPiece(BaseModel):
    piece: Piece
    no_wear_since: date


class ClearOutResult(PagedResult):
    rows_field = "pieces"
    pieces: list[ClearOutPiece]


class WeatherDay(BaseModel):
    date: date
    low_c: float
    high_c: float


class ClimateDay(WeatherDay):
    source: Literal["climate"] = "climate"


class ForecastDay(WeatherDay):
    source: Literal["forecast"] = "forecast"
    condition: str
    precipitation_chance: int


class WeatherResult(BaseModel):
    days: list[Annotated[ClimateDay | ForecastDay, Field(discriminator="source")]]


class Wear(BaseModel):
    id: UUID
    outfit_id: UUID
    date: date
    pieces: list[OutfitPiece]


class WearsResult(PagedResult):
    rows_field = "wears"
    wears: list[Wear]


class Suggestion(BaseModel):
    id: UUID
    outfit_id: UUID
    is_plan: bool
    pieces: list[OutfitPiece]


class SuggestionsResult(TrimmedResult):
    trimmable_fields = ("suggestions",)
    date: date
    suggestions: list[Suggestion]


class SavedOutfit(BaseModel):
    id: UUID
    untrusted_text: PieceText
    pieces: list[OutfitPiece]


class SavedOutfitsResult(PagedResult):
    rows_field = "outfits"
    outfits: list[SavedOutfit]


class TripText(BaseModel):
    destination: ShortText


class TripDay(BaseModel):
    date: date
    piece_ids: list[UUID]


class TripSummary(BaseModel):
    id: UUID
    start_date: date
    end_date: date
    untrusted_text: TripText


class UpcomingTrip(TripSummary):
    days: list[TripDay]
    pieces: list[OutfitPiece]

    def summary(self) -> "LongTrip":
        return LongTrip(
            id=self.id,
            start_date=self.start_date,
            end_date=self.end_date,
            untrusted_text=self.untrusted_text,
        )


class LongTrip(TripSummary):
    too_long_to_show: Literal[True] = True


class TripsResult(BaseModel):
    trips: list[UpcomingTrip]
    left_out: int


class TripSearchResult(PagedResult):
    rows_field = "trips"
    trips: list[TripSummary]


class ColorPreference(BaseModel):
    color: str
    scope: AvoidScope


class PairingRule(BaseModel):
    kind: Literal[WITH, NEVER]
    piece: OutfitPiece
    target_piece: OutfitPiece | None
    target_type: str | None


class NeverOutfit(BaseModel):
    id: UUID
    pieces: list[OutfitPiece]


class RulesText(BaseModel):
    standing_rules: list[ShortText]


class RulesResult(TrimmedResult):
    trimmable_fields = ("favorite_colors", "pairing_rules", "excluded_pieces", "never_outfits")
    favorite_colors: list[ColorPreference]
    avoided_colors: list[ColorPreference]
    pairing_rules: list[PairingRule]
    excluded_pieces: list[OutfitPiece]
    never_outfits: list[NeverOutfit]
    layering_preference: str
    temperature_unit: str
    temperature_sensitivity: str
    cold_threshold: int
    hot_threshold: int
    threshold_unit: Literal["C"] = "C"
    avoid_repeat_days: int
    prefer_underused_items: bool
    variety_level: str
    untrusted_text: RulesText


class NotFound(Exception):
    pass


class NoHomePlace(Exception):
    pass


def piece(item: ClothingItem) -> OutfitPiece:
    return OutfitPiece(
        id=item.id,
        type=item.type,
        color=item.primary_color or next(iter(item.colors or []), None),
        untrusted_text=PieceText(name=untrusted(item.name)),
        archived=item.is_archived,
    )


async def action_wear_pieces(db, user_id, outfit, action):
    if not isinstance(action, (RateAction, NoteAction)) or not action.wear_id:
        return None
    ids = await db.scalars(
        select(ItemHistory.item_id)
        .join(OutfitWear, OutfitWear.id == ItemHistory.outfit_wear_id)
        .where(
            OutfitWear.id == action.wear_id,
            OutfitWear.user_id == user_id,
            OutfitWear.outfit_id == outfit.id,
        )
    )
    return list({str(item_id) for item_id in ids}) or None


async def action_feedback(db, user_id, outfit, action, *, lock=False):
    record = await OutfitRatingService(db).record_for(outfit)
    if lock:
        record = await db.scalar(
            select(Outfit)
            .where(Outfit.id == record.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        if record is None:
            return None
    wear = None
    if action.wear_id:
        wear = await db.scalar(
            select(OutfitWear).where(
                OutfitWear.id == action.wear_id,
                OutfitWear.outfit_id == outfit.id,
                OutfitWear.user_id == user_id,
            )
        )
        if wear is None:
            return None
        note = wear.note
    else:
        feedback = await db.scalar(select(UserFeedback).where(UserFeedback.outfit_id == outfit.id))
        note = feedback.comment if feedback else None
    return {
        "old_rating": record.rating,
        "old_note": note,
        "old_never": record.never_at is not None or outfit.never_at is not None,
        "wear_day": wear.local_date.isoformat() if wear else None,
    }


async def action_was_undone(db, user_id, result):
    if result.get("undone"):
        return True
    if result.get("action") != "not_today":
        return False
    state = (
        await db.execute(
            select(OutfitSuggestion.status, OutfitSuggestion.responded_at).where(
                OutfitSuggestion.id == UUID(result["suggestion_id"]),
                OutfitSuggestion.user_id == user_id,
            )
        )
    ).first()
    return state is not None and (
        state.status != "not_today"
        or state.responded_at is None
        or result.get("dismissed_at") is None
        or state.responded_at.isoformat() != result["dismissed_at"]
    )


async def action_state_matches(db, user_id, outfit, action, card, suggestion=None):
    shown = card.get("piece_ids")
    if not isinstance(shown, list):
        return False
    try:
        shown_ids = TypeAdapter(list[UUID]).validate_python(shown)
    except ValidationError:
        return False
    current = (
        [item["item_id"] for item in suggestion.proposed_items]
        if suggestion is not None
        else await action_wear_pieces(db, user_id, outfit, action)
        or [
            str(item_id)
            for item_id in await db.scalars(
                select(OutfitItem.item_id).where(OutfitItem.outfit_id == outfit.id)
            )
        ]
    )
    if set(current) != set(shown):
        return False
    if not isinstance(action, (SaveAction, RenameAction, ChangePiecesAction, DeleteAction)):
        available = await db.scalars(
            select(ClothingItem.id).where(
                ClothingItem.user_id == user_id, ClothingItem.id.in_(shown_ids), owned_item()
            )
        )
        if {str(item_id) for item_id in available} != set(shown):
            return False
    if isinstance(action, (RateAction, NoteAction)):
        feedback = await action_feedback(db, user_id, outfit, action, lock=True)
        keys = (
            ("old_rating", "old_never", "wear_day")
            if isinstance(action, RateAction)
            else ("old_note", "wear_day")
        )
        return feedback is not None and all(
            key in card and card[key] == feedback[key] for key in keys
        )
    return True


class Lookups:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], user_id: UUID):
        self.sessions = sessions
        self.user_id = user_id

    @asynccontextmanager
    async def read(self) -> AsyncIterator[AsyncSession]:
        async with self.sessions.begin() as db:
            await db.execute(text("SET TRANSACTION READ ONLY"))
            yield db

    async def user(self, db: AsyncSession) -> User:
        user = await db.get(User, self.user_id)
        if user is None:
            raise NotFound
        return user

    async def clear_out(self, args: OffsetQuery) -> ClearOutResult:
        async with self.read() as db:
            deck = await ClearOutService(db).deck(
                await self.user(db), offset=args.offset, limit=PAGE_LIMIT
            )

            return ClearOutResult(
                pieces=[
                    ClearOutPiece(
                        piece=Piece(
                            id=row.item.id,
                            type=row.item.type,
                            color=row.item.primary_color or next(iter(row.item.colors or []), None),
                            untrusted_text=PieceText(name=untrusted(row.item.name)),
                        ),
                        no_wear_since=max(row.added_on, deck.log_since or row.added_on),
                    )
                    for row in deck.pieces
                ],
                offset=args.offset,
                total=deck.total,
            )

    async def wishlist(self, args: OffsetQuery) -> WishlistResult:
        async with self.read() as db:
            conditions = (
                ClothingItem.user_id == self.user_id,
                ItemPurchase.state.in_(("considering", "passed")),
            )
            query = (
                select(ItemPurchase, ClothingItem)
                .join(ClothingItem, ClothingItem.id == ItemPurchase.item_id)
                .where(*conditions)
            )
            total = await db.scalar(
                select(func.count())
                .select_from(ItemPurchase)
                .join(ClothingItem, ClothingItem.id == ItemPurchase.item_id)
                .where(*conditions)
            )
            rows = (
                await db.execute(
                    query.order_by(ItemPurchase.created_at.desc(), ItemPurchase.item_id)
                    .offset(args.offset)
                    .limit(PAGE_LIMIT)
                )
            ).all()
            return WishlistResult(
                pieces=[
                    WishlistPiece(
                        id=item.id,
                        type=item.type,
                        state=purchase.state,
                        price=str(purchase.price) if purchase.price is not None else None,
                        currency=purchase.currency,
                        untrusted_text=ClosetText(
                            name=untrusted(item.name), brand=untrusted(item.brand)
                        ),
                    )
                    for purchase, item in rows
                ],
                offset=args.offset,
                total=total,
            )

    async def saved_outfits(self, args: OutfitSearch) -> SavedOutfitsResult:
        async with self.read() as db:
            filters = OutfitListFilters(user_id=self.user_id, is_lookbook=True, search=args.name)
            clauses = await OutfitService(db)._build_filter_clauses(filters)
            total = await db.scalar(select(func.count()).select_from(Outfit).where(*clauses))
            outfits = list(
                await db.scalars(
                    select(Outfit)
                    .where(*clauses)
                    .order_by(Outfit.created_at.desc(), Outfit.id.asc())
                    .offset(args.offset)
                    .limit(PAGE_LIMIT)
                )
            )
            pieces = await self.outfit_pieces(
                db, [outfit.id for outfit in outfits], include_unowned=True
            )
            return SavedOutfitsResult(
                outfits=[
                    SavedOutfit(
                        id=outfit.id,
                        untrusted_text=PieceText(name=untrusted(outfit.name)),
                        pieces=pieces.get(outfit.id, []),
                    )
                    for outfit in outfits
                ],
                total=total,
                offset=args.offset,
            )

    async def outfit_action(self, args: OutfitActionOffer) -> dict | OfferRefused:
        action = args.action
        async with self.read() as db:
            user = await self.user(db)
            suggestion = None
            if isinstance(action, (NotTodayAction, NeverAction, RemovePlanAction)):
                suggestion = await db.scalar(
                    select(OutfitSuggestion).where(
                        OutfitSuggestion.id == action.suggestion_id,
                        OutfitSuggestion.user_id == user.id,
                    )
                )
                if suggestion is None or suggestion.status not in OPEN_STATUSES:
                    return OfferRefused("suggestion_unavailable", [])
                if suggestion.suggested_for < get_user_today(user):
                    return OfferRefused("suggestion_unavailable", [])
                if (
                    isinstance(action, (NotTodayAction, RemovePlanAction))
                    and action.day != suggestion.suggested_for
                ):
                    return OfferRefused("suggestion_unavailable", [])
                if isinstance(action, RemovePlanAction):
                    listed = await SuggestionService(db).listed_for_day(user, action.day)
                    plan = next((row for row in listed if row.is_plan), None)
                    if plan is None or plan.id != suggestion.id:
                        return OfferRefused("plan_changed", [])
                outfit_id = suggestion.outfit_id
            else:
                outfit_id = action.outfit_id
            outfit = await OutfitRatingService(db).owned(outfit_id, user.id)
            if outfit is None:
                return OfferRefused("outfit_unavailable", [])
            if suggestion is not None:
                piece_ids = [item["item_id"] for item in suggestion.proposed_items]
            else:
                piece_ids = await action_wear_pieces(db, user.id, outfit, action) or [
                    str(item_id)
                    for item_id in await db.scalars(
                        select(OutfitItem.item_id).where(OutfitItem.outfit_id == outfit_id)
                    )
                ]
            card = {"piece_ids": piece_ids, "outfit_id": str(outfit_id)}
            if isinstance(action, (RenameAction, DeleteAction)):
                card["old_name"] = outfit.name
            if isinstance(action, SaveAction):
                record = await OutfitRatingService(db).record_for(outfit)
                card.update(
                    old_name=record.name,
                    save_target=str(record.id),
                )
            if isinstance(action, ChangePiecesAction):
                if action.name is not None:
                    card["old_name"] = outfit.name
                if len(set(action.piece_ids)) != len(action.piece_ids):
                    return OfferRefused("repeated_piece", action.piece_ids)
                added = set(action.piece_ids) - {UUID(item_id) for item_id in piece_ids}
                available = set(
                    await db.scalars(
                        select(ClothingItem.id).where(
                            ClothingItem.id.in_(added),
                            ClothingItem.user_id == user.id,
                            owned_item(),
                            ClothingItem.is_archived.is_(False),
                        )
                    )
                )
                if available != added:
                    return OfferRefused("piece_unavailable", list(added - available))
                card["separates"] = await OutfitReadService(db).edit_separates(
                    user.id, outfit.id, action.piece_ids, keep_unavailable=True
                )
            if isinstance(action, DeleteAction):
                wear_ids = list(
                    await db.scalars(
                        select(OutfitWear.id).where(
                            OutfitWear.outfit_id == outfit.id, OutfitWear.user_id == user.id
                        )
                    )
                )
                card["wear_ids"] = [str(wear_id) for wear_id in wear_ids]
                card["wear_count"] = len(wear_ids)
            if isinstance(action, (RateAction, NoteAction)):
                feedback = await action_feedback(db, user.id, outfit, action)
                if feedback is None:
                    return OfferRefused("outfit_unavailable", [])
                card.update(feedback)
            return card

    async def offer_log(self, args: WearOffer | WashOffer) -> OfferAccepted | OfferRefused:
        async with self.read() as db:
            user = await self.user(db)
            if isinstance(args, WearOffer) and args.day > get_user_today(user):
                return OfferRefused("day_out_of_range", args.piece_ids)
            if len(args.piece_ids) != len(set(args.piece_ids)):
                return OfferRefused("repeated_piece", args.piece_ids)
            owned = set(
                await db.scalars(
                    select(ClothingItem.id).where(
                        ClothingItem.id.in_(args.piece_ids),
                        ClothingItem.user_id == user.id,
                        owned_item(),
                    )
                )
            )
            missing = [piece_id for piece_id in args.piece_ids if piece_id not in owned]
            if missing:
                return OfferRefused("piece_unavailable", missing)
            if isinstance(args, WashOffer) and not isinstance(args, WearOffer):
                washable = set(
                    await db.scalars(
                        select(ClothingItem.id).where(
                            ClothingItem.id.in_(args.piece_ids),
                            ClothingItem.user_id == user.id,
                            owned_item(),
                            ClothingItem.is_archived.is_(False),
                            in_wash(),
                            ~never_washed(ClothingItem),
                        )
                    )
                )
                clean = [piece_id for piece_id in args.piece_ids if piece_id not in washable]
                if clean:
                    return OfferRefused("nothing_to_wash", clean)
            return OfferAccepted()

    async def offer_outfit(self, args: OutfitOffer) -> OfferAccepted | OfferRefused:
        async with self.read() as db:
            user = await self.user(db)
            today = get_user_today(user)
            if not today <= args.day <= today + timedelta(days=PLAN_AHEAD_DAYS):
                return OfferRefused("day_out_of_range", args.piece_ids)
            if len(args.piece_ids) != len(set(args.piece_ids)):
                return OfferRefused("repeated_piece", args.piece_ids)
            if any(ord(char) < 32 for value in (args.name, args.reason) for char in value):
                return OfferRefused("bad_text", args.piece_ids)
            items = list(
                await db.scalars(
                    select(ClothingItem).where(
                        ClothingItem.id.in_(args.piece_ids),
                        ClothingItem.user_id == self.user_id,
                        available_for_suggestion(),
                    )
                )
            )
            available_ids = {item.id for item in items}
            unavailable_ids = [
                item_id for item_id in args.piece_ids if item_id not in available_ids
            ]
            if unavailable_ids:
                return OfferRefused("piece_unavailable", unavailable_ids)
            item_types = {item.id: (item.type or "").strip().lower() for item in items}
            item_subtypes = {item.id: (item.subtype or "").lower() for item in items}
            if any(not is_suggestion_type(item.type) for item in items) or len(
                deduplicate_by_body_slot(args.piece_ids, item_types)
            ) != len(args.piece_ids):
                return OfferRefused("incomplete_outfit", args.piece_ids)
            upper_ids = {
                item_id
                for item_id in args.piece_ids
                if ITEM_ROLE.get(item_types[item_id])
                in {"base_top", "mid_layer", "outer_layer", "full_body"}
            }
            repaired = repair_top_layers(args.piece_ids, args.piece_ids, item_types, item_subtypes)
            if not upper_ids.issubset(repaired) or not {"base_top", "bottom", "base"}.issubset(
                worn_parts(args.piece_ids, item_types, item_subtypes)
            ):
                return OfferRefused("incomplete_outfit", args.piece_ids)
            preferences = await PreferenceService(db).get_preferences(self.user_id)
            restrictions = {
                item.id: suggestion_restriction(item, preferences, None) for item in items
            }
            for item_id in args.piece_ids:
                restriction = restrictions[item_id]
                if restriction != "allowed":
                    return OfferRefused(
                        restriction,
                        [
                            piece_id
                            for piece_id in args.piece_ids
                            if restrictions[piece_id] == restriction
                        ],
                    )
            avoided_ids = {item.id for item in items if avoid_colors_on(item, preferences)}
            if avoided_ids:
                return OfferRefused(
                    "avoided_color",
                    [item_id for item_id in args.piece_ids if item_id in avoided_ids],
                )
            clash = await first_clash(db, self.user_id, args.piece_ids)
            if clash:
                return OfferRefused("pieces_clash", [item.id for item in clash])
            suggestions = SuggestionService(db)
            if await suggestions.never_outfit(self.user_id, args.piece_ids):
                return OfferRefused("never_outfit", args.piece_ids)
            identity = await suggestions.identity_key_for_items(
                self.user_id, args.piece_ids, args.piece_ids[0]
            )
            outfit = await suggestions.find_keyed_outfit(self.user_id, identity)
            if isinstance(
                await WearService(db)._logged_day(user.id, args.day, outfit, args.piece_ids),
                AlreadyThis,
            ):
                return OfferRefused("already_answered", args.piece_ids)
            answered = await db.scalars(
                select(OutfitSuggestion).where(
                    OutfitSuggestion.user_id == self.user_id,
                    OutfitSuggestion.suggested_for == args.day,
                    ~OutfitSuggestion.status.in_((*OPEN_STATUSES, "expired")),
                )
            )
            if any(
                proposed_ids(row) == {str(piece_id) for piece_id in args.piece_ids}
                for row in answered
            ):
                return OfferRefused("already_answered", args.piece_ids)
            return OfferAccepted()

    async def pieces(self, db: AsyncSession, ids: Collection[UUID]) -> dict[UUID, OutfitPiece]:
        if not ids:
            return {}
        return {
            item.id: piece(item)
            for item in await db.scalars(
                select(ClothingItem).where(
                    ClothingItem.user_id == self.user_id, ClothingItem.id.in_(ids), owned_item()
                )
            )
        }

    async def outfit_pieces(
        self, db: AsyncSession, ids: Collection[UUID], *, include_unowned: bool = False
    ) -> dict[UUID, list[OutfitPiece]]:
        pieces = defaultdict(list)
        if ids:
            rows = await db.execute(
                select(OutfitItem.outfit_id, ClothingItem)
                .join(Outfit, Outfit.id == OutfitItem.outfit_id)
                .join(ClothingItem, ClothingItem.id == OutfitItem.item_id)
                .where(
                    OutfitItem.outfit_id.in_(ids),
                    Outfit.user_id == self.user_id,
                    ClothingItem.user_id == self.user_id,
                    True if include_unowned else owned_item(),
                )
                .order_by(OutfitItem.position)
            )
            for outfit_id, item in rows:
                pieces[outfit_id].append(piece(item))
        return pieces

    async def search_closet(self, args: ClosetSearch) -> ClosetResult:
        filters = ItemFilter(
            search=args.words,
            type=args.type,
            group=args.group,
            seasons=[args.season] if args.season else None,
            needs_wash=False if args.wash == "clean" else None,
            in_wash=args.wash == "in_wash",
            status=None if args.archived else ItemStatus.ready,
            is_archived=args.archived,
        )
        async with self.read() as db:
            items, total = await ItemService(db).get_list(
                self.user_id, filters, page_size=PAGE_LIMIT, include_notes=False, offset=args.offset
            )
            preferences = await PreferenceService(db).get_preferences(self.user_id)
            excluded = set(preferences.excluded_item_ids or ()) if preferences else set()
            return ClosetResult(
                pieces=[
                    ClosetPiece(
                        id=item.id,
                        type=item.type,
                        color=item.primary_color or next(iter(item.colors or []), None),
                        colors=list(
                            dict.fromkeys(
                                color
                                for color in (item.primary_color, *(item.colors or []))
                                if color
                            )
                        )
                        or None,
                        pattern=item.pattern or None,
                        material=item.material or None,
                        formality=item.formality or None,
                        seasons=item.season or None,
                        needs_wash=item.needs_wash,
                        in_wash=item.needs_wash or item.clean_count < item.quantity,
                        indoor_only=item.indoor_only,
                        excluded=item.id in excluded,
                        untrusted_text=ClosetText(
                            name=untrusted(item.name or None),
                            brand=untrusted(item.brand or None),
                        )
                        if item.name or item.brand
                        else None,
                    )
                    for item in items
                ],
                total=total,
                offset=args.offset,
            )

    async def piece_rules(self, args: PieceRulesQuery) -> PieceRulesResult:
        async with self.read() as db:
            item = await ItemService(db).get_by_id(args.piece_id, self.user_id)
            if item is None:
                raise NotFound
            rules = await ItemRuleService(db).listed(self.user_id, args.piece_id)
            return PieceRulesResult(
                rules=[
                    ListedPieceRule(
                        id=listed.rule.id,
                        kind=listed.rule.kind,
                        piece_id=listed.rule.item_id,
                        target_piece_id=listed.rule.target_item_id,
                        target_type=listed.rule.target_type,
                    )
                    for listed in rules
                ]
            )

    async def weather(self, args: WeatherQuery) -> WeatherResult:
        place = args.place
        coordinates = None
        async with self.read() as db:
            user = await self.user(db)
            start = args.start_date or get_user_today(user)
            if place is None:
                if user.location_lat is not None and user.location_lon is not None:
                    coordinates = (float(user.location_lat), float(user.location_lon))
                else:
                    place = (user.location_name or "").strip()
                    if not place:
                        raise NoHomePlace
            hours = await PreferenceService(db).active_hours(self.user_id)
        try:
            dates = [start + timedelta(days=offset) for offset in range(args.days)]
        except OverflowError as error:
            raise InvalidArguments from error
        trip_weather = TripWeather()
        if coordinates is not None:
            days = await trip_weather.for_coordinates(*coordinates, dates, active_hours=hours)
        else:
            days = await trip_weather.for_dates(place, dates, active_hours=hours)
        result: list[ClimateDay | ForecastDay] = []
        for day, (weather, source) in zip(dates, days, strict=True):
            if source == "climate":
                result.append(
                    ClimateDay(date=day, low_c=weather.window_min, high_c=weather.window_max)
                )
            else:
                result.append(
                    ForecastDay(
                        date=day,
                        low_c=weather.window_min,
                        high_c=weather.window_max,
                        condition=weather.condition,
                        precipitation_chance=weather.precipitation_chance,
                    )
                )
        return WeatherResult(days=result)

    async def recent_wears(self, args: RecentWears) -> WearsResult:
        offset = 0 if args.wear_id else args.offset
        async with self.read() as db:
            user = await self.user(db)
            entries, total = await WearListService(db).get_page(
                self.user_id,
                date_from=None,
                date_to=get_user_today(user),
                before=None,
                timezone=user.timezone,
                page=1,
                page_size=PAGE_LIMIT,
                wear_id=args.wear_id,
                include_details=False,
                offset=offset,
            )
            if args.wear_id and not entries:
                raise NotFound
            pieces = await self.pieces(
                db, {worn.item.id for entry in entries for worn in entry.pieces}
            )
            return WearsResult(
                wears=[
                    Wear(
                        id=entry.wear.id,
                        outfit_id=entry.wear.outfit_id,
                        date=entry.wear.local_date,
                        pieces=[
                            pieces[worn.item.id] for worn in entry.pieces if worn.item.id in pieces
                        ],
                    )
                    for entry in entries
                ],
                total=total,
                offset=offset,
            )

    async def suggestions_for_day(self, args: DaySuggestions) -> SuggestionsResult:
        async with self.read() as db:
            user = await self.user(db)
            day = args.day or get_user_today(user)
            suggestions = await SuggestionService(db).listed_for_day(user, day)
            if args.suggestion_id:
                suggestions = [row for row in suggestions if row.id == args.suggestion_id]
                if not suggestions:
                    raise NotFound
            ids = {
                row.id: [
                    UUID(item["item_id"])
                    for item in sorted(row.proposed_items, key=lambda item: item["position"])
                ]
                for row in suggestions
            }
            pieces = await self.pieces(
                db, {item_id for values in ids.values() for item_id in values}
            )
            return SuggestionsResult(
                date=day,
                suggestions=[
                    Suggestion(
                        id=row.id,
                        outfit_id=row.outfit_id,
                        is_plan=row.is_plan,
                        pieces=[pieces[item_id] for item_id in ids[row.id] if item_id in pieces],
                    )
                    for row in suggestions
                ],
            )

    async def trips(self, args: TripsQuery) -> TripsResult:
        async with self.read() as db:
            today = get_user_today(await self.user(db))
            trips, total = await TripService(db).upcoming(self.user_id, today, trip_id=args.trip_id)
            if args.trip_id and not trips:
                raise NotFound
            pieces = await self.outfit_pieces(
                db,
                {outfit_id for trip in trips for outfit_id in trip_day_ids(trip.days, "outfit_id")},
            )
            planned = []
            for trip in trips:
                days = []
                trip_pieces = {}
                for day in trip.days:
                    day_pieces = [
                        item
                        for outfit_id in trip_day_ids([day], "outfit_id")
                        for item in pieces.get(outfit_id, [])
                    ]
                    days.append(
                        TripDay(date=day["date"], piece_ids=[item.id for item in day_pieces])
                    )
                    trip_pieces.update((item.id, item) for item in day_pieces)
                planned.append(
                    UpcomingTrip(
                        id=trip.id,
                        start_date=trip.start_date,
                        end_date=trip.end_date,
                        untrusted_text=TripText(destination=untrusted(trip.destination)),
                        days=days,
                        pieces=list(trip_pieces.values()),
                    )
                )
            return TripsResult(trips=planned, left_out=total - len(trips))

    async def find_trips(self, args: OffsetQuery) -> TripSearchResult:
        async with self.read() as db:
            total = await db.scalar(
                select(func.count()).select_from(Trip).where(Trip.user_id == self.user_id)
            )
            rows = await db.scalars(
                select(Trip)
                .where(Trip.user_id == self.user_id)
                .order_by(Trip.start_date.desc(), Trip.id)
                .offset(args.offset)
                .limit(PAGE_LIMIT)
            )
            return TripSearchResult(
                trips=[
                    TripSummary(
                        id=trip.id,
                        start_date=trip.start_date,
                        end_date=trip.end_date,
                        untrusted_text=TripText(destination=untrusted(trip.destination)),
                    )
                    for trip in rows
                ],
                total=total,
                offset=args.offset,
            )

    async def my_rules(self, args: Arguments) -> RulesResult:
        async with self.read() as db:
            preferences = await PreferenceService(db).get_preferences(self.user_id)
            if preferences is None:
                preferences = PreferenceService.default_preferences(self.user_id)
            rules = await rules_in_force(db, self.user_id)
            excluded = preferences.excluded_item_ids or []
            pieces = await self.pieces(
                db,
                {
                    *excluded,
                    *(rule.asked_by for rule in rules),
                    *(rule.target_id for rule in rules if rule.target_id is not None),
                },
            )
            never_rows = (
                await db.execute(
                    select(Outfit.id, func.count().over())
                    .where(
                        Outfit.user_id == self.user_id, Outfit.never_at.is_not(None), owned_outfit()
                    )
                    .order_by(Outfit.never_at.desc(), Outfit.id)
                    .limit(NEVER_LIMIT)
                )
            ).all()
            never_ids = [outfit_id for outfit_id, _total in never_rows]
            never_total = never_rows[0][1] if never_rows else 0
            never_pieces = await self.outfit_pieces(db, never_ids)
            return RulesResult(
                left_out=never_total - len(never_ids),
                favorite_colors=[
                    ColorPreference(color=color, scope="everywhere")
                    for color in preferences.color_favorites or []
                ],
                avoided_colors=[
                    ColorPreference(color=color, scope=scope)
                    for color, scope in avoid_scopes(preferences).items()
                ],
                pairing_rules=[
                    PairingRule(
                        kind=rule.kind,
                        piece=pieces[rule.asked_by],
                        target_piece=pieces.get(rule.target_id)
                        if rule.target_id is not None
                        else None,
                        target_type=rule.target_type if rule.target_id is None else None,
                    )
                    for rule in rules
                    if rule.asked_by in pieces
                    and (rule.target_id is None or rule.target_id in pieces)
                ],
                excluded_pieces=[pieces[item_id] for item_id in excluded if item_id in pieces],
                never_outfits=[
                    NeverOutfit(id=outfit_id, pieces=never_pieces.get(outfit_id, []))
                    for outfit_id in never_ids
                ],
                layering_preference=preferences.layering_preference,
                temperature_unit=preferences.temperature_unit,
                temperature_sensitivity=preferences.temperature_sensitivity,
                cold_threshold=preferences.cold_threshold,
                hot_threshold=preferences.hot_threshold,
                avoid_repeat_days=preferences.avoid_repeat_days,
                prefer_underused_items=preferences.prefer_underused_items,
                variety_level=preferences.variety_level,
                untrusted_text=RulesText(
                    standing_rules=[untrusted(rule) for rule in preferences.standing_rules or []]
                ),
            )


class InvalidArguments(Exception):
    pass


Args = TypeVar("Args", bound=Arguments)


def failure(code: ToolError) -> dict:
    return {"error": code}


def encoded_size(value: object) -> int:
    return len(RESULT_ENCODER.encode(value).encode())


def fit_result(result: BaseModel) -> dict:
    data = result.model_dump(mode="json", exclude_none=True)
    payload = {"data": data}
    if isinstance(result, PagedResult):
        rows = data[result.rows_field]
        if rows and result.offset + len(rows) < result.total:
            data["next_offset"] = result.offset + len(rows)
        while len(rows) > 1 and encoded_size(payload) > MAX_RESULT_BYTES:
            rows.pop()
            data["next_offset"] = result.offset + len(rows)
    elif isinstance(result, TrimmedResult):
        trim_lists(payload, result.trimmable_fields)
    elif isinstance(result, TripsResult) and encoded_size(payload) > MAX_RESULT_BYTES:
        full_trips = data["trips"]
        summaries = [trip.summary().model_dump(mode="json") for trip in result.trips]
        data["trips"] = summaries
        for index, full_trip in enumerate(full_trips):
            summary = summaries[index]
            summaries[index] = full_trip
            if encoded_size(payload) > MAX_RESULT_BYTES:
                summaries[index] = summary
    return payload if encoded_size(payload) <= MAX_RESULT_BYTES else failure("result_too_large")


def trim_lists(payload: dict, fields: tuple[str, ...]) -> None:
    size = encoded_size(payload)
    if size <= MAX_RESULT_BYTES:
        return
    data = payload["data"]
    rows_by_field = {field: [encoded_size(row) for row in data[field]] for field in fields}
    separator_size = len(RESULT_ENCODER.item_separator.encode())
    list_sizes = {
        field: sum(row_sizes) + separator_size * max(0, len(row_sizes) - 1)
        for field, row_sizes in rows_by_field.items()
    }
    while size > MAX_RESULT_BYTES:
        field = max(list_sizes, key=list_sizes.__getitem__)
        row_sizes = rows_by_field[field]
        if not row_sizes:
            break
        removed_size = row_sizes.pop() + (separator_size if row_sizes else 0)
        list_sizes[field] -= removed_size
        data[field].pop()
        before = data["left_out"]
        data["left_out"] += 1
        size += len(str(data["left_out"])) - len(str(before)) - removed_size


@dataclass(frozen=True)
class Tool(Generic[Args]):
    name: str
    description: str
    arguments: type[Args]
    function: Callable[[Lookups, Args], Awaitable[BaseModel]]

    def bind(self, lookups: Lookups) -> BoundTool:
        async def run(arguments: dict) -> dict:
            try:
                args = self.arguments.model_validate(arguments)
            except ValidationError:
                return failure("invalid_arguments")
            try:
                async with asyncio.timeout(TOOL_TIMEOUT):
                    return fit_result(await self.function(lookups, args))
            except (NotFound, DestinationNotFound):
                return failure("not_found")
            except NoHomePlace:
                return failure("no_home_place")
            except InvalidArguments:
                return failure("invalid_arguments")
            except TimeoutError:
                return failure("timed_out")
            except Exception:
                logger.warning("Chat lookup failed: %s", self.name)
                return failure("unavailable")

        return BoundTool(self.description, self.arguments, run)


REGISTRY = (
    Tool(
        "find_trips",
        "Find trips, including past trips. Pass next_offset as offset to see more.",
        OffsetQuery,
        Lookups.find_trips,
    ),
    Tool(
        "wishlist",
        "Find considering and passed wishlist pieces. Pass next_offset as offset to see more.",
        OffsetQuery,
        Lookups.wishlist,
    ),
    Tool(
        "clear_out",
        "Find pieces the clear-out screen asks about. Pass next_offset to see more.",
        OffsetQuery,
        Lookups.clear_out,
    ),
    Tool(
        "saved_outfits",
        "Find saved outfits by name. Pass next_offset as offset to see more.",
        OutfitSearch,
        Lookups.saved_outfits,
    ),
    Tool(
        "search_closet",
        "Find owned clothes by words like blue, or filter by type, closet group, season or wash status. "
        "To see more, pass next_offset as offset.",
        ClosetSearch,
        Lookups.search_closet,
    ),
    Tool(
        "piece_rules",
        "Find rules on a piece, including rules held by another piece.",
        PieceRulesQuery,
        Lookups.piece_rules,
    ),
    Tool(
        "weather",
        "Check weather for the hours the person is out. Without a place, use home. "
        "The start date defaults to today. Distant days use whole-day climate average lows and highs.",
        WeatherQuery,
        Lookups.weather,
    ),
    Tool(
        "recent_wears",
        "See what the person wore recently, newest first, to check repeats or find a previous outfit. "
        "To see more, pass next_offset as offset.",
        RecentWears,
        Lookups.recent_wears,
    ),
    Tool(
        "suggestions_for_day",
        "See open outfit suggestions and the person's plan for a day. Omit the day for today.",
        DaySuggestions,
        Lookups.suggestions_for_day,
    ),
    Tool(
        "trips",
        "Check upcoming or ongoing travel and the clothes planned for each day before giving trip or packing advice.",
        TripsQuery,
        Lookups.trips,
    ),
    Tool(
        "my_rules",
        "Read clothing rules and preferences before choosing an outfit. "
        "Includes color scopes, pairings, exclusions, Never outfits, layering, temperature and repeats.",
        Arguments,
        Lookups.my_rules,
    ),
)


def bind_tools(
    sessions: async_sessionmaker[AsyncSession],
    user_id: UUID,
    emit=None,
    *,
    chat_id: UUID | None = None,
    connection_kind=None,
) -> Tools:
    lookups = Lookups(sessions, user_id)
    tools = {tool.name: tool.bind(lookups) for tool in REGISTRY}
    offered = 0
    seen_outfits: set[str] = set()
    seen_wears: set[tuple[str, str]] = set()
    seen_suggestions: set[str] = set()
    offered_edits: dict[UUID, set[str]] = {}
    seen_pieces: set[str] = set()
    seen_rules: set[str] = set()
    offered_piece_fields: dict[UUID, set[str]] = {}
    offered_rule_pairs: set[tuple[str, str]] = set()
    offered_delete = False
    offered_main_photos: set[UUID] = set()
    seen_wishlist_photos: set[str] = set()

    original_closet = tools["search_closet"]

    async def remember_pieces(arguments: dict) -> dict:
        result = await original_closet.run(arguments)
        seen_pieces.update(piece["id"] for piece in result.get("data", {}).get("pieces", []))
        return result

    tools["search_closet"] = BoundTool(
        original_closet.description, original_closet.arguments, remember_pieces
    )
    original_rules = tools["piece_rules"]

    async def remember_rules(arguments: dict) -> dict:
        result = await original_rules.run(arguments)
        seen_rules.update(rule["id"] for rule in result.get("data", {}).get("rules", []))
        return result

    tools["piece_rules"] = BoundTool(
        original_rules.description, original_rules.arguments, remember_rules
    )
    offered_clear_out: set[UUID] = set()

    for name in ("recent_wears", "suggestions_for_day", "saved_outfits"):
        original = tools[name]

        async def remember(arguments: dict, *, tool=original, lookup=name) -> dict:
            result = await tool.run(arguments)
            data = result.get("data", {})
            if lookup == "recent_wears":
                for wear in data.get("wears", []):
                    seen_outfits.add(wear["outfit_id"])
                    seen_wears.add((wear["outfit_id"], wear["id"]))
            elif lookup == "suggestions_for_day":
                for suggestion in data.get("suggestions", []):
                    seen_suggestions.add(suggestion["id"])
                    seen_outfits.add(suggestion["outfit_id"])
            else:
                seen_outfits.update(outfit["id"] for outfit in data.get("outfits", []))
            return result

        tools[name] = BoundTool(original.description, original.arguments, remember)

    async def offer(arguments: dict) -> dict:
        nonlocal offered
        if offered >= MAX_CARDS_PER_TURN:
            try:
                limited_ids = TypeAdapter(list[UUID]).validate_python(arguments["piece_ids"])
            except (KeyError, TypeError, ValidationError):
                limited_ids = []
            return offer_refusal(OfferRefused("card_limit", limited_ids))
        try:
            args = OutfitOffer.model_validate(arguments)
        except ValidationError as error:
            if isinstance(arguments, dict) and all(
                issue["loc"] and issue["loc"][0] in {"name", "reason"} for issue in error.errors()
            ):
                try:
                    args = OutfitOffer.model_validate({**arguments, "name": "x", "reason": "x"})
                except ValidationError:
                    return failure("invalid_arguments")
                return offer_refusal(OfferRefused("bad_text", args.piece_ids))
            return failure("invalid_arguments")
        try:
            async with asyncio.timeout(TOOL_TIMEOUT):
                result = await lookups.offer_outfit(args)
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat offer validation failed")
            return failure("unavailable")
        if result.kind == "refused":
            return offer_refusal(result)
        if emit is None:
            return failure("unavailable")
        await emit(
            {
                "kind": EventKind.CARD,
                "card": {
                    "version": 1,
                    "kind": "outfit",
                    "day": args.day.isoformat(),
                    "name": args.name,
                    "reason": args.reason,
                    "piece_ids": [str(item) for item in args.piece_ids],
                },
            },
            None,
        )
        offered += 1
        return {
            "data": {"shown": True, "instruction": "The card is shown. Do not list its pieces."}
        }

    tools["offer_outfit"] = BoundTool(
        "Show a validated outfit card. The person chooses whether to plan it.", OutfitOffer, offer
    )

    def log_offer(kind: Literal["wear", "wash"]):
        async def run(arguments: dict) -> dict:
            nonlocal offered
            if offered >= MAX_CARDS_PER_TURN:
                try:
                    piece_ids = TypeAdapter(list[UUID]).validate_python(arguments["piece_ids"])
                except (KeyError, TypeError, ValidationError):
                    piece_ids = []
                return {
                    **offer_refusal(OfferRefused("card_limit", piece_ids)),
                    "instruction": "Stop offering cards for this turn.",
                }
            try:
                args = (WearOffer if kind == "wear" else WashOffer).model_validate(arguments)
            except ValidationError:
                return failure("invalid_arguments")
            try:
                async with asyncio.timeout(TOOL_TIMEOUT):
                    result = await lookups.offer_log(args)
            except TimeoutError:
                return failure("timed_out")
            except Exception:
                logger.warning("Chat offer validation failed")
                return failure("unavailable")
            if result.kind == "refused":
                return offer_refusal(result)
            if emit is None:
                return failure("unavailable")
            await emit(
                {
                    "kind": EventKind.CARD,
                    "card": {"version": 1, "kind": kind, **args.model_dump(mode="json")},
                },
                None,
            )
            offered += 1
            return {
                "data": {
                    "shown": True,
                    "instruction": "The card is shown. Nothing is logged until the person taps it.",
                }
            }

        return run

    tools["offer_wear"] = BoundTool("Offer a card to log a wear.", WearOffer, log_offer("wear"))
    tools["offer_wash"] = BoundTool(
        "Offer a card to log a wash today.", WashOffer, log_offer("wash")
    )

    async def offer_action(arguments: dict) -> dict:
        nonlocal offered
        if offered >= MAX_CARDS_PER_TURN:
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = OutfitActionOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        action = args.action
        changes_name = isinstance(action, RenameAction) or (
            isinstance(action, SaveAction) and action.name is not None
        )
        if changes_name or isinstance(action, ChangePiecesAction):
            edits = offered_edits.get(action.outfit_id, set())
            if (changes_name and "change_pieces" in edits) or (
                isinstance(action, ChangePiecesAction) and action.name is None and "name" in edits
            ):
                return {
                    **offer_refusal(OfferRefused("combine_actions", [])),
                    "instruction": "Combine the name and pieces in one change_pieces card.",
                }
        if isinstance(
            action,
            (RateAction, NoteAction, SaveAction, RenameAction, ChangePiecesAction, DeleteAction),
        ):
            if str(action.outfit_id) not in seen_outfits or (
                isinstance(action, (RateAction, NoteAction))
                and action.wear_id is not None
                and (str(action.outfit_id), str(action.wear_id)) not in seen_wears
            ):
                return {
                    **offer_refusal(OfferRefused("outfit_unavailable", [])),
                    "instruction": "Look it up again, then offer the card.",
                }
        elif str(action.suggestion_id) not in seen_suggestions:
            return {
                **offer_refusal(OfferRefused("suggestion_unavailable", [])),
                "instruction": "Look it up again, then offer the card.",
            }
        try:
            async with asyncio.timeout(TOOL_TIMEOUT):
                result = await lookups.outfit_action(args)
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat action offer validation failed")
            return failure("unavailable")
        if isinstance(result, OfferRefused):
            return offer_refusal(result)
        if emit is None:
            return failure("unavailable")
        await emit(
            {
                "kind": EventKind.CARD,
                "card": {
                    "version": 1,
                    "kind": "outfit_action",
                    **args.model_dump(mode="json"),
                    **result,
                },
            },
            None,
        )
        offered += 1
        if changes_name or isinstance(action, ChangePiecesAction):
            offered_edits.setdefault(action.outfit_id, set()).add(
                "name" if changes_name else "change_pieces"
            )
        return {
            "data": {
                "shown": True,
                "instruction": "The action is only done when the person taps the card.",
            }
        }

    tools["offer_outfit_action"] = BoundTool(
        "Offer the requested outfit action for confirmation.", OutfitActionOffer, offer_action
    )

    async def offer_preference(arguments: dict) -> dict:
        nonlocal offered
        if offered >= MAX_CARDS_PER_TURN:
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = PreferenceOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if emit is None:
            return failure("unavailable")
        resolved_location = None
        found_place = None
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                old_value = await current_value(db, user_id, args.change)
                if await color_conflict(db, user_id, args.change):
                    return {
                        **offer_refusal(OfferRefused("color_conflict", [])),
                        "instruction": "Open Settings > Colors to resolve the conflicting color.",
                    }
                if args.change.kind not in ("fit_measurement", "body_measurement", "location"):
                    preferences = await PreferenceService(db).get_preferences(user_id)
                    preferences = preferences or PreferenceService.default_preferences(user_id)
                    if manual_wash(preferences, args.change):
                        return {
                            **offer_refusal(OfferRefused("manual_wash", [])),
                            "instruction": MANUAL_WASH_INSTRUCTION,
                        }
                    preference_update(preferences, args.change)
                if args.change.kind == "location":
                    place = await WeatherService().geocode_location_name(args.change.location_name)
                    if place is None:
                        return {
                            **offer_refusal(OfferRefused("location_unavailable", [])),
                            "instruction": "Open Settings > Account > Location.",
                        }
                    latitude, longitude, found_place = place
                    resolved_location = UserProfileUpdate(
                        location_name=args.change.location_name,
                        location_lat=latitude,
                        location_lon=longitude,
                    ).model_dump(exclude_unset=True, mode="json")
                    found_place = found_place or args.change.location_name
        except TimeoutError:
            return failure("timed_out")
        except GeocodingServiceError:
            return {
                **offer_refusal(OfferRefused("location_unavailable", [])),
                "instruction": "Open Settings > Account > Location.",
            }
        except ValidationError:
            return failure("invalid_arguments")
        except Exception:
            logger.warning("Chat preference offer validation failed")
            return failure("unavailable")
        await emit(
            {
                "kind": EventKind.CARD,
                "card": {
                    "version": 1,
                    "kind": "preference_change",
                    **args.model_dump(mode="json", exclude_unset=True),
                    "old_value": old_value,
                    **(
                        {"resolved_location": resolved_location, "found_place": found_place}
                        if resolved_location is not None
                        else {}
                    ),
                    **(
                        {"new_value": normalized_value(args.change)}
                        if args.change.kind
                        in (
                            "body_measurement",
                            "fit_measurement",
                            "cold_threshold",
                            "hot_threshold",
                        )
                        else {}
                    ),
                },
            },
            None,
        )
        offered += 1
        return {
            "data": {
                "shown": True,
                "instruction": "The change is only saved when the person taps the card.",
            }
        }

    tools["offer_preference_change"] = BoundTool(
        "Offer a requested preference change for confirmation.", PreferenceOffer, offer_preference
    )

    async def offer_piece(arguments: dict) -> dict:
        nonlocal offered, offered_delete
        if offered >= MAX_CARDS_PER_TURN:
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = PieceActionOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        action = args.action
        if action.kind == "delete" and offered_delete:
            return offer_refusal(OfferRefused("delete_limit", [action.piece_id]))
        if (
            action.kind == "edit"
            and "type" in action.changes.model_fields_set
            and action.changes.type not in TYPES
        ) or (
            action.kind == "add_rule"
            and action.target_type is not None
            and action.target_type not in TYPES
        ):
            return {
                **offer_refusal(OfferRefused("invalid_piece_type", [action.piece_id])),
                "instruction": "Choose a piece type from the available types.",
                "valid_types": TYPES,
            }
        if str(args.action.piece_id) not in seen_pieces:
            return offer_refusal(OfferRefused("piece_unavailable", [args.action.piece_id]))
        if (
            args.action.kind == "add_rule"
            and args.action.target_piece_id is not None
            and str(args.action.target_piece_id) not in seen_pieces
        ):
            return offer_refusal(OfferRefused("piece_unavailable", [args.action.target_piece_id]))
        if args.action.kind == "remove_rule" and str(args.action.rule_id) not in seen_rules:
            return failure("not_found")
        if args.action.kind == "edit":
            fields = set(args.action.changes.model_fields_set) - {"tags"}
            if args.action.changes.tags is not None:
                fields.update(
                    field if field in ("primary_color", "colors") else f"tags.{field}"
                    for field in args.action.changes.tags.model_fields_set
                )
        elif args.action.kind in ("archive", "restore"):
            fields = {"is_archived"}
        elif args.action.kind in ("in_the_wash", "still_clean"):
            fields = {"wash_status"}
        elif args.action.kind == "add_rule":
            fields = {f"rule.{args.action.target_piece_id or args.action.target_type}"}
        elif args.action.kind == "remove_rule":
            fields = {f"rule_id.{args.action.rule_id}"}
        else:
            fields = {args.action.kind}
        if emit is None:
            return failure("unavailable")
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                item = await ItemService(db).get_by_id(args.action.piece_id, user_id)
                if item is None:
                    return offer_refusal(OfferRefused("piece_unavailable", [args.action.piece_id]))
                if args.action.kind == "archive" and item.is_archived:
                    return offer_refusal(OfferRefused("already_archived", [item.id]))
                if args.action.kind == "restore" and not item.is_archived:
                    return offer_refusal(OfferRefused("not_archived", [item.id]))
                if not edit_fields_available(item, args.action):
                    return {
                        **offer_refusal(OfferRefused("field_unavailable", [item.id])),
                        "instruction": "This field is unavailable for this piece's type.",
                    }
                if args.action.kind in ("in_the_wash", "still_clean") and never_washed(item):
                    return offer_refusal(OfferRefused("never_washed", [item.id]))
                if args.action.kind == "edit":
                    prepare_type_edit(item, args.action.changes)
                    if "subtype" in args.action.changes.model_fields_set:
                        fields.add("subtype")
                if await manual_piece_wash(db, user_id, item, args.action):
                    return {
                        **offer_refusal(OfferRefused("manual_wash", [item.id])),
                        "instruction": MANUAL_WASH_INSTRUCTION,
                    }
                if args.action.kind == "edit" and args.action.changes.tags is not None:
                    tags = args.action.changes.tags
                    try:
                        normalized = normalize_tag_edits(
                            tags.model_dump(exclude_unset=True), item.tags
                        )
                    except ValueError:
                        return offer_refusal(OfferRefused("invalid_tag_value", [item.id]))
                    args.action.changes.tags = type(tags).model_validate(normalized)
                if args.action.kind == "edit":
                    prepare_color_edit(item, args.action.changes)
                if args.action.kind == "add_rule":
                    target_id = args.action.target_piece_id
                    if target_id == item.id:
                        return offer_refusal(OfferRefused("rule_on_itself", [item.id]))
                    target = (
                        await ItemService(db).get_by_id(target_id, user_id) if target_id else None
                    )
                    if target_id and target is None:
                        return offer_refusal(OfferRefused("piece_unavailable", [target_id]))
                    types = {item.id: item.type}
                    if target:
                        types[target.id] = target.type
                    rule = PieceRule(
                        item.id,
                        args.action.rule_kind,
                        target.type if target else args.action.target_type,
                        target_id,
                    )
                    try:
                        await ItemRuleService(db)._refuse_clash(user_id, rule, types)
                    except HTTPException as refusal:
                        reasons = {"RULE_EXISTS": "rule_exists", "RULE_CONFLICT": "rule_conflict"}
                        reason = reasons.get(refusal.detail.get("error_code"))
                        if reason is None:
                            raise
                        return {
                            **offer_refusal(OfferRefused(reason, [item.id])),
                            "instruction": refusal.detail["message"],
                        }
                old_values = await action_values(db, user_id, item, args.action)
                if args.action.kind == "delete" and old_values["archive_reasons"]:
                    reason = (
                        "archive_only_worn"
                        if "worn" in old_values["archive_reasons"]
                        else "archive_only_rated"
                    )
                    instruction = "This piece can only be archived."
                    if not item.is_archived:
                        instruction += " Offer the archive card."
                    return {
                        **offer_refusal(OfferRefused(reason, [item.id])),
                        "instruction": instruction,
                    }
                if args.action.kind == "delete":
                    old_values = deletion_summary(item, old_values)
                old_values, old_hashes = bounded_values(old_values)
                effects = (
                    edit_effects(item, args.action.changes) if args.action.kind == "edit" else {}
                )
                fields.update(effects)
                if "primary_color" in fields:
                    fields.add("colors")
                if "colors" in fields:
                    fields.add("primary_color")
                rule_pair = None
                if args.action.kind == "add_rule":
                    rule_pair = (
                        str(item.id),
                        str(args.action.target_piece_id or args.action.target_type),
                    )
                    if args.action.rule_kind == "never" and args.action.target_piece_id:
                        rule_pair = tuple(sorted(rule_pair))
                elif args.action.kind == "remove_rule":
                    rule_pair = (
                        old_values["piece_id"],
                        str(old_values["target_piece_id"] or old_values["target_type"]),
                    )
                    if old_values["kind"] == "never" and old_values["target_piece_id"]:
                        rule_pair = tuple(sorted(rule_pair))
                if rule_pair in offered_rule_pairs:
                    return offer_refusal(OfferRefused("combine_actions", [item.id]))
                previous_fields = offered_piece_fields.get(item.id, set())
                if (action.kind == "delete" and previous_fields) or "delete" in previous_fields:
                    return offer_refusal(OfferRefused("combine_actions", [item.id]))
                if ("quantity" in fields and "wash_status" in previous_fields) or (
                    "wash_status" in fields and "quantity" in previous_fields
                ):
                    return {
                        **offer_refusal(OfferRefused("combine_actions", [item.id])),
                        "instruction": "Offer this action after the person taps the first card.",
                    }
                if fields & previous_fields:
                    return offer_refusal(OfferRefused("combine_actions", [item.id]))
                piece_name = item.name or item.type
                piece_type = item.type if args.action.kind == "delete" and not item.name else None
                subtype_type = (
                    item.type
                    if args.action.kind == "edit"
                    and "subtype" in args.action.changes.model_fields_set
                    and "type" not in args.action.changes.model_fields_set
                    else None
                )
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat piece offer validation failed")
            return failure("unavailable")
        await emit(
            {
                "kind": EventKind.CARD,
                "card": {
                    "version": 1,
                    "kind": "piece_action",
                    **args.model_dump(mode="json", exclude_unset=True),
                    "old_values": old_values,
                    "old_hashes": old_hashes,
                    **({"subtype_type": subtype_type} if subtype_type is not None else {}),
                    "effects": effects,
                    "piece_name": piece_name,
                    **({"piece_type": piece_type} if piece_type is not None else {}),
                },
            },
            None,
        )
        offered += 1
        if action.kind == "delete":
            offered_delete = True
        offered_piece_fields.setdefault(args.action.piece_id, set()).update(fields)
        if rule_pair is not None:
            offered_rule_pairs.add(rule_pair)
        return {
            "data": {
                "shown": True,
                "instruction": "The action is only done when the person taps the card.",
            }
        }

    tools["offer_piece_action"] = BoundTool(
        "Offer a requested piece action for confirmation.", PieceActionOffer, offer_piece
    )

    async def offer_clear_out(arguments: dict) -> dict:
        nonlocal offered
        if offered >= MAX_CARDS_PER_TURN:
            return offer_refusal(OfferRefused("card_limit", []))
        try:
            args = ClearOutOffer.model_validate(arguments)
        except ValidationError:
            return failure("invalid_arguments")
        if args.item_id in offered_clear_out:
            return offer_refusal(OfferRefused("already_answered", [args.item_id]))
        if emit is None:
            return failure("unavailable")
        try:
            async with asyncio.timeout(TOOL_TIMEOUT), lookups.read() as db:
                found, old_answer = await offer_snapshot(db, user_id, args.item_id)
        except TimeoutError:
            return failure("timed_out")
        except Exception:
            logger.warning("Chat clear-out offer validation failed")
            return failure("unavailable")
        if not found:
            return offer_refusal(OfferRefused("piece_unavailable", [args.item_id]))
        await emit(
            {
                "kind": EventKind.CARD,
                "card": {
                    "version": 1,
                    "kind": "clear_out",
                    **args.model_dump(mode="json"),
                    "old_answer": old_answer,
                },
            },
            None,
        )
        offered += 1
        offered_clear_out.add(args.item_id)
        return {
            "data": {
                "shown": True,
                "instruction": "The answer is saved only when the person taps the card.",
            }
        }

    tools["offer_clear_out"] = BoundTool(
        "Offer the requested clear-out answer for confirmation.", ClearOutOffer, offer_clear_out
    )

    def card_limit():
        return offered >= MAX_CARDS_PER_TURN

    def card_added():
        nonlocal offered
        offered += 1

    tools.update(bind_wishlist_tools(tools, lookups, user_id, emit, card_limit, card_added))
    wishlist = tools["wishlist"]

    async def remember_wishlist_photos(arguments: dict) -> dict:
        result = await wishlist.run(arguments)
        seen_wishlist_photos.update(
            piece["id"] for piece in result.get("data", {}).get("pieces", [])
        )
        return result

    tools["wishlist"] = BoundTool(
        wishlist.description, wishlist.arguments, remember_wishlist_photos
    )
    if connection_kind == ConnectionKind.OWN_KEY:
        tools["offer_photo_edit"] = bind_photo_edit_tool(
            lookups,
            user_id,
            emit,
            lambda item_id: item_id in seen_pieces or item_id in seen_wishlist_photos,
            offered_main_photos,
            card_limit,
            card_added,
        )
    tools["offer_buy_check"] = bind_buy_check_tool(lookups, user_id, emit, card_limit, card_added)
    tools.update(
        bind_trip_delete_tools(tools, lookups, sessions, user_id, emit, card_limit, card_added)
    )

    tools.update(
        bind_inspiration_tools(
            lookups, user_id, emit, chat_id, connection_kind, card_limit, card_added
        )
    )
    tools.update(
        bind_piece_photo_tools(
            lookups,
            user_id,
            emit,
            chat_id,
            connection_kind,
            card_limit,
            card_added,
            offered_main_photos,
        )
    )
    tools["offer_picture"] = bind_picture_tool(
        lookups, user_id, emit, seen_outfits, card_limit, card_added
    )
    tools["offer_day_suggestions"] = bind_day_suggestions_tool(
        lookups, user_id, emit, card_limit, card_added
    )
    tools["offer_trip_plan"] = bind_trip_plan_tool(lookups, user_id, emit, card_limit, card_added)
    return tools
