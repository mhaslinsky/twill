"""Scope client-supplied chat IDs to an account."""

import sqlalchemy as sa
from alembic import op

revision = "war398_chat_client_ids"
down_revision = "war382_chat_connections"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("chats", sa.Column("client_id", sa.Uuid(), nullable=True))
    op.execute("UPDATE chats SET client_id = id")
    op.alter_column("chats", "client_id", nullable=False)
    op.create_unique_constraint("uq_chats_user_client_id", "chats", ["user_id", "client_id"])


def downgrade() -> None:
    op.drop_constraint("uq_chats_user_client_id", "chats", type_="unique")
    op.drop_column("chats", "client_id")
