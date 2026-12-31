from datetime import UTC, datetime, timedelta
from typing import NamedTuple
from uuid import UUID, uuid4

from fastapi import HTTPException
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.models.chat import Chat, ChatEvent, ChatTurn, ConnectionKind, EventKind, TurnStatus
from app.services.chat_connection import ErrorCode, History, SavedTurn

STALE_AFTER = timedelta(seconds=30)
MAX_EVENT_BYTES = 16_384


class TurnRef(NamedTuple):
    chat_id: UUID
    turn_id: UUID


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

    async def create(self, user_id: UUID, kind: ConnectionKind, address: str | None = None) -> UUID:
        async with self.sessions.begin() as db:
            chat = Chat(
                id=uuid4(), user_id=user_id, connection_kind=kind, connection_address=address
            )
            db.add(chat)
        return chat.id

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
        turn = await db.scalar(
            select(ChatTurn)
            .where(ChatTurn.chat_id == chat_id, ChatTurn.finished_at.is_(None))
            .with_for_update()
        )
        if turn is not None and turn.heartbeat_at < datetime.now(UTC) - STALE_AFTER:
            finish(db, turn, TurnStatus.INTERRUPTED)
            await db.flush()
            return None
        return turn

    async def set_connection(
        self, user_id: UUID, chat_id: UUID, kind: ConnectionKind, address: str | None
    ) -> None:
        async with self.sessions.begin() as db:
            chat = await self._chat(db, chat_id, user_id)
            active = await self._active(db, chat_id)
            changed = (chat.connection_kind, chat.connection_address) != (kind, address)
            if changed and active is None:
                chat.connection_kind, chat.connection_address, chat.connection_state = (
                    kind,
                    address,
                    {},
                )
        if changed and active is not None:
            raise HTTPException(409, "Chat has an active turn")

    async def delete(self, user_id: UUID, chat_id: UUID) -> None:
        async with self.sessions.begin() as db:
            await db.delete(await self._chat(db, chat_id, user_id))

    async def accept(
        self, user_id: UUID, chat_id: UUID, client_message_id: UUID, message: str
    ) -> tuple[TurnRef, bool]:
        if not message.strip() or len(message.encode("utf-8")) > MAX_EVENT_BYTES:
            raise HTTPException(422, "Invalid chat message")
        async with self.sessions.begin() as db:
            chat = await self._chat(db, chat_id, user_id)
            active = await self._active(db, chat_id)
            existing = await db.scalar(
                select(ChatTurn.id).where(
                    ChatTurn.chat_id == chat_id, ChatTurn.client_message_id == client_message_id
                )
            )
            if existing is not None:
                return TurnRef(chat_id, existing), False
            if active is not None:
                raise HTTPException(409, "Chat has an active turn")
            turn = ChatTurn(
                id=uuid4(),
                chat_id=chat_id,
                client_message_id=client_message_id,
                status=TurnStatus.QUEUED,
                connection_state=chat.connection_state,
            )
            db.add(turn)
            await db.flush()
            record(db, turn, EventKind.USER_MESSAGE, text=message)
        return TurnRef(chat_id, turn.id), True

    async def poll(
        self, user_id: UUID, ref: TurnRef, after: int = 0
    ) -> tuple[TurnStatus, list[ChatEvent]]:
        async with self.sessions.begin() as db:
            await self._chat(db, ref.chat_id, user_id)
            await self._active(db, ref.chat_id)
            turn = await self._turn(db, ref)
            if turn is None:
                raise HTTPException(404, "Turn not found")
            events = await db.scalars(
                select(ChatEvent)
                .where(ChatEvent.turn_id == turn.id, ChatEvent.id > after)
                .order_by(ChatEvent.id)
            )
            return TurnStatus(turn.status), list(events)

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
        async with self.sessions.begin() as db:
            chat = await self._chat(db, ref.chat_id)
            turn = await self._turn(db, ref) if chat is not None else None
            if turn is None or turn.status != TurnStatus.QUEUED or turn.run_id is not None:
                return None
            turn.status, turn.run_id = TurnStatus.RUNNING, run_id
            turn.started_at = turn.heartbeat_at = datetime.now(UTC)
            rows = await db.execute(
                select(ChatEvent.kind, ChatEvent.payload)
                .join(ChatTurn)
                .where(
                    ChatTurn.chat_id == ref.chat_id,
                    (ChatTurn.status == TurnStatus.FINISHED) | (ChatTurn.id == ref.turn_id),
                    ChatEvent.kind.in_((EventKind.TEXT, EventKind.USER_MESSAGE)),
                )
                .order_by(ChatEvent.id)
            )
            history: History = []
            for kind, payload in rows:
                if kind == EventKind.USER_MESSAGE:
                    history.append(("user", payload["text"]))
                elif history[-1][0] == "assistant":
                    history[-1] = ("assistant", history[-1][1] + payload["text"])
                else:
                    history.append(("assistant", payload["text"]))
            saved = SavedTurn(turn.id, chat.user_id, chat.connection_address, turn.connection_state)
            return ConnectionKind(chat.connection_kind), saved, history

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
        self, ref: TurnRef, run_id: UUID, kind: EventKind, payload: dict, state: dict | None
    ) -> bool:
        async with self.sessions.begin() as db:
            chat = await self._chat(db, ref.chat_id)
            turn = await self._turn(db, ref) if chat is not None else None
            if (
                turn is None
                or turn.status != TurnStatus.RUNNING
                or turn.run_id != run_id
                or turn.stop_requested_at is not None
            ):
                return False
            record(db, turn, kind, **payload)
            if state is not None:
                chat.connection_state = turn.connection_state = state
            return True

    async def settle(
        self,
        ref: TurnRef,
        run_id: UUID | None,
        status: TurnStatus,
        final_text: str = "",
        error: ErrorCode | None = None,
    ) -> SavedTurn | None:
        async with self.sessions.begin() as db:
            chat = await self._chat(db, ref.chat_id)
            turn = await self._turn(db, ref) if chat is not None else None
            expected = TurnStatus.QUEUED if run_id is None else TurnStatus.RUNNING
            if turn is None or turn.status != expected or turn.run_id != run_id:
                return None
            if turn.stop_requested_at is not None and status != TurnStatus.INTERRUPTED:
                status, error = TurnStatus.STOPPED, None
            finish(db, turn, status, final_text, error)
            if status == TurnStatus.STOPPED:
                return SavedTurn(
                    turn.id, chat.user_id, chat.connection_address, turn.connection_state
                )
            return None

    async def interrupt_all(self) -> None:
        async with self.sessions() as db:
            rows = (
                await db.execute(
                    select(ChatTurn.chat_id, ChatTurn.id, ChatTurn.run_id).where(
                        ChatTurn.finished_at.is_(None)
                    )
                )
            ).all()
        for chat_id, turn_id, run_id in rows:
            await self.settle(TurnRef(chat_id, turn_id), run_id, TurnStatus.INTERRUPTED)
