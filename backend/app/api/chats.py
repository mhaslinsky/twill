from datetime import UTC, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy import select

from app.api.suggestions import begin_plan, save_plan
from app.config import get_settings
from app.database import DbSession
from app.models.chat import Chat, ChatEvent, ChatTurn, ConnectionKind, EventKind, TurnStatus
from app.models.item import ClothingItem
from app.models.user import User
from app.schemas.suggestion import SuggestionRead
from app.services.chat_connection_probe import harborwall_owner
from app.services.chat_runner import ChatRunner
from app.services.chat_store import MAX_EVENT_BYTES, TurnRef
from app.services.chat_tools import OutfitOffer
from app.services.studio_service import StudioService
from app.services.wear_service import wear_http
from app.utils.auth import SessionUser, get_current_user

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
        case EventKind.TEXT | EventKind.USER_MESSAGE | EventKind.QUESTION | EventKind.STATUS:
            payload = {"text": event.payload["text"]}
        case EventKind.CARD:
            payload = {"card": event.payload["card"]}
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
    chat_id: UUID, body: MessageInput, user_id: ChatUserID, runner: Runner
) -> MessageAccepted:
    internal_id = await runner.store.resolve(user_id, chat_id)
    ref = await runner.send(user_id, internal_id, body.client_message_id, body.message)
    return MessageAccepted(turn_id=ref.turn_id)


@router.post("/cards/{event_id}/plan", response_model=SuggestionRead, status_code=201)
@wear_http()
async def plan_card(
    event_id: int, db: DbSession, user: Annotated[User, Depends(get_current_user)]
) -> SuggestionRead:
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
    if outfit.saved_at is None:
        outfit.saved_at = datetime.now(UTC)
    items = [
        {"item_id": str(item_id), "layer_type": None, "position": position}
        for position, item_id in enumerate(offer.piece_ids)
    ]
    row = await save_plan(db, user, wears, outfit, offer.day, items)
    await db.commit()
    return SuggestionRead.model_validate(row)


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
