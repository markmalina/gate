"""Raise the Watch Dropbox archive ceiling to 50 MiB."""

import sqlalchemy as sa
from alembic import op

revision = "0129_watch_voice_source_limit"
down_revision = "0128_gate_personal_readback"
branch_labels = None
depends_on = None

_TABLE = "watch_voice_notes"
_CONSTRAINT = "ck_watch_voice_size"
_OLD_LIMIT = 25 * 1024 * 1024
_NEW_LIMIT = 50 * 1024 * 1024


def _set_limit(limit: int) -> None:
    op.drop_constraint(_CONSTRAINT, _TABLE, type_="check")
    op.create_check_constraint(_CONSTRAINT, _TABLE, f"size_bytes > 0 AND size_bytes <= {limit}")


def upgrade() -> None:
    _set_limit(_NEW_LIMIT)


def downgrade() -> None:
    oversized = op.get_bind().execute(
        sa.text("SELECT 1 FROM watch_voice_notes WHERE size_bytes > :old_limit LIMIT 1"),
        {"old_limit": _OLD_LIMIT},
    ).first()
    if oversized:
        raise RuntimeError("watch_voice_source_limit_downgrade_blocked_by_oversized_rows")
    _set_limit(_OLD_LIMIT)
