"""The owner-approved cap changes only the exact Gate voice entitlement."""

import importlib.util
from pathlib import Path
from types import SimpleNamespace

MIGRATION = (
    Path(__file__).resolve().parents[1]
    / "alembic/versions/0110_gate_voice_three_dollar_cap.py"
)


def test_migration_targets_only_owner_gate_voice_scope_and_is_reversible():
    _check_scope(MIGRATION, 1000000, 3000000)
    _check_scope(MIGRATION.with_name("0131_gate_voice_cap.py"), 3000000, 8000000)


def _check_scope(path, before, after):
    spec = importlib.util.spec_from_file_location("gate_voice_cap", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    statements = []
    module.op = SimpleNamespace(get_bind=lambda: SimpleNamespace(
        execute=lambda statement: statements.append(str(statement)), scalar=lambda _: 0
    ), create_table=lambda *a: None, drop_table=lambda *a: None)
    module.upgrade()
    module.downgrade()
    assert len(statements) == 2
    for sql in statements:
        assert "w.key = 'mark-personal'" in sql
        assert "w.is_active IS TRUE" in sql
        assert "entitlement_key = 'gate-telegram-voice-v1'" in sql
        assert "scope_kind = 'telegram_connector'" in sql
        assert "scope_ref = 'telegram_business'" in sql
        assert "state = 'active'" in sql
        assert "valid_until IS NULL" in sql
        assert "billing_budget_reservations" not in sql
    assert f"SET hard_limit_microusd = {after}" in statements[0]
    assert f"hard_limit_microusd = {before}" in statements[0]
    assert f"SET hard_limit_microusd = {before}" in statements[1]
    assert f"hard_limit_microusd = {after}" in statements[1]
