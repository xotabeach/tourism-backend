"""Use the app's illustrated profile background, not random place photos (BACKEND-89).

Only covers explicitly marked as automatically assigned are archived. Real
uploads, avatars, route/place covers and previously archived records stay intact.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0105_archive_profile_covers"
down_revision: str | Sequence[str] | None = "0104_apk_stats_device_bot"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        UPDATE media_attachments
        SET status = 'archived', updated_at = now()
        WHERE entity_type = 'user' AND role = 'cover' AND status = 'active'
          AND alt_text = 'Default profile cover'
        """
    )


def downgrade() -> None:
    # Do not revive manually removed or older defaults: archived media has no
    # provenance telling us which rows this upgrade changed. The previous app
    # and server versions already support profiles with no cover attachment.
    pass
