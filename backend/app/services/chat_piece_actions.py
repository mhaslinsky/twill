from contextlib import nullcontext
from copy import deepcopy
from types import SimpleNamespace
from typing import Annotated, Literal
from uuid import UUID

from fastapi import HTTPException
from pydantic import BaseModel, ConfigDict, Field, create_model, model_validator
from sqlalchemy import select

from app.api.items import (
    _apply_edit,
    item_regroup_busy_error,
    mark_item_still_clean,
    put_item_in_the_wash,
)
from app.models.item import ClothingItem
from app.models.item_review import ARCHIVING_OUTCOMES, ItemReview
from app.models.item_rule import ItemRule
from app.models.user import User
from app.schemas.item import ItemTags, ItemUpdate
from app.schemas.item_rule import ItemRuleCreate, RuleKind
from app.services.item_rule_service import ItemRuleService
from app.services.item_service import ItemService, _keep_colours_in_step
from app.services.item_type_regroup import combined_and_split, regroup_after_type_change
from app.services.outfit_regroup_service import RegroupBusy, busy_if_locked
from app.services.preference_service import PreferenceService
from app.services.wear_service import WearService
from app.utils.garment_vocabulary import ITEM_ROLE, LEG_LENGTH_TYPES, SUBTYPES, TYPES
from app.utils.washing import manual_laundry_mode, never_washed


class PieceChange(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


EDIT_FIELDS = (
    "name",
    "type",
    "subtype",
    "brand",
    "notes",
    "favorite",
    "always_in_preview",
    "indoor_only",
    "wash_interval",
    "quantity",
    "primary_color",
    "colors",
)
TAG_FIELDS = (
    "colors",
    "primary_color",
    "pattern",
    "material",
    "style",
    "season",
    "formality",
    "fit",
    "leg_length",
    "sock_height",
)
EditableTags = create_model(
    "EditablePieceTags",
    __base__=PieceChange,
    **{
        name: (ItemTags.model_fields[name].annotation, deepcopy(ItemTags.model_fields[name]))
        for name in TAG_FIELDS
    },
)
PieceEdits = create_model(
    "PieceEdits",
    __base__=PieceChange,
    **{
        name: (ItemUpdate.model_fields[name].annotation, deepcopy(ItemUpdate.model_fields[name]))
        for name in EDIT_FIELDS
    },
    tags=(EditableTags | None, None),
)


class EditPiece(PieceChange):
    kind: Literal["edit"]
    piece_id: UUID
    changes: PieceEdits

    @model_validator(mode="after")
    def has_changes(self):
        fields = self.changes.model_fields_set - {"tags"}
        tags = self.changes.tags
        if not fields and (tags is None or not tags.model_fields_set):
            raise ValueError("Choose a field to change")
        if tags is not None and fields.intersection(
            tags.model_fields_set, {"colors", "primary_color"}
        ):
            raise ValueError("Set each color field once")
        for name in ("type", "favorite", "always_in_preview", "indoor_only", "quantity", "colors"):
            if name in fields and getattr(self.changes, name) is None:
                raise ValueError("A value is required")
        if "wash_interval" in fields and self.changes.wash_interval is not None:
            if not 1 <= self.changes.wash_interval <= 100:
                raise ValueError("Wash interval must be between 1 and 100")
        return self


class FavoritePiece(PieceChange):
    kind: Literal["favorite"]
    piece_id: UUID
    value: bool


class ChangePieceStatus(PieceChange):
    kind: Literal["archive", "restore", "in_the_wash", "still_clean"]
    piece_id: UUID


class AddPieceRule(PieceChange):
    kind: Literal["add_rule"]
    piece_id: UUID
    rule_kind: RuleKind
    target_piece_id: UUID | None = None
    target_type: str | None = None

    @model_validator(mode="after")
    def validate_target(self):
        ItemRuleCreate(
            kind=self.rule_kind, target_item_id=self.target_piece_id, target_type=self.target_type
        )
        return self


class RemovePieceRule(PieceChange):
    kind: Literal["remove_rule"]
    piece_id: UUID
    rule_id: UUID


PieceAction = Annotated[
    EditPiece | FavoritePiece | ChangePieceStatus | AddPieceRule | RemovePieceRule,
    Field(discriminator="kind"),
]


class PieceActionOffer(PieceChange):
    action: PieceAction


def prepare_type_edit(item, changes):
    if "type" not in changes.model_fields_set or "subtype" in changes.model_fields_set:
        return
    if changes.type == item.type:
        return
    candidate = item.subtype or ""
    if not candidate and item.type == "unknown" and isinstance(item.ai_raw_response, dict):
        unrecognized = item.ai_raw_response.get("unrecognized_type")
        if isinstance(unrecognized, str):
            candidate = unrecognized
    key = "-".join(candidate.strip().lower().split())
    if key and key not in SUBTYPES.get(changes.type, ()):
        if key in TYPES or any(
            key in choices for kind, choices in SUBTYPES.items() if kind != changes.type
        ):
            candidate = ""
    subtype = candidate.strip() or None
    if (subtype or "") != (item.subtype or ""):
        changes.subtype = subtype


def edit_fields_available(item, action):
    if action.kind != "edit":
        return True
    changes = action.changes
    piece_type = changes.type if "type" in changes.model_fields_set else item.type
    piece_type = (piece_type or "").strip().lower()
    fields = changes.model_fields_set
    if piece_type == "glasses" and fields.intersection({"quantity", "wash_interval"}):
        return False
    if piece_type != "glasses" and "always_in_preview" in fields:
        return False
    tags = changes.tags
    tag_fields = tags.model_fields_set if tags is not None else set()
    if "leg_length" in tag_fields and piece_type not in LEG_LENGTH_TYPES:
        return False
    if "sock_height" in tag_fields and ITEM_ROLE.get(piece_type) != "socks":
        return False
    return True


def edit_values(item, changes):
    values = changes.model_dump(exclude_unset=True, mode="json")
    current = {name: getattr(item, name) for name in values if name != "tags"}
    if "tags" in values and values["tags"] is not None:
        current["tags"] = {name: (item.tags or {}).get(name) for name in values["tags"]}
    for name in edit_effects(item, changes):
        current[name] = getattr(item, name)
    return current


def edit_effects(item, changes):
    values = changes.model_dump(exclude_unset=True)
    incoming = values.pop("tags", None) or {}
    explicit_colors = "colors" in values or "colors" in incoming
    current = {name: getattr(item, name) for name in ("type", "subtype", "primary_color", "colors")}
    _keep_colours_in_step(values, incoming, current, dict(item.tags or {}))
    effects = {}
    if not explicit_colors and "colors" in values and values["colors"] != item.colors:
        effects["colors"] = values["colors"]
    if (
        "type" in values
        and (values["type"] or "").strip().lower() != "glasses"
        and "always_in_preview" not in values
        and item.always_in_preview
    ):
        effects["always_in_preview"] = False
    return effects


async def manual_piece_wash(db, user_id, item, action):
    if action.kind != "edit" or "wash_interval" not in action.changes.model_fields_set:
        return False
    preferences = await PreferenceService(db).get_preferences(user_id)
    piece_type = action.changes.type if "type" in action.changes.model_fields_set else item.type
    return manual_laundry_mode(
        SimpleNamespace(type=piece_type), preferences.laundry_modes if preferences else None
    )


async def action_values(db, user_id, item, action):
    if action.kind == "edit":
        return edit_values(item, action.changes)
    if action.kind == "favorite":
        return {"favorite": item.favorite}
    if action.kind in ("archive", "restore"):
        result = {
            "is_archived": item.is_archived,
            "status": item.status.value,
            "archived_at": item.archived_at.isoformat() if item.archived_at else None,
            "archive_reason": item.archive_reason,
        }
        if action.kind == "archive":
            result.update(
                processing_kind=item.processing_kind,
                ai_job_id=item.ai_job_id,
                ai_started_at=item.ai_started_at.isoformat() if item.ai_started_at else None,
            )
        else:
            review = await db.get(ItemReview, item.id)
            result["review"] = (
                [review.outcome, review.reason, review.answered_at.isoformat()]
                if review and review.outcome in ARCHIVING_OUTCOMES
                else None
            )
        return result
    if action.kind in ("in_the_wash", "still_clean"):
        return {
            "needs_wash": item.needs_wash,
            "clean_count": item.clean_count,
            "quantity": item.quantity,
            "manually_needs_wash": item.manually_needs_wash,
            "washable": not never_washed(item),
        }
    if action.kind == "remove_rule":
        rule = await db.scalar(select(ItemRule).where(ItemRule.id == action.rule_id))
        listed = await ItemRuleService(db).listed(user_id, item.id)
        if rule is None or not any(row.rule.id == rule.id for row in listed):
            raise HTTPException(404, "Rule not found")
        return {
            "rule_id": str(rule.id),
            "piece_id": str(rule.item_id),
            "kind": rule.kind,
            "target_piece_id": str(rule.target_item_id) if rule.target_item_id else None,
            "target_type": rule.target_type,
        }
    return {}


async def apply_piece_card(db, user, offer, card):
    retypes = offer.action.kind == "edit" and "type" in offer.action.changes.model_fields_set
    try:
        async with busy_if_locked(db) if retypes else nullcontext():
            return await _apply_piece_card(db, user, offer, card)
    except RegroupBusy:
        await db.rollback()
        raise item_regroup_busy_error() from None


async def _apply_piece_card(db, user, offer, card):
    action = offer.action
    await WearService(db).begin(user)
    await db.scalar(select(User).where(User.id == user.id).with_for_update())
    piece_ids = {action.piece_id}
    if action.kind == "add_rule" and action.target_piece_id is not None:
        piece_ids.add(action.target_piece_id)
    if action.kind == "remove_rule":
        piece_ids.add(UUID(card["old_values"]["piece_id"]))
        if card["old_values"]["target_piece_id"]:
            piece_ids.add(UUID(card["old_values"]["target_piece_id"]))
    locked = await db.scalars(
        select(ClothingItem)
        .where(ClothingItem.id.in_(piece_ids), ClothingItem.user_id == user.id)
        .order_by(ClothingItem.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    item = next((piece for piece in locked if piece.id == action.piece_id), None)
    if item is None:
        raise HTTPException(404, "Item not found")
    if not edit_fields_available(item, action):
        raise HTTPException(409, "This has changed. Ask again.")
    if await manual_piece_wash(db, user.id, item, action):
        raise HTTPException(409, "This has changed. Ask again.")
    if await action_values(db, user.id, item, action) != card["old_values"]:
        raise HTTPException(409, "This has changed. Ask again.")
    result = {"kind": "piece_action", "action": action.kind}
    if action.kind in ("edit", "favorite"):
        values = (
            action.changes.model_dump(exclude_unset=True)
            if action.kind == "edit"
            else {"favorite": action.value}
        )
        data = ItemUpdate.model_validate(values)
        old_type = item.type
        item = await _apply_edit(db, item, data, data.model_dump(exclude_unset=True))
        regrouped = await regroup_after_type_change(db, user, item.id, old_type, item.type)
        if regrouped is not None:
            db.info["chat_piece_relearn"] = (user.id, regrouped.pairs)
        result["combined"], result["split"] = combined_and_split(regrouped)
    elif action.kind == "archive":
        await ItemService(db).archive(item)
    elif action.kind == "restore":
        await ItemService(db).restore(item)
    elif action.kind == "in_the_wash":
        await put_item_in_the_wash(item.id, db, user)
    elif action.kind == "still_clean":
        await mark_item_still_clean(item.id, db, user)
    elif action.kind == "add_rule":
        data = ItemRuleCreate(
            kind=action.rule_kind,
            target_item_id=action.target_piece_id,
            target_type=action.target_type,
        )
        await ItemRuleService(db).add(user.id, item.id, data)
    elif action.kind == "remove_rule":
        await ItemRuleService(db).remove(
            user.id, UUID(card["old_values"]["piece_id"]), action.rule_id
        )
    return result, None
