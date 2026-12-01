"""Join the Watch and personal Telegram branches and persist readback time."""

import sqlalchemy as sa
from alembic import op

revision = "0128_gate_personal_readback"
down_revision = ("0124_watch_work_transcripts", "0127_s3_operation_permit")
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "personal_command_operations",
        sa.Column("telegram_sent_at", sa.DateTime(timezone=True), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("personal_command_operations", "telegram_sent_at")
