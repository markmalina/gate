"""F5. Identity moves within the same SQLAlchemy registry and migration chain."""

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from app import models
from app.models import domain, identity
from app.models.base import Base
from app.personal_telegram.command_store import PersonalRuntimeBase
from sqlalchemy import inspect
from sqlalchemy.orm import configure_mappers


def test_identity_models_keep_single_class_and_registration_order():
    configure_mappers()
    assert Base is domain.Base is models.Base
    assert Base.metadata is not PersonalRuntimeBase.metadata
    assert domain.ReplyMode is identity.ReplyMode
    assert list(Base.metadata.tables)[:5] == [
        "bots", "accounts", "projects", "routes", "gate_events"
    ]
    for name in ("Bot", "Account", "Project", "Route"):
        cls = getattr(identity, name)
        assert getattr(domain, name) is getattr(models, name) is cls
        assert cls.__table__ is Base.metadata.tables[cls.__tablename__]
        assert cls.__tablename__ not in PersonalRuntimeBase.metadata.tables
        assert cls.__table__.schema is None


def test_identity_relationships_keep_cross_module_resolution():
    configure_mappers()
    assert inspect(identity.Bot).relationships["conversations"].mapper.class_ is domain.Conversation
    assert inspect(domain.Conversation).relationships["bot"].mapper.class_ is identity.Bot
    assert inspect(identity.Project).relationships["accounts"].mapper.class_ is identity.Account
    assert (
        inspect(identity.Account).relationships["linked_project"].mapper.class_
        is identity.Project
    )
    assert {
        (key.parent.name, key.target_fullname)
        for key in identity.Route.__table__.foreign_keys
    } == {
        ("project_id", "projects.id"), ("account_id", "accounts.id"), ("bot_id", "bots.id"),
    }
    assert {key.target_fullname for key in identity.Account.__table__.foreign_keys} == {
        "projects.id"
    }
    assert identity.Account.__table__.c.reply_mode.default.arg == "manual"


def test_identity_migration_history_remains_single_head():
    root = Path(__file__).resolve().parents[1]
    config = Config(str(root / "alembic.ini"))
    config.set_main_option("script_location", str(root / "alembic"))
    revisions = ScriptDirectory.from_config(config)
    assert len(revisions.get_heads()) == 1
    assert revisions.get_revision("0001_initial_gate_domain").down_revision is None
