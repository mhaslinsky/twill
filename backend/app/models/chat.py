from datetime import datetime
from enum import StrEnum
from uuid import UUID, uuid4

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Identity,
    Index,
    Integer,
    LargeBinary,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base


class ConnectionKind(StrEnum):
    OWN_KEY = "own_key"
    HARBORWALL = "harborwall"
    SCRIPTED = "scripted"


class TurnStatus(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    FINISHED = "finished"
    FAILED = "failed"
    STOPPED = "stopped"
    INTERRUPTED = "interrupted"


class EventKind(StrEnum):
    USER_MESSAGE = "user_message"
    TEXT = "text"
    TOOL_CALL = "tool_call"
    TOOL_RESULT = "tool_result"
    QUESTION = "question"
    CARD = "card"
    STATUS = "status"
    TURN_DONE = "turn_done"
    ERROR = "error"


def allowed(column: str, values: type[StrEnum]) -> CheckConstraint:
    literals = ", ".join(repr(value.value) for value in values)
    return CheckConstraint(f"{column} IN ({literals})", name=f"ck_chat_{column}")


class Chat(Base):
    __tablename__ = "chats"
    __table_args__ = (
        allowed("connection_kind", ConnectionKind),
        UniqueConstraint("user_id", "client_id", name="uq_chats_user_client_id"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    client_id: Mapped[UUID]
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"), index=True)
    connection_kind: Mapped[str] = mapped_column(Text)
    connection_address: Mapped[str | None] = mapped_column(Text)
    connection_state: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))


class ChatRemoteDeletion(Base):
    __tablename__ = "chat_remote_deletions"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    user_id: Mapped[UUID] = mapped_column(ForeignKey("users.id", ondelete="CASCADE"))
    address: Mapped[str | None] = mapped_column(Text)
    state: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    next_attempt: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    attempts: Mapped[int] = mapped_column(Integer, server_default=text("0"))
    alerted: Mapped[bool] = mapped_column(Boolean, server_default=text("false"))


class ChatTurn(Base):
    __tablename__ = "chat_turns"
    __table_args__ = (
        allowed("status", TurnStatus),
        UniqueConstraint("chat_id", "client_message_id"),
        Index(
            "uq_chat_active_turn",
            "chat_id",
            unique=True,
            postgresql_where=text("finished_at IS NULL"),
        ),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    chat_id: Mapped[UUID] = mapped_column(ForeignKey("chats.id", ondelete="CASCADE"))
    client_message_id: Mapped[UUID]
    status: Mapped[str] = mapped_column(Text)
    connection_state: Mapped[dict] = mapped_column(JSONB, server_default=text("'{}'::jsonb"))
    run_id: Mapped[UUID | None]
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    heartbeat_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    stop_requested_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ChatEvent(Base):
    __tablename__ = "chat_events"
    __table_args__ = (
        allowed("kind", EventKind),
        Index("ix_chat_events_turn_sequence", "turn_id", "id"),
        Index(
            "uq_chat_final_event",
            "turn_id",
            unique=True,
            postgresql_where=text("kind IN ('turn_done', 'error')"),
        ),
    )

    id: Mapped[int] = mapped_column(BigInteger, Identity(), primary_key=True)
    turn_id: Mapped[UUID] = mapped_column(ForeignKey("chat_turns.id", ondelete="CASCADE"))
    kind: Mapped[str] = mapped_column(Text)
    payload: Mapped[dict] = mapped_column(JSONB)


class ChatPhoto(Base):
    __tablename__ = "chat_photos"

    id: Mapped[UUID] = mapped_column(primary_key=True, default=uuid4)
    turn_id: Mapped[UUID] = mapped_column(
        ForeignKey("chat_turns.id", ondelete="CASCADE"), index=True
    )
    position: Mapped[int]
    data: Mapped[bytes] = mapped_column(LargeBinary)
