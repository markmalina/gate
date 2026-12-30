"""B1 / T06. Real MCP and read code, synthetic bridge, Telegram and in-memory ledger.

The boundary measures Gate calls in the test. It makes no claim about provider
bills, production telemetry or the cost of the client running the search.
"""

import asyncio
import json
import socket
from collections import Counter
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from app.api import mtproto_mcp as mcp
from app.api import personal_product_mcp as legacy
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.billing_budget import SqlBillingBudgetService
from app.infrastructure.dropbox_transcription_storage import DropboxTranscriptionStorage
from app.infrastructure.openai_agent_runtime import OpenAIResponsesAgentRuntime
from app.infrastructure.openai_project_budget import ProjectBudget, budget_totals
from app.infrastructure.openai_transcription import OpenAITranscriptionClient
from app.infrastructure.openai_transcription_parts import OpenAITranscriptionPartClient
from app.infrastructure.telegram_voice import TelegramVoiceDownloader
from app.models.billing import BillingBudgetReservationModel as Hold
from app.models.domain import TELEGRAM_MARK_BY_ACCOUNT_ID, TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.mtproto import Session
from app.personal_telegram.mtproto_contract import INPUTS, PATH, PREFIX, search_arguments
from app.personal_telegram.ru_read_admission import RuReadAdmission, RuReadLimited
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.saved_messages_read import (
    READ_TOOL,
    SEARCH_TOOL,
    SavedRead,
    SavedSearch,
    read_saved_messages,
)
from sqlalchemy import event, select
from sqlalchemy.engine import Engine
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from telethon.errors import FloodPremiumWaitError, FloodWaitError
from telethon.tl import functions, types

import test_personal_dialog_catalog as catalog
import test_personal_ru_history as history
from test_mtproto_dual import settings
from test_personal_ru_read_admission import Clock
from test_saved_messages_history import SyntheticHistory, document, entry

pytestmark = pytest.mark.anyio
SELF = types.PeerUser(history.OWNER)
PORTS = {
    OpenAIResponsesAgentRuntime: ("propose",),
    OpenAITranscriptionClient: ("transcribe", "_transcribe_part"),
    OpenAITranscriptionPartClient: ("transcribe_part", "_request_part"),
    TelegramVoiceDownloader: ("download",),
    DropboxTranscriptionStorage: ("download_bytes", "download_to_file"),
    ProjectBudget: ("reserve", "finish"),
    SqlBillingBudgetService: ("reserve", "settle", "release", "mark_unknown"),
    socket.socket: ("connect", "connect_ex", "sendto"),
    socket: ("getaddrinfo",),
    httpx.HTTPTransport: ("handle_request",),
}


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def attempted():
    return Counter()


@pytest.fixture
async def guarded(monkeypatch, attempted):

    def forbid(name):
        def blocked(*args, **kwargs):
            attempted[name] += 1
            pytest.fail(f"unexpected search effect: {name}")

        return blocked

    for port, methods in PORTS.items():
        for method in methods:
            monkeypatch.setattr(port, method, forbid(f"{port.__name__}.{method}"))
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbid("http"))
    engine = create_async_engine("sqlite+aiosqlite://")
    workspace = uuid4()
    period = "2026-12"
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Hold.__table__.create)
        async with AsyncSession(engine) as db:
            for state, settled in (("reserved", None), ("settled", 7)):
                db.add(
                    Hold(
                        workspace_id=workspace,
                        reservation_key=state,
                        product="gate",
                        operation="transcription",
                        scope_kind="openai_project",
                        scope_ref="speech",
                        period_key=period,
                        state=state,
                        reserved_microusd=19,
                        settled_microusd=settled,
                    )
                )
            await db.commit()

            async def snapshot():
                rows = (await db.execute(select(Hold.__table__).order_by(Hold.id))).all()
                return rows, await budget_totals(db, workspace, period)

            before = await snapshot()
            assert before[1]["pending_microusd"] == 19
            assert before[1]["project_settled_microusd"] == 7
            # Also catch transient writes, rollbacks and attempts through a different engine.
            blocked_sql = forbid("SQL")
            event.listen(Engine, "before_cursor_execute", blocked_sql)
            try:
                yield db, forbid
            finally:
                event.remove(Engine, "before_cursor_execute", blocked_sql)
            assert not attempted and not db.new and not db.dirty and not db.deleted
            assert await snapshot() == before
    finally:
        await engine.dispose()


class Search:
    """Only a single known read route per MCP call. No content in the counters."""

    def __init__(self, account, guarded, monkeypatch):
        self.db, self.forbid = guarded
        self.account = account
        self.config = settings()
        self.provider = history.FakeTelegram()
        self.rpc = Counter()
        self.bridge = 0
        self.clock = Clock()
        self.scope = "mark-personal"
        self.expected = None

        async def auth(**kwargs):
            assert kwargs["authorization"] == "Bearer fixture"
            assert kwargs["required_scope"] == mcp.OWNER_SCOPE
            allowed = (
                TELEGRAM_MARK_RU_ACCOUNT_ID if account == "RU" else TELEGRAM_MARK_BY_ACCOUNT_ID
            )
            return Principal(
                "fixture",
                "oauth2",
                frozenset({mcp.OWNER_SCOPE}),
                AccessScope(self.scope, frozenset({allowed}), frozenset()),
            )

        async def connect(action):
            return await action(
                TelegramRuText(self, owner_id=history.OWNER, by_id=None, group_id=None)
            )

        admission = RuReadAdmission(
            clock=self.clock, interval_clock=self.clock, sleep=self.clock.sleep
        )
        self.worker = Session(
            account,
            history.OWNER,
            "test",
            history.tokens(),
            lambda _: b"s" * 32,
            connect,
            admission,
            (),
        )

        async def route(_, request):
            if request.method != "POST" or str(request.url) != self.url or self.expected is None:
                self.forbid("unexpected HTTP")()
            op, self.expected = self.expected, None
            self.bridge += 1
            body = json.loads(request.content)
            assert body["tool"] == op
            if op in (SEARCH_TOOL, READ_TOOL):
                query = (SavedSearch if op == SEARCH_TOOL else SavedRead)(**body["arguments"])
                page = await read_saved_messages(self, owner_id=history.OWNER, query=query)
                return httpx.Response(200, json=page.model_dump(mode="json"))
            version = request.headers.get("X-Gate-Search-Window")
            if op in {"dialogs", "messages", "inbox"}:
                assert version == "2"
            query = INPUTS[op].model_validate(search_arguments(op, body["arguments"], version))
            try:
                payload = await self.worker.run(op, query, None)
            except RuReadLimited as exc:
                payload = {"error": "ru_read_rate_limited", "retry_after": exc.retry_after}
            return httpx.Response(200, json={"account": account, **payload})

        monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", route)
        for module in (mcp, legacy):
            monkeypatch.setattr(module, "authenticate_mcp_oauth", auth)

    def __getattr__(self, key):
        return self.forbid("unexpected Telegram method " + key)

    async def __call__(self, request):
        name = type(request).__name__
        self.rpc[name] += 1
        if type(request) not in (
            functions.messages.GetHistoryRequest,
            functions.messages.GetDialogsRequest,
            functions.messages.SearchRequest,
            functions.users.GetFullUserRequest,
        ):
            self.forbid("unexpected Telegram RPC " + name)()
        return await self.provider(request)

    async def get_messages(self, peer, *, ids):
        self.rpc["get_messages"] += 1
        return await self.provider.get_messages(peer, ids=ids)

    async def call(self, op, *, error=None, **args):
        self.expected = op
        before = self.rpc.total()
        if op in (SEARCH_TOOL, READ_TOOL):
            self.url = legacy.BRIDGE_ORIGIN + legacy.SAVED_BRIDGE_PATH
            envelope = await legacy.product_call(self.config, 1, op, args, "Bearer fixture")
        else:
            origin = mcp.BRIDGE_ORIGIN if self.account == "RU" else mcp.BY_SENDER_ORIGIN
            self.url = origin + PATH
            envelope = await mcp.call(
                self.config,
                1,
                PREFIX + op,
                {"account": self.account, **args},
                "Bearer fixture",
                session=self.db,
            )
        result = envelope["result"]
        self.summary = result["content"][0]["text"]
        data = result["structuredContent"]
        if error:
            assert result["isError"] and data["error"] == error
        else:
            assert not result["isError"], data
            assert self.expected is None
            if "history_rpc_count" in data:
                assert data["history_rpc_count"] == self.rpc.total() - before
        return data


@pytest.fixture(params=("RU", "BY"))
def search(request, guarded, monkeypatch):
    return Search(request.param, guarded, monkeypatch)


@pytest.mark.parametrize(("size", "requests"), [(0, 1), (1, 2), (400, 9), (401, 10), (801, 18)])
async def test_history_windows_and_exact_reopen(search, size, requests):
    search.provider = history.FakeTelegram(
        *(
            history.message(
                i, SELF, out=True, text="needle" if i in (1, 2) else "other", noforwards=i == 2
            )
            for i in range(1, size + 1)
        )
    )
    page = await search.call("messages", peer_ref=history.target(SELF, "saved"), text="needle")
    hits, windows = [], 0
    while True:
        hits.extend(page["items"])
        cursor = page.get("resume_cursor") or page.get("next_cursor")
        if not cursor:
            break
        windows += bool(page.get("resume_cursor"))
        assert search.bridge < 25
        page = await search.call("messages", cursor=cursor)
    assert page["coverage"] == "complete" and page["scanned_total"] == size
    assert windows == (max(1, size) - 1) // 400
    assert [item["message_id"] for item in hits] == ([1] if size else [])
    assert search.rpc == {"GetHistoryRequest": requests}
    if size:
        exact = await search.call("messages", message_ref=hits[0]["message_ref"])
        assert [item["message_id"] for item in exact["items"]] == [1]
        assert search.rpc["get_messages"] == 1


def voice():
    return document(data=b"fixture", mime="audio/ogg", voice=True)


async def test_voice_without_text_and_page_replay(search):
    search.provider = history.FakeTelegram(
        *(history.message(i, SELF, out=True, text="", media=voice()) for i in range(1, 52))
    )
    first = await search.call("messages", peer_ref=history.target(SELF, "saved"), text="needle")
    for _ in range(2):
        page = await search.call("messages", cursor=first["next_cursor"])
        assert not page["items"] and page["scanned_total"] == 51
    assert search.rpc == {"GetHistoryRequest": 4}


async def test_archive_inbox_and_saved_voice(search, monkeypatch):
    search.provider = catalog.Telegram(
        catalog.catalog_segment(0, 0, 0, -1, final=True),
        catalog.catalog_segment(0, 1, 1, 0, final=True),
    )
    page = await search.call("dialogs", folder="all", query="needle")
    archive = await search.call("dialogs", cursor=page["next_cursor"])
    assert [item["folder"] for item in archive["items"]] == ["archive"]
    by = types.PeerUser(history.BY)
    search.provider = history.OwnerViewTelegram()
    search.provider.rows = [history.message(1, by, sender=by, text="", media=voice())]
    inbox = await search.call(
        "inbox",
        peer_ref=history.target(by, "person"),
        from_at=(history.NOW - timedelta(hours=1)).isoformat(),
        until=(history.NOW + timedelta(hours=1)).isoformat(),
    )
    assert [item["message_id"] for item in inbox["items"]] == [1]
    search.provider = SyntheticHistory([entry(3, media=voice(), peer=history.OWNER)]).invoke
    # Compare complete signed projections at the same issuance time.
    monkeypatch.setattr("app.personal_telegram.saved_messages_history.utc_now", lambda: history.NOW)
    listed = await search.call("saved_list", limit=1)
    exact = await search.call("saved_get", message_id=3)
    assert listed["messages"] == exact["messages"] and len(exact["messages"]) == 1
    assert search.rpc == {"GetDialogsRequest": 2, "GetFullUserRequest": 1, "GetHistoryRequest": 4}


async def test_legacy_saved_search_and_read(guarded, monkeypatch):
    search = Search("RU", guarded, monkeypatch)

    async def reply(request):
        return SimpleNamespace(messages=[entry(3, "needle", media=voice(), peer=history.OWNER)])

    search.provider = reply
    result = await search.call(SEARCH_TOOL, query="needle")
    exact = await search.call(READ_TOOL, message_id=3)
    assert exact["messages"] == result["messages"] and len(result["messages"]) == 1
    assert search.rpc == {"SearchRequest": 1, "GetHistoryRequest": 1}


@pytest.mark.parametrize(
    "reason", [FloodWaitError, FloodPremiumWaitError, httpx.ReadTimeout, asyncio.CancelledError]
)
async def test_no_retry_or_fallback_after_failure(search, reason):
    async def fail(request):
        if reason in (FloodWaitError, FloodPremiumWaitError):
            raise reason(request, capture=7)
        raise reason("synthetic")

    search.provider = fail
    peer = history.target(SELF, "saved")
    if reason is asyncio.CancelledError:
        with pytest.raises(asyncio.CancelledError):
            await search.call("messages", peer_ref=peer)
    elif reason is httpx.ReadTimeout:
        await search.call("messages", peer_ref=peer, error="mtproto_unavailable")
    else:
        for second in (0, 6):
            search.clock.now = 100 + second
            error = await search.call("messages", peer_ref=peer, error="ru_read_rate_limited")
            assert error["retry_after"] == 7 - second
    assert search.rpc == {"GetHistoryRequest": 1}
    search.clock.now = 107
    search.provider = history.FakeTelegram()
    page = await search.call("messages", peer_ref=peer)
    assert page["coverage"] == "complete" and search.rpc == {"GetHistoryRequest": 2}


async def test_denial_before_bridge(search):
    peer = history.target(SELF, "saved")
    search.scope = "unrelated"
    await search.call("messages", peer_ref=peer, error="mtproto_scope_denied")
    search.scope = "mark-personal"
    await search.call("messages", peer_ref=peer, paid=True, error="invalid_arguments")
    assert search.bridge == 0 and not search.rpc


async def test_guard_detects_attempts_even_if_suppressed(guarded, attempted):
    # Negative controls exercise the installed guards, never a concrete provider.
    db, _ = guarded
    for port in (
        OpenAIResponsesAgentRuntime,
        OpenAITranscriptionClient,
        TelegramVoiceDownloader,
        ProjectBudget,
        SqlBillingBudgetService,
    ):
        method = PORTS[port][0]
        with pytest.raises(pytest.fail.Exception, match="unexpected search effect"):
            getattr(port, method)()
        assert attempted.pop(f"{port.__name__}.{method}") == 1
    with pytest.raises(pytest.fail.Exception, match="unexpected search effect"):
        await db.execute(Hold.__table__.update().values(reserved_microusd=21))
    assert attempted.pop("SQL") == 1


async def test_empty_middle_page_does_not_negate_previous_matches(search):
    search.provider = history.FakeTelegram(
        *(history.message(i, SELF, out=True, text="needle" if i == 101 else "other")
          for i in range(1, 102))
    )
    first = await search.call("messages", peer_ref=history.target(SELF, "saved"), text="needle")
    assert [item["message_id"] for item in first["items"]] == [101]
    middle = await search.call("messages", cursor=first["next_cursor"])
    assert middle["scanned_total"] == 100 and not middle["items"] and middle["next_cursor"]
    assert "На этой странице результатов нет." in search.summary
    last = await search.call("messages", cursor=middle["next_cursor"])
    assert last["coverage"] == "complete" and last["scanned_total"] == 101
    assert search.rpc == {"GetHistoryRequest": 4}
