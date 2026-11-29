"""Queue delivery of new support ticket alerts."""

import sqlalchemy as sa
from alembic import op

revision = "0099_support_alerts"
down_revision = "0098_archive_default_avatars"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "support_alerts",
        sa.Column(
            "ticket_id",
            sa.Uuid(),
            sa.ForeignKey("support_tickets.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "message_id",
            sa.Uuid(),
            sa.ForeignKey("support_messages.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column("channel", sa.String(16), primary_key=True),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_support_alerts_batch_id", "support_alerts", ["batch_id"])
    op.create_index("ix_support_alerts_ticket_id", "support_alerts", ["ticket_id"])
    op.create_index("ix_support_alerts_due_at", "support_alerts", ["due_at"])


def downgrade() -> None:
    op.drop_table("support_alerts")
