"""Store chat connections separately from other AI settings."""

import sqlalchemy as sa
from alembic import op

revision = "war382_chat_connections"
down_revision = "ac3810000001"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "chat_connections",
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column("kind", sa.String(12), primary_key=True),
        sa.Column("address", sa.Text(), nullable=False),
        sa.Column("model", sa.Text(), nullable=False),
        sa.Column("encrypted_key", sa.Text()),
        sa.Column("revision", sa.Uuid(), nullable=False),
        sa.Column("test_status", sa.String(32)),
        sa.Column("model_missing", sa.Boolean()),
        sa.CheckConstraint("kind IN ('own_key', 'harborwall')", name="ck_chat_connections_kind"),
    )


def downgrade() -> None:
    op.drop_table("chat_connections")
