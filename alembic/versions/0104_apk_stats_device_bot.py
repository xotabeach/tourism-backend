"""Split APK download counters by device kind and bot flag (BACKEND-85)."""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0104_apk_stats_device_bot"
down_revision: str | Sequence[str] | None = "0103_editorial_showcase"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "apk_download_daily",
        sa.Column("device_kind", sa.String(16), nullable=False, server_default="unknown"),
    )
    op.add_column(
        "apk_download_daily",
        sa.Column("is_bot", sa.Boolean(), nullable=False, server_default=sa.text("false")),
    )
    op.create_check_constraint(
        "ck_apk_download_daily_device_kind",
        "apk_download_daily",
        "device_kind IN ('android', 'ios', 'desktop', 'other', 'unknown')",
    )
    op.drop_constraint("pk_apk_download_daily", "apk_download_daily", type_="primary")
    op.create_primary_key(
        "pk_apk_download_daily",
        "apk_download_daily",
        ["day", "source", "apk_version", "device_kind", "is_bot"],
    )


def downgrade() -> None:
    # Collapse rows back into (day, source, apk_version), dropping bot hits to match pre-0104 semantics.
    op.execute("DELETE FROM apk_download_daily WHERE is_bot IS TRUE")
    op.execute(
        """
        WITH summed AS (
            SELECT day, source, apk_version, SUM(count) AS total
            FROM apk_download_daily
            GROUP BY day, source, apk_version
        ),
        cleared AS (
            DELETE FROM apk_download_daily RETURNING 1
        )
        INSERT INTO apk_download_daily (day, source, apk_version, device_kind, is_bot, count)
        SELECT day, source, apk_version, 'unknown', false, total FROM summed
        """
    )
    op.drop_constraint("pk_apk_download_daily", "apk_download_daily", type_="primary")
    op.drop_constraint("ck_apk_download_daily_device_kind", "apk_download_daily", type_="check")
    op.drop_column("apk_download_daily", "is_bot")
    op.drop_column("apk_download_daily", "device_kind")
    op.create_primary_key(
        "pk_apk_download_daily",
        "apk_download_daily",
        ["day", "source", "apk_version"],
    )
