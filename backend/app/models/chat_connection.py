from typing import Literal
from uuid import UUID

from sqlalchemy import CheckConstraint, ForeignKey, String, Text, false
from sqlalchemy.orm import Mapped, mapped_column

from app.database import Base

ChatConnectionKind = Literal["own_key", "harborwall"]


class ChatConnection(Base):
    __tablename__ = "chat_connections"
    __table_args__ = (
        CheckConstraint("kind IN ('own_key', 'harborwall')", name="ck_chat_connections_kind"),
    )

    user_id: Mapped[UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    kind: Mapped[ChatConnectionKind] = mapped_column(String(12), primary_key=True)
    address: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(Text)
    encrypted_key: Mapped[str | None] = mapped_column(Text)
    revision: Mapped[UUID] = mapped_column()
    test_status: Mapped[str | None] = mapped_column(String(32))
    model_missing: Mapped[bool | None] = mapped_column()
    preferred: Mapped[bool] = mapped_column(server_default=false())
