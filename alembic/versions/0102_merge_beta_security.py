"""Join support/SMS and invitation-ledger migration branches (BACKEND-79).

Keep both published branch histories upgradeable. In particular a database
already at 0101 must still receive 0099/0100, and a database at 0100 must
receive 0101. No source migration is rewritten by this merge revision.
"""

revision = "0102_merge_beta_security"
down_revision = ("0100_encrypt_sms_delivery", "0101_companion_invite_sends")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
