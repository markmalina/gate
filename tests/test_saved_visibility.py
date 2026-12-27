"""Saved projections and public search summaries, without Telegram or media access."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.api import personal_product_mcp as product
from app.core.config import Settings
from app.core.mcp_security import AccessScope, Principal
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.mtproto import Session
from app.personal_telegram.ru_read_admission import RuReadAdmission
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.saved_messages_history import (
    SavedGet,
    SavedHistoryResult,
    SavedList,
)
from app.personal_telegram.saved_messages_read import (
    SAVED_READ_SCOPE,
    SEARCH_TOOL,
    SavedRead,
    SavedSearch,
    read_saved_messages,
)
from jsonschema import Draft202012Validator
from telethon.tl import functions, types

from test_saved_messages_history import OWNER, SyntheticHistory, document, entry


@pytest.fixture
def anyio_backend():
    return "asyncio"


GUARDS = ("noforwards", "ttl_period", "ttl_seconds")
SECRET = "needle" * 800


def hidden(guard, *, copied=False, text=SECRET):
    media = document(data=b"synthetic") if guard == "ttl_seconds" else None
    row = entry(3, text, media=media, copied=copied)
    if media is not None:
        media.ttl_seconds = 9
    else:
        setattr(row, guard, True if guard == "noforwards" else 9)
    return row


@pytest.mark.anyio
@pytest.mark.parametrize("guard", GUARDS)
@pytest.mark.parametrize("copied", [False, True])
async def test_saved_read_redacts_with_context_and_preserves_ordinary_copy_policy(guard, copied):
    rows = [entry(4, "a" * 5000), hidden(guard, copied=copied), entry(2, "visible", copied=True)]
    invoke = AsyncMock(return_value=SimpleNamespace(messages=rows))
    result = await read_saved_messages(
        invoke, owner_id=OWNER, query=SavedRead(message_id=3, radius=1)
    )
    newer, center, older = result.messages
    assert (newer.text, newer.text_truncated) == ("a" * 512, True)
    assert center.telegram_message_id == 3 and center.text is None and not center.text_truncated
    assert center.kind == ("saved_copy" if copied else "owned")
    assert older.kind == "saved_copy" and older.text is None and not older.text_truncated
    assert invoke.await_count == 1
    history = SyntheticHistory(rows)
    page = await history.read(SavedList(limit=3))
    exact = await history.read(SavedGet(message_id=3))
    assert page.messages[1] == exact.messages[0]
    assert page.messages[1].text is None and not page.messages[1].text_truncated
    assert page.messages[1].attachment is None
    assert page.messages[0].text == "a" * 4096 and page.messages[0].text_truncated
    assert page.messages[2].text == "visible" and page.messages[2].kind == "saved_copy"
    assert not history.downloads


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize("guard", GUARDS)
async def test_shared_saved_list_and_lookup_never_leak_protected_content(account, guard):
    history = SyntheticHistory([hidden(guard), entry(2, "ordinary")])

    async def connect(action):
        return await action(
            TelegramRuText(history.invoke, owner_id=OWNER, by_id=None, group_id=None)
        )

    session = Session(
        account,
        OWNER,
        "test",
        RxTokens(account.encode() * 16, OWNER, account),
        lambda _: b"s" * 32,
        connect,
        RuReadAdmission(),
        (),
    )
    for name, query in (("saved_list", SavedList(limit=2)), ("saved_get", SavedGet(message_id=3))):
        result = await session.run(name, query, None)
        item = result["messages"][0]
        assert item["telegram_message_id"] == 3
        assert item["text"] is None and not item["text_truncated"] and item["attachment"] is None
        if guard == "ttl_seconds":
            assert item["media_status"] == "protected"
    assert len(history.history_requests) == 2 and not history.downloads


@pytest.mark.anyio
@pytest.mark.parametrize("guard", GUARDS)
@pytest.mark.parametrize("with_visible", [False, True])
async def test_search_does_not_expose_protected_hits_or_signal_why_missing(
    monkeypatch, guard, with_visible
):
    settings = Settings(
        _env_file=None,
        GATE_ENV="production",
        GATE_MCP_ENABLED=True,
        MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN="a" * 43,
    )
    actor = Principal(
        "synthetic",
        "oauth2",
        frozenset({SAVED_READ_SCOPE}),
        AccessScope("mark-personal", frozenset({TELEGRAM_MARK_RU_ACCOUNT_ID}), frozenset()),
    )
    monkeypatch.setattr(product, "authenticate_mcp_oauth", AsyncMock(return_value=actor))
    visible = [entry(2, "visible needle")] if with_visible else []
    schema = next(
        item["outputSchema"]
        for item in product.product_tools(settings)
        if item["name"] == SEARCH_TOOL
    )
    observations = []
    for restricted in ([], [hidden(guard)], [hidden(guard, copied=True)]):
        invoke = AsyncMock(return_value=SimpleNamespace(messages=restricted + visible))
        result = await read_saved_messages(
            invoke, owner_id=OWNER, query=SavedSearch(query="needle")
        )
        assert invoke.await_count == 1
        request = invoke.await_args.args[0]
        assert isinstance(request, functions.messages.SearchRequest)
        assert isinstance(request.peer, types.InputPeerSelf) and request.q == "needle"
        assert request.limit == 10
        monkeypatch.setattr(
            product, "_bridge_call", AsyncMock(return_value=result.model_dump(mode="json"))
        )
        envelope = await product.product_call(
            settings, 1, SEARCH_TOOL, {"query": "needle"}, "Bearer synthetic"
        )
        reply = envelope["result"]
        assert not reply["isError"]
        Draft202012Validator(schema).validate(reply["structuredContent"])
        assert [x["telegram_message_id"] for x in reply["structuredContent"]["messages"]] == [
            v.id for v in visible
        ]
        observations.append(reply)
    assert observations[0] == observations[1] == observations[2]
    assert "Полнота поиска не подтверждена" in observations[0]["content"][0]["text"]


def test_older_worker_cannot_relay_text_for_explicitly_protected_media():
    page = SavedHistoryResult.model_validate(
        {
            "messages": [
                {
                    "telegram_message_id": 3,
                    "telegram_saved_at": "2026-01-01T00:00:00Z",
                    "kind": "owned",
                    "text": "needle",
                    "text_truncated": True,
                    "media_status": "protected",
                }
            ],
        }
    )
    item = page.messages[0]
    assert item.text is None and not item.text_truncated
