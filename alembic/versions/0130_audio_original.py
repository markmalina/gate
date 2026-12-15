"""External originals. Metadata only, never rewrite the existing archives."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "0130_audio_original"
down_revision = "0129_watch_voice_source_limit"
branch_labels = None
depends_on = None

_TABLES = ("phone_call_recordings", "watch_voice_notes", "telegram_voice_archives")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '2s'")
    for table in _TABLES:
        op.add_column(table, sa.Column("original_receipt", JSONB(), nullable=True))
        op.create_check_constraint(
            f"ck_{table}_original",
            table,
            "data IS NOT NULL OR original_receipt IS NOT NULL",
            postgresql_not_valid=True,
        )
        op.alter_column(table, "data", nullable=True)


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '2s'")
    for table in _TABLES:
        if op.get_bind().scalar(
            sa.text(
                f"SELECT EXISTS (SELECT FROM {table} "
                "WHERE data IS NULL OR original_receipt IS NOT NULL)"
            )
        ):
            raise RuntimeError("restore local originals and preserve receipts before downgrade")
        op.alter_column(table, "data", nullable=False)
        op.drop_constraint(f"ck_{table}_original", table, type_="check")
        op.drop_column(table, "original_receipt")
