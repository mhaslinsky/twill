"""Store the Harborwall owner's choice for new chats."""

import sqlalchemy as sa
from alembic import op

revision = "war408_harborwall_preference"
down_revision = "war398_chat_client_ids"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "chat_connections",
        sa.Column("preferred", sa.Boolean(), server_default=sa.false(), nullable=False),
    )


def downgrade() -> None:
    op.drop_column("chat_connections", "preferred")
