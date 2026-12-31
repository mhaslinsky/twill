"""Add chat storage

Revision ID: ac3810000001
Revises: war380_preview_requests
Create Date: 2026-12-30 22:16:26.801089

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "ac3810000001"
down_revision: str | None = "war380_preview_requests"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "chats",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.UUID(), nullable=False),
        sa.Column("connection_kind", sa.Text(), nullable=False),
        sa.Column("connection_address", sa.Text(), nullable=True),
        sa.Column(
            "connection_state",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.CheckConstraint(
            "connection_kind IN ('own_key', 'harborwall', 'scripted')",
            name="ck_chat_connection_kind",
        ),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(op.f("ix_chats_user_id"), "chats", ["user_id"], unique=False)
    op.create_table(
        "chat_turns",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("chat_id", sa.Uuid(), nullable=False),
        sa.Column("client_message_id", sa.Uuid(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "connection_state",
            postgresql.JSONB(astext_type=sa.Text()),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("run_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "heartbeat_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.Column("stop_requested_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('queued', 'running', 'finished', 'failed', 'stopped', 'interrupted')",
            name="ck_chat_status",
        ),
        sa.ForeignKeyConstraint(["chat_id"], ["chats.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("chat_id", "client_message_id"),
    )
    op.create_index(
        "uq_chat_active_turn",
        "chat_turns",
        ["chat_id"],
        unique=True,
        postgresql_where=sa.text("finished_at IS NULL"),
    )
    op.create_table(
        "chat_events",
        sa.Column("id", sa.BigInteger(), sa.Identity(always=False), nullable=False),
        sa.Column("turn_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("payload", postgresql.JSONB(astext_type=sa.Text()), nullable=False),
        sa.CheckConstraint(
            "kind IN ('user_message', 'text', 'tool_call', 'tool_result', 'question', 'card', 'status', 'turn_done', 'error')",
            name="ck_chat_kind",
        ),
        sa.ForeignKeyConstraint(["turn_id"], ["chat_turns.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_chat_events_turn_sequence", "chat_events", ["turn_id", "id"], unique=False)
    op.create_index(
        "uq_chat_final_event",
        "chat_events",
        ["turn_id"],
        unique=True,
        postgresql_where=sa.text("kind IN ('turn_done', 'error')"),
    )


def downgrade() -> None:
    op.drop_index(
        "uq_chat_final_event",
        table_name="chat_events",
        postgresql_where=sa.text("kind IN ('turn_done', 'error')"),
    )
    op.drop_index("ix_chat_events_turn_sequence", table_name="chat_events")
    op.drop_table("chat_events")
    op.drop_index(
        "uq_chat_active_turn",
        table_name="chat_turns",
        postgresql_where=sa.text("finished_at IS NULL"),
    )
    op.drop_table("chat_turns")
    op.drop_index(op.f("ix_chats_user_id"), table_name="chats")
    op.drop_table("chats")
