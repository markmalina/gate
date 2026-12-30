"""Exact private receipt selectors. No live transports or external accounts."""

from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import jsonschema
import pytest
from app.api import acceptance_entry, mcp_routes
from app.application.owner_reply_readiness import (
    OWNER_REPLY_READINESS_INPUT_SCHEMA,
    OWNER_REPLY_READINESS_OUTPUT_SCHEMA,
    OWNER_REPLY_READINESS_TOOL_NAME,
    OwnerReplyReadinessError,
    build_owner_reply_readiness,
)
from app.models.canonical import CanonicalMessage, Dialog
from app.models.domain import (
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    Account,
    Conversation,
    Message,
    ReplyTask,
    TelegramBusinessConnection,
    TelegramReceipt,
)
from sqlalchemy import insert, update

from test_acceptance_entry import settings
from test_acceptance_path import OWNER
from test_owner_reply_readiness import NOW, RECIPIENT, _database, _seed, _seed_agent
from trial_http_support import application, call

PAIR = replace(OWNER, scopes=OWNER.scopes | {"gate:personal:owner", "gate:status:read"})
SELECTOR = {"account_alias": "RU", "recipient_chat_id": "owner:BY", "provider_message_id": "77"}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_exact_owner_event_requires_processed_receipt(backend):
    jsonschema.validate(SELECTOR, OWNER_REPLY_READINESS_INPUT_SCHEMA)
    async with _database(backend) as session:
        ids = await _seed(session, backend=backend)

        await session.execute(update(Account).values(owner=PAIR.access_scope.workspace_id))
        await session.execute(update(Message).values(telegram_update_id=777))

        async def lookup(actor=PAIR, **kwargs):
            return await build_owner_reply_readiness(
                session=session, principal=actor, now=NOW, **(SELECTOR | kwargs),
            )

        result = await lookup()
        jsonschema.validate(result, OWNER_REPLY_READINESS_OUTPUT_SCHEMA)
        assert result == await lookup(recipient_chat_id=RECIPIENT)
        assert result["task"]["task_id"] == str(ids["task"])
        for invalid in (
            {"provider_message_id": None}, {"provider_message_id": "0"},
            {"provider_message_id": "999"}, {"recipient_chat_id": "owner:RU"},
            {"recipient_chat_id": "owner:by"}, {"account_alias": "BY"},
            {"account_alias": "BY", "recipient_chat_id": "owner:RU"},
        ):
            with pytest.raises(OwnerReplyReadinessError):
                await lookup(**invalid)
        for scope in (
            replace(PAIR.access_scope, project_ids_restricted=False),
            replace(PAIR.access_scope, account_ids_restricted=False),
            replace(PAIR.access_scope, project_ids=PAIR.access_scope.project_ids | {uuid4()}),
            replace(PAIR.access_scope, account_ids=PAIR.access_scope.account_ids | {uuid4()}),
        ):
            with pytest.raises(OwnerReplyReadinessError):
                await lookup(replace(PAIR, access_scope=scope))
        with pytest.raises(OwnerReplyReadinessError):
            await lookup(replace(PAIR, auth_method="temporary_bearer"))
        for patch, restore in (
            ({"bot_key": "telegram_alpha_group"}, {"bot_key": "telegram_business"}),
            ({"update_id": 778}, {"update_id": 777}),
            ({"processed_at": None}, {"processed_at": NOW}),
        ):
            await session.execute(update(TelegramReceipt).values(**patch))
            with pytest.raises(OwnerReplyReadinessError):
                await lookup()
            await session.execute(update(TelegramReceipt).values(**restore))
        conn = update(TelegramBusinessConnection).where(
            TelegramBusinessConnection.account_id == TELEGRAM_MARK_BY_ACCOUNT_ID,
        )
        await session.execute(conn.values(user_chat_id=None))
        with pytest.raises(OwnerReplyReadinessError):
            await lookup()
        await session.execute(conn.values(user_chat_id=int(RECIPIENT)))
        await session.execute(update(Account).values(owner="other"))
        with pytest.raises(OwnerReplyReadinessError):
            await lookup()
        await session.execute(update(Account).values(owner=PAIR.access_scope.workspace_id))
        assert await lookup() == result
        reverse = uuid4()
        await session.execute(insert(Dialog).values(
            id=reverse, workspace_id=ids["workspace"], connector_id=ids["connector"],
            provider_dialog_id="10101", dialog_kind="private",
        ))
        await _seed_agent(session, {**ids, "dialog": reverse})
        assert (await lookup())["seed_observation"]["state"] == "blocked"
        original = await lookup(recipient_chat_id=RECIPIENT)
        assert original["seed_observation"]["state"] == "unbound"
        await session.execute(
            update(TelegramReceipt).where(TelegramReceipt.id == ids["receipt"])
            .values(status="processing")
        )
        with pytest.raises(OwnerReplyReadinessError):
            await lookup()
        assert (await lookup(recipient_chat_id=RECIPIENT))["task"]["receipt_processed"] is False


@pytest.mark.anyio
@pytest.mark.parametrize("backend", ["sqlite", "postgres"])
async def test_by_requires_business_event_from_ru(backend):
    async with _database(backend) as session:
        await _seed(session, backend=backend)
        await session.execute(update(Account).values(owner=PAIR.access_scope.workspace_id))
        await session.execute(update(Dialog).values(provider_dialog_id="10101"))
        await session.execute(update(CanonicalMessage).values(provider_sender_id="10101"))
        await session.execute(update(ReplyTask).values(account_id=TELEGRAM_MARK_BY_ACCOUNT_ID))
        binding = {
            "account_id": TELEGRAM_MARK_BY_ACCOUNT_ID,
            "chat_id": "10101", "business_connection_id": "synthetic-owner-by-connection",
        }
        await session.execute(update(Conversation).values(**binding))
        await session.execute(update(Message).values(
            **binding, sender_id="10101", telegram_update_id=777,
        ))

        async def lookup():
            return await build_owner_reply_readiness(
                session=session, principal=PAIR, now=NOW, account_alias="BY",
                recipient_chat_id="owner:RU", provider_message_id="77",
            )

        assert (await lookup())["recipient_chat_id"] == "10101"
        await session.execute(update(Message).values(event_type="edited_business_message"))
        with pytest.raises(OwnerReplyReadinessError):
            await lookup()


@pytest.mark.anyio
@pytest.mark.parametrize("profile", ["service", "transcription"])
async def test_pair_selector_checks_signed_owner_before_resolver(monkeypatch, profile):
    config = settings()
    app = application(config, None, None, None, profile)
    signed = AsyncMock(return_value=PAIR)
    reader = AsyncMock(return_value={"ok": True})
    active = AsyncMock(return_value=PAIR)
    monkeypatch.setattr(mcp_routes, "_require_mcp_principal", active)
    monkeypatch.setattr(acceptance_entry, "authenticate_trial", signed)
    monkeypatch.setattr(mcp_routes, "build_owner_reply_readiness", reader)
    for token in (replace(PAIR, subject="other"), OWNER):
        signed.return_value = token
        assert (await call(app, OWNER_REPLY_READINESS_TOOL_NAME, SELECTOR))["isError"]
    signed.side_effect = ValueError("private sentry")
    denied = await call(app, OWNER_REPLY_READINESS_TOOL_NAME, SELECTOR)
    assert denied["isError"] and "private sentry" not in str(denied)
    signed.side_effect = None
    signed.return_value = PAIR
    active.return_value = replace(PAIR, access_scope=replace(
        PAIR.access_scope, project_ids=PAIR.access_scope.project_ids | {uuid4()},
    ))
    assert (await call(app, OWNER_REPLY_READINESS_TOOL_NAME, SELECTOR))["isError"]
    reader.assert_not_awaited()
    active.return_value = PAIR
    result = await call(app, OWNER_REPLY_READINESS_TOOL_NAME, SELECTOR)
    assert not result["isError"]
    reader.assert_awaited_once()
    signed.reset_mock()
    await call(app, OWNER_REPLY_READINESS_TOOL_NAME, SELECTOR | {"recipient_chat_id": RECIPIENT})
    signed.assert_not_awaited()
