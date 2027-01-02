import asyncio
from asyncio import timeout
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from uuid import UUID, uuid4
from weakref import WeakValueDictionary

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.chat import (
    Chat,
    ChatEvent,
    ChatPhoto,
    ChatRemoteDeletion,
    ChatTurn,
    ConnectionKind,
    EventKind,
    TurnStatus,
)
from app.models.chat_connection import ChatConnection
from app.services.chat_buy_check import KIND as BUY_CHECK_KIND
from app.services.chat_buy_check import buy_check_history
from app.services.chat_clear_out import clear_out_result
from app.services.chat_connection import (
    ErrorCode,
    History,
    SavedConversation,
    SavedTurn,
    selected_history,
)
from app.services.chat_day_suggestions import day_suggestions_result
from app.services.chat_inspiration import inspiration_result
from app.services.chat_photo_access import previous_photo_fingerprints
from app.services.chat_photos import MAX_PHOTOS, PHOTO_FINGERPRINTS, PreparedChatPhoto
from app.services.chat_tools import OutfitOffer, action_was_undone, untrusted
from app.services.chat_trip_plan import trip_plan_result
from app.services.chat_wishlist_photo import KIND as WISHLIST_PHOTO_KIND
from app.services.trip_service import TripRequest
from app.services.wear_service import wear_was_undone
from app.utils.rate_limit import RATE_LIMIT_UNAVAILABLE, rate_limit_by_user

STALE_AFTER = timedelta(seconds=30)
MAX_EVENT_BYTES = 16_384
MAX_DAILY_MESSAGES = 100
CHAT_QUOTA_TIMEOUT = 2.0
DAY_SECONDS = int(timedelta(days=1).total_seconds())
CHAT_LIST_LIMIT = 50
CHAT_PREVIEW_LENGTH = 80


class TurnRef(NamedTuple):
    chat_id: UUID
    turn_id: UUID


class ChatSummary(NamedTuple):
    chat: Chat
    first_message: str | None
    last_message_at: datetime | None


RemoteStop = tuple[ConnectionKind, SavedTurn]
RemoteAction = tuple[ConnectionKind, SavedTurn | SavedConversation]


def stop_snapshot(chat: Chat, turn: ChatTurn) -> RemoteStop:
    return (
        ConnectionKind(chat.connection_kind),
        SavedTurn(turn.id, chat.user_id, chat.connection_address, turn.connection_state),
    )


def deletion(chat: Chat) -> RemoteAction:
    return (
        ConnectionKind(chat.connection_kind),
        SavedConversation(chat.user_id, chat.connection_address, chat.connection_state),
    )


def queue_remote_deletion(db: AsyncSession, saved: SavedConversation) -> None:
    if "conversation_id" in saved.state:
        state = {key: saved.state.get(key) for key in ("conversation_id", "origin")}
        db.add(ChatRemoteDeletion(user_id=saved.user_id, address=saved.address, state=state))


def record(db: AsyncSession, turn: ChatTurn, kind: EventKind, **payload) -> None:
    db.add(ChatEvent(turn_id=turn.id, kind=kind, payload=payload))


def finish(
    db: AsyncSession,
    turn: ChatTurn,
    status: TurnStatus,
    final_text: str = "",
    error: ErrorCode | None = None,
) -> None:
    if final_text:
        record(db, turn, EventKind.TEXT, text=final_text)
    if error is None:
        record(db, turn, EventKind.TURN_DONE, status=status)
    else:
        record(db, turn, EventKind.ERROR, code=error)
    turn.status = status
    turn.finished_at = datetime.now(UTC)


class ChatStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self.sessions = sessions
        self.clean_remote: Callable[[RemoteAction], Awaitable[None]] | None = None
        self._locks: WeakValueDictionary[UUID, asyncio.Lock] = WeakValueDictionary()
        self._stops: dict[UUID, asyncio.Task[None]] = {}
        self._deletions: set[asyncio.Task[None]] = set()

    @asynccontextmanager
    async def _change(self, chat_id: UUID):
        lock = self._locks.get(chat_id)
        if lock is None:
            lock = self._locks[chat_id] = asyncio.Lock()
        while True:
            async with lock:
                stopping = self._stops.get(chat_id)
                if stopping is None:
                    stops: list[RemoteAction] = []
                    async with self.sessions.begin() as db:
                        yield db, stops
                        for _kind, saved in stops:
                            if isinstance(saved, SavedConversation):
                                queue_remote_deletion(db, saved)
                    if stops and self.clean_remote is not None:
                        action = stops[0]
                        if isinstance(action[1], SavedConversation):
                            deletion_task = asyncio.create_task(
                                self.clean_remote(action), name="chat-remote-delete"
                            )
                            self._deletions.add(deletion_task)
                            deletion_task.add_done_callback(self._deletions.discard)
                        else:
                            self._stops[chat_id] = stopping = asyncio.create_task(
                                self._stop(chat_id, action), name="chat-remote-stop"
                            )
                    break
            await asyncio.shield(stopping)
        if stopping is not None:
            await asyncio.shield(stopping)

    async def _stop(self, chat_id: UUID, action: RemoteAction) -> None:
        try:
            await self.clean_remote(action)
        finally:
            del self._stops[chat_id]

    async def create(
        self,
        user_id: UUID,
        kind: ConnectionKind,
        address: str | None = None,
        *,
        client_id: UUID | None = None,
    ) -> UUID:
        chat_id = uuid4()
        client_id = chat_id if client_id is None else client_id
        use_saved_address = kind == ConnectionKind.OWN_KEY and address is None
        async with self.sessions.begin() as db:
            if use_saved_address:
                existing = await db.scalar(
                    select(Chat).where(Chat.user_id == user_id, Chat.client_id == client_id)
                )
                if existing is not None:
                    if existing.connection_kind != kind:
                        raise HTTPException(409, "Chat ID already used with another connection")
                    return existing.id
                address = await db.scalar(
                    select(ChatConnection.address).where(
                        ChatConnection.user_id == user_id, ChatConnection.kind == kind.value
                    )
                )
                if address is None:
                    raise HTTPException(409, "not_configured")
            statement = insert(Chat).values(
                id=chat_id,
                client_id=client_id,
                user_id=user_id,
                connection_kind=kind,
                connection_address=address,
            )
            same_connection = Chat.connection_kind == kind
            if not use_saved_address:
                same_connection &= Chat.connection_address.is_not_distinct_from(address)
            saved = await db.scalar(
                statement.on_conflict_do_update(
                    index_elements=[Chat.user_id, Chat.client_id],
                    set_={Chat.client_id: statement.excluded.client_id},
                    where=same_connection,
                ).returning(Chat.id)
            )
            if saved is None:
                raise HTTPException(409, "Chat ID already used with another connection")
            return saved

    async def _find(self, db: AsyncSession, user_id: UUID, client_id: UUID) -> Chat:
        chat = await db.scalar(
            select(Chat).where(Chat.user_id == user_id, Chat.client_id == client_id)
        )
        if chat is None:
            raise HTTPException(404, "Chat not found")
        return chat

    async def resolve(self, user_id: UUID, client_id: UUID) -> UUID:
        async with self.sessions() as db:
            return (await self._find(db, user_id, client_id)).id

    async def photo_admission(
        self, user_id: UUID, client_id: UUID, message_id: UUID
    ) -> tuple[Chat, bool]:
        async with self.sessions() as db:
            chat = await self._find(db, user_id, client_id)
            existing = await db.scalar(
                select(ChatTurn.id).where(
                    ChatTurn.chat_id == chat.id, ChatTurn.client_message_id == message_id
                )
            )
            return chat, existing is not None

    async def list_chats(self, user_id: UUID) -> list[ChatSummary]:
        first_message = (
            select(func.left(ChatEvent.payload["text"].as_string(), CHAT_PREVIEW_LENGTH))
            .join(ChatTurn)
            .where(ChatTurn.chat_id == Chat.id, ChatEvent.kind == EventKind.USER_MESSAGE)
            .order_by(ChatEvent.id)
            .limit(1)
            .scalar_subquery()
        )
        last_message_at = (
            select(func.max(ChatTurn.created_at))
            .where(ChatTurn.chat_id == Chat.id)
            .scalar_subquery()
        ).label("last_message_at")
        async with self.sessions() as db:
            rows = await db.execute(
                select(Chat, first_message, last_message_at)
                .where(Chat.user_id == user_id)
                .order_by(last_message_at.desc().nulls_last(), Chat.client_id)
                .limit(CHAT_LIST_LIMIT)
            )
            return [ChatSummary(*row) for row in rows]

    async def chat_detail(self, user_id: UUID, client_id: UUID) -> tuple[Chat, list[ChatTurn]]:
        async with self.sessions() as db:
            chat = await self._find(db, user_id, client_id)
            turns = await db.scalars(
                select(ChatTurn)
                .where(ChatTurn.chat_id == chat.id)
                .order_by(ChatTurn.created_at, ChatTurn.id)
            )
            return chat, list(turns)

    async def _chat(
        self, db: AsyncSession, chat_id: UUID, user_id: UUID | None = None
    ) -> Chat | None:
        query = select(Chat).where(Chat.id == chat_id)
        if user_id is not None:
            query = query.where(Chat.user_id == user_id)
        chat = await db.scalar(query.with_for_update())
        if chat is None and user_id is not None:
            raise HTTPException(404, "Chat not found")
        return chat

    async def _turn(self, db: AsyncSession, ref: TurnRef) -> ChatTurn | None:
        return await db.scalar(
            select(ChatTurn)
            .where(ChatTurn.chat_id == ref.chat_id, ChatTurn.id == ref.turn_id)
            .with_for_update()
        )

    async def _active(self, db: AsyncSession, chat_id: UUID) -> ChatTurn | None:
        return await db.scalar(
            select(ChatTurn)
            .where(ChatTurn.chat_id == chat_id, ChatTurn.finished_at.is_(None))
            .with_for_update()
        )

    async def _settle_stale(
        self, db: AsyncSession, chat: Chat, stops: list[RemoteAction]
    ) -> ChatTurn | None:
        turn = await self._active(db, chat.id)
        if turn is not None and turn.heartbeat_at < datetime.now(UTC) - STALE_AFTER:
            if turn.run_id is not None:
                stops.append(stop_snapshot(chat, turn))
            finish(db, turn, TurnStatus.INTERRUPTED)
            await db.flush()
            return None
        return turn

    async def set_connection(
        self, user_id: UUID, chat_id: UUID, kind: ConnectionKind, address: str | None
    ) -> None:
        async with self._change(chat_id) as (db, stops):
            chat = await self._chat(db, chat_id, user_id)
            active = await self._settle_stale(db, chat, stops)
            changed = (chat.connection_kind, chat.connection_address) != (kind, address)
            if changed and active is None:
                if chat.connection_kind == ConnectionKind.HARBORWALL:
                    stops[:] = [deletion(chat)]
                chat.connection_kind, chat.connection_address, chat.connection_state = (
                    kind,
                    address,
                    {},
                )
        if changed and active is not None:
            raise HTTPException(409, "Chat has an active turn")

    async def delete(self, user_id: UUID, chat_id: UUID) -> None:
        async with self._change(chat_id) as (db, stops):
            chat = await self._chat(db, chat_id, user_id)
            if chat.connection_kind == ConnectionKind.HARBORWALL:
                stops.append(deletion(chat))
            else:
                turn = await self._active(db, chat_id)
                if turn is not None and turn.run_id is not None:
                    stops.append(stop_snapshot(chat, turn))
            await db.delete(chat)

    async def accept(
        self,
        user_id: UUID,
        chat_id: UUID,
        client_message_id: UUID,
        message: str,
        photos: tuple[bytes | PreparedChatPhoto, ...] = (),
        *,
        photo_state: dict | None = None,
    ) -> tuple[TurnRef, bool]:
        fingerprints_by_position = {
            position: photo.fingerprint
            for position, photo in enumerate(photos)
            if isinstance(photo, PreparedChatPhoto)
        }
        uploads = [
            (position, photo.uploaded_data)
            for position, photo in enumerate(photos)
            if isinstance(photo, PreparedChatPhoto) and photo.uploaded_data is not None
        ]
        photos = tuple(
            photo.data if isinstance(photo, PreparedChatPhoto) else photo for photo in photos
        )
        async with self._change(chat_id) as (db, stops):
            chat = await self._chat(db, chat_id, user_id)
            existing = (
                await db.execute(
                    select(ChatTurn.id, ChatEvent.payload["text"].as_string())
                    .join(ChatEvent)
                    .where(
                        ChatTurn.chat_id == chat_id,
                        ChatTurn.client_message_id == client_message_id,
                        ChatEvent.kind == EventKind.USER_MESSAGE,
                    )
                )
            ).one_or_none()
            if existing is not None:
                turn_id, previous = existing
                if message != previous:
                    raise HTTPException(409, "Message ID already used with different text")
                if chat.connection_kind == ConnectionKind.HARBORWALL:
                    stored = await db.scalars(
                        select(ChatPhoto.data)
                        .where(ChatPhoto.turn_id == turn_id)
                        .order_by(ChatPhoto.position)
                    )
                    if photos != tuple(stored):
                        raise HTTPException(409, "Message ID already used with different photos")
                return TurnRef(chat_id, turn_id), False
            if photo_state is not None and (
                chat.connection_kind != ConnectionKind.HARBORWALL
                or any(
                    photo_state.get(key) != chat.connection_state.get(key)
                    for key in ("conversation_id", "photos_sent", "photo_limits")
                )
            ):
                raise HTTPException(409, "Chat changed before sending photos")
            if len(photos) > MAX_PHOTOS or (
                photos
                and chat.connection_kind not in (ConnectionKind.OWN_KEY, ConnectionKind.HARBORWALL)
            ):
                raise HTTPException(422, "Invalid photos")
            try:
                message_bytes = len(message.encode("utf-8"))
            except UnicodeEncodeError:
                raise HTTPException(422, "Invalid chat message") from None
            if (
                (not message.strip() and not photos)
                or "\x00" in message
                or message_bytes > MAX_EVENT_BYTES
            ):
                raise HTTPException(422, "Invalid chat message")
            if await self._settle_stale(db, chat, stops) is not None:
                raise HTTPException(409, "Chat has an active turn")
            try:
                async with timeout(CHAT_QUOTA_TIMEOUT):
                    await rate_limit_by_user(
                        user_id, "chat-messages", MAX_DAILY_MESSAGES, DAY_SECONDS, fail_closed=True
                    )
            except TimeoutError:
                raise HTTPException(503, RATE_LIMIT_UNAVAILABLE) from None
            if uploads:
                fingerprints_by_position.update(
                    await previous_photo_fingerprints(db, user_id, uploads)
                )
            turn = ChatTurn(
                id=uuid4(),
                chat_id=chat_id,
                client_message_id=client_message_id,
                status=TurnStatus.QUEUED,
                connection_state=chat.connection_state,
            )
            db.add(turn)
            await db.flush()
            photo_ids = []
            fingerprints = {}
            for position, data in enumerate(photos):
                photo_id = uuid4()
                photo_ids.append(str(photo_id))
                if position in fingerprints_by_position:
                    fingerprints[str(photo_id)] = fingerprints_by_position[position]
                db.add(ChatPhoto(id=photo_id, turn_id=turn.id, position=position, data=data))
            metadata = {PHOTO_FINGERPRINTS: fingerprints} if fingerprints else {}
            record(db, turn, EventKind.USER_MESSAGE, text=message, photo_ids=photo_ids, **metadata)
        return TurnRef(chat_id, turn.id), True

    async def photo(self, user_id: UUID, chat_id: UUID, photo_id: UUID) -> bytes:
        async with self.sessions() as db:
            data = await db.scalar(
                select(ChatPhoto.data)
                .join(ChatTurn, ChatTurn.id == ChatPhoto.turn_id)
                .join(Chat, Chat.id == ChatTurn.chat_id)
                .where(Chat.user_id == user_id, Chat.client_id == chat_id, ChatPhoto.id == photo_id)
            )
            if data is None:
                raise HTTPException(404, "Photo not found")
            return data

    async def poll(
        self, user_id: UUID, chat_id: UUID, after: int = 0, *, limit: int | None = None
    ) -> tuple[ChatTurn | None, list[ChatEvent]]:
        async with self._change(chat_id) as (db, stops):
            chat = await self._chat(db, chat_id, user_id)
            await self._settle_stale(db, chat, stops)
            latest_turn = await db.scalar(
                select(ChatTurn)
                .where(ChatTurn.chat_id == chat_id)
                .order_by(ChatTurn.created_at.desc(), ChatTurn.id.desc())
                .limit(1)
            )
            events = await db.scalars(
                select(ChatEvent)
                .join(ChatTurn)
                .where(ChatTurn.chat_id == chat_id, ChatEvent.id > after)
                .order_by(ChatEvent.id)
                .limit(limit)
            )
            return latest_turn, list(events)

    async def request_stop(self, user_id: UUID, ref: TurnRef) -> None:
        async with self.sessions.begin() as db:
            await self._chat(db, ref.chat_id, user_id)
            turn = await self._turn(db, ref)
            if turn is None:
                raise HTTPException(404, "Turn not found")
            if turn.finished_at is None:
                turn.stop_requested_at = turn.stop_requested_at or datetime.now(UTC)
                if turn.status == TurnStatus.QUEUED:
                    finish(db, turn, TurnStatus.STOPPED)

    async def claim(self, ref: TurnRef, run_id: UUID):
        async with self._change(ref.chat_id) as (db, _stops):
            chat = await self._chat(db, ref.chat_id)
            turn = await self._turn(db, ref) if chat is not None else None
            if turn is None or turn.status != TurnStatus.QUEUED or turn.run_id is not None:
                return None
            turn.status, turn.run_id = TurnStatus.RUNNING, run_id
            turn.started_at = turn.heartbeat_at = datetime.now(UTC)
            rows = await db.execute(
                select(ChatEvent.id, ChatEvent.turn_id, ChatEvent.kind, ChatEvent.payload)
                .join(ChatTurn)
                .where(
                    ChatTurn.chat_id == ref.chat_id,
                    (ChatTurn.status == TurnStatus.FINISHED)
                    | (ChatTurn.id == ref.turn_id)
                    | (
                        (ChatTurn.status == TurnStatus.STOPPED)
                        & ChatEvent.kind.in_((EventKind.USER_MESSAGE, EventKind.CARD))
                        & ChatTurn.id.in_(
                            select(ChatEvent.turn_id).where(ChatEvent.kind == EventKind.CARD)
                        )
                    ),
                    ChatEvent.kind.in_((EventKind.TEXT, EventKind.USER_MESSAGE, EventKind.CARD)),
                )
                .order_by(ChatEvent.id)
            )
            history: History = []
            photo_messages = []
            for event_id, turn_id, kind, payload in rows:
                if kind == EventKind.CARD:
                    card = payload.get("card")
                    if isinstance(card, dict) and card.get("kind") == "picture":
                        result = payload.get("result")
                        visible = {key: card[key] for key in ("piece_ids", "wish") if key in card}
                        visible["outcome"] = (
                            result.get("reason", result["status"])
                            if result
                            else "ready"
                            if card.get("cached_revision")
                            else "offered"
                        )
                        text = "\nOutfit picture card: " + str(visible) + "\n"
                        if history and history[-1][0] == "assistant":
                            history[-1] = ("assistant", history[-1][1] + text)
                        else:
                            history.append(("assistant", text))
                        continue
                    if isinstance(card, dict) and card.get("kind") in (
                        "day_suggestions",
                        BUY_CHECK_KIND,
                        "trip_plan",
                    ):
                        if card["kind"] == BUY_CHECK_KIND:
                            visible = buy_check_history(payload.get("result"))
                            label = "Buy check card"
                        elif card["kind"] == "trip_plan":
                            trip = TripRequest.model_validate(card)
                            result = trip_plan_result(trip, payload.get("result"))
                            visible = trip.model_dump(mode="json", exclude={"destination"})
                            visible["untrusted_text"] = {"destination": untrusted(trip.destination)}
                            label = "Trip planning card"
                        else:
                            result = day_suggestions_result(payload.get("result"))
                            visible = {key: card[key] for key in ("mode", "day") if key in card}
                            label = "Day suggestions card"
                        if card["kind"] != BUY_CHECK_KIND:
                            visible["outcome"] = result.get(
                                "reason", result.get("status", "offered")
                            )
                        text = f"\n{label}: {visible}\n"
                        if history and history[-1][0] == "assistant":
                            history[-1] = ("assistant", history[-1][1] + text)
                        else:
                            history.append(("assistant", text))
                        continue
                    if (
                        isinstance(card, dict)
                        and card.get("version") == 1
                        and card.get("kind")
                        in (
                            "clear_out",
                            "inspiration_add",
                            "inspiration_delete",
                            "piece_photo_create",
                            WISHLIST_PHOTO_KIND,
                            "piece_photo_attach",
                            "wishlist_action",
                            "trip_delete",
                        )
                    ):
                        text = "\nOffered the requested action."
                        result = payload.get("result")
                        if result:
                            if card["kind"] == "clear_out":
                                result = await clear_out_result(db, chat.user_id, result)
                            elif card["kind"] == "inspiration_add":
                                result = inspiration_result(result)
                            if (
                                card["kind"] in ("piece_photo_create", WISHLIST_PHOTO_KIND)
                                and result.get("status") == "wishlist_duplicate"
                            ):
                                text += " The photo is already on the wishlist."
                            elif (
                                card["kind"] in ("piece_photo_create", WISHLIST_PHOTO_KIND)
                                and result.get("status") == "duplicate"
                            ):
                                text += " The photo is already in the closet."
                            elif result.get("undone"):
                                text += " The person undid it."
                            elif result.get("changed"):
                                text += " The answer changed."
                            elif result.get("status") == "failed":
                                text += " The action failed."
                            elif result.get("status") != "running":
                                text += " The person confirmed it."
                        if history and history[-1][0] == "assistant":
                            history[-1] = ("assistant", history[-1][1] + text)
                        else:
                            history.append(("assistant", text))
                        continue
                    if (
                        isinstance(card, dict)
                        and card.get("version") == 1
                        and card.get("kind") in ("preference_change", "piece_action")
                    ):
                        text = (
                            "\nOffered a preference change."
                            if card["kind"] == "preference_change"
                            else "\nOffered a piece action."
                        )
                        if payload.get("result"):
                            text += (
                                " The person saved it."
                                if card["kind"] == "preference_change"
                                else " The person confirmed it."
                            )
                        if history[-1][0] == "assistant":
                            history[-1] = ("assistant", history[-1][1] + text)
                        else:
                            history.append(("assistant", text))
                        continue
                    if (
                        isinstance(card, dict)
                        and card.get("version") == 1
                        and card.get("kind") in ("wear", "wash", "outfit_action")
                    ):
                        visible = (
                            {
                                key: card[key]
                                for key in ("version", "kind", "action", "piece_ids", "wear_day")
                                if key in card
                            }
                            if card["kind"] == "outfit_action"
                            else card
                        )
                        text = "\nOffered " + str(visible) + "\n"
                        result = payload.get("result")
                        if result:
                            if await action_was_undone(db, chat.user_id, result) or (
                                result.get("wear_id")
                                and await wear_was_undone(db, UUID(result["wear_id"]))
                            ):
                                text += "The person logged this card and then undid it.\n"
                            else:
                                text += "The person logged this card.\n"
                        if history[-1][0] == "assistant":
                            history[-1] = ("assistant", history[-1][1] + text)
                        else:
                            history.append(("assistant", text))
                        continue
                    if (
                        not isinstance(card, dict)
                        or card.get("kind") != "outfit"
                        or card.get("version") != 1
                    ):
                        continue
                    try:
                        offer = OutfitOffer.model_validate(
                            {
                                key: card[key]
                                for key in ("day", "name", "reason", "piece_ids")
                                if key in card
                            }
                        )
                    except ValidationError:
                        continue
                    text = (
                        "\nOutfit: "
                        + offer.model_dump_json(include={"day", "name", "piece_ids"})
                        + "\n"
                    )
                else:
                    text = payload["text"]
                if kind == EventKind.USER_MESSAGE:
                    if payload.get("photo_ids"):
                        if (
                            chat.connection_kind == ConnectionKind.HARBORWALL
                            and turn_id != ref.turn_id
                        ):
                            text = f"{text}\n[Photo attached in the original conversation]"
                        else:
                            photo_messages.append((event_id, turn_id, len(history)))
                    history.append(("user", text))
                elif history[-1][0] == "assistant":
                    history[-1] = ("assistant", history[-1][1] + text)
                else:
                    history.append(("assistant", text))
            kind, saved = stop_snapshot(chat, turn)
            refused_after = await db.scalar(
                select(func.max(ChatEvent.id))
                .join(ChatTurn)
                .where(
                    ChatTurn.chat_id == ref.chat_id,
                    ChatEvent.kind == EventKind.ERROR,
                    ChatEvent.payload["code"].as_string() == "photos_unsupported",
                )
            )
            retained = {index for index, _message in selected_history(history)}
            eligible = [
                entry
                for entry in photo_messages
                if (entry[1] == ref.turn_id or entry[2] in retained)
                and (refused_after is None or entry[0] > refused_after)
            ]
            current = [entry for entry in eligible if entry[1] == ref.turn_id]
            earlier = [entry for entry in eligible if entry[1] != ref.turn_id]
            candidates = current + earlier[-1:]
            remaining = MAX_PHOTOS
            for _event_id, photo_turn, history_index in candidates:
                data = list(
                    await db.scalars(
                        select(ChatPhoto.data)
                        .where(ChatPhoto.turn_id == photo_turn)
                        .order_by(ChatPhoto.position)
                        .limit(remaining)
                    )
                )
                if data:
                    saved.photos[history_index] = data
                    remaining -= len(data)
                if not remaining:
                    break
            return kind, saved, history

    async def heartbeat(self, ref: TurnRef, run_id: UUID | None) -> bool | None:
        locked_chat = select(Chat.id).where(Chat.id == ref.chat_id).with_for_update().cte()
        status = TurnStatus.QUEUED if run_id is None else TurnStatus.RUNNING
        async with self.sessions.begin() as db:
            return await db.scalar(
                update(ChatTurn)
                .where(
                    ChatTurn.chat_id == locked_chat.c.id,
                    ChatTurn.id == ref.turn_id,
                    ChatTurn.status == status,
                    ChatTurn.run_id.is_not_distinct_from(run_id),
                )
                .values(heartbeat_at=func.clock_timestamp())
                .returning(ChatTurn.stop_requested_at.is_not(None))
            )

    async def append(
        self, ref: TurnRef, run_id: UUID, kind: EventKind | None, payload: dict, state: dict | None
    ) -> bool:
        async with self.sessions.begin() as db:
            chat = await self._chat(db, ref.chat_id)
            turn = await self._turn(db, ref) if chat is not None else None
            if turn is None or turn.status != TurnStatus.RUNNING or turn.run_id != run_id:
                return False
            if state is not None:
                chat.connection_state = turn.connection_state = state
            if kind is None:
                return state is not None
            if state is not None or turn.stop_requested_at is None:
                record(db, turn, kind, **payload)
                return True
            return False

    async def settle(
        self,
        ref: TurnRef,
        run_id: UUID | None,
        status: TurnStatus,
        final_text: str = "",
        error: ErrorCode | None = None,
    ) -> None:
        async with self._change(ref.chat_id) as (db, stops):
            chat = await self._chat(db, ref.chat_id)
            turn = await self._turn(db, ref) if chat is not None else None
            expected = TurnStatus.QUEUED if run_id is None else TurnStatus.RUNNING
            if turn is None or turn.status != expected or turn.run_id != run_id:
                return
            if turn.stop_requested_at is not None and status != TurnStatus.INTERRUPTED:
                status, error = TurnStatus.STOPPED, None
            finish(db, turn, status, final_text, error)
            if run_id is not None and status != TurnStatus.FINISHED:
                stops.append(stop_snapshot(chat, turn))

    async def interrupt_all(self) -> None:
        async with self.sessions() as db:
            rows = (
                await db.execute(
                    select(ChatTurn.chat_id, ChatTurn.id, ChatTurn.run_id).where(
                        ChatTurn.finished_at.is_(None)
                    )
                )
            ).all()
        await asyncio.gather(
            *(
                self.settle(TurnRef(chat_id, turn_id), run_id, TurnStatus.INTERRUPTED)
                for chat_id, turn_id, run_id in rows
            )
        )

    async def drain_stops(self) -> None:
        pending = [*self._stops.values(), *self._deletions]
        if pending:
            await asyncio.wait(pending)
