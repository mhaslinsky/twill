import sqlalchemy as sa
from alembic import op

revision = "war380_preview_requests"
down_revision = "e324a1b2c3d4"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "preview_requests",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "outfit_id", sa.Uuid(), sa.ForeignKey("outfits.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("original_outfit_id", sa.Uuid(), nullable=True),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column(
            "started_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint("status IN ('running', 'ready', 'failed', 'refused')"),
    )
    op.create_index("ix_preview_requests_user_id", "preview_requests", ["user_id"])


def downgrade():
    op.drop_table("preview_requests")
