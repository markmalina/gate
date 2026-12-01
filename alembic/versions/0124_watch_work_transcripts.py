"""Store owner-submitted Watch text independently of the binary archive."""

import sqlalchemy as sa
from alembic import op

revision = "0124_watch_work_transcripts"
down_revision = "0123_watch_mark_updates"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "watch_work_texts",
        sa.Column("event_id", sa.String(36), sa.ForeignKey("watch_early_cards.id"),
                  primary_key=True),
        sa.Column("transcript", sa.Text(), nullable=False),
        sa.Column("transcript_sha256", sa.String(64), nullable=False),
        sa.Column("saved_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade() -> None:
    exists = op.get_bind().execute(sa.text("SELECT 1 FROM watch_work_texts LIMIT 1")).first()
    if exists:
        raise RuntimeError("watch_work_transcript_downgrade_would_lose_text")
    op.drop_table("watch_work_texts")
