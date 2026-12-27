"""New main receipt contracts are shipped before schema changes, including rollback."""

from pathlib import Path

import pytest
from alembic.script import ScriptDirectory
from ops.recovery.storage import MAIN_REVISIONS, MainSchemaIncomplete, require_main_schema

ROOT = Path(__file__).resolve().parents[1]
JOURNAL = {"messages": {}, "telegram_receipts": {}, "reply_tasks": {}, "reply_drafts": {}}
CURRENT = {**JOURNAL, "gate_openai_actions": {}}


def test_current_and_preceding_heads_have_explicit_contracts():
    script = ScriptDirectory(str(ROOT / "alembic"))
    head = script.get_revision(script.get_current_head())
    assert head.revision in MAIN_REVISIONS
    assert head.down_revision in MAIN_REVISIONS


def test_pre_upgrade_and_rollback_contract_keeps_new_unrelated_tables():
    require_main_schema({"migration": ["0130_audio_original"], "tables": JOURNAL})
    require_main_schema({"migration": ["0131_gate_voice_cap"], "tables": CURRENT})
    require_main_schema({"migration": ["0130_audio_original"], "tables": CURRENT})
    require_main_schema({"migration": ["0131_gate_voice_cap"], "tables": {**CURRENT, "extra": {}}})


@pytest.mark.parametrize("versions", [
    [], ["0131_gate_voice_cap", "0130_audio_original"], [None], [""],
    "0131_gate_voice_cap", ["future_unreviewed"], None,
])
def test_unverified_head_cannot_be_approved_by_accident(versions):
    with pytest.raises(MainSchemaIncomplete, match="^main_schema_incomplete$"):
        require_main_schema({"migration": versions, "tables": CURRENT})


@pytest.mark.parametrize("missing", CURRENT)
def test_missing_table_prevents_a_new_main_receipt(missing):
    with pytest.raises(MainSchemaIncomplete):
        require_main_schema({
            "migration": ["0131_gate_voice_cap"],
            "tables": {k: v for k, v in CURRENT.items() if k != missing},
        })
