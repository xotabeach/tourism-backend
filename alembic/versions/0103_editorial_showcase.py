"""Editorial showcase assessments (BACKEND-80). No inferred or seeded scores."""

import sqlalchemy as sa
from alembic import op

revision = "0103_editorial_showcase"
down_revision = "0102_merge_beta_security"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("places", "routes"):
        for field in ("scenery_score", "photo_quality_score"):
            op.add_column(table, sa.Column(field, sa.Float(), nullable=True))
            op.create_check_constraint(
                op.f(f"ck_{table}_{field}"), table, f"{field} BETWEEN 0 AND 5"
            )
        op.add_column(table, sa.Column("showcase_cover_url", sa.Text(), nullable=True))
        op.add_column(table, sa.Column("showcase_review_note", sa.Text(), nullable=True))


def downgrade() -> None:
    for table in ("routes", "places"):
        op.drop_column(table, "showcase_review_note")
        op.drop_column(table, "showcase_cover_url")
        for field in ("photo_quality_score", "scenery_score"):
            op.drop_constraint(op.f(f"ck_{table}_{field}"), table, type_="check")
            op.drop_column(table, field)
