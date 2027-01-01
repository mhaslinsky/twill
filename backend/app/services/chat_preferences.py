from copy import deepcopy
from functools import reduce
from math import floor
from operator import or_
from typing import Annotated, Literal, get_args
from uuid import UUID

from fastapi import HTTPException
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictInt,
    TypeAdapter,
    ValidationError,
    create_model,
    model_validator,
)
from pydantic_core import PydanticUndefined
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from app.api.preferences import _build_preference_response
from app.api.users import (
    BODY_MEASUREMENT_KEYS,
    BodyMeasurement,
    UserProfileUpdate,
    apply_profile_update,
)
from app.models.preference import UserPreference
from app.models.user import User
from app.schemas.color import AvoidScope, ColorName
from app.schemas.fit_profile import FitProfile, Measurement
from app.schemas.preference import (
    LaundryModes,
    PreferenceUpdate,
    StandingRules,
    StyleProfile,
    WashIntervals,
)
from app.schemas.user import PlaceName
from app.services.color_preferences import avoid_scopes
from app.services.fit_profile_service import FitProfileService
from app.services.preference_service import PreferenceService
from app.utils.garment_vocabulary import DEFAULT_WASH_INTERVALS
from app.utils.scales import MEASUREMENT_CONVERSION, TEMPERATURE_CONVERSION


class Change(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


SCALAR_SETTINGS = (
    "options_per_day",
    "temperature_unit",
    "temperature_sensitivity",
    "layering_preference",
    "avoid_repeat_days",
    "prefer_underused_items",
    "suggest_underwear",
    "variety_level",
    "default_occasion",
    "color_season",
)


def scalar_change(name: str):
    field = deepcopy(PreferenceUpdate.model_fields[name])
    field.default = PydanticUndefined
    annotation = field.annotation
    if name not in ("options_per_day", "color_season") and type(None) in get_args(annotation):
        annotation = next(option for option in get_args(annotation) if option is not type(None))
    return create_model(
        f"Change_{name}",
        __base__=Change,
        kind=(Literal[name], ...),
        value=(annotation, field),
    )


class ActiveHoursChange(Change):
    kind: Literal["active_hours"]
    active_start_hour: (
        Annotated[int, *PreferenceUpdate.model_fields["active_start_hour"].metadata] | None
    )
    active_end_hour: (
        Annotated[int, *PreferenceUpdate.model_fields["active_end_hour"].metadata] | None
    )

    @model_validator(mode="after")
    def validate_hours(self):
        PreferenceUpdate.model_validate(self.model_dump(exclude={"kind"}))
        return self


class StyleChange(Change):
    kind: Literal["style_score"]
    name: Literal["casual", "formal", "sporty", "minimalist", "bold"]
    value: Annotated[int, *StyleProfile.model_fields["casual"].metadata]


class WashChange(Change):
    kind: Literal["wash_interval"]
    name: str
    value: StrictInt

    @model_validator(mode="after")
    def validate_interval(self):
        TypeAdapter(WashIntervals).validate_python({self.name: self.value})
        return self


class LaundryChange(Change):
    kind: Literal["laundry_mode"]
    name: str
    value: Literal["count", "manual"]

    @model_validator(mode="after")
    def validate_mode(self):
        TypeAdapter(LaundryModes).validate_python({self.name: self.value})
        return self


class RuleChange(Change):
    kind: Literal["standing_rule"]
    operation: Literal["add", "remove"]
    value: str

    @model_validator(mode="after")
    def validate_rule(self):
        if not TypeAdapter(StandingRules).validate_python([self.value]):
            raise ValueError("Rule required")
        return self


class FavoriteChange(Change):
    kind: Literal["favorite_color"]
    operation: Literal["add", "remove"]
    value: ColorName


class AvoidChange(Change):
    kind: Literal["avoided_color"]
    operation: Literal["add", "remove"]
    value: ColorName
    scope: AvoidScope


class BodyMeasurementChange(Change):
    kind: Literal["body_measurement"]
    name: Literal[*BODY_MEASUREMENT_KEYS]
    value: Annotated[float, Field(strict=True, allow_inf_nan=False)] | None
    unit: Literal["cm", "in", "kg", "lb"]

    @model_validator(mode="after")
    def validate_measurement(self):
        if (self.name == "weight") != (self.unit in ("kg", "lb")):
            raise ValueError("Unit does not match measurement")
        if self.value is not None:
            TypeAdapter(BodyMeasurement).validate_python(normalized_value(self))
        return self


class FitMeasurementChange(Change):
    kind: Literal["fit_measurement"]
    name: Literal["neck", "sleeve", "thigh"]
    value: Annotated[float, Field(strict=True, allow_inf_nan=False)] | None
    unit: Literal["cm", "in"]

    @model_validator(mode="after")
    def validate_measurement(self):
        if self.value is not None:
            TypeAdapter(Measurement).validate_python(normalized_value(self))
        return self


class TemperatureChange(Change):
    kind: Literal["cold_threshold", "hot_threshold"]
    value: Annotated[float, Field(strict=True, allow_inf_nan=False)]
    unit: Literal["C", "F"]

    @model_validator(mode="after")
    def validate_threshold(self):
        PreferenceUpdate.model_validate({self.kind: normalized_value(self)})
        return self


def normalized_value(change):
    if change.value is None:
        return None
    if change.unit == "F":
        return floor(
            (change.value - TEMPERATURE_CONVERSION["offset"])
            * TEMPERATURE_CONVERSION["celsius_scale"]
            / TEMPERATURE_CONVERSION["fahrenheit_scale"]
            + 0.5
        )
    if change.unit == "C":
        return int(change.value)
    factor = {
        "in": MEASUREMENT_CONVERSION["cm_per_inch"],
        "lb": MEASUREMENT_CONVERSION["kg_per_lb"],
    }.get(change.unit, 1)
    return floor(change.value * factor * 10 + 0.5) / 10 if factor != 1 else change.value


class LocationChange(Change):
    kind: Literal["location"]
    location_name: PlaceName


PreferenceChange = Annotated[
    reduce(
        or_,
        tuple(scalar_change(name) for name in SCALAR_SETTINGS)
        + (
            ActiveHoursChange,
            StyleChange,
            WashChange,
            LaundryChange,
            RuleChange,
            FavoriteChange,
            AvoidChange,
            BodyMeasurementChange,
            FitMeasurementChange,
            TemperatureChange,
            LocationChange,
        ),
    ),
    Field(discriminator="kind"),
]


class PreferenceOffer(Change):
    change: PreferenceChange


def preference_value(preferences, change):
    kind = change.kind
    if kind in SCALAR_SETTINGS or kind in ("cold_threshold", "hot_threshold"):
        response = _build_preference_response(preferences, {"rev": "new"})
        return getattr(response, kind)
    if kind == "active_hours":
        return [preferences.active_start_hour, preferences.active_end_hour]
    if kind == "style_score":
        return getattr(StyleProfile.model_validate(preferences.style_profile or {}), change.name)
    if kind in ("wash_interval", "laundry_mode"):
        field = "wash_intervals" if kind == "wash_interval" else "laundry_modes"
        default = DEFAULT_WASH_INTERVALS.get(change.name) if kind == "wash_interval" else "count"
        return (getattr(preferences, field) or {}).get(change.name, default)
    if kind == "standing_rule":
        return change.value in (preferences.standing_rules or [])
    if kind == "favorite_color":
        return change.value in (preferences.color_favorites or [])
    if kind == "avoided_color":
        return avoid_scopes(preferences).get(change.value)
    raise ValueError("Unknown preference")


async def color_conflict(db, user_id, change):
    if change.kind not in ("favorite_color", "avoided_color"):
        return False
    preferences = await PreferenceService(db).get_preferences(user_id)
    if preferences is None:
        return False
    target = (
        preferences.color_favorites if change.kind == "favorite_color" else preferences.color_avoid
    )
    other = (
        preferences.color_avoid if change.kind == "favorite_color" else preferences.color_favorites
    )
    updated = set(target or []) - {change.value}
    if change.operation == "add":
        updated.add(change.value)
    return bool(updated & set(other or []))


def manual_wash(preferences, change):
    return (
        change.kind == "wash_interval"
        and (preferences.laundry_modes or {}).get(change.name) == "manual"
    )


def preference_update(preferences, change):
    kind = change.kind
    if kind in SCALAR_SETTINGS or kind in ("cold_threshold", "hot_threshold"):
        values = {
            kind: normalized_value(change)
            if kind in ("cold_threshold", "hot_threshold")
            else change.value
        }
    elif kind == "active_hours":
        values = change.model_dump(exclude={"kind"})
    elif kind == "style_score":
        values = {"style_profile": {change.name: change.value}}
    elif kind in ("wash_interval", "laundry_mode"):
        field = "wash_intervals" if kind == "wash_interval" else "laundry_modes"
        values = {field: {**(getattr(preferences, field) or {}), change.name: change.value}}
    else:
        field = {
            "standing_rule": "standing_rules",
            "favorite_color": "color_favorites",
            "avoided_color": "color_avoid",
        }[kind]
        current = list(getattr(preferences, field) or [])
        updated = (
            current
            if change.operation == "add"
            else [value for value in current if value != change.value]
        )
        if change.operation == "add" and change.value not in updated:
            updated.append(change.value)
        values = {field: updated}
        if kind == "avoided_color" and change.operation == "add":
            values["color_avoid_scopes"] = {change.value: change.scope}
    return PreferenceUpdate.model_validate(values)


async def current_value(db, user_id: UUID, change):
    if change.kind == "fit_measurement":
        return getattr(await FitProfileService(db).get(user_id), change.name)
    if change.kind in ("body_measurement", "location"):
        user = await db.get(User, user_id)
        if change.kind == "body_measurement":
            return (user.body_measurements or {}).get(change.name)
        return UserProfileUpdate.model_validate(user, from_attributes=True).model_dump(
            include={"location_name", "location_lat", "location_lon"}, mode="json"
        )
    preferences = await PreferenceService(db).get_preferences(user_id)
    return preference_value(preferences or PreferenceService.default_preferences(user_id), change)


async def apply_preference_card(db, user, offer, card):
    change = offer.change
    await db.scalar(
        select(User)
        .where(User.id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if change.kind not in ("fit_measurement", "body_measurement", "location"):
        await db.execute(
            insert(UserPreference)
            .values(user_id=user.id)
            .on_conflict_do_nothing(index_elements=[UserPreference.user_id])
        )
        await db.scalar(
            select(UserPreference)
            .where(UserPreference.user_id == user.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    fit_profile = (
        await FitProfileService(db).get(user.id) if change.kind == "fit_measurement" else None
    )
    shown = (
        getattr(fit_profile, change.name)
        if fit_profile
        else await current_value(db, user.id, change)
    )
    if shown != card["old_value"] or await color_conflict(db, user.id, change):
        raise HTTPException(409, "This has changed. Ask again.")
    if change.kind == "wash_interval" and manual_wash(
        await PreferenceService(db).get_preferences(user.id), change
    ):
        raise HTTPException(409, "This has changed. Ask again.")
    if change.kind == "fit_measurement":
        profile = FitProfile.model_validate(
            {"rev": fit_profile.rev, change.name: normalized_value(change)}
        )
        await FitProfileService(db).update(user.id, profile, commit=False)
    elif change.kind in ("body_measurement", "location"):
        person = await db.get(User, user.id, populate_existing=True)
        if change.kind == "body_measurement":
            values = dict(person.body_measurements or {})
            if change.value is None:
                values.pop(change.name, None)
            else:
                values[change.name] = normalized_value(change)
            data = UserProfileUpdate(body_measurements=values or None)
        else:
            data = UserProfileUpdate.model_validate(card["resolved_location"])
        await apply_profile_update(data, db, person)
    else:
        preferences = await PreferenceService(db).get_preferences(user.id)
        try:
            data = preference_update(preferences, change)
        except ValidationError:
            raise HTTPException(409, "This has changed. Ask again.") from None
        await PreferenceService(db).update_preferences(user.id, data, commit=False)
    return {"kind": "preference_change"}, None
