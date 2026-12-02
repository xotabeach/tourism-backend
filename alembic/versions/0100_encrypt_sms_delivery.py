"""Add encrypted SMS payloads alongside existing queue rows."""

import sqlalchemy as sa
from alembic import op

revision = "0100_encrypt_sms_delivery"
down_revision = "0099_support_alerts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("sms_delivery_jobs", sa.Column("encrypted_code", sa.LargeBinary(), nullable=True))


def downgrade() -> None:
    op.drop_column("sms_delivery_jobs", "encrypted_code")
