"""The Stage 4 send path with Telegram TL fixtures and a disposable journal."""

import asyncio
import base64
import json
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from app.api import mcp_routes
from app.api import personal_product_mcp as product
from app.api.deps import get_db_session
from app.api.routes import get_telegram_client
from app.core.config import Settings, get_settings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram import product_bridge
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import CommandPayloadCipher, RuntimeOperationRow
from app.personal_telegram.dialog_catalog import BY_LABEL, CONTROL_GROUP_TITLE, SAVED_LABEL
from app.personal_telegram.ru_text_bridge import RuTextBridge
from app.personal_telegram.ru_text_contract import (
    FORWARD_PREPARE,
    TEXT_EXECUTE,
    TEXT_PATH,
    TEXT_PREPARE,
    TEXT_RESULT,
    TextExecute,
    TextPrepare,
    TextResult,
)
from app.personal_telegram.ru_text_journal import RuTextJournal
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_operations import DialogJournalScope, RxOperations, RxTokens
from fastapi import FastAPI
from pydantic import SecretStr
from telethon import utils
from telethon.errors import ChatWriteForbiddenError, FloodWaitError, SlowModeWaitError
from telethon.tl import functions, types

from test_personal_by_dialog import journal as journal_fixture
from test_personal_command_grants_postgres import pg_grants as pg_grants_fixture
from test_personal_ru_history import BOT, BY, GROUP, NOW, OWNER, FakeTelegram, message, read, target

journal = journal_fixture  # pytest fixture registration
pg_grants = pg_grants_fixture


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Telegram(FakeTelegram):
    def __init__(self):
        super().__init__(
            message(11, types.PeerUser(BY), sender=types.PeerUser(BY)),
            message(12, types.PeerChat(GROUP), sender=types.PeerUser(BY)),
        )
        self.sent = []
        self.entered = asyncio.Event()
        self.proceed = asyncio.Event()
        self.proceed.set()
        self.failure = None
        self.readback_lost = False
        self.lose_receipt = False

    async def get_entity(self, peer):
        self.calls.append(("entity", peer))
        return types.User(peer.user_id, bot=peer.user_id == BOT)

    async def __call__(self, request):
        if isinstance(request, functions.messages.GetChatsRequest):
            return types.messages.Chats([
                types.Chat(GROUP, CONTROL_GROUP_TITLE, types.ChatPhotoEmpty(), 2, NOW, 1),
            ])
        if not isinstance(request, functions.messages.SendMessageRequest):
            return await super().__call__(request)
        self.sent.append(request)
        self.entered.set()
        await self.proceed.wait()
        if self.failure is not None:
            raise self.failure(request)
        peer = utils.get_peer(self.peer_id(request.peer))
        number = 100 + len(self.sent)
        reply = None
        if request.reply_to:
            reply = types.MessageReplyHeader(reply_to_msg_id=request.reply_to.reply_to_msg_id)
        self.rows.append(message(
            number, peer, text=request.message, out=True, reply_to=reply, entities=request.entities,
        ))
        if self.lose_receipt:
            return types.Updates(
                [types.UpdateMessageID(number, request.random_id + 1)], [], [], NOW, 1
            )
        return types.UpdateShortSentMessage(number, 1, 1, NOW)

    async def get_messages(self, peer, *, ids):
        if self.readback_lost and ids >= 100:
            raise TimeoutError
        return await super().get_messages(peer, ids=ids)

    async def run(self, action):
        return await action(TelegramRuText(self, owner_id=OWNER, by_id=BY, group_id=-GROUP))


def bridge(store, telegram):
    return RuTextBridge(
        RuTextJournal(store, RxTokens(b"a" * 32, OWNER, "owner"), b"stable", "owner"),
        RxTokens(b"k" * 32, OWNER, "owner"),
        telegram.run,
        rx_id=BOT,
    )


def prepare(key, peer=None, kind="person", label=BY_LABEL, **extra):
    destination = types.PeerUser(BY) if peer is None else peer
    return TextPrepare(
        request_key=key,
        peer_ref=target(destination, kind, label),
        text=extra.pop("text", "Синтетический текст RU"),
        **extra,
    )


@pytest.mark.anyio
async def test_owner_approval_cannot_be_relayed_even_with_an_old_ticket():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from app.personal_telegram.command_scope import CommandRuntimeError
    from app.personal_telegram.ru_text_telegram import TelegramRuText

    command = "/gate_test " + "a" * 64
    with pytest.raises(ValueError, match="private message"):
        prepare("synthetic", text=command)
    with pytest.raises(ValueError, match="private message"):
        prepare("synthetic", text=f"**{command}**", text_format="markdown")
    accepted = prepare("example", text="Use /gate_test only in private")
    assert accepted.rendered[0] == "Use /gate_test only in private"
    sender = SimpleNamespace(client=AsyncMock())
    with pytest.raises(CommandRuntimeError, match="ru_text_write_forbidden"):
        await TelegramRuText.send(sender, None, SimpleNamespace(text=command), None, 100)
    sender.client.assert_not_awaited()


@pytest.mark.anyio
async def test_reply_uses_same_history_reference_and_one_receipt(journal):
    tg = Telegram()
    ru = bridge(journal.store, tg)
    group = types.PeerChat(GROUP)
    source = (await read(tg, peer_ref=target(group, "group", CONTROL_GROUP_TITLE))).items[0]
    draft = await ru.call(
        prepare(
            "same-intent",
            group,
            "group",
            CONTROL_GROUP_TITLE,
            reply_to=source.message_ref,
        )
    )
    repeated = await ru.call(
        prepare(
            "same-intent",
            group,
            "group",
            CONTROL_GROUP_TITLE,
            reply_to=source.message_ref,
        )
    )
    assert draft["operation_id"] == repeated["operation_id"]
    assert (draft["account"], draft["label"], draft["reply_to"]) == ("RU", CONTROL_GROUP_TITLE, 12)

    calls = len(tg.calls)
    with pytest.raises(CommandRuntimeError, match="ru_text_reply_peer_mismatch"):
        await ru.call(prepare("wrong-chat", reply_to=source.message_ref))
    with pytest.raises(CommandRuntimeError, match="request_key_payload_conflict"):
        await ru.call(prepare("same-intent"))
    assert len(tg.calls) == calls

    receipt = await ru.call(TextExecute(approval=draft["approval"]))
    assert receipt["state"] == "succeeded"
    assert receipt["telegram_message_ids"] == [101]
    assert receipt["telegram_sent_at"] == NOW.isoformat()
    assert receipt["reply_to"] == 12
    assert tg.sent[0].peer == types.InputPeerChat(GROUP)
    assert tg.sent[0].reply_to.reply_to_msg_id == 12
    assert tg.sent[0].message == draft["text"]
    assert await ru.call(TextExecute(approval=repeated["approval"])) == receipt
    restarted = bridge(journal.store, tg)
    assert await restarted.call(TextResult(operation_id=draft["operation_id"])) == receipt
    assert len(tg.sent) == 1


@pytest.mark.anyio
async def test_changed_control_group_membership_blocks_prepared_draft(journal):
    tg = Telegram()
    ru = bridge(journal.store, tg)
    draft = await ru.call(
        prepare(
            "membership",
            types.PeerChat(GROUP),
            "group",
            CONTROL_GROUP_TITLE,
        )
    )
    tg.only_owners = False
    receipt = await ru.call(TextExecute(approval=draft["approval"]))
    assert receipt["state"] == "rejected"
    assert receipt["error"] == "group_membership_changed" and not tg.sent


@pytest.mark.anyio
async def test_selected_bot_is_verified_and_only_the_exact_peer_is_sent_to(journal):
    tg = Telegram()
    ru = bridge(journal.store, tg)
    bot = types.PeerUser(BOT)
    with pytest.raises(CommandRuntimeError, match="ru_text_peer_unavailable"):
        await ru.call(prepare("wrong-kind", bot, "person", None))
    prepared = await ru.call(prepare("bot", bot, "bot", None))
    receipt = await ru.call(TextExecute(approval=prepared["approval"]))
    assert receipt["peer_kind"] == "bot" and receipt["telegram_message_ids"] == [101]
    assert len(tg.sent) == 1 and tg.sent[0].peer.user_id == BOT


@pytest.mark.anyio
async def test_postgres_concurrent_execute_and_release_do_not_duplicate(pg_grants):
    from app.personal_telegram.command_store import SqlCommandStore

    store = SqlCommandStore(
        pg_grants.sessions,
        scope=pg_grants.scope,
        payload_cipher=CommandPayloadCipher(pg_grants.key),
    )
    tg = Telegram()
    ru = bridge(store, tg)
    draft = await ru.call(prepare("parallel"))
    call = TextExecute(approval=draft["approval"])

    # The normal runtime shares this lease with every other RU tool.
    token = await store.acquire_owner(now=utc_now(), ttl=timedelta(seconds=30))

    async def run(action):
        try:
            return await tg.run(action)
        finally:
            await store.release_disconnected_owner(token)

    ru.with_telegram = run
    tg.proceed.clear()
    running = asyncio.create_task(ru.call(call))
    try:
        await asyncio.wait_for(tg.entered.wait(), timeout=5)
        replay = await asyncio.wait_for(ru.call(call), timeout=5)
        assert replay["operation_id"] == draft["operation_id"] and replay["state"] == "running"
        assert (await ru.call(TextResult(operation_id=draft["operation_id"])))["state"] == "running"
    finally:
        tg.proceed.set()
        receipt = await running
    assert receipt["state"] == "succeeded" and len(tg.sent) == 1
    ru.with_telegram = tg.run
    second_intent = await ru.call(prepare("distinct-intent"))
    assert second_intent["operation_id"] != draft["operation_id"]
    rate = await ru.call(TextExecute(approval=second_intent["approval"]))
    assert rate["error"] == "ru_text_rate_limited" and "retry_at" in rate
    assert len(tg.sent) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["transport", "readback", "mapping", "telegram_denied"])
async def test_unknown_and_rejected_outcomes_have_no_automatic_resend(journal, failure):
    tg = Telegram()
    ru = bridge(journal.store, tg)
    draft = await ru.call(prepare("ambiguous"))
    if failure == "transport":
        tg.failure = lambda _: TimeoutError()
    elif failure == "readback":
        tg.readback_lost = True
    elif failure == "mapping":
        tg.lose_receipt = True
    else:
        tg.failure = ChatWriteForbiddenError
    execute = TextExecute(approval=draft["approval"])
    result = await ru.call(execute)
    rejected = failure == "telegram_denied"
    assert result["state"] == ("rejected" if rejected else "unknown")
    assert result["error"] == (
        "ru_text_write_forbidden" if rejected else "ru_text_delivery_unknown"
    )
    assert result["telegram_message_ids"] == []
    assert await ru.call(execute) == result
    assert await ru.call(TextResult(operation_id=draft["operation_id"])) == result
    another = await ru.call(prepare("another"))
    if not rejected:
        with pytest.raises(CommandRuntimeError, match="ru_text_reconciliation_required"):
            await ru.call(TextExecute(approval=another["approval"]))
    assert len(tg.sent) == 1
    tg.readback_lost = False
    recovered = await ru.call(TextResult(operation_id=draft["operation_id"], reconcile=True))
    if failure == "readback":
        assert recovered["state"] == "succeeded" and recovered["telegram_message_ids"] == [101]
    else:
        assert recovered == result
    assert len(tg.sent) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", ["rx_quiz", "group_album"])
async def test_unknown_on_old_capabilities_survives_new_route(journal, scenario):
    from uuid import uuid4

    tg = Telegram()
    ru = bridge(journal.store, tg)
    if scenario == "rx_quiz":
        legacy = RxOperations(journal.store, journal.tokens, b"x", "legacy")
        old = ("ru_to_rx", "quiz")
        request = prepare("guarded", types.PeerUser(BOT), "bot", None)
    else:
        legacy = RxOperations(
            journal.store,
            journal.tokens,
            b"x",
            "legacy",
            DialogJournalScope("owner_dialog_media", f"chat:-{GROUP}", "media_", {"album": 2}),
        )
        old = ("album", "album")
        request = prepare("guarded", types.PeerChat(GROUP), "group", CONTROL_GROUP_TITLE)
    operation = uuid4()
    await legacy.reserve(operation, "f" * 64, old[0], 1, old[1])
    original = await legacy.finish(operation, state="unknown", code="legacy_delivery_unknown")
    prepared = await ru.call(request)
    with pytest.raises(CommandRuntimeError, match="ru_text_reconciliation_required"):
        await ru.call(TextExecute(approval=prepared["approval"]))
    assert await legacy.get(operation) == original
    assert not tg.sent
    other = await ru.call(prepare("different"))
    assert (await ru.call(TextExecute(approval=other["approval"])))["state"] == "succeeded"


@pytest.mark.anyio
@pytest.mark.parametrize("wait", [FloodWaitError, SlowModeWaitError])
async def test_rate_pause_survives_restart_and_has_correct_scope(journal, wait):
    tg = Telegram()
    ru = bridge(journal.store, tg)
    draft = await ru.call(prepare("wait"))
    tg.failure = lambda request: wait(request, capture=30)
    receipt = await ru.call(TextExecute(approval=draft["approval"]))
    assert receipt["state"] == "rejected" and receipt["retry_at"]
    assert receipt["error"] == (
        "ru_text_flood_wait" if wait is FloodWaitError else "ru_text_slow_mode"
    )
    ru = bridge(journal.store, tg)
    same = await ru.call(prepare("next"))
    assert (await ru.call(TextExecute(approval=same["approval"])))[
        "error"
    ] == "ru_text_rate_limited"
    tg.failure = None
    saved = await ru.call(prepare("other", types.PeerUser(OWNER), "saved", SAVED_LABEL))
    other = await ru.call(TextExecute(approval=saved["approval"]))
    if wait is FloodWaitError:
        assert other["error"] == "ru_text_rate_limited" and len(tg.sent) == 1
    else:
        assert other["state"] == "succeeded" and len(tg.sent) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("armed", [False, True])
async def test_expired_dispatch_after_restart_is_fenced_by_attempt_checkpoint(journal, armed):
    from uuid import UUID

    tg = Telegram()
    ru = bridge(journal.store, tg)
    draft = await ru.call(prepare("interrupted"))
    operation = UUID(hex=draft["operation_id"].removeprefix("ru_text_"))
    row = await ru.journal.lookup(operation)
    await ru.journal.claim(operation, row.fingerprint, ru.rx_key)
    if armed:
        await ru.journal.arm(operation, ru.journal.random_ids(operation, 1)[0])
    async with journal.store.sessions.begin() as db:
        row = await db.get(RuntimeOperationRow, operation)
        row.available_at = utc_now() - timedelta(seconds=1)
    ru = bridge(journal.store, tg)
    receipt = await ru.call(TextResult(operation_id=draft["operation_id"]))
    assert receipt["state"] == ("unknown" if armed else "rejected")
    assert await ru.call(TextExecute(approval=draft["approval"])) == receipt
    assert not tg.sent


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["text", "forward", "documents", "video"])
@pytest.mark.parametrize(
    "response_mode", ["normal", "lost", "malformed", "invalid", "http_error", "worker_error"],
)
async def test_public_mcp_reads_same_operation_after_ru_response_loss(
    journal, monkeypatch, kind, response_mode,
):
    execute_name, result_name = TEXT_EXECUTE, TEXT_RESULT
    execute_files = {}
    if kind == "forward":
        from test_personal_ru_forward import ForwardTelegram, draft_for

        telegram = ForwardTelegram()
        query = await draft_for(telegram, [13], key="wire")
        prepare_name = FORWARD_PREPARE
        send_calls = telegram.sent
    elif kind in {"documents", "video"}:
        from app.personal_telegram import ru_document_bridge
        from app.personal_telegram.ru_text_contract import (
            DOCUMENT_EXECUTE,
            DOCUMENT_PREPARE,
            DOCUMENT_RESULT,
            VIDEO_EXECUTE,
            VIDEO_PREPARE,
            VIDEO_RESULT,
            VideoPrepare,
        )
        from app.personal_telegram.rx_contract import WorkFile
        from app.personal_telegram.rx_telegram import Upload

        from test_personal_ru_documents import DocumentTelegram
        from test_personal_ru_documents import prepare as prepare_documents

        video = kind == "video"
        telegram = DocumentTelegram(BY if video else BOT)
        name, mime = ("test.mp4", "video/mp4") if video else ("test.pdf", "application/pdf")
        work_file = WorkFile(
            download_url="https://files.oaiusercontent.com/test?fixture=1",
            file_id="file_test", file_name=name, mime_type=mime,
        )
        execute_upload = work_file.model_copy(update={
            "file_id": "file_execute_upload",
            "download_url": "https://files.oaiusercontent.com/test?fixture=2",
        })
        execute_files = {"files": [execute_upload.model_dump()]}
        if video:
            query = VideoPrepare(
                request_key="one-video", peer_ref=target(types.PeerUser(BY), "person"),
                files=[work_file], caption="Проверка",
            )
            prepare_name, execute_name, result_name = VIDEO_PREPARE, VIDEO_EXECUTE, VIDEO_RESULT
        else:
            query = prepare_documents([work_file])
            prepare_name, execute_name, result_name = (
                DOCUMENT_PREPARE, DOCUMENT_EXECUTE, DOCUMENT_RESULT,
            )
        send_calls = telegram.sends

        async def load_files(*_):
            return [Upload(name, mime, "fixture", b"fixture")]

        async def probe(_):
            return {"duration": 1.0, "width": 48, "height": 84, "has_audio": False,
                    "supports_streaming": True}

        monkeypatch.setattr(ru_document_bridge, "load_work_files", load_files)
        monkeypatch.setattr(ru_document_bridge, "probe_mp4", probe)
    else:
        telegram = Telegram()
        query = prepare(
            "wire", types.PeerChat(GROUP), "group", CONTROL_GROUP_TITLE, text_format="rich_text",
            text=None, rich_text=[{"type": "heading", "runs": [{"text": "Пример 🚀"}]}],
        )
        prepare_name = TEXT_PREPARE
        send_calls = telegram.sent
    settings = Settings(
        GATE_ENV="production",
        GATE_MCP_ENABLED=True,
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("q" * 43),
        MCP_AUTH_MODE="oauth",
        MCP_AUTHORIZATION_SERVER="https://oauth.example",
        MCP_OAUTH_JWKS_URL="https://oauth.example/jwks.json",
    )
    names = {entry["name"]: entry for entry in product.product_tools(settings)}
    assert names[execute_name]["annotations"]["openWorldHint"]
    assert set(names) >= {TEXT_PREPARE, TEXT_EXECUTE, TEXT_RESULT, FORWARD_PREPARE}
    assert result_name in names[execute_name]["description"]

    async def authorize(**kwargs):
        assert kwargs["authorization"] == "Bearer fixture"
        assert kwargs["required_scope"] == product.PRODUCT_OWNER_SCOPE
        return SimpleNamespace(access_scope=SimpleNamespace(
            workspace_id="mark-personal", account_ids=[TELEGRAM_MARK_RU_ACCOUNT_ID],
        ))

    async def check_binding():
        return None

    async def run(action, **kwargs):
        return await telegram.run(action)

    async def read_once(request, tokens, **kwargs):
        from app.personal_telegram.ru_history import read_ru_history

        return await read_ru_history(telegram, request, tokens, owner_id=OWNER, **kwargs)

    class StoreProxy:
        def __getattr__(self, name):
            return getattr(journal.store, name)

        def _principal(self, *_):
            return "owner"

    state_journal = SimpleNamespace(
        for_client=lambda _: None,
        store=StoreProxy(),
        check_binding=check_binding,
        _read_worker=lambda *_: SimpleNamespace(ru_text_once=run, read_ru_history_once=read_once),
    )
    config = SimpleNamespace(
        bridge_token=SecretStr("q" * 43),
        ru_text_enabled=True, ru_history_enabled=True,
        oauth_settings=lambda: None,
        oauth_owner_subject=None,
        expected_provider_owner=OWNER,
        by_peer_id=BY,
        rx_bot_id=BOT,
        rx_file_hosts=(),
        group_peer_id=-GROUP,
        key=lambda purpose: base64.urlsafe_b64encode(
            b"k" * 32 if purpose == "dialog-catalog" else b"a" * 32,
        ),
    )
    monkeypatch.setattr(product_bridge, "authenticate_mcp_oauth", authorize)
    monkeypatch.setattr(product, "authenticate_mcp_oauth", authorize)
    ru_app = FastAPI()
    ru_app.include_router(product_bridge.router)
    ru_app.state.personal_product = product_bridge.ProductRuntime(
        state_journal, config, asyncio.Event(), {}
    )
    args = query.model_dump(exclude_none=True)
    http_client = httpx.AsyncClient
    ru_transport = httpx.ASGITransport(app=ru_app)
    async with http_client(transport=ru_transport, base_url="https://ru") as client:
        denied = await client.post(TEXT_PATH, json={"tool": prepare_name, "arguments": args})
        assert denied.status_code == 403

    calls = []
    accepted = []

    async def simulate_ru(request):
        command = json.loads(request.content)
        calls.append(command["tool"])
        response = await ru_transport.handle_async_request(request)
        await response.aread()
        if command["tool"] == execute_name and response.json().get("state") == "succeeded":
            accepted.append(response.json())
            if response_mode == "lost":
                raise httpx.ReadTimeout("response lost after durable write", request=request)
            if response_mode == "malformed":
                return httpx.Response(200, content=b"{", request=request)
            if response_mode == "invalid":
                return httpx.Response(200, json={
                    "operation_id": accepted[0]["operation_id"], "state": "succeeded",
                }, request=request)
            if response_mode == "http_error":
                return httpx.Response(502, request=request)
            if response_mode == "worker_error":
                return httpx.Response(200, json={"error": "rx_worker_unavailable"}, request=request)
        if (
            command["tool"] == result_name and response_mode == "lost"
            and calls.count(result_name) == 1
        ):
            raise httpx.RemoteProtocolError("receipt lookup interrupted", request=request)
        return response

    monkeypatch.setattr(product.httpx, "AsyncClient", lambda **kwargs: http_client(
        transport=httpx.MockTransport(simulate_ru), **kwargs,
    ))
    app = FastAPI()
    app.include_router(mcp_routes.router)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db_session] = lambda: None
    app.dependency_overrides[get_telegram_client] = lambda: None
    async with http_client(
        transport=httpx.ASGITransport(app=app), base_url="https://gate",
    ) as client:
        async def call(tool, arguments):
            response = await client.post("/mcp", headers={"Authorization": "Bearer fixture"}, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": tool, "arguments": arguments},
            })
            assert response.status_code == 200
            return response.json()["result"]

        denied = await call(execute_name, {"approval": "short", **execute_files})
        assert denied["isError"] and denied["structuredContent"]["sent"] is False
        assert not calls
        denied = await call(execute_name, {"approval": "x" * 64, **execute_files})
        assert denied["isError"] and denied["structuredContent"]["sent"] is False
        assert denied["structuredContent"]["error"] == "ru_text_approval_invalid"
        assert not send_calls and not accepted
        calls.clear()

        if kind == "text":
            bad = await call(prepare_name, {
                "request_key": "bad", "peer_ref": args["peer_ref"], "text_format": "rich_text",
                "rich_text": [{"type": "table", "runs": [{"text": "private text"}]}],
            })
            assert bad["isError"] and bad["structuredContent"]["sent"] is False
            assert "rich_text.0.type" in bad["content"][0]["text"]
            assert "private text" not in str(bad) and not calls
        draft = (await call(prepare_name, args))["structuredContent"]
        if kind == "text":
            assert draft["text"] == "Пример 🚀" and draft["entities"][0]["type"] == "bold"
        operation = {"operation_id": draft["operation_id"]}
        result = await call(execute_name, {"approval": draft["approval"], **execute_files})
        assert not result["isError"]
        if response_mode == "normal":
            assert result["structuredContent"] == accepted[0]
        else:
            assert "Исход уточняется" in result["content"][0]["text"]
            assert result["structuredContent"] == {
                "state": "unknown", "error": "ru_receipt_unconfirmed", "result_tool": result_name,
                "result_arguments": {},
            }
        if response_mode == "lost":
            pending = await call(result_name, operation)
            assert pending["structuredContent"] == {
                **result["structuredContent"], "result_arguments": operation,
            }
        stored = await asyncio.gather(call(result_name, operation), call(result_name, operation))
        if kind == "text":
            from app.personal_telegram.ru_history import HISTORY_TOOL

            exact = await call(HISTORY_TOOL, {
                "message_ref": accepted[0]["message_ref"], "owner_view": True,
            })
            item, = exact["structuredContent"]["items"]
            assert item["text"] == draft["text"]
            assert item["entities"][0]["type"] == "bold"
    assert len(accepted) == 1 and accepted[0]["state"] == "succeeded"
    assert all(receipt["structuredContent"] == accepted[0] for receipt in stored)
    assert calls.count(prepare_name) == calls.count(execute_name) == 1
    if kind == "forward":
        assert accepted[0]["action"] == "forward" and len(telegram.forwards) == 1
        assert not send_calls
    else:
        assert len(send_calls) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("wait", [FloodWaitError, SlowModeWaitError])
async def test_reconcile_persists_telegram_pause(journal, wait, monkeypatch):
    tg = Telegram()
    ru = bridge(journal.store, tg)
    draft = await ru.call(prepare("reconcile-wait"))
    tg.readback_lost = True
    assert (await ru.call(TextExecute(approval=draft["approval"])))["state"] == "unknown"
    calls = []

    async def limited(*args, **kwargs):
        calls.append(1)
        raise wait(None, capture=30)

    monkeypatch.setattr(tg, "get_messages", limited)
    query = TextResult(operation_id=draft["operation_id"], reconcile=True)
    first = await ru.call(query)
    assert await bridge(journal.store, tg).call(query) == first
    assert len(calls) == len(tg.sent) == 1
    assert first["state"] == "unknown" and first["retry_at"]


@pytest.mark.anyio
async def test_exact_readback_cannot_cross_topics(monkeypatch):
    from app.personal_telegram import ru_text_telegram
    from app.personal_telegram.ru_text_telegram import TextDraft

    peer = types.PeerChannel(90)
    destination = SimpleNamespace(entry=SimpleNamespace(kind="supergroup"), peer_id=-1000000000090)
    draft = TextDraft(destination, "test", 11, None)
    row = message(
        50, peer, out=True, text="test",
        reply_to=types.MessageReplyHeader(
            forum_topic=True, reply_to_msg_id=11, reply_to_top_id=10,
        ),
    )

    async def exact(client, dialog, identifier):
        assert identifier == 50
        return row

    monkeypatch.setattr(ru_text_telegram, "exact_message", exact)
    api = TelegramRuText(Telegram(), owner_id=OWNER, by_id=BY, group_id=-GROUP)
    assert await api.verify(None, draft, 10, 50) == NOW
    with pytest.raises(CommandRuntimeError, match="ru_text_delivery_unknown"):
        await api.verify(None, draft, 12, 50)
