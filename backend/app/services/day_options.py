import hashlib
import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import date, timedelta
from typing import Literal
from uuid import UUID

from app.models.outfit_record import OutfitSuggestion
from app.models.user import User
from app.services.suggested_outfit import SuggestedOutfit
from app.utils.timezone import get_user_today

DAY_OPTION_ORIGINS = ("scheduled", "on_demand", "external")
SUGGEST_AHEAD_DAYS = 7
DayMode = Literal["more", "new"]
DayReason = Literal[
    "full",
    "logged",
    "busy",
    "no_location",
    "ai_off",
    "nothing_found",
    "day_out_of_range",
    "options_changed",
]


@dataclass(kw_only=True)
class GenerationAttempt:
    ai_sent: bool = False
    provider_status: int | None = None
    before_request: Callable[[], Awaitable[None]] | None = None

    def note_attempt(self, status: int | None) -> None:
        self.ai_sent = True
        self.provider_status = status


@dataclass
class DayGeneration(GenerationAttempt):
    shown_revision: str | None


@dataclass
class DayTopUp:
    outfits: list[SuggestedOutfit]
    new_ids: tuple[UUID, ...] = ()
    ai_sent: bool = False
    reason: DayReason | None = None
    skipped_occasions: tuple[str | None, ...] = ()
    problem: Exception | None = None


@dataclass
class DayCapacity:
    outfits: list[SuggestedOutfit]
    count: int
    replace: list[OutfitSuggestion]
    reason: DayReason | None = None


class DayLocationError(ValueError):
    pass


class DayBusyError(Exception):
    pass


def in_suggestion_range(user: User, day: date) -> bool:
    today = get_user_today(user)
    return today <= day <= today + timedelta(days=SUGGEST_AHEAD_DAYS)


def has_location(user: User) -> bool:
    return bool(
        user.location_name or (user.location_lat is not None and user.location_lon is not None)
    )


def options_revision(rows: list[OutfitSuggestion]) -> str:
    state = [
        [
            str(row.id),
            str(row.outfit_id),
            row.proposed_items,
            (row.created_at if row.updated_at == row.viewed_at else row.updated_at).isoformat(),
            row.responded_at.isoformat() if row.responded_at else None,
        ]
        for row in sorted(rows, key=lambda row: row.id)
    ]
    return hashlib.sha256(json.dumps(state, sort_keys=True).encode()).hexdigest()
