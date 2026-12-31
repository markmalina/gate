"""Keep the F6 map current without loading any deployment settings."""

import pytest
from scripts.gate_config_inventory import ROOT, inventory


def test_config_inventory_is_current():
    path = ROOT / "docs/operations/CONFIG-INVENTORY.md"
    if path.read_text(encoding="utf-8") != inventory():
        pytest.fail("Refresh the configuration map with python scripts/gate_config_inventory.py")


def test_config_inventory_does_not_expose_sensitive_alias_defaults(tmp_path):
    core = tmp_path / "app" / "core"
    core.mkdir(parents=True)
    (core / "config.py").write_text(
        "class Settings:\n"
        "    limit: int = Field(default=321123, validation_alias='SYNTHETIC_OWNER_ID')\n"
        "    visible: int = Field(default=42, validation_alias='PUBLIC_LIMIT')\n"
    )
    (tmp_path / "railway.toml").write_text(
        "[deploy]\nstartCommand='export PUBLIC_LIMIT=999999'\n"
        "[environments.staging.deploy]\nstartCommand='export SYNTHETIC_OWNER_ID=888888'\n"
    )
    (tmp_path / ".env").write_text("PUBLIC_LIMIT=777777\n")
    (tmp_path / "app" / "consumer.py").write_text("result = settings.limit\n")
    result = inventory(tmp_path)
    assert "SYNTHETIC_OWNER_ID | скрыто | env, staging | consumer.py | чувствительное" in result
    assert "PUBLIC_LIMIT | 42 | env, production" in result
    for private in ("321123", "999999", "888888", "777777"):
        assert private not in result
