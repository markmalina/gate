"""Both workers behind the real Work router, using only synthetic Telegram fixtures."""

import asyncio
import base64
from contextlib import asynccontextmanager
from time import time
from types import SimpleNamespace

import httpx
import pytest
from app.api import mcp_routes, mtproto_mcp
from app.core.config import Settings, get_settings
from app.core.mcp_security import AccessScope, Principal
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram import by_sender_worker, product_bridge
from app.personal_telegram.by_sender_worker import BySender
from app.personal_telegram.cloud_worker import TelegramApplication
from app.personal_telegram.dialog_catalog import CatalogEntry, make_dialog_card
from app.personal_telegram.mtproto import Session
from app.personal_telegram.mtproto_contract import INPUTS, PREFIX, READS, TOOLS
from app.personal_telegram.ru_read_admission import RuReadAdmission
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.s2_enrollment_web import Config
from app.personal_telegram.sender_contract import BY_SENDER_ORIGIN, GATE_MCP_RESOURCE, OWNER_SCOPE
from cryptography.fernet import Fernet
from fastapi import FastAPI
from jsonschema import Draft202012Validator
from pydantic import SecretStr

from test_personal_by_dialog import journal as journal_fixture
from test_personal_ru_history import BY, GROUP, OWNER
from test_personal_ru_text import Telegram
from test_ru_group_attachment import _MESSAGE_ID, _PERSON, TelegramPrivateDialog

journal = journal_fixture


@pytest.fixture
def anyio_backend():
    return "asyncio"


def settings():
    return Settings.model_validate({
        "GATE_ENV": "production", "GATE_MCP_ENABLED": True, "MCP_AUTH_MODE": "oauth",
        "MCP_PUBLIC_RESOURCE_URL": GATE_MCP_RESOURCE,
        "MCP_AUTHORIZATION_SERVER": "https://fixture.invalid",
        "MCP_OAUTH_JWKS_URL": "https://fixture.invalid/jwks",
        "GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN": "A" * 43,
        "GATE_PERSONAL_BY_SENDER_BRIDGE_TOKEN": "B" * 43,
        "GATE_PERSONAL_OWNER_MEDIA_TOOLS_ENABLED": True, "GATE_SEND_ENABLED": True,
    })


def test_parity_and_schema():
    tools = {item["name"]: item for item in mtproto_mcp.tools(settings())}
    assert set(tools) == set(TOOLS)
    assert set(READS) == set(mtproto_mcp.OUTPUTS)
    legacy = mcp_routes.mcp_tool_catalog(settings())
    for item in legacy:
        name = item["name"]
        if name.startswith("gate_personal_ru_"):
            assert name.removeprefix("gate_personal_ru_").removeprefix("group_") in INPUTS
    for name, tool in tools.items():
        schema = tool["inputSchema"]
        Draft202012Validator.check_schema(schema)
        assert "account" in schema["required"]
        assert schema["properties"]["account"]["enum"] == ["RU", "BY"]
        assert tool["annotations"]["readOnlyHint"] == (
            not name.endswith("_execute") and name != "gate_story_prepare"
        )
        if "files" in schema["properties"]:
            assert tool["_meta"]["openai/fileParams"] == ["files"]


@pytest.mark.anyio
@pytest.mark.parametrize("emoji", [False, True])
async def test_two_workers_one_work_interface(tmp_path, monkeypatch, journal, emoji):
    config = settings()
    providers = {"RU": Telegram(), "BY": Telegram()}
    by_config = Config(
        TelegramApplication(17, "a" * 32), "", "A" * 43, Fernet(Fernet.generate_key()),
        BY_SENDER_ORIGIN, tmp_path, account="BY", expected_owner_id=OWNER,
    )

    class ConnectedBy(BySender):
        @asynccontextmanager
        async def connected(self, *, timeout=18):
            yield providers["BY"]

    async def authorize(**kwargs):
        assert kwargs["required_scope"] == OWNER_SCOPE
        assert kwargs["authorization"] == "Bearer fixture"
        return Principal(
            "fixture-owner", "oauth2", frozenset({OWNER_SCOPE}),
            AccessScope("mark-personal", frozenset({TELEGRAM_MARK_RU_ACCOUNT_ID}), frozenset()),
            oauth_issuer="https://fixture.invalid", oauth_client_id="fixture-client",
        )

    for module in (mtproto_mcp, by_sender_worker, product_bridge):
        monkeypatch.setattr(module, "authenticate_mcp_oauth", authorize)
    worker = FastAPI()
    worker.include_router(by_sender_worker.router)
    worker.state.by_sender = ConnectedBy(
        by_config, config, "B" * 43, "fixture-owner", "fixture-client",
    )
    ru = FastAPI()
    ru.include_router(product_bridge.router)

    async def verified():
        return None

    async def run(action, **kw):
        return await providers["RU"].run(action)

    monkeypatch.setattr(journal.store, "_principal", lambda *_: "owner")
    ru.state.personal_product = product_bridge.ProductRuntime(
        SimpleNamespace(
            for_client=lambda _: None, store=journal.store, check_binding=verified,
            _read_worker=lambda *_: SimpleNamespace(ru_text_once=run),
        ),
        SimpleNamespace(
            bridge_token=SecretStr("A" * 43), dialog_catalog_enabled=True,
            ru_text_enabled=True, ru_history_enabled=True, oauth_settings=lambda: None,
            oauth_owner_subject=None, expected_provider_owner=OWNER, by_peer_id=BY,
            rx_bot_id=None, ru_channel_grant=None, rx_file_hosts=(), group_peer_id=-GROUP,
            key=lambda purpose: base64.urlsafe_b64encode(b"k" * 32),
        ),
        asyncio.Event(), {},
    )
    work = FastAPI()
    work.include_router(mcp_routes.router)
    work.dependency_overrides[get_settings] = lambda: config
    work.dependency_overrides[mcp_routes.get_db_session] = object
    class PublicSet:
        async def get_sticker_set(self, name):
            assert emoji and name == "MurMalinaHeart"
            return {"ok": True, "result": {
                "name": name, "sticker_type": "custom_emoji", "stickers": [
                    {"emoji": "💚", "custom_emoji_id": "9007199254740993"},
                    {"emoji": "💌", "custom_emoji_id": "9007199254740995"},
                ],
            }}

    work.dependency_overrides[mcp_routes.get_telegram_client] = PublicSet

    async def route(request):
        app = {BY_SENDER_ORIGIN: worker, mtproto_mcp.BRIDGE_ORIGIN: ru}[
            "https://" + request.url.host
        ]
        return await httpx.ASGITransport(app=app).handle_async_request(request)

    monkeypatch.setattr(mtproto_mcp, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.MockTransport(route), **kwargs,
        ), HTTPError=httpx.HTTPError,
    ))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=work), base_url="https://work.invalid",
    ) as client:
        async def call(op, **args):
            response = await client.post("/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": PREFIX + op, "arguments": args},
            }, headers={"Authorization": "Bearer fixture"})
            return response.json()["result"]["structuredContent"]

        assert (await call("saved"))["error"] == "mtproto_account_required"
        receipts = {}
        for account, other in [("RU", "BY"), ("BY", "RU")]:
            saved = await call("saved", account=account)
            assert saved["account"] == account
            peer = saved["peer_ref"]
            bad = await call("text_prepare", account=other, peer_ref=peer,
                             request_key="wrong", text="denied")
            assert "error" in bad
            source = "**synthetic**"
            if emoji:
                source += " :murmalina_heart: :murmalina_signature:"
            draft = await call("text_prepare", account=account, peer_ref=peer, request_key="one",
                               text_format="markdown", text=source)
            assert draft["account"] == account and draft["entities"][0]["type"] == "bold"
            assert "error" in await call("text_execute", account=other, approval=draft["approval"])
            sent = await call("text_execute", account=account, approval=draft["approval"])
            assert sent["state"] == "succeeded", sent
            assert await call("text_execute", account=account, approval=draft["approval"]) == sent
            assert len(providers[account].sent) == 1
            receipts[account] = draft["operation_id"]
            assert await call("text_result", account=account,
                              operation_id=receipts[account]) == sent
            assert "error" in await call("text_result", account=other,
                                         operation_id=receipts[account])
            page = await call("messages", account=account, message_ref=sent["message_ref"],
                              owner_view=True)
            assert page["items"][0]["text"] == ("synthetic 💚 💌" if emoji else "synthetic")
            if emoji:
                expected = [("9007199254740993", 10), ("9007199254740995", 13)]
                for record in [draft, page["items"][0]]:
                    assert [(e["custom_emoji_id"], e["offset"]) for e in record["entities"]
                            if e["type"] == "custom_emoji"] == expected
            assert page["items"][0]["author"] == account.lower()
        assert receipts["RU"] != receipts["BY"]
        assert b"synthetic" not in (tmp_path / "by-operations.sqlite3").read_bytes()


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
async def test_download_original_rechecks_protection(account):
    data = b"synthetic PDF"
    tg = TelegramPrivateDialog(original=data)
    tg.outgoing = True
    refs = RxTokens(account.encode() * 16, OWNER, "test")
    peer = make_dialog_card(_PERSON, CatalogEntry(kind="person", folder="main", label=None),
                            refs, int(time()), access_hash=919)

    async def connect(action):
        return await action(TelegramRuText(tg, owner_id=OWNER, by_id=None, group_id=None))

    session = Session(account, OWNER, "test", refs, None, connect, RuReadAdmission(), ())
    query = INPUTS["attachment"](peer_ref=peer.peer_ref, message_id=_MESSAGE_ID)
    meta = await session.run("attachment", query, None)
    block = INPUTS["attachment_part"](attachment_ref=meta["attachment_ref"])
    result = await session.run("attachment_part", block, None)
    assert base64.b64decode(result["data"]) == data and result["version"] == meta["version"]
    tg.protected = True
    with pytest.raises(RuntimeError, match="protected"):
        await session.run("attachment_part", block, None)
    assert tg.downloads == [0]


@asynccontextmanager
async def store_for(account, tmp_path, journal):
    from uuid import uuid4

    from app.personal_telegram.by_journal import ByScope, by_store

    if account == "BY":
        async with by_store(tmp_path / "ops", ByScope(uuid4(), "owner"),
                            Fernet.generate_key()) as store:
            yield store
    else:
        yield journal.store


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
async def test_forward_and_reply(account, journal, tmp_path):
    from telethon.tl import types

    from test_personal_ru_forward import BY_PEER, SOURCE, ForwardTelegram
    from test_personal_ru_history import NOW, target, tokens

    class Groups(ForwardTelegram):
        async def get_entity(self, peer):
            if isinstance(peer, types.InputPeerChat):
                return types.Chat(GROUP, "Synthetic", types.ChatPhotoEmpty(), 2, NOW, 1)
            return await super().get_entity(peer)

    tg = Groups()
    session = Session(account, OWNER, "test", tokens(), lambda _: b"s" * 32, tg.run,
                      RuReadAdmission(), ())
    async with store_for(account, tmp_path, journal) as store:
        async def run(name, **args):
            return await session.run(name, INPUTS[name](**args), store)

        source = target(SOURCE, "group")
        peer = target(BY_PEER, "person")
        page = await run("messages", peer_ref=source, owner_view=True)
        reference = next(item["message_ref"] for item in page["items"]
                         if item["message_id"] == 13)
        preview = await run("forward_prepare", peer_ref=peer, message_refs=[reference],
                            request_key="one")
        assert preview["account"] == account
        receipt = await run("text_execute", approval=preview["approval"])
        assert receipt["state"] == "succeeded", receipt
        assert await run("text_execute", approval=preview["approval"]) == receipt
        assert len(tg.forwards) == 1
        draft = await run("text_prepare", peer_ref=source, text="reply", reply_to=reference,
                          request_key="two", require_owner_pair=True)
        assert draft["reply_to"] == 13 and draft["account"] == account


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize("lost", [False, True])
@pytest.mark.parametrize("background", [False, True])
async def test_media_admission_and_replay(
    account, lost, tmp_path, journal, monkeypatch, background,
):
    from hashlib import sha256

    from app.personal_telegram import mtproto_large, mtproto_media
    from app.personal_telegram.rx_telegram import Upload
    from telethon.tl import functions, types

    from test_personal_ru_history import NOW, message, target, tokens

    release = asyncio.Event()
    if background:
        monkeypatch.setattr(mtproto_large, "INLINE", 1)

    class Files(Telegram):
        def iter_download(self, *args, **kw):
            from test_mtproto_transfer import Stream

            return Stream(body)

        async def get_messages(self, peer, *, ids=None, limit=None, **kw):
            if ids is None:
                return self.rows[:1]
            return await super().get_messages(peer, ids=ids)

        async def upload_file(self, data, *, file_name):
            assert mtproto_large.extended() is background
            if background:
                await release.wait()
            assert data == b"original"
            return types.InputFile(1, 1, file_name, "fixture")

        async def __call__(self, request):
            if isinstance(request, functions.users.GetFullUserRequest):
                full = types.UserFull(BY, types.PeerSettings(), types.PeerNotifySettings(), 0)
                return types.users.UserFull(full, [], [])
            if not isinstance(request, functions.messages.SendMediaRequest):
                return await super().__call__(request)
            self.sent.append(request)
            if lost:
                raise TimeoutError
            from app.personal_telegram.command_scope import utc_now
            doc = types.Document(1, 2, b"x", NOW, "application/pdf", len(body), 2,
                                 [types.DocumentAttributeFilename("test.pdf")])
            self.rows.append(message(200, types.PeerUser(BY), out=True, text=request.message,
                                     date=utc_now(), media=types.MessageMediaDocument(
                                         document=doc)))
            return types.UpdateShortSentMessage(200, 1, 1, NOW)

    body = b"original"

    async def files(query, hosts):
        return [Upload("test.pdf", "application/pdf", sha256(body).hexdigest(), body)]

    monkeypatch.setattr(mtproto_media, "download_work_files", files)
    tg = Files()
    session = Session(account, OWNER, "test", tokens(), lambda _: b"r" * 32, tg.run,
                      RuReadAdmission(), ())
    async with store_for(account, tmp_path, journal) as store:
        async def run(name, **args):
            return await mtproto_large.worker_call(
                name, session.run(name, INPUTS[name](**args), store),
            )

        params = dict(
            peer_ref=target(types.PeerUser(BY), "person"), request_key="media-test",
            payload={"kind": "document", "text": "test"},
            files=[{"download_url": "https://files.oaiusercontent.com/fixture?key=1",
                    "file_id": "file_fixture", "file_name": "test.pdf"}],
        )
        draft = await run("media_prepare", **params)
        assert draft["files"][0]["size"] == len(body)
        params["approval"] = draft["approval"]
        body = b"changed"
        with pytest.raises(RuntimeError, match="approval_changed"):
            await run("media_execute", **params)
        assert tg.sent == []
        body = b"original"
        receipt = await run("media_execute", **params)
        if background:
            assert receipt["state"] == "running" and receipt["retry_after"] > 0
            assert not receipt["retryable"] and not tg.sent
            assert (await run("media_execute", **params))["state"] == "running"
            release.set()
            async with asyncio.timeout(5):
                while receipt["state"] == "running":
                    await asyncio.sleep(.01)
                    receipt = await run("media_result", operation_id=draft["operation_id"])
        assert receipt["state"] == ("unknown" if lost else "succeeded"), receipt
        assert await run("media_execute", **params) == receipt
        assert await run("media_result", operation_id=draft["operation_id"]) == receipt
        if lost:
            # Previously both calls raised a bare error and left drafts prepared.
            next_file = {**params, "request_key": "next-file", "payload": {"kind": "document"}}
            del next_file["approval"]
            for route, request in (
                ("media", next_file),
                ("text", dict(peer_ref=params["peer_ref"], request_key="next-text", text="ok")),
            ):
                another = await run(route + "_prepare", **request)
                assert another["state"] == "prepared"
                query = dict(operation_id=another["operation_id"], reconcile=True)
                probe = await run(route + "_result", **query)
                assert probe["current_blocker"]["blocking_operation_id"] == draft["operation_id"]
                args = dict(approval=another["approval"])
                if route == "media":
                    args.update(request)
                refused = await run(route + "_execute", **args)
                assert refused["state"] == "rejected" and not refused["telegram_message_ids"]
                assert refused["delivery_status"] == "not_sent" and refused["sent"] is False
                assert refused["retryable"] is False
                assert refused["error"] == "ru_text_reconciliation_required"
                assert refused["diagnostic"] == {
                    "reason": refused["error"], "stage": "claim", "prior_state": "unknown",
                    "blocking_operation_id": draft["operation_id"], "result_tool": "media_result",
                }
                assert await run(route + "_result", **query) == refused
                assert await run(route + "_execute", **args) == refused
                assert await run("media_result", operation_id=draft["operation_id"]) == receipt

            other = Session(account, OWNER, "other", tokens(), lambda _: b"r" * 32, tg.run,
                            RuReadAdmission(), ())
            alt = await other.run("text_prepare", INPUTS["text_prepare"](**request), store)
            deny = await other.run("text_execute", INPUTS["text_execute"](
                approval=alt["approval"]), store)
            assert deny["sent"] is False
            assert "blocking_operation_id" not in deny["diagnostic"]
            assert "result_tool" not in deny["diagnostic"]
            if not background:
                # The owner later posted an original by hand, without its caption.
                # Never turn that copy into a receipt for the original RPC.
                from datetime import timedelta

                from app.personal_telegram import mtproto_receipt, ru_text_journal
                from app.personal_telegram.command_scope import utc_now

                future = utc_now() + timedelta(hours=2)
                probe = dict(operation_id=draft["operation_id"], reconcile=True)
                doc = types.Document(1, 2, b"x", NOW, "application/pdf", len(body), 2,
                                     [types.DocumentAttributeFilename("test.pdf")])
                copy = message(250, types.PeerUser(BY), out=True, text="",
                               date=future - timedelta(hours=1),
                               media=types.MessageMediaDocument(document=doc))
                tg.rows.insert(0, copy)
                assert (await run("media_result", **probe))["state"] == "unknown"
                monkeypatch.setattr(mtproto_receipt, "utc_now", lambda: future)
                monkeypatch.setattr(ru_text_journal, "utc_now", lambda: future)
                copy.message = "different instruction"
                assert (await run("media_result", **probe))["state"] == "unknown"
                copy.message = ""
                body = b"modified"
                wrong = await run("media_result", **probe)
                assert wrong["state"] == "unknown"
                assert wrong["reconciliation"]["reason"] == "media_content_unverified"
                body = b"original"
                closed = await run("media_result", **probe)
                assert closed["state"] == "cancelled", closed
                assert closed["delivery_status"] == "unknown" and not closed["retryable"]
                assert closed["telegram_message_ids"] == []
                assert closed["reconciliation"]["copy_message_id"] == 250
                assert closed["reconciliation"]["sha256_verified"]
                assert not closed["reconciliation"]["caption_verified"]
                assert await run("media_result", **probe) == closed
                assert await run("media_execute", **params) == closed
                assert await run("text_result", **query) == refused
                fresh = await run("text_prepare", **{**request, "request_key": "fresh-text"})
                fresh_check = await run("text_result", operation_id=fresh["operation_id"],
                                        reconcile=True)
                assert fresh_check["state"] == "prepared"
                assert "current_blocker" not in fresh_check
        if background and not lost:
            check = dict(operation_id=draft["operation_id"], reconcile=True)
            verifying = await run("media_result", **check)
            assert verifying["reconciliation"]["status"] == "checking"
            async with asyncio.timeout(5):
                while verifying["reconciliation"]["status"] == "checking":
                    await asyncio.sleep(.01)
                    verifying = await run("media_result", **check)
            assert verifying["reconciliation"] == {"status": "verified", "sha256_verified": True}
        assert len(tg.sent) == 1


def test_no_new_single_account_personal_commands():
    # Keep backwards-compatible fixed contracts. New personal operations must
    # use the shared registry even if both adapters use different storage.
    import ast
    from pathlib import Path

    existing = {
        "by_dialogs", "by_messages", "by_prepare", "by_read", "by_execute", "by_result",
        "ru_messages", "ru_dialogs", "ru_inbox", "ru_members", "ru_common_groups",
        "ru_group_attachment", "ru_group_attachment_read", "ru_group_attachment_part",
        "ru_channel_posts", "ru_channel_summary", "ru_text_prepare", "ru_text_execute",
        "ru_text_result", "ru_forward_prepare", "ru_document_prepare", "ru_document_execute",
        "ru_document_result", "ru_video_prepare", "ru_video_execute", "ru_video_result",
    }
    names = {
        node.value.removeprefix("gate_personal_")
        for path in Path("app").rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
        and node.value.startswith(("gate_personal_ru_", "gate_personal_by_"))
        and node.value.isidentifier() and not node.value.endswith("_")
    }
    assert names <= existing


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize("case", [
    "direct", "reconcile", "other_sender", "other_origin", "edited", "wrong_text",
    "missing_mapping", "changed_original", "same_id", "not_saved_source", "not_saved_target",
])
async def test_saved_copy_without_forward_header(account, case, journal, tmp_path):
    from telethon.tl import types

    from test_personal_ru_forward import BY_PEER, ForwardTelegram
    from test_personal_ru_history import NOW, message, target, tokens

    owner = types.PeerUser(OWNER)
    source = BY_PEER if case == "not_saved_source" else owner
    destination = BY_PEER if case == "not_saved_target" else owner

    class Headerless(ForwardTelegram):
        async def __call__(self, request):
            result = await super().__call__(request)
            if self.forwards and request is self.forwards[-1]:
                copy = self.rows[-1]
                copy.fwd_from = None
                if case == "other_sender":
                    copy.from_id = BY_PEER
                elif case == "other_origin":
                    copy.saved_peer_id = BY_PEER
                elif case == "edited":
                    copy.edit_date = NOW
                elif case == "wrong_text":
                    copy.message = "different"
                elif case == "same_id":
                    result.updates[0].id = 17
                elif case == "changed_original":
                    original.message += " edited"
            return result

    tg = Headerless()
    original = message(17, source, sender=source, out=True, text="Saved test")
    tg.rows.append(original)
    if case == "missing_mapping":
        tg.omit_mapping.add(17)
    if case == "reconcile":
        tg.hide.add(101)
    session = Session(account, OWNER, "test", tokens(), lambda _: b"s" * 32, tg.run,
                      RuReadAdmission(), ())
    async with store_for(account, tmp_path, journal) as store:
        async def run(name, **args):
            return await session.run(name, INPUTS[name](**args), store)

        page = await run("messages", peer_ref=target(
            source, "saved" if source == owner else "person",
        ))
        ref = next(x["message_ref"] for x in page["items"] if x["message_id"] == 17)
        preview = await run(
            "forward_prepare", request_key="saved-copy", message_refs=[ref],
            peer_ref=target(destination, "saved" if destination == owner else "person"),
        )
        sent = await run("text_execute", approval=preview["approval"])
        assert sent["state"] == ("succeeded" if case == "direct" else "unknown")
        tg.hide.clear()
        verified = await run("text_result", operation_id=preview["operation_id"], reconcile=True)
        if case in {"direct", "reconcile"}:
            assert verified["state"] == "succeeded"
            assert verified["telegram_message_ids"] == [101]
        else:
            assert verified["state"] == "unknown"
        assert await run("text_execute", approval=preview["approval"]) == verified
        assert len(tg.forwards) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize("fault", ["ok", "before_album", "text_lost", "album_lost", "changed"])
async def test_ordered_packet(account, fault, journal, tmp_path, monkeypatch):
    from hashlib import sha256

    from app.personal_telegram import mtproto_media
    from app.personal_telegram.command_scope import utc_now
    from app.personal_telegram.rx_telegram import Upload
    from telethon.tl import functions, types

    from test_personal_ru_history import NOW, message, target, tokens

    class Files(Telegram):
        def __init__(self):
            super().__init__()
            self.intro_reads = 0
            self.albums = []

        async def get_messages(self, peer, *, ids=None, limit=None, **kw):
            if ids is None:
                return self.rows[:1]
            if ids == 101:
                self.intro_reads += 1
                if self.intro_reads == 2:
                    if fault == "before_album":
                        raise OSError
                    if fault == "changed":
                        self.rows[-1].message = "edited"
            return await super().get_messages(peer, ids=ids)

        async def upload_file(self, data, *, file_name):
            return types.InputFile(int(file_name[0]), 1, file_name, "fixture")

        def media(self, num):
            doc = types.Document(num, 2, b"x", NOW, "application/pdf", 3, 2,
                                 [types.DocumentAttributeFilename(f"{num}.pdf")])
            return types.MessageMediaDocument(document=doc)

        async def __call__(self, request):
            if isinstance(request, functions.messages.UploadMediaRequest):
                return self.media(request.media.file.id)
            if not isinstance(request, functions.messages.SendMultiMediaRequest):
                return await super().__call__(request)
            self.albums.append(request)
            if fault == "album_lost":
                raise TimeoutError
            updates = []
            for n, item in enumerate(request.multi_media, 1):
                assert item.media.id.id == n
                self.rows.append(message(200+n, types.PeerUser(BY), out=True, text=item.message,
                                         date=utc_now(), media=self.media(n), grouped_id=7))
                updates.append(types.UpdateMessageID(200+n, item.random_id))
            return types.Updates(updates, [], [], NOW, 1)

    async def files(query, hosts):
        return [Upload(f"{i}.pdf", "application/pdf", sha256(b"doc").hexdigest(), b"doc")
                for i in [1, 2]]

    monkeypatch.setattr(mtproto_media, "download_work_files", files)
    tg = Files()
    tg.lose_receipt = fault == "text_lost"
    session = Session(account, OWNER, "test", tokens(), lambda _: b"r" * 32, tg.run,
                      RuReadAdmission(), ())
    async with store_for(account, tmp_path, journal) as store:
        async def run(name, **args):
            return await session.run(name, INPUTS[name](**args), store)

        params = dict(
            peer_ref=target(types.PeerUser(BY), "person"), request_key="ordered",
            payload={"kind": "album", "text": "Standalone", "items": [
                {"kind": "document", "caption": "First"}, {"kind": "document"}]},
            files=[{"download_url": f"https://files.oaiusercontent.com/fixture?key={i}",
                    "file_id": f"file_fixture{i}", "file_name": f"{i}.pdf"} for i in [1, 2]],
        )
        draft = await run("media_prepare", **params)
        assert draft["sequence"] == ["text", "album"]
        params["approval"] = draft["approval"]
        changed = dict(params, payload={**params["payload"], "text": "new"})
        with pytest.raises(RuntimeError, match="approval_changed"):
            await run("media_execute", **changed)
        assert tg.sent == []
        receipt = await run("media_execute", **params)
        check = {"operation_id": draft["operation_id"]}
        assert await run("media_result", **check) == receipt
        if fault == "before_album":
            assert receipt["retryable"] and receipt["delivery_status"] == "partial"
            assert receipt["telegram_message_ids"] == [101]
            assert not tg.albums
            receipt = await run("media_execute", **params)
        if fault in {"ok", "before_album"}:
            assert receipt["state"] == "succeeded", receipt
            assert receipt["telegram_message_ids"] == [101, 201, 202]
        elif fault == "changed":
            assert receipt["state"] == "rejected" and not receipt["retryable"]
        else:
            assert receipt["state"] == "unknown" and not receipt["retryable"]
            if fault == "text_lost":
                proof = await run("media_result", **check, reconcile=True)
                assert proof["reconciliation"]["reason"] == "media_intro_unconfirmed"
        assert await run("media_execute", **params) == receipt
        assert len(tg.sent) == 1 and tg.sent[0].message == "Standalone"
        assert len(tg.albums) == int(fault not in {"text_lost", "changed"})


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
async def test_paid_search_is_explicit_only_inside_owner_scope(account, monkeypatch):
    config = settings()
    workspace = "mark-personal"
    accounts = frozenset({TELEGRAM_MARK_RU_ACCOUNT_ID})

    async def authorize(**kwargs):
        assert kwargs["required_scope"] == OWNER_SCOPE
        if not kwargs["authorization"]:
            raise mtproto_mcp.McpOAuthError(error="invalid_token", description="fixture")
        return Principal(
            "fixture-owner", "oauth2", frozenset({OWNER_SCOPE}),
            AccessScope(workspace, accounts, frozenset()),
        )

    def no_bridge(*args, **kwargs):
        pytest.fail("disabled paid search must not reach a bridge")

    monkeypatch.setattr(mtproto_mcp, "authenticate_mcp_oauth", authorize)
    monkeypatch.setattr(mtproto_mcp.httpx, "AsyncClient", no_bridge)

    async def reject(op, args, authorization="Bearer fixture"):
        envelope = await mtproto_mcp.call(
            config, 1, PREFIX + op, {"account": account, **args}, authorization,
        )
        result = envelope["result"]
        assert result["isError"] and result["structuredContent"]["sent"] is False
        return result

    args = {"peer_ref": "fixture", "paid": True}
    for op in ("dialogs", "messages", "inbox", "saved", "saved_get", "saved_list",
               "channel_posts", "channel_summary"):
        assert "paid" not in INPUTS[op].model_json_schema()["properties"]
        denied = await reject(op, args)
        assert denied["structuredContent"] == {
            "error": "invalid_arguments", "reason": "paid_operation_not_enabled", "sent": False,
        }
        assert denied["content"] == [{"type": "text", "text": "paid_operation_not_enabled"}]

    for value in (False, 1, "true", None):
        invalid = await reject("messages", {"peer_ref": "fixture", "paid": value})
        assert invalid["structuredContent"] == {"error": "invalid_arguments", "sent": False}
    for op in ("text_prepare", "attachment"):
        invalid = await reject(op, args)
        assert invalid["structuredContent"] == {"error": "invalid_arguments", "sent": False}

    for authorization, scope, permitted in (
        (None, "mark-personal", accounts),
        ("Bearer fixture", "other", accounts),
        ("Bearer fixture", "mark-personal", frozenset()),
    ):
        workspace, accounts = scope, permitted
        result = await reject("messages", args, authorization)
        assert result == await reject("messages", {"peer_ref": "fixture"}, authorization)
        code = "invalid_token" if not authorization else "mtproto_scope_denied"
        assert result["structuredContent"]["error"] == code
