"""Private Business commands can inspect evidence, never grant Telegram rights."""

from dataclasses import replace
from uuid import uuid4

import pytest
from app.api.scoped_admin import TelegramAdminContext
from app.api.sprint14b_routes import (
    BusinessAssignmentCommand,
    _confirm_business_connection,
    _format_status_with_business_connections,
    _load_business_connection_statuses,
)
from app.application.acceptance_plan import AdmissionDenied, executor
from app.core.config import Settings
from app.models.domain import (
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    Account,
    TelegramBusinessConnection,
)
from sqlalchemy import select

from test_acceptance_path import OWNER
from test_reply_sends_postgres import _postgres_sessions


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_revalidation_of_approved_executor_rejects_larger_grants() -> None:
    scope = OWNER.access_scope
    proof = bytes(range(32))
    assert executor(OWNER, proof)
    for field in ("account_ids", "project_ids"):
        wider = replace(scope, **{field: getattr(scope, field) | {uuid4()}})
        with pytest.raises(AdmissionDenied):
            executor(replace(OWNER, access_scope=wider), proof)


@pytest.mark.anyio
async def test_two_accounts_status_and_confirmation_do_not_mutate_grants() -> None:
    ru_id, by_id = TELEGRAM_MARK_RU_ACCOUNT_ID, TELEGRAM_MARK_BY_ACCOUNT_ID
    ru = TelegramAdminContext(True, account_id=ru_id, account_alias="telegram_mark_ru")
    by = TelegramAdminContext(True, account_id=by_id, account_alias="telegram_mark_by")
    admin = TelegramAdminContext(True, is_super_admin=True)
    async with _postgres_sessions() as sessions, sessions() as session:
        bindings = []
        for account, alias, identity in ((ru_id, "ru", 10101), (by_id, "by", 20202)):
            session.add(
                Account(
                    id=account,
                    owner="mark-personal",
                    alias=f"telegram_mark_{alias}",
                    country_code=alias.upper(),
                    telegram_user_id=identity,
                    account_type="telegram_personal",
                )
            )
            await session.flush()
            conn = TelegramBusinessConnection(
                account_id=account,
                business_connection_id=f"synthetic-{alias}",
                user_chat_id=identity,
                telegram_user_id=identity,
                rights={"can_reply": True},
                is_enabled=True,
            )
            session.add(conn)
            bindings.append(conn)
        await session.commit()

        async def confirm(actor, alias, ref, workspace="mark-personal"):
            return await _confirm_business_connection(
                command=BusinessAssignmentCommand(f"telegram_mark_{alias}", ref),
                context=actor,
                workspace=workspace,
                session=session,
            )

        async def status(actor):
            return await _load_business_connection_statuses(
                session=session,
                settings=Settings(_env_file=None),
                context=actor,
            )

        for actor, alias in ((ru, "ru"), (by, "by")):
            rows = await status(actor)
            assert [r["business_connection_id"] for r in rows] == [f"synthetic-{alias}"]
            report = _format_status_with_business_connections(
                status_payload={},
                business_connections=rows,
                admin_context=actor,
                scoped_unanswered=0,
            )
            assert report.count("synthetic-") == 1
            assert "Messages:" not in report
            for _ in range(2):
                assert await confirm(actor, alias, f"synthetic-{alias}")
        assert len(await status(admin)) == 2
        for actor in (TelegramAdminContext(False), TelegramAdminContext(True)):
            assert await status(actor) == []
            assert not await confirm(actor, "ru", "synthetic-ru")
        assert not await confirm(ru, "by", "synthetic-by")
        assert not await confirm(by, "ru", "synthetic-ru")
        assert not await confirm(admin, "ru", "synthetic-by")
        assert not await confirm(admin, "by", "synthetic-ru")
        assert not await confirm(admin, "by", "unknown")
        assert not await confirm(admin, "ru", "synthetic-ru", "other")
        assert not session.dirty and not session.new and not session.deleted
        connection = bindings[1]
        for field, value in (
            ("rights", {"can_reply": False}),
            ("rights", {"can_reply": "true"}),
            ("rights", {}),
            ("is_enabled", False),
            ("telegram_user_id", 10101),
            ("user_chat_id", 10101),
            ("telegram_user_id", None),
        ):
            previous = getattr(connection, field)
            setattr(connection, field, value)
            await session.flush()
            assert not await confirm(admin, "by", "synthetic-by")
            assert not session.dirty
            await session.refresh(connection)
            assert getattr(connection, field) == value
            setattr(connection, field, previous)
            await session.flush()
        await session.commit()
        state = (
            await session.execute(
                select(
                    TelegramBusinessConnection.account_id,
                    TelegramBusinessConnection.business_connection_id,
                    TelegramBusinessConnection.rights,
                    TelegramBusinessConnection.is_enabled,
                )
            )
        ).all()
        assert {k: (v, r, enabled) for k, v, r, enabled in state} == {
            ru_id: ("synthetic-ru", {"can_reply": True}, True),
            by_id: ("synthetic-by", {"can_reply": True}, True),
        }
