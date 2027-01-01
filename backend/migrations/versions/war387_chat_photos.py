"""Store chat photos with their turn."""

import sqlalchemy as sa
from alembic import op

revision = "war387_chat_photos"
down_revision = "war408_harborwall_preference"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_photos",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "turn_id", sa.Uuid(), sa.ForeignKey("chat_turns.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("data", sa.LargeBinary(), nullable=False),
    )
    op.create_index("ix_chat_photos_turn_id", "chat_photos", ["turn_id"])


def downgrade() -> None:
    op.drop_table("chat_photos")
