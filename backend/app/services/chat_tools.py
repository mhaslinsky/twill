import asyncio
import json
import logging
from collections import defaultdict
from collections.abc import AsyncIterator, Awaitable, Callable, Collection
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Annotated, Generic, Literal, TypeVar
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.considering import owned_item, owned_outfit
from app.models.item import ClothingItem, ItemStatus
from app.models.outfit import Outfit, OutfitItem
from app.models.user import User
from app.schemas.color import AvoidScope
from app.schemas.item import ItemFilter
from app.services.chat_connection import BoundTool, Tools
from app.services.color_preferences import avoid_scopes
from app.services.item_rule_service import rules_in_force
from app.services.item_service import ItemService
from app.services.outfit_references import trip_day_ids
from app.services.preference_service import PreferenceService
from app.services.suggestion_service import SuggestionService
from app.services.trip_service import DestinationNotFound, TripService, TripWeather
from app.services.wear_list_service import WearListService
from app.utils.garment_vocabulary import SEASONS
from app.utils.item_search import GROUPS
from app.utils.piece_rules import NEVER, WITH
from app.utils.timezone import get_user_today

logger = logging.getLogger(__name__)
TOOL_TIMEOUT = 20
MAX_RESULT_BYTES = 8 * 1024
TEXT_LIMIT = 300
PAGE_LIMIT = 30
NEVER_LIMIT = 30

Page = Annotated[int, Field(strict=True, ge=1, le=2**31 - 1)]
PageSize = Annotated[int, Field(strict=True, ge=1, le=PAGE_LIMIT)]
ToolError = Literal[
    "invalid_arguments", "not_found", "timed_out", "result_too_large", "unavailable"
]


class Arguments(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ClosetSearch(Arguments):
    words: str | None = Field(default=None, max_length=TEXT_LIMIT)
    type: str | None = Field(default=None, min_length=1, max_length=50)
    group: Literal[GROUPS] | None = None
    season: Literal[SEASONS] | None = None
    wash: Literal["clean", "in_wash"] | None = None
    page: Page = 1
    page_size: PageSize = PAGE_LIMIT


class WeatherQuery(Arguments):
    place: str = Field(min_length=1, max_length=200)
    start_date: date | None = None
    days: int = Field(default=1, strict=True, ge=1, le=14)


class RecentWears(Arguments):
    wear_id: UUID | None = None
    page: Page = 1
    page_size: PageSize = 10


class DaySuggestions(Arguments):
    day: date | None = None
    suggestion_id: UUID | None = None


class TripsQuery(Arguments):
    trip_id: UUID | None = None


ShortText = Annotated[str, StringConstraints(max_length=TEXT_LIMIT)]


def untrusted(value: str | None) -> str | None:
    return value.replace("\x00", "")[:TEXT_LIMIT] if value is not None else None


class PieceText(BaseModel):
    name: ShortText | None


class ClosetText(PieceText):
    brand: ShortText | None
    description: ShortText | None


class Piece(BaseModel):
    id: UUID
    type: str
    color: str | None
    untrusted_text: PieceText


class ClosetPiece(Piece):
    needs_wash: bool
    in_wash: bool
    untrusted_text: ClosetText


class ClosetResult(BaseModel):
    pieces: list[ClosetPiece]
    total: int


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
    date: date
    pieces: list[Piece]


class WearsResult(BaseModel):
    wears: list[Wear]
    total: int


class Suggestion(BaseModel):
    id: UUID
    pieces: list[Piece]


class SuggestionsResult(BaseModel):
    date: date
    suggestions: list[Suggestion]


class TripText(BaseModel):
    destination: ShortText


class TripDay(BaseModel):
    date: date
    pieces: list[Piece]


class UpcomingTrip(BaseModel):
    id: UUID
    start_date: date
    end_date: date
    days: list[TripDay]
    untrusted_text: TripText


class TripsResult(BaseModel):
    trips: list[UpcomingTrip]


class ColorPreference(BaseModel):
    color: str
    scope: AvoidScope


class PairingRule(BaseModel):
    item_id: UUID
    kind: Literal[WITH, NEVER]
    target_type: str
    target_item_id: UUID | None


class NeverOutfit(BaseModel):
    id: UUID
    pieces: list[Piece]


class RulesText(BaseModel):
    standing_rules: list[ShortText]


class RulesResult(BaseModel):
    favorite_colors: list[ColorPreference]
    avoided_colors: list[ColorPreference]
    pairing_rules: list[PairingRule]
    excluded_pieces: list[Piece]
    never_outfits: list[NeverOutfit]
    layering_preference: str
    temperature_unit: str
    temperature_sensitivity: str
    cold_threshold: int
    hot_threshold: int
    avoid_repeat_days: int
    prefer_underused_items: bool
    variety_level: str
    untrusted_text: RulesText


class NotFound(Exception):
    pass


def piece(item: ClothingItem) -> Piece:
    return Piece(
        id=item.id,
        type=item.type,
        color=item.primary_color or next(iter(item.colors or []), None),
        untrusted_text=PieceText(name=untrusted(item.name)),
    )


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

    async def pieces(self, db: AsyncSession, ids: Collection[UUID]) -> dict[UUID, Piece]:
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
        self, db: AsyncSession, ids: Collection[UUID]
    ) -> dict[UUID, list[Piece]]:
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
                    owned_item(),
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
            status=ItemStatus.ready,
        )
        async with self.read() as db:
            items, total = await ItemService(db).get_list(
                self.user_id, filters, args.page, args.page_size, include_notes=False
            )
            return ClosetResult(
                pieces=[
                    ClosetPiece(
                        id=item.id,
                        type=item.type,
                        color=item.primary_color or next(iter(item.colors or []), None),
                        needs_wash=item.needs_wash,
                        in_wash=item.needs_wash or item.clean_count < item.quantity,
                        untrusted_text=ClosetText(
                            name=untrusted(item.name),
                            brand=untrusted(item.brand),
                            description=untrusted(item.ai_description),
                        ),
                    )
                    for item in items
                ],
                total=total,
            )

    async def weather(self, args: WeatherQuery) -> WeatherResult:
        async with self.read() as db:
            start = args.start_date or get_user_today(await self.user(db))
            hours = await PreferenceService(db).active_hours(self.user_id)
        try:
            dates = [start + timedelta(days=offset) for offset in range(args.days)]
        except OverflowError as error:
            raise InvalidArguments from error
        days = await TripWeather().for_dates(args.place, dates, active_hours=hours)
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
        async with self.read() as db:
            user = await self.user(db)
            entries, total = await WearListService(db).get_page(
                self.user_id,
                date_from=None,
                date_to=get_user_today(user),
                before=None,
                timezone=user.timezone,
                page=1 if args.wear_id else args.page,
                page_size=args.page_size,
                wear_id=args.wear_id,
                include_details=False,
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
                        date=entry.wear.local_date,
                        pieces=[
                            pieces[worn.item.id] for worn in entry.pieces if worn.item.id in pieces
                        ],
                    )
                    for entry in entries
                ],
                total=total,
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
                        pieces=[pieces[item_id] for item_id in ids[row.id] if item_id in pieces],
                    )
                    for row in suggestions
                ],
            )

    async def trips(self, args: TripsQuery) -> TripsResult:
        async with self.read() as db:
            today = get_user_today(await self.user(db))
            trips = await TripService(db).listed(self.user_id, from_day=today, trip_id=args.trip_id)
            if args.trip_id and not trips:
                raise NotFound
            pieces = await self.outfit_pieces(
                db,
                {outfit_id for trip in trips for outfit_id in trip_day_ids(trip.days, "outfit_id")},
            )
            return TripsResult(
                trips=[
                    UpcomingTrip(
                        id=trip.id,
                        start_date=trip.start_date,
                        end_date=trip.end_date,
                        untrusted_text=TripText(destination=untrusted(trip.destination)),
                        days=[
                            TripDay(
                                date=day["date"],
                                pieces=[
                                    item
                                    for outfit_id in trip_day_ids([day], "outfit_id")
                                    for item in pieces.get(outfit_id, [])
                                ],
                            )
                            for day in trip.days
                        ],
                    )
                    for trip in trips
                ]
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
            never_ids = list(
                await db.scalars(
                    select(Outfit.id)
                    .where(
                        Outfit.user_id == self.user_id, Outfit.never_at.is_not(None), owned_outfit()
                    )
                    .order_by(Outfit.never_at.desc(), Outfit.id)
                    .limit(NEVER_LIMIT)
                )
            )
            never_pieces = await self.outfit_pieces(db, never_ids)
            return RulesResult(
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
                        item_id=rule.asked_by,
                        kind=rule.kind,
                        target_type=rule.target_type,
                        target_item_id=rule.target_id,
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
                    result = {"data": (await self.function(lookups, args)).model_dump(mode="json")}
                    size = len(json.dumps(result, ensure_ascii=False, allow_nan=False).encode())
                    return result if size <= MAX_RESULT_BYTES else failure("result_too_large")
            except (NotFound, DestinationNotFound):
                return failure("not_found")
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
        "search_closet",
        "Find owned pieces by words, filters and page.",
        ClosetSearch,
        Lookups.search_closet,
    ),
    Tool(
        "weather",
        "Get forecast or climate temperatures for a place.",
        WeatherQuery,
        Lookups.weather,
    ),
    Tool(
        "recent_wears",
        "List recently worn outfits and their pieces.",
        RecentWears,
        Lookups.recent_wears,
    ),
    Tool(
        "suggestions_for_day",
        "List open outfit suggestions for a day.",
        DaySuggestions,
        Lookups.suggestions_for_day,
    ),
    Tool("trips", "List current and upcoming trips and planned pieces.", TripsQuery, Lookups.trips),
    Tool("my_rules", "Read standing rules and outfit preferences.", Arguments, Lookups.my_rules),
)


def bind_tools(sessions: async_sessionmaker[AsyncSession], user_id: UUID) -> Tools:
    lookups = Lookups(sessions, user_id)
    return {tool.name: tool.bind(lookups) for tool in REGISTRY}
