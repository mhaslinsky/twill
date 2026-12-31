import asyncio
import logging
from typing import Annotated, Literal
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, status
from typing_extensions import TypedDict

from app.config import get_settings
from app.data.color_seasons import COLOR_SEASONS, ColorSeason, stored_color_season
from app.database import DbSession
from app.models.user import User
from app.schemas.fit_profile import FitProfile
from app.schemas.outfit import stored_occasion_or_default
from app.schemas.outfit_regroup import RegroupApply, RegroupReport, RegroupRequest
from app.schemas.preference import (
    ColorSeasonPalette,
    PreferenceResponse,
    PreferenceUpdate,
    PreviewPreferenceReset,
    StyleProfile,
    stored_laundry_modes,
    stored_outfit_identity_types,
    stored_wash_intervals,
)
from app.services.color_preferences import avoid_scopes
from app.services.fit_profile_service import FitProfileService
from app.services.learning_service import LearningService
from app.services.outfit_identity import counting_rule
from app.services.outfit_regroup_plan import plan_regroup
from app.services.outfit_regroup_service import (
    RegroupBusy,
    RegroupPlanChanged,
    apply_regroup,
)
from app.services.pinned_ai import (
    AIAddressNotAllowed,
    InvalidAIAddress,
    InvalidAIReply,
    PinnedAIClient,
    models_url,
    personal_ai_address,
    tags_url,
)
from app.services.preference_service import PreferenceService
from app.services.preview_learning_service import learning_status
from app.utils.auth import get_current_user
from app.utils.preference_defaults import (
    DEFAULT_LAYERING_PREFERENCE,
    DEFAULT_PREFER_UNDERUSED_ITEMS,
    DEFAULT_TEMPERATURE_SENSITIVITY,
    DEFAULT_TEMPERATURE_UNIT,
    DEFAULT_VARIETY_LEVEL,
)
from app.utils.rate_limit import rate_limit_by_user
from app.utils.scales import (
    DEFAULT_AVOID_REPEAT_DAYS,
    DEFAULT_COLD_THRESHOLD,
    DEFAULT_HOT_THRESHOLD,
)

router = APIRouter(prefix="/users/me/preferences", tags=["Preferences"])
logger = logging.getLogger(__name__)


@router.get("/color-seasons", response_model=dict[ColorSeason, ColorSeasonPalette])
async def get_color_season_palettes(
    current_user: Annotated[User, Depends(get_current_user)],
) -> dict[str, dict[str, list[str]]]:
    return COLOR_SEASONS


def _build_preference_response(preferences, preview_preferences) -> PreferenceResponse:
    return PreferenceResponse(
        options_per_day=preferences.options_per_day,
        active_start_hour=preferences.active_start_hour,
        active_end_hour=preferences.active_end_hour,
        wash_intervals=stored_wash_intervals(preferences.wash_intervals),
        laundry_modes=stored_laundry_modes(preferences.laundry_modes),
        outfit_identity_types=stored_outfit_identity_types(preferences.outfit_identity_types),
        color_season=stored_color_season(preferences.style_profile),
        preview_preferences={
            **preview_preferences,
            "learning": learning_status(preview_preferences),
        },
        standing_rules=preferences.standing_rules if preferences.standing_rules is not None else [],
        color_favorites=preferences.color_favorites
        if preferences.color_favorites is not None
        else [],
        color_avoid=preferences.color_avoid if preferences.color_avoid is not None else [],
        color_avoid_scopes=avoid_scopes(preferences),
        style_profile=preferences.style_profile
        if preferences.style_profile is not None
        else StyleProfile().model_dump(),
        default_occasion=stored_occasion_or_default(preferences.default_occasion),
        temperature_unit=preferences.temperature_unit
        if preferences.temperature_unit is not None
        else DEFAULT_TEMPERATURE_UNIT,
        temperature_sensitivity=preferences.temperature_sensitivity
        if preferences.temperature_sensitivity is not None
        else DEFAULT_TEMPERATURE_SENSITIVITY,
        cold_threshold=preferences.cold_threshold
        if preferences.cold_threshold is not None
        else DEFAULT_COLD_THRESHOLD,
        hot_threshold=preferences.hot_threshold
        if preferences.hot_threshold is not None
        else DEFAULT_HOT_THRESHOLD,
        layering_preference=preferences.layering_preference
        if preferences.layering_preference is not None
        else DEFAULT_LAYERING_PREFERENCE,
        avoid_repeat_days=preferences.avoid_repeat_days
        if preferences.avoid_repeat_days is not None
        else DEFAULT_AVOID_REPEAT_DAYS,
        prefer_underused_items=preferences.prefer_underused_items
        if preferences.prefer_underused_items is not None
        else DEFAULT_PREFER_UNDERUSED_ITEMS,
        suggest_underwear=bool(preferences.suggest_underwear),
        variety_level=preferences.variety_level
        if preferences.variety_level is not None
        else DEFAULT_VARIETY_LEVEL,
        ai_endpoints=preferences.ai_endpoints if preferences.ai_endpoints is not None else [],
    )


@router.get("", response_model=PreferenceResponse)
async def get_preferences(
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
) -> PreferenceResponse:
    service = PreferenceService(db)
    preferences = await service.get_or_create_preferences(current_user.id)
    return _build_preference_response(
        preferences, await service.preview_preferences(current_user.id)
    )


@router.patch("", response_model=PreferenceResponse)
async def update_preferences(
    data: PreferenceUpdate,
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
) -> PreferenceResponse:
    allowed_addresses = get_settings().ai_allowed_addresses
    for endpoint in data.ai_endpoints or ():
        try:
            personal_ai_address(endpoint.url, allowed_addresses)
        except (InvalidAIAddress, AIAddressNotAllowed) as error:
            raise HTTPException(
                status.HTTP_422_UNPROCESSABLE_ENTITY, detail={"error_code": error.code}
            ) from None
    service = PreferenceService(db)
    preferences = await service.update_preferences(current_user.id, data)
    return _build_preference_response(
        preferences, await service.preview_preferences(current_user.id)
    )


@router.post("/reset", response_model=PreferenceResponse)
async def reset_preferences(
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
    data: PreviewPreferenceReset | None = None,
) -> PreferenceResponse:
    service = PreferenceService(db)
    preferences = await service.reset_preferences(current_user.id, data.rev if data else None)
    return _build_preference_response(
        preferences, await service.preview_preferences(current_user.id)
    )


@router.post("/outfit-types/preview", response_model=RegroupReport)
async def preview_outfit_types(
    data: RegroupRequest,
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
) -> RegroupReport:
    """What counting these clothing types would merge and split. Reads only."""
    settings = data.outfit_identity_types
    plan = await plan_regroup(db, current_user.id, counting_rule(settings))
    return RegroupReport.of(plan, settings)


@router.post("/outfit-types/apply", response_model=RegroupReport)
async def apply_outfit_types(
    data: RegroupApply,
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
) -> RegroupReport:
    """Save these counting types and regroup the outfits, if the preview still holds."""
    settings = data.outfit_identity_types
    user_id = current_user.id
    try:
        regrouped = await apply_regroup(db, current_user, settings, data.token)
    except (RegroupPlanChanged, RegroupBusy) as refusal:
        await db.rollback()
        code, message = (
            ("REGROUP_PLAN_CHANGED", "Preview the change again")
            if isinstance(refusal, RegroupPlanChanged)
            else ("REGROUP_BUSY", "Try again in a moment")
        )
        raise HTTPException(
            status.HTTP_409_CONFLICT, detail={"error_code": code, "message": message}
        ) from None
    except Exception:
        await db.rollback()
        raise
    await db.commit()
    try:
        await LearningService(db).relearn(user_id, regrouped.pairs)
    except Exception:
        await db.rollback()
        logger.exception("learning rebuild failed after a regroup for user %s", user_id)
    report = RegroupReport.of(regrouped.plan, settings)
    # The plan now names the new outfits, which the previewed token did not cover.
    report.token = data.token
    return report


@router.post("/excluded-items/{item_id}", response_model=dict)
async def add_excluded_item(
    item_id: UUID,
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
) -> dict:
    service = PreferenceService(db)
    preferences = await service.add_excluded_item(current_user.id, item_id)
    return {"excluded_item_ids": [str(i) for i in preferences.excluded_item_ids]}


@router.delete("/excluded-items/{item_id}", response_model=dict)
async def remove_excluded_item(
    item_id: UUID,
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
) -> dict:
    service = PreferenceService(db)
    preferences = await service.remove_excluded_item(current_user.id, item_id)
    return {"excluded_item_ids": [str(i) for i in preferences.excluded_item_ids]}


class AIEndpointTestError(TypedDict):
    status: Literal["error"]
    error: Literal[
        "invalid_address", "address_not_allowed", "timeout", "invalid_models", "connection_failed"
    ]


class AIEndpointTestSuccess(TypedDict):
    status: Literal["connected"]
    available_models: list[str]
    vision_models: list[str]
    text_models: list[str]


@router.post("/test-ai-endpoint")
async def test_ai_endpoint(
    data: dict,
    current_user: Annotated[User, Depends(get_current_user)],
) -> AIEndpointTestSuccess | AIEndpointTestError:
    try:
        await rate_limit_by_user(current_user.id, "ai-endpoint-test", 6, 60, fail_closed=True)
    except HTTPException as error:
        if error.status_code == status.HTTP_429_TOO_MANY_REQUESTS:
            raise HTTPException(error.status_code, "rate_limited") from None
        raise
    address = data.get("url")
    if not isinstance(address, str):
        return {"status": "error", "error": "invalid_address"}
    try:
        url, private = personal_ai_address(address, get_settings().ai_allowed_addresses)
        async with asyncio.timeout(10):
            async with await PinnedAIClient.connect(url, private=private, timeout=5) as client:
                response = await client.get(models_url(url), read_error_body=False)
                collection, field = "data", "id"
                tags = tags_url(url)
                if tags is not None and not response.is_success and not response.is_redirect:
                    response = await client.get(tags, read_error_body=False)
                    collection, field = "models", "name"
                if not response.is_success:
                    return {"status": "error", "error": "connection_failed"}
                models = response.json()[collection]
                if not isinstance(models, list) or not all(
                    isinstance(model, dict) and isinstance(model.get(field), str)
                    for model in models
                ):
                    return {"status": "error", "error": "invalid_models"}
    except (InvalidAIAddress, AIAddressNotAllowed) as error:
        return {"status": "error", "error": error.code}
    except (TimeoutError, httpx.TimeoutException):
        return {"status": "error", "error": "timeout"}
    except (InvalidAIReply, ValueError, KeyError, TypeError, RecursionError):
        return {"status": "error", "error": "invalid_models"}
    except (httpx.HTTPError, OSError):
        return {"status": "error", "error": "connection_failed"}

    names = [model[field] for model in models]
    vision = [
        name
        for name in names
        if any(hint in name.lower() for hint in ("moondream", "llava", "bakllava", "vision"))
    ]
    vision_names = set(vision)
    return {
        "status": "connected",
        "available_models": names,
        "vision_models": vision,
        "text_models": [name for name in names if name not in vision_names],
    }


@router.get("/fit-profile", response_model=FitProfile)
async def get_fit_profile(
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
) -> FitProfile:
    return await FitProfileService(db).get(current_user.id)


@router.patch("/fit-profile", response_model=FitProfile)
async def update_fit_profile(
    data: FitProfile,
    db: DbSession,
    current_user: Annotated[User, Depends(get_current_user)],
) -> FitProfile:
    return await FitProfileService(db).update(current_user.id, data)
