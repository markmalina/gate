"""Raise only Mark's existing Gate voice entitlement to USD 8 monthly.

Revision ID: 0131_gate_voice_cap
Revises: 0129_watch_voice_source_limit
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0131_gate_voice_cap"
down_revision: str | None = "0129_watch_voice_source_limit"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_WHERE = """
  FROM workspaces AS w
 WHERE billing_entitlements.workspace_id = w.id
   AND w.key = 'mark-personal' AND w.is_active IS TRUE
   AND billing_entitlements.entitlement_key = 'gate-telegram-voice-v1'
   AND billing_entitlements.product = 'gate'
   AND billing_entitlements.scope_kind = 'telegram_connector'
   AND billing_entitlements.scope_ref = 'telegram_business'
   AND billing_entitlements.state = 'active'
   AND billing_entitlements.valid_until IS NULL
"""


def upgrade() -> None:
    op.create_table(
        "gate_openai_actions",
        sa.Column("workspace_id", sa.UUID(), sa.ForeignKey("workspaces.id"), primary_key=True),
        sa.Column("action", sa.String(100), primary_key=True),
        sa.Column("state", sa.String(48), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(),
                  nullable=False),
    )
    op.get_bind().execute(sa.text(
        "UPDATE billing_entitlements SET hard_limit_microusd = 8000000, "
        "updated_at = now() " + _WHERE
        + " AND billing_entitlements.hard_limit_microusd = 3000000"
    ))


def downgrade() -> None:
    # Never discard live deduplication evidence in an automatic downgrade.
    if op.get_bind().scalar(sa.text("SELECT count(*) FROM gate_openai_actions")):
        raise RuntimeError("openai_action_history_present")
    op.drop_table("gate_openai_actions")
    op.get_bind().execute(sa.text(
        "UPDATE billing_entitlements SET hard_limit_microusd = 3000000, "
        "updated_at = now() " + _WHERE
        + " AND billing_entitlements.hard_limit_microusd = 8000000"
    ))
