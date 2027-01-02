from datetime import datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select
from starlette.datastructures import UploadFile

from app.api.outfits import (
    FeedbackRequest,
    _check_studio_kill_switch,
    _run_learning_safely,
    after_wore,
    finish_outfit_delete,
    prepare_feedback,
    prepare_outfit_delete,
)
from app.api.suggestions import begin_plan, save_plan
from app.config import get_settings
from app.database import DbSession
from app.models.chat import Chat, ChatEvent, ChatTurn, ConnectionKind, EventKind, TurnStatus
from app.models.considering import owned_item
from app.models.item import ClothingItem
from app.models.outfit import Outfit
from app.models.outfit_record import OutfitWear
from app.schemas.suggestion import SuggestionRead
from app.services.chat_buy_check import KIND as BUY_CHECK_KIND
from app.services.chat_buy_check import BuyCheckOffer, buy_check_result, start_buy_check_card
from app.services.chat_clear_out import (
    ClearOutOffer,
    apply_clear_out_card,
    clear_out_result,
    undo_clear_out_card,
)
from app.services.chat_connection import ConnectionNotConfigured, ProviderError, SavedConversation
from app.services.chat_day_suggestions import (
    DaySuggestionsCard,
    day_suggestions_result,
    start_day_suggestions_card,
)
from app.services.chat_inspiration import (
    InspirationAddOffer,
    InspirationDeleteOffer,
    add_inspiration_card,
    delete_inspiration_card,
    inspiration_result,
)
from app.services.chat_photo_edit import PhotoEditOffer, apply_photo_edit_card, photo_edit_result
from app.services.chat_photos import MAX_PHOTOS, prepare_photo_limited
from app.services.chat_picture import PictureCard, picture_result, start_picture_card
from app.services.chat_piece_actions import PieceActionOffer, apply_piece_card
from app.services.chat_piece_photo import (
    ExistingPiecePhotoOffer,
    PiecePhotoOffer,
    attach_piece_photo_card,
    create_piece_photo_card,
    prepare_piece_photo_card,
)
from app.services.chat_preferences import PreferenceOffer, apply_preference_card
from app.services.chat_runner import ChatRunner
from app.services.chat_store import MAX_EVENT_BYTES, TurnRef
from app.services.chat_tools import (
    ChangePiecesAction,
    DeleteAction,
    NeverAction,
    NoteAction,
    NotTodayAction,
    OutfitActionOffer,
    OutfitOffer,
    RateAction,
    RemovePlanAction,
    RenameAction,
    SaveAction,
    WashOffer,
    WearOffer,
    action_state_matches,
    action_was_undone,
)
from app.services.chat_trip_delete import TripDeleteOffer, apply_trip_delete_card
from app.services.chat_trip_plan import start_trip_plan_card, trip_plan_result
from app.services.chat_wishlist import WishlistOffer, apply_wishlist_card
from app.services.chat_wishlist_photo import KIND as WISHLIST_PHOTO_KIND
from app.services.chat_wishlist_photo import WishlistPhotoOffer
from app.services.harborwall_connection import HarborwallConnection, harborwall_owner
from app.services.item_service import ItemService
from app.services.outfit_rating_service import OutfitRatingService
from app.services.outfit_read_service import OutfitReadService
from app.services.outfit_service import OutfitService
from app.services.outfit_tries import lock_user_and_outfit
from app.services.photo_redraw_service import photo_redraw_enabled
from app.services.preview_service import PreviewService, finish_before_cancel
from app.services.studio_service import StudioService
from app.services.suggestion_cache import clear_suggestions
from app.services.suggestion_service import SuggestionService
from app.services.trip_service import TripRequest
from app.services.wear_service import (
    AlreadyThis,
    ItemOwnershipError,
    WearService,
    require_wear,
    wear_http,
    wear_was_undone,
)
from app.utils.auth import SessionUser
from app.utils.timezone import get_user_today
from app.utils.uploads import UploadTooLargeError, read_upload_within_limit

CHATS_PATH = "/chats"
MAX_EVENT_PAGE = 100
router = APIRouter(prefix=CHATS_PATH, tags=["chats"])


class ChatInput(BaseModel):
    id: UUID
    connection_kind: ConnectionKind = ConnectionKind.OWN_KEY


class ChatInfo(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID = Field(validation_alias="client_id")
    connection_kind: ConnectionKind


class ChatListItem(ChatInfo):
    first_message: str | None
    last_message_at: datetime | None


class TurnState(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: UUID
    status: TurnStatus


class TurnInfo(TurnState):
    client_message_id: UUID


class ChatDetail(ChatInfo):
    turns: list[TurnInfo]


class MessageInput(BaseModel):
    client_message_id: UUID
    message: str = Field(max_length=MAX_EVENT_BYTES)


class MessageAccepted(BaseModel):
    turn_id: UUID


class BrowserEvent(BaseModel):
    id: int
    turn_id: UUID
    kind: EventKind
    payload: dict


class EventPage(BaseModel):
    latest_turn: TurnState | None
    events: list[BrowserEvent]
    next_after: int
    has_more: bool


def browser_event(event: ChatEvent) -> BrowserEvent | None:
    kind = EventKind(event.kind)
    match kind:
        case EventKind.TOOL_RESULT:
            return None
        case EventKind.TOOL_CALL:
            payload = {"name": event.payload["name"], "call_id": event.payload["call_id"]}
        case EventKind.USER_MESSAGE:
            payload = {"text": event.payload["text"]}
            if event.payload.get("photo_ids"):
                payload["photo_ids"] = event.payload["photo_ids"]
        case EventKind.TEXT | EventKind.QUESTION | EventKind.STATUS:
            payload = {"text": event.payload["text"]}
        case EventKind.CARD:
            card = event.payload["card"]
            if card.get("kind") == "picture":
                card = {key: value for key, value in card.items() if key != "cached_image_path"}
            elif card.get("kind") == "day_suggestions":
                card = {key: value for key, value in card.items() if key != "revision"}
            payload = {"card": card}
        case EventKind.TURN_DONE:
            payload = {"status": event.payload["status"]}
        case EventKind.ERROR:
            payload = {"code": event.payload["code"]}
    return BrowserEvent(id=event.id, turn_id=event.turn_id, kind=kind, payload=payload)


def get_runner(request: Request) -> ChatRunner:
    runner = getattr(request.app.state, "chat_runner", None)
    if runner is None:
        raise HTTPException(503, "chat_unavailable")
    return runner


Runner = Annotated[ChatRunner, Depends(get_runner)]


async def chat_user_id(user: SessionUser, db: DbSession) -> UUID:
    user_id = user.id
    # Release the auth connection before the chat store opens its own transaction.
    await db.commit()
    return user_id


ChatUserID = Annotated[UUID, Depends(chat_user_id)]


@router.post("", status_code=201)
async def create_chat(body: ChatInput, user_id: ChatUserID, runner: Runner) -> ChatInfo:
    settings = get_settings()
    if body.connection_kind == ConnectionKind.HARBORWALL and not harborwall_owner(
        settings, user_id
    ):
        raise HTTPException(404, "connection_not_found")
    if body.connection_kind == ConnectionKind.SCRIPTED and not settings.chat_scripted_test:
        raise HTTPException(404, "Connection not found")
    await runner.store.create(user_id, body.connection_kind, client_id=body.id)
    return ChatInfo(client_id=body.id, connection_kind=body.connection_kind)


@router.get("")
async def list_chats(user_id: ChatUserID, runner: Runner) -> list[ChatListItem]:
    return [
        ChatListItem(
            client_id=chat.client_id,
            connection_kind=chat.connection_kind,
            first_message=first_message,
            last_message_at=last_message_at,
        )
        for chat, first_message, last_message_at in await runner.store.list_chats(user_id)
    ]


@router.get("/harborwall-capabilities")
async def harborwall_capabilities(user_id: ChatUserID, runner: Runner) -> dict[str, bool]:
    connection = runner.connections.get(ConnectionKind.HARBORWALL)
    if isinstance(connection, HarborwallConnection):
        try:
            return {"images": await connection.allows_photos(SavedConversation(user_id, None, {}))}
        except ConnectionNotConfigured:
            pass
        except (ProviderError, TimeoutError):
            raise HTTPException(503, "harborwall_unreachable") from None
    return {"images": False}


@router.get("/{chat_id}")
async def open_chat(chat_id: UUID, user_id: ChatUserID, runner: Runner) -> ChatDetail:
    chat, turns = await runner.store.chat_detail(user_id, chat_id)
    return ChatDetail(
        client_id=chat.client_id,
        connection_kind=chat.connection_kind,
        turns=[TurnInfo.model_validate(turn) for turn in turns],
    )


@router.delete("/{chat_id}", status_code=204)
async def delete_chat(chat_id: UUID, user_id: ChatUserID, runner: Runner) -> Response:
    await runner.store.delete(user_id, await runner.store.resolve(user_id, chat_id))
    return Response(status_code=204)


@router.post("/{chat_id}/messages", status_code=202)
async def send_message(
    chat_id: UUID, request: Request, user_id: ChatUserID, runner: Runner
) -> MessageAccepted:
    photos = []
    try:
        if request.headers.get("content-type", "").startswith("multipart/form-data"):
            async with request.form(max_files=MAX_PHOTOS) as form:
                body = MessageInput.model_validate(
                    {
                        "client_message_id": form.get("client_message_id"),
                        "message": form.get("message", ""),
                    }
                )
                uploads = form.getlist("photos")
                if len(uploads) > MAX_PHOTOS or any(
                    not isinstance(upload, UploadFile) for upload in uploads
                ):
                    raise HTTPException(422, "Invalid photos")
                for upload in uploads:
                    data = await read_upload_within_limit(upload, get_settings().max_upload_size_mb)
                    photos.append(await prepare_photo_limited(data, upload.filename or ""))
        else:
            body = MessageInput.model_validate(await request.json())
    except UploadTooLargeError as error:
        raise HTTPException(413, str(error)) from None
    except ValidationError:
        raise HTTPException(422, "Invalid message or photo") from None
    except ValueError as error:
        raise HTTPException(422, str(error)) from None
    photo_state = None
    if photos:
        chat, exists = await runner.store.photo_admission(user_id, chat_id, body.client_message_id)
        internal_id = chat.id
        if chat.connection_kind == ConnectionKind.HARBORWALL and not exists:
            connection = runner.connections.get(ConnectionKind.HARBORWALL)
            saved = SavedConversation(user_id, chat.connection_address, chat.connection_state)
            try:
                if not isinstance(connection, HarborwallConnection):
                    raise ConnectionNotConfigured
                if not await connection.allows_photos(saved, count=len(photos)):
                    raise HTTPException(422, "harborwall_photos_disabled")
                photo_state = chat.connection_state
            except ConnectionNotConfigured:
                raise HTTPException(422, "not_configured") from None
            except ProviderError as error:
                status = 429 if error.code == "quota_reached" else 422
                if error.code == "service_down":
                    raise HTTPException(503, "harborwall_unreachable") from None
                raise HTTPException(status, error.code) from None
            except TimeoutError:
                raise HTTPException(503, "harborwall_unreachable") from None
    else:
        internal_id = await runner.store.resolve(user_id, chat_id)
    ref = await runner.send(
        user_id,
        internal_id,
        body.client_message_id,
        body.message,
        tuple(photos),
        photo_state=photo_state,
    )
    return MessageAccepted(turn_id=ref.turn_id)


@router.get("/{chat_id}/photos/{photo_id}")
async def chat_photo(
    chat_id: UUID, photo_id: UUID, user_id: ChatUserID, runner: Runner
) -> Response:
    data = await runner.store.photo(user_id, chat_id, photo_id)
    return Response(data, media_type="image/jpeg", headers={"Cache-Control": "private, no-store"})


@router.post("/cards/{event_id}/plan", response_model=SuggestionRead, status_code=201)
@wear_http()
async def plan_card(event_id: int, db: DbSession, user: SessionUser) -> SuggestionRead:
    event = await db.scalar(
        select(ChatEvent)
        .join(ChatTurn, ChatTurn.id == ChatEvent.turn_id)
        .join(Chat, Chat.id == ChatTurn.chat_id)
        .where(ChatEvent.id == event_id, ChatEvent.kind == EventKind.CARD, Chat.user_id == user.id)
    )
    card = event.payload.get("card") if event is not None else None
    if not isinstance(card, dict) or card.get("kind") != "outfit" or card.get("version") != 1:
        raise HTTPException(404, "Card not found")
    try:
        offer = OutfitOffer.model_validate(
            {key: card[key] for key in ("day", "piece_ids", "name", "reason") if key in card}
        )
    except ValidationError:
        raise HTTPException(404, "Card not found") from None
    wears = await begin_plan(db, user, offer.day)
    dirty = list(
        await db.scalars(
            select(ClothingItem).where(
                ClothingItem.id.in_(offer.piece_ids),
                ClothingItem.user_id == user.id,
                ClothingItem.needs_wash.is_(True),
            )
        )
    )
    if dirty:
        raise HTTPException(
            409,
            detail={
                "error_code": "OUTFIT_PIECES_IN_WASH",
                "pieces": [item.name or item.type for item in dirty],
            },
        )
    outfit = await StudioService(db).create_from_scratch(
        user, offer.piece_ids, "casual", offer.name, None, False, None, keyed=True
    )
    StudioService._mark_saved(outfit, {})
    items = [
        {"item_id": str(item_id), "layer_type": None, "position": position}
        for position, item_id in enumerate(offer.piece_ids)
    ]
    row = await save_plan(db, user, wears, outfit, offer.day, items)
    await db.commit()
    return SuggestionRead.model_validate(row)


async def log_card_event(db: DbSession, user_id: UUID, event_id: int, *, lock: bool = False):
    query = (
        select(ChatEvent)
        .join(ChatTurn, ChatTurn.id == ChatEvent.turn_id)
        .join(Chat, Chat.id == ChatTurn.chat_id)
        .where(ChatEvent.id == event_id, ChatEvent.kind == EventKind.CARD, Chat.user_id == user_id)
    )
    if lock:
        query = query.with_for_update(of=ChatEvent)
    event = await db.scalar(query.execution_options(populate_existing=lock))
    card = event.payload.get("card") if event is not None else None
    if (
        not isinstance(card, dict)
        or card.get("version") != 1
        or card.get("kind") not in CARD_HANDLERS
    ):
        raise HTTPException(404, "Card not found")
    try:
        model, _handler = CARD_HANDLERS[card["kind"]]
        offer = model.model_validate({key: card[key] for key in model.model_fields if key in card})
    except ValidationError:
        raise HTTPException(404, "Card not found") from None
    return event, offer


@router.get("/cards/{event_id}/result")
async def card_result(event_id: int, db: DbSession, user: SessionUser) -> dict:
    event, offer = await log_card_event(db, user.id, event_id)
    result = event.payload.get("result")
    if isinstance(offer, PictureCard):
        return await picture_result(db, user.id, offer, result)
    if isinstance(offer, DaySuggestionsCard):
        return day_suggestions_result(result)
    if isinstance(offer, BuyCheckOffer):
        return buy_check_result(result)
    if isinstance(offer, TripRequest):
        return trip_plan_result(offer, result)
    if isinstance(offer, PhotoEditOffer):
        return await photo_edit_result(db, user.id, event, result)
    if result and isinstance(offer, ClearOutOffer):
        return await clear_out_result(db, user.id, result)
    if result and isinstance(offer, InspirationAddOffer):
        return inspiration_result(result)
    if result and result.get("wear_id"):
        return {**result, "undone": await wear_was_undone(db, UUID(result["wear_id"]))}
    if result and await action_was_undone(db, user.id, result):
        return {**result, "undone": True}
    if result is not None:
        return result
    logged = False
    if isinstance(offer, WearOffer):
        logged = (
            await db.scalar(
                select(OutfitWear.id)
                .where(OutfitWear.user_id == user.id, OutfitWear.local_date == offer.day)
                .limit(1)
            )
            is not None
        )
    return {"result": None, "day_logged": logged}


async def log_wear_card(db, user, offer, card):
    service = WearService(db)
    await service.begin(user, offer.day)
    await service.lock_day(user.id, offer.day)
    past = offer.day < get_user_today(user)
    if not past and await db.scalar(
        select(ClothingItem.id)
        .where(
            ClothingItem.id.in_(offer.piece_ids),
            ClothingItem.user_id == user.id,
            ClothingItem.is_archived.is_(True),
        )
        .limit(1)
    ):
        raise ItemOwnershipError("Items are unavailable")
    source = await StudioService(db).create_from_scratch(
        user,
        offer.piece_ids,
        "casual",
        None,
        None,
        False,
        None,
        keyed=True,
        allow_owned=past,
    )
    await service._validate(user, source, offer.piece_ids, availability=False)
    worn = await service.log_worn(
        user,
        source,
        offer.day,
        offer.piece_ids,
        caller="wore",
        allow_owned=past,
        baseline_item_ids=offer.piece_ids,
    )
    outfit = require_wear(worn)
    return {
        "kind": "wear",
        "outfit_id": str(outfit.id),
        "wear_id": str(worn.wear_id) if worn.wear_id else None,
        "day": offer.day.isoformat(),
        "already_logged": isinstance(worn, AlreadyThis),
    }, outfit


async def log_wash_card(db, user, offer, card):
    washed = await ItemService(db).laundry_done(user.id, get_user_today(user), set(offer.piece_ids))
    if set(washed) != set(offer.piece_ids):
        unavailable = set(offer.piece_ids) - set(washed)
        items = list(
            await db.scalars(
                select(ClothingItem).where(
                    ClothingItem.id.in_(unavailable), ClothingItem.user_id == user.id
                )
            )
        )
        raise HTTPException(
            409,
            detail={
                "error_code": "NOTHING_TO_WASH",
                "pieces": [item.name or item.type for item in items],
            },
        )
    return {"kind": "wash", "piece_ids": [str(item_id) for item_id in washed]}, None


async def log_outfit_action(db, user, offer, card):
    action = offer.action
    wears = WearService(db)
    await wears.begin(user)
    service = SuggestionService(db)
    suggestion = None
    plans = []
    if isinstance(action, (NotTodayAction, NeverAction, RemovePlanAction)):
        suggestion_card = await service.card(user.id, action.suggestion_id)
        if suggestion_card is None:
            raise HTTPException(409, "Suggestion unavailable")
        outfit_id = suggestion_card.outfit_id
        if (
            isinstance(action, (NotTodayAction, RemovePlanAction))
            and suggestion_card.suggested_for != action.day
        ):
            raise HTTPException(409, "Suggestion changed")
        if isinstance(action, (NotTodayAction, RemovePlanAction)) and action.day < get_user_today(
            user
        ):
            raise HTTPException(409, "Suggestion changed")
        if isinstance(action, RemovePlanAction):
            await wears.lock_day(user.id, action.day)
            plans = await service.open_plans(user, action.day)
            if not plans or plans[-1].id != action.suggestion_id:
                raise HTTPException(409, "Plan changed")
            suggestion = plans[-1]
        else:
            suggestion = await service.owned(user.id, action.suggestion_id)
    else:
        outfit_id = action.outfit_id
    if isinstance(action, (SaveAction, RenameAction, ChangePiecesAction, DeleteAction)):
        await lock_user_and_outfit(db, user.id, outfit_id)
    outfit = await db.scalar(
        select(Outfit)
        .where(Outfit.id == outfit_id, Outfit.user_id == user.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if outfit is None or str(outfit.id) != card.get("outfit_id"):
        raise HTTPException(409, "Outfit unavailable")
    if not await action_state_matches(db, user.id, outfit, action, card, suggestion):
        raise HTTPException(409, "This has changed. Ask again.")
    if isinstance(action, (SaveAction, RenameAction, ChangePiecesAction, DeleteAction)):
        return await log_outfit_edit(db, user, outfit, action, card)
    if isinstance(action, RateAction):
        await OutfitRatingService(db).set_rating(outfit, action.rating)
    elif isinstance(action, NoteAction):
        await prepare_feedback(
            outfit.id, FeedbackRequest(comment=action.text, wear_id=action.wear_id), db, user
        )
    elif isinstance(action, RemovePlanAction):
        service.mark_skipped(plans)
    else:
        suggestion = await service.dismiss(
            user, action.suggestion_id, never=isinstance(action, NeverAction), comment=None
        )
    result = {"kind": "outfit_action", "action": action.kind, "outfit_id": str(outfit.id)}
    if suggestion is not None:
        result.update(suggestion_id=str(suggestion.id), occasion=suggestion.occasion)
    if isinstance(action, NotTodayAction):
        result["dismissed_at"] = suggestion.responded_at.isoformat()
    if plans:
        result["occasions"] = list({plan.occasion for plan in plans})
    return result, None


async def log_outfit_edit(db, user, outfit, action, card):
    matched = False
    if isinstance(action, (RenameAction, DeleteAction)) or (
        isinstance(action, ChangePiecesAction) and action.name is not None
    ):
        if "old_name" not in card or card["old_name"] != outfit.name:
            raise HTTPException(409, "This has changed. Ask again.")
    if isinstance(action, DeleteAction):
        wear_ids = {
            str(wear_id)
            for wear_id in await db.scalars(
                select(OutfitWear.id).where(
                    OutfitWear.outfit_id == outfit.id, OutfitWear.user_id == user.id
                )
            )
        }
        if not isinstance(card.get("wear_ids"), list) or set(card["wear_ids"]) != wear_ids:
            raise HTTPException(409, "This has changed. Ask again.")
    if isinstance(action, ChangePiecesAction):
        warning = await OutfitReadService(db).edit_separates(
            user.id, outfit.id, action.piece_ids, keep_unavailable=True
        )
        shown_warning = card.get("separates")
        if shown_warning is None and isinstance(card.get("wear_count"), int):
            shown_warning = card["wear_count"] > 0
        if shown_warning is not warning:
            raise HTTPException(409, "This has changed. Ask again.")
        added = set(action.piece_ids) - {UUID(item_id) for item_id in card["piece_ids"]}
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
        if added != available:
            raise HTTPException(409, "This has changed. Ask again.")
    service = OutfitService(db)
    if isinstance(action, (RenameAction, ChangePiecesAction)) or (
        isinstance(action, SaveAction) and action.name is not None
    ):
        _check_studio_kill_switch()
    if isinstance(action, SaveAction):
        record = await OutfitRatingService(db).record_for(outfit)
        if (
            card.get("save_target") != str(record.id)
            or "old_name" not in card
            or card["old_name"] != record.name
        ):
            raise HTTPException(409, "This has changed. Ask again.")
        outfit = await service.save(user, outfit.id, allow_unowned=True)
        if action.name is not None:
            StudioService._mark_saved(outfit, {"name": action.name})
    elif isinstance(action, RenameAction):
        outfit = await service.patch_outfit(user, outfit.id, None, {"name": action.name})
    elif isinstance(action, ChangePiecesAction):
        fields = {"name": action.name} if action.name is not None else {}
        outfit, matched = await service.patch_outfit(
            user, outfit.id, action.piece_ids, fields, keep_unavailable=True, return_match=True
        )
    else:
        undo_wears = bool(wear_ids)
        user_id, occasion, pairs = await prepare_outfit_delete(db, user, outfit.id, undo_wears)
        db.info["chat_outfit_delete"] = (user_id, outfit.id, occasion, pairs, undo_wears)
    result = {"kind": "outfit_action", "action": action.kind, "outfit_id": str(outfit.id)}
    if matched:
        result.update(matched_outfit=True, matched_name=outfit.name)
    return result, None


CARD_HANDLERS = {
    "wear": (WearOffer, log_wear_card),
    "wash": (WashOffer, log_wash_card),
    "outfit_action": (OutfitActionOffer, log_outfit_action),
    "preference_change": (PreferenceOffer, apply_preference_card),
    "piece_action": (PieceActionOffer, apply_piece_card),
    "wishlist_action": (WishlistOffer, apply_wishlist_card),
    "trip_delete": (TripDeleteOffer, apply_trip_delete_card),
    "clear_out": (ClearOutOffer, apply_clear_out_card),
    "inspiration_add": (InspirationAddOffer, None),
    "inspiration_delete": (InspirationDeleteOffer, delete_inspiration_card),
    "piece_photo_create": (PiecePhotoOffer, None),
    WISHLIST_PHOTO_KIND: (WishlistPhotoOffer, None),
    "piece_photo_attach": (ExistingPiecePhotoOffer, None),
    "photo_edit": (PhotoEditOffer, apply_photo_edit_card),
    "picture": (PictureCard, start_picture_card),
    "day_suggestions": (DaySuggestionsCard, start_day_suggestions_card),
    BUY_CHECK_KIND: (BuyCheckOffer, start_buy_check_card),
    "trip_plan": (TripRequest, start_trip_plan_card),
}


@router.post("/cards/{event_id}/log")
@wear_http()
async def log_card(event_id: int, db: DbSession, user: SessionUser, request: Request) -> dict:
    candidate, picture = await log_card_event(db, user.id, event_id)
    prepared_photo = None
    if isinstance(
        picture, (PiecePhotoOffer, ExistingPiecePhotoOffer)
    ) and not candidate.payload.get("result"):
        prepared_photo = await prepare_piece_photo_card(db, user.id, candidate, picture)
    if (
        isinstance(picture, PictureCard)
        and not candidate.payload.get("result")
        and not picture.cached_revision
        and photo_redraw_enabled()
    ):
        await PreviewService(db).warm_face(user.id)
    event, offer = await log_card_event(db, user.id, event_id, lock=True)
    if isinstance(offer, PictureCard):
        return await start_picture_card(
            db, user, event, offer, getattr(request.app.state, "picture_runner", None)
        )
    if isinstance(offer, DaySuggestionsCard):
        return await start_day_suggestions_card(
            db, user, event, offer, getattr(request.app.state, "day_suggestions_runner", None)
        )
    if isinstance(offer, BuyCheckOffer):
        return await start_buy_check_card(
            db, user, event, offer, getattr(request.app.state, "day_suggestions_runner", None)
        )
    if isinstance(offer, TripRequest):
        return await start_trip_plan_card(
            db, user, event, offer, getattr(request.app.state, "day_suggestions_runner", None)
        )
    if isinstance(offer, PhotoEditOffer):
        return await finish_before_cancel(apply_photo_edit_card(db, user, event, offer))
    if result := event.payload.get("result"):
        if isinstance(offer, ClearOutOffer):
            return await clear_out_result(db, user.id, result)
        return inspiration_result(result) if isinstance(offer, InspirationAddOffer) else result
    if isinstance(offer, InspirationAddOffer):
        return await add_inspiration_card(db, user, event, offer)
    if isinstance(offer, PiecePhotoOffer):
        purchase = offer.purchase() if isinstance(offer, WishlistPhotoOffer) else None
        return await finish_before_cancel(
            create_piece_photo_card(db, user, event, offer, prepared_photo, purchase=purchase)
        )
    if isinstance(offer, ExistingPiecePhotoOffer):
        return await finish_before_cancel(
            attach_piece_photo_card(db, user, event, offer, prepared_photo)
        )
    card = event.payload["card"]
    _model, handler = CARD_HANDLERS[card["kind"]]
    result, worn_outfit = await handler(db, user, offer, card)
    event.payload = {**event.payload, "result": result}
    await db.commit()
    deleted_trip = db.info.pop("chat_trip_delete", None)
    if deleted_trip:
        deleted_trip.finish_delete()
    purchase_relearn = db.info.pop("chat_purchase_relearn", None)
    if purchase_relearn:
        from app.api.considering import relearn_after_purchase

        await relearn_after_purchase(db, *purchase_relearn)
    piece_delete = db.info.pop("chat_piece_delete", None)
    if piece_delete:
        from app.api.items import _relearn_after_delete

        await _relearn_after_delete(db, *piece_delete)
    if isinstance(offer, InspirationDeleteOffer):
        image_path = db.info.pop("chat_inspiration_image", None)
        if image_path:
            image_path.unlink(missing_ok=True)
    piece_relearn = db.info.pop("chat_piece_relearn", None)
    if piece_relearn:
        from app.api.items import relearn_after_type_change

        await relearn_after_type_change(db, *piece_relearn)
    if isinstance(offer, WearOffer):
        await after_wore(db, user, worn_outfit, result["already_logged"])
    elif isinstance(offer, OutfitActionOffer):
        deletion = db.info.pop("chat_outfit_delete", None)
        if deletion:
            await finish_outfit_delete(db, *deletion)
        elif not isinstance(offer.action, (SaveAction, RenameAction, ChangePiecesAction)):
            await _run_learning_safely(db, UUID(result["outfit_id"]), user.id)
        if "suggestion_id" in result:
            for occasion in result.get("occasions", [result["occasion"]]):
                await clear_suggestions(user.id, occasion)
    return result


@router.post("/cards/{event_id}/undo")
async def undo_card_action(event_id: int, db: DbSession, user: SessionUser) -> dict:
    event, offer = await log_card_event(db, user.id, event_id, lock=True)
    result = event.payload.get("result")
    if isinstance(offer, ClearOutOffer) and result:
        if result.get("undone"):
            return result
        result = await undo_clear_out_card(db, user, offer, result)
        event.payload = {**event.payload, "result": result}
        await db.commit()
        return result
    if (
        not isinstance(offer, OutfitActionOffer)
        or not isinstance(offer.action, NotTodayAction)
        or not result
    ):
        raise HTTPException(404, "Card not found")
    if result.get("undone"):
        return result
    wears = WearService(db)
    await wears.begin(user)
    service = SuggestionService(db)
    card = await service.card(user.id, offer.action.suggestion_id)
    if card is None:
        raise HTTPException(409, "This has changed. Ask again.")
    if card.is_plan:
        await wears.lock_day(user.id, card.suggested_for)
        if await service.open_plans(user, card.suggested_for):
            raise HTTPException(409, "This has changed. Ask again.")
    current = await service.owned(user.id, offer.action.suggestion_id)
    if (
        current.status != "not_today"
        or current.responded_at is None
        or current.responded_at.isoformat() != result.get("dismissed_at")
    ):
        raise HTTPException(409, "This has changed. Ask again.")
    suggestion = await service.undo_dismiss(user, offer.action.suggestion_id)
    result = {**result, "undone": True}
    event.payload = {**event.payload, "result": result}
    await db.commit()
    await _run_learning_safely(db, suggestion.outfit_id, user.id)
    await clear_suggestions(user.id, suggestion.occasion)
    return result


@router.get("/{chat_id}/events")
async def read_events(
    chat_id: UUID,
    user_id: ChatUserID,
    runner: Runner,
    after: Annotated[int, Query(ge=0, le=2**63 - 1)] = 0,
    limit: Annotated[int, Query(ge=1, le=MAX_EVENT_PAGE)] = MAX_EVENT_PAGE,
) -> EventPage:
    internal_id = await runner.store.resolve(user_id, chat_id)
    latest_turn, rows = await runner.store.poll(user_id, internal_id, after, limit=limit + 1)
    page = rows[:limit]
    return EventPage(
        latest_turn=TurnState.model_validate(latest_turn) if latest_turn is not None else None,
        events=[visible for row in page if (visible := browser_event(row)) is not None],
        next_after=page[-1].id if page else after,
        has_more=len(rows) > limit,
    )


@router.post("/{chat_id}/turns/{turn_id}/stop", status_code=204)
async def stop_turn(chat_id: UUID, turn_id: UUID, user_id: ChatUserID, runner: Runner) -> Response:
    internal_id = await runner.store.resolve(user_id, chat_id)
    await runner.store.request_stop(user_id, TurnRef(internal_id, turn_id))
    return Response(status_code=204)
