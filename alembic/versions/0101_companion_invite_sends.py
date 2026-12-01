"""Keep invitation sends independently of membership/inbox mutations (BACKEND-78)."""

import sqlalchemy as sa
from alembic import op

revision = "0101_companion_invite_sends"
down_revision = "0098_archive_default_avatars"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "companion_invite_sends",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column(
            "actor_user_id",
            sa.Uuid(),
            sa.ForeignKey("users.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("sent_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_companion_invite_sends_actor_sent",
        "companion_invite_sends",
        ["actor_user_id", "sent_at"],
    )
    # Preserve at least the old counter's known rolling-day history. Past
    # repeated sends of a mutable membership cannot be reconstructed fully.
    op.execute(
        """
        INSERT INTO companion_invite_sends (id, actor_user_id, sent_at)
        SELECT id, invited_by_user_id, created_at
        FROM companion_members
        WHERE invited_by_user_id IS NOT NULL
          AND created_at > now() - interval '1 day'
        """
    )


def downgrade() -> None:
    op.drop_table("companion_invite_sends")
