"""C24 common route. Synthetic Telegram and HTTPS only."""

import base64
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from time import time
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram import bot_link_browser, bot_link_check, ru_text_bridge
from app.personal_telegram.bot_content import describe, destination, visible_text
from app.personal_telegram.bot_link_browser import LoginPolicy, verify_login
from app.personal_telegram.by_journal import ByScope, by_store
from app.personal_telegram.command_scope import RuCommandScope, utc_now
from app.personal_telegram.command_store import (
    CommandPayloadCipher,
    PersonalRuntimeBase,
    RuntimeBindingRow,
    SqlCommandStore,
)
from app.personal_telegram.dialog_catalog import CatalogEntry, make_dialog_card
from app.personal_telegram.mtproto import Session
from app.personal_telegram.mtproto_contract import INPUTS
from app.personal_telegram.ru_read_admission import RuReadAdmission
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_operations import RxTokens
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.tl import functions, types

SCRIPT = b"fixture"
POLICY = LoginPolicy(
    "BY", "fixture_bot", "/check", "Open", "https://fixture.invalid",
    "/protected", sha256(SCRIPT).hexdigest(),
)
OWNER = 100
BOT = 101


@pytest.fixture
def anyio_backend():
    return "asyncio"


def fragment():
    return "a" * 43


def markup():
    return types.ReplyInlineMarkup([types.KeyboardButtonRow([
        types.KeyboardButtonUrl("Open", POLICY.origin + "/#grant=" + fragment()),
        types.KeyboardButtonCallback("Next", b"private"),
    ])])


class Telegram:
    def __init__(self):
        now = utc_now() - timedelta(seconds=1)
        self.row = types.Message(
            20, types.PeerUser(BOT), date=now, message="💚 Link", reply_markup=markup(),
            entities=[types.MessageEntityTextUrl(3, 4, "https://example.org/help")],
        )
        self.sent = []
        self.protected = False
        self.changed = False

    async def get_entity(self, peer):
        return types.User(BOT, bot=True, username=POLICY.bot, first_name="Synthetic")

    async def get_messages(self, peer, *, ids):
        if ids == 20:
            if self.changed:
                new = markup()
                new.rows[0].buttons[0].url += "changed"
                return types.Message(
                    20, types.PeerUser(BOT), date=self.row.date,
                    message=self.row.message, reply_markup=new,
                )
            return self.row
        return self.sent[0]

    async def __call__(self, request):
        if isinstance(request, functions.users.GetFullUserRequest):
            return SimpleNamespace(full_user=types.UserFull(
                BOT, types.PeerSettings(), types.PeerNotifySettings(), 0,
                noforwards_peer_enabled=self.protected,
            ))
        if isinstance(request, functions.messages.SendMessageRequest):
            self.sent.append(types.Message(
                19, types.PeerUser(BOT), date=self.row.date, out=True, message=request.message,
            ))
            return types.UpdateShortSentMessage(19, 1, 1, self.row.date)
        assert isinstance(request, functions.messages.GetHistoryRequest)
        return types.messages.Messages([self.row, *self.sent], [], [], [])

    async def run(self, action):
        return await action(TelegramRuText(self, owner_id=OWNER, by_id=None, group_id=None))


def setup(account, tg):
    refs = RxTokens(account.encode() * 16, OWNER, "test")
    card = make_dialog_card(
        BOT, CatalogEntry(kind="bot", folder="main", label=None), refs, int(time()), access_hash=5,
    )
    return Session(
        account, OWNER, "test", refs, lambda _: b"s" * 32, tg.run, RuReadAdmission(), (),
    ), card.peer_ref


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
async def test_common_history_and_inbox(account):
    tg = Telegram()
    session, ref = setup(account, tg)

    async def first(name="messages", **kw):
        page = await session.run(name, INPUTS[name](**kw), None)
        assert fragment() not in str(page) and "private" not in str(page)
        return page["items"][0]

    assert "bot_content" not in await first(peer_ref=ref)
    current = await first(peer_ref=ref, owner_view=True)
    view = current["bot_content"]
    assert view["keyboard"] == "inline"
    assert view["spans"][0]["offset"] == 3
    assert view["spans"][0]["destination"]["url"] == "https://example.org/help"
    assert view["buttons"][0]["destination"]["withheld"]
    assert view["buttons"][1]["kind"] == "callback"
    assert view["buttons"][1]["column"] == 1
    exact = await first(message_ref=current["message_ref"], owner_view=True)
    assert exact["bot_content"] == view
    inbox = await first("inbox", peer_ref=ref, from_at=utc_now() - timedelta(minutes=5))
    assert inbox["bot_content"] == view
    tg.protected = True
    assert "bot_content" not in await first(peer_ref=ref, owner_view=True)


def test_reply_and_sensitive_controls():
    row = Telegram().row
    row.reply_markup = types.ReplyKeyboardMarkup([
        types.KeyboardButtonRow([types.KeyboardButton("send"), types.KeyboardButtonRequestPhone(
            "number",
        )])
    ], single_use=True)
    result = describe(row, row.message, row.message)
    assert result.keyboard == "reply" and result.single_use
    assert [b.action for b in result.buttons] == ["send_label", "stop"]
    row.reply_markup = types.ReplyKeyboardHide()
    assert describe(row, "", "").keyboard == "hide"
    for value in ("https://user@example.com", "https://example.com/?code=abc",
                  "https://example.com/#key", "tg://open", "https://example.com/auth/s"):
        assert not destination(value).url
    assert fragment() not in visible_text("https://example.com/#grant=" + fragment())


@asynccontextmanager
async def storage(tmp_path, account):
    key = base64.urlsafe_b64encode(b"k" * 32)
    if account == "BY":
        async with by_store(tmp_path / "ops", ByScope(uuid4(), "owner"), key) as store:
            yield store
        return
    scope = RuCommandScope("mark-personal", TELEGRAM_MARK_RU_ACCOUNT_ID, uuid4(), "owner")
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(PersonalRuntimeBase.metadata.create_all)
        db = async_sessionmaker(engine, expire_on_commit=False)
        async with db.begin() as session:
            session.add(RuntimeBindingRow(
                id=scope.binding_id, workspace=scope.workspace, account_id=str(scope.account_id),
                owner_subject=scope.owner_subject, session_generation=1, ciphertext=b"opaque",
                revision=1, key_version="v1", custody_state="prepared",
            ))
        yield SqlCommandStore(db, scope=scope, payload_cipher=CommandPayloadCipher(key))
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize("case", [
    "ok", "plain", "changed", "protected", "ambiguous", "lost", "offline", "missing",
])
async def test_single_claim_and_immutable_receipt(tmp_path, monkeypatch, case, account):
    tg = Telegram()
    tg.changed = case == "changed"
    tg.protected = case == "protected"
    if case == "ambiguous":
        tg.row.reply_markup.rows[0].buttons.append(types.KeyboardButton("Open"))
    session, ref = setup(account, tg)
    rule = replace(POLICY, account=account)
    monkeypatch.setattr(bot_link_check, "POLICIES", (rule,))
    calls = []

    async def check(policy, url, deadline):
        assert policy == rule and deadline > time() and url.endswith(fragment())
        calls.append(True)
        return "unknown" if case == "lost" else "verified"

    probes = []

    async def preflight(policy, deadline):
        assert not tg.sent
        probes.append(True)
        return "page_unavailable" if case == "offline" else "ready"

    monkeypatch.setattr(ru_text_bridge, "preflight_login", preflight)
    monkeypatch.setattr(ru_text_bridge, "verify_login", check)
    if case == "missing":
        monkeypatch.setattr(ru_text_bridge, "browser_ready", lambda: False)
    async with storage(tmp_path, account) as store:
        async def run(name, **args):
            return await session.run(name, INPUTS[name](**args), store)

        preview = await run("text_prepare", peer_ref=ref, text=POLICY.command, request_key="one")
        if case == "missing":
            assert preview["link_check_status"] == "browser_unavailable"
            assert "link_check" not in preview and preview["approval"]
            assert not tg.sent and not probes
            return
        option = preview["link_check"]
        assert option["approval"] != preview["approval"] and option["origin"] == POLICY.origin
        choice = preview if case == "plain" else option
        receipt = await run("text_execute", approval=choice["approval"])
        assert fragment() not in str(receipt)
        assert len(tg.sent) == int(case not in ("protected", "offline"))
        if case == "offline":
            assert receipt["state"] == "rejected"
            assert receipt["link_check_status"] == "page_unavailable"
            assert receipt["login_verified"] is False
        if case in ("protected", "plain"):
            assert not probes
        assert len(calls) == int(case in ("ok", "lost"))
        if case in ("ok", "lost"):
            assert receipt["link_check_status"] == ("verified" if case == "ok" else "unknown")
        if case == "plain":
            assert "link_check_status" not in receipt
        assert await run("text_result", operation_id=preview["operation_id"]) == receipt
        assert await run("text_execute", approval=option["approval"]) == receipt
        assert await run("text_execute", approval=preview["approval"]) == receipt
        assert len(tg.sent) <= 1 and len(calls) <= 1 and len(probes) <= 1


@pytest.mark.anyio
@pytest.mark.parametrize(("case", "outcome"), [
    ("ok", "verified"), ("foreign", "blocked"), ("expired", "expired_or_used"),
    ("redirect", "unconfirmed"), ("fake", "unconfirmed"), ("lost", "unknown"),
    ("changed", "unexpected_script"), ("deadline", "blocked"),
])
async def test_browser(case, outcome, caplog):
    history = []

    async def respond(request):
        assert request.url.host == "fixture.invalid"
        history.append(request.method)
        if request.url.path == "/redeem.js":
            return httpx.Response(200, content=b"changed" if case == "changed" else SCRIPT)
        if request.url.path == "/login":
            assert request.headers["origin"] == POLICY.origin
            assert request.content == b"grant=" + fragment().encode()
            if case == "lost":
                raise TimeoutError
            return httpx.Response(401 if case == "expired" else 303, headers={
                "location": "/" if case != "redirect" else "https://untrusted.invalid",
                "set-cookie": "__Host-test=synthetic; Secure; HttpOnly; Path=/; SameSite=Lax",
            })
        assert request.url.path == "/"
        if "cookie" in request.headers and case != "fake":
            return httpx.Response(200, text='<a href="/protected">SYNTHETIC CONTENT</a>')
        return httpx.Response(200, text=(
            '<form id="redeem" action="/login" method="post">'
            '<input type="hidden" name="grant"></form><script src="/redeem.js" defer></script>'
        ))

    policy = replace(POLICY, origin="https://other.invalid") if case == "foreign" else POLICY
    result = await verify_login(
        policy, POLICY.origin + "/#grant=" + fragment(),
        int(time()) + (0 if case == "deadline" else 60),
        transport=httpx.MockTransport(respond),
    )
    assert result == outcome
    assert history.count("POST") <= 1
    assert fragment() not in caplog.text and "SYNTHETIC CONTENT" not in caplog.text
    if case in ("foreign", "deadline"):
        assert not history


@pytest.mark.anyio
@pytest.mark.parametrize(("fail", "expected"), [
    ("package", "browser_unavailable"), ("html", "page_unavailable"),
    ("js", "script_unavailable"), ("drift", "unexpected_script"), ("none", "ready"),
])
async def test_public_preflight_never_redeems(fail, expected, monkeypatch, caplog):
    history = []

    def unavailable(module):
        raise ImportError("DO NOT EXPOSE")

    if fail == "package":
        monkeypatch.setattr(bot_link_browser, "import_module", unavailable)
        assert not bot_link_browser.browser_ready()

    async def respond(request):
        history.append((request.method, request.url.path))
        if request.url.path == "/":
            if fail == "html":
                raise httpx.ConnectError("DO NOT EXPOSE")
            return httpx.Response(200, text=(
                '<form id="redeem" action="/login" method="post">'
                '<input type="hidden" name="grant"></form><script src="/redeem.js" defer></script>'
            ))
        if fail == "js":
            return httpx.Response(502)
        return httpx.Response(200, content=b"changed" if fail == "drift" else SCRIPT)

    result = await bot_link_browser.preflight_login(
        POLICY, int(time()) + 60, transport=httpx.MockTransport(respond),
    )
    assert result == expected
    assert history == [("GET", "/"), ("GET", "/redeem.js")][
        :{"package": 0, "html": 1}.get(fail, 2)
    ]
    assert "DO NOT EXPOSE" not in caplog.text
