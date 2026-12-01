"""Exercise the fixed Telegram boundary and durable RX receipts with synthetic data."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from uuid import uuid4

import pytest
from app.api.personal_product_mcp import PRODUCT_OWNER_SCOPE, rx_tools
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.command_scope import CommandRuntimeError, RuCommandScope
from app.personal_telegram.command_store import (
    CommandPayloadCipher,
    PersonalRuntimeBase,
    RuntimeBindingRow,
    SqlCommandStore,
)
from app.personal_telegram.rx_bridge import RxBridge, _text_digest
from app.personal_telegram.rx_contract import RX_CHUNK, RX_EXECUTE, RxHistory, RxPayload, RxSend
from app.personal_telegram.rx_operations import (
    RxOperations,
    RxTokens,
    WorkFileOriginError,
    check_work_file_origin,
    digest,
)
from app.personal_telegram.rx_telegram import TelegramRx, Upload, _file
from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.tl import functions, types

OWNER = 41
BOT = 72
NOW = datetime.now(UTC)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def message(identifier, *, out=False, body="test", peer=BOT):
    return types.Message(
        id=identifier,
        peer_id=types.PeerUser(peer),
        from_id=types.PeerUser(OWNER if out else BOT),
        date=NOW,
        message=body,
        out=out,
    )


class Telegram:
    def __init__(self):
        self.messages = [
            message(503, body="Ответ RX"),
            message(502, out=True, body="/rx_acceptance"),
            message(499),
            message(497),
        ]
        self.requests = []

    async def upload_file(self, data, *, file_name):
        assert data
        return types.InputFile(1, 1, file_name, "checksum")

    async def __call__(self, request):
        self.requests.append(request)
        if isinstance(request, functions.contacts.ResolveUsernameRequest):
            self.username = request.username
            return SimpleNamespace(
                users=[types.User(id=BOT, bot=True, access_hash=15)],
                peer=types.PeerUser(BOT),
            )
        if isinstance(request, functions.messages.SendMessageRequest):
            return types.UpdateShortSentMessage(id=502, pts=1, pts_count=1, date=NOW)
        if isinstance(request, functions.messages.GetBotCallbackAnswerRequest):
            return SimpleNamespace(message="Каталог")
        raise AssertionError(request)

    async def get_messages(
        self, peer, *, ids=None, limit=1, offset_id=0, min_id=0, max_id=0, search=None
    ):
        assert peer.user_id == BOT
        if ids:
            return next((msg for msg in self.messages if msg.id == ids), None)
        # Descending Telethon history uses max(offset_id, max_id) as the request offset.
        boundary = max(offset_id, max_id)
        return [
            msg
            for msg in self.messages
            if (not boundary or msg.id < boundary)
            and msg.id > min_id and (not search or search in msg.message)
        ][:limit]


@pytest.mark.anyio
async def test_telegram_upload_preserves_round_video_voice_and_animated_sticker():
    dialog = TelegramRx(Telegram(), OWNER, BOT, lambda _: "token", lambda _: {})
    clip = Upload("silent.mp4", "video/mp4", "fixture", b"mp4")
    video = await dialog.upload("video", 2, 320, 240, clip)
    assert video.nosound_video and video.attributes[1].supports_streaming
    assert (video.attributes[1].w, video.attributes[1].h) == (320, 240)
    note = await dialog.upload("video_note", 2, 240, 240, clip)
    assert note.nosound_video and note.attributes[1].round_message
    posted = message(504, out=True)
    posted.media = types.MessageMediaDocument(document=types.Document(
        81, 1, b"file", NOW, "video/mp4", 3, 1,
        [*note.attributes, types.DocumentAttributeAnimated()],
    ))
    assert _file(posted)[0] == "video_note"
    voice = await dialog.upload("voice", 2, 0, 0, Upload(
        "sample.ogg", "application/octet-stream", "fixture", b"OggSfixture",
    ))
    assert voice.mime_type == "audio/ogg" and voice.attributes[1].voice
    sticker = await dialog.upload("sticker", 0, 0, 0, Upload(
        "sample.tgs", "application/octet-stream", "fixture", b"\x1f\x8bfixture",
    ))
    assert sticker.mime_type == "application/x-tgsticker"
    assert isinstance(sticker.attributes[1], types.DocumentAttributeSticker)


def test_album_video_dimensions_are_optional_and_keep_old_fingerprints():
    base = {"kind": "video", "caption": "Example", "duration": 2}
    album = RxPayload(kind="album", items=[base, {"kind": "photo"}])
    assert album.model_dump()["items"][0] == base
    sized = RxPayload(kind="album", items=[
        {**base, "width": 320, "height": 240}, {"kind": "photo"},
    ])
    assert sized.model_dump()["items"][0] == {**base, "width": 320, "height": 240}


@pytest.mark.anyio
async def test_ru_text_reply_history_and_catalog():
    client = Telegram()
    tokens = RxTokens(b"k" * 32, BOT, "work")
    telegram = TelegramRx(client, OWNER, BOT, tokens.encode, tokens.decode)
    await telegram.resolve()
    assert client.username == "ErexoBot"
    ids, extra = await telegram.send(RxPayload(kind="text", text="/rx_acceptance"), [], [123], None)
    assert ids == [502] and extra == {}
    assert client.requests[-1].random_id == 123
    read = await telegram.history(RxHistory(after_id=502))
    assert [(msg["sender"], msg["message_id"], msg["text"]) for msg in read["messages"]] == [
        ("@ErexoBot", 503, "Ответ RX"),
    ]
    page = await telegram.history(RxHistory(limit=2))
    assert [msg["message_id"] for msg in page["messages"]] == [503, 502]
    client.messages.insert(0, message(504))
    older = await telegram.history(RxHistory(limit=2, cursor=page["next_cursor"]))
    assert [msg["message_id"] for msg in older["messages"]] == [499, 497]
    assert older["next_cursor"] is None
    client.messages[1].reply_markup = types.ReplyInlineMarkup(
        [
            types.KeyboardButtonRow([types.KeyboardButtonCallback("Каталог", b"catalog")]),
        ]
    )
    click = RxPayload(kind="button", button_message_id=503)
    _, _, approval = await telegram.button(click)
    assert approval["label"] == "Каталог"
    ids, outcome = await telegram.send(click, [], [124], approval)
    assert ids == [] and outcome["callback"] is True
    assert client.requests[-1].msg_id == 503
    with pytest.raises(CommandRuntimeError, match="rx_button_changed"):
        await telegram.send(click, [], [124], {**approval, "label": "Some other button"})


@pytest.mark.anyio
async def test_wrong_peer_and_foreign_message_are_rejected():
    client = Telegram()
    tokens = RxTokens(b"k" * 32, BOT, "work")
    wrong = TelegramRx(client, OWNER, BOT + 1, tokens.encode, tokens.decode)
    with pytest.raises(CommandRuntimeError, match="rx_peer_mismatch"):
        await wrong.resolve()
    right = TelegramRx(client, OWNER, BOT, tokens.encode, tokens.decode)
    await right.resolve()
    client.messages[0] = message(503, peer=52)
    with pytest.raises(CommandRuntimeError, match="rx_message_not_found"):
        await right.history(RxHistory(message_id=503))


def test_owner_tool_schema_and_utf16_contract():
    tools = {tool["name"]: tool for tool in rx_tools()}
    assert all(
        tool["securitySchemes"][0]["scopes"] == [PRODUCT_OWNER_SCOPE] for tool in tools.values()
    )
    assert tools[RX_EXECUTE]["annotations"]["readOnlyHint"] is False
    assert tools[RX_EXECUTE]["_meta"]["openai/fileParams"] == ["files"]
    assert tools[RX_CHUNK]["_meta"]["ui"]["visibility"] == ["app"]
    Rp = RxPayload(kind="text", text="🙂x", entities=[{"type": "bold", "offset": 2, "length": 1}])
    assert Rp.entities[0].offset == 2
    with pytest.raises(ValidationError):
        RxPayload(kind="text", text="🙂x", entities=[{"type": "bold", "offset": 1, "length": 1}])


def test_work_file_origin_pins_the_hostname_and_redacts_the_signed_url():
    check_work_file_origin("https://files.oaiusercontent.com/file?sig=sample", ())
    alternate = "https://storage.blob.core.windows.net/private/file?sig=sample"
    with pytest.raises(WorkFileOriginError, match="rx_work_file_host_unconfigured") as error:
        check_work_file_origin(alternate, ())
    assert error.value.host == "storage.blob.core.windows.net"
    assert "sig" not in str(error.value)
    check_work_file_origin(alternate, (error.value.host,))
    allowed = ("region-one.oaiusercontent.com", "region-two.oaiusercontent.com")
    for host in allowed:
        check_work_file_origin(f"https://{host}/file?sig=sample", allowed)
    with pytest.raises(WorkFileOriginError, match="rx_untrusted_work_file") as unknown:
        check_work_file_origin("https://region-three.oaiusercontent.com/file?sig=sample", allowed)
    assert unknown.value.host == "region-three.oaiusercontent.com"
    with pytest.raises(CommandRuntimeError, match="rx_untrusted_work_file"):
        check_work_file_origin("https://files.oaiusercontent.com@other.example/f?sig=sample", ())
    with pytest.raises(CommandRuntimeError, match="rx_untrusted_work_file"):
        check_work_file_origin("https://files.oaiusercontent.com/file", ())


def test_all_structured_formats_serialize_on_the_pinned_mtproto_layer():
    payloads = [
        RxPayload(kind="dice"),
        RxPayload(kind="contact", phone="+15550100101", first_name="Fixture"),
        RxPayload(kind="location", latitude=10, longitude=20),
        RxPayload(kind="live_location", latitude=10, longitude=20),
        RxPayload(kind="venue", latitude=10, longitude=20, title="Fixture", address="Example"),
        RxPayload(kind="poll", text="Test?", options=["A", "B"]),
        RxPayload(kind="quiz", text="Test?", options=["A", "B"], correct_option=0),
    ]
    assert all(bytes(TelegramRx.structured_media(payload)) for payload in payloads)


@pytest.mark.anyio
async def test_journal_holds_unknown_and_never_repeats_the_same_send():
    binding = uuid4()
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.run_sync(PersonalRuntimeBase.metadata.create_all)
        db = async_sessionmaker(engine, expire_on_commit=False)
        scope = RuCommandScope("mark-personal", TELEGRAM_MARK_RU_ACCOUNT_ID, binding, "test")
        async with db.begin() as session:
            session.add(
                RuntimeBindingRow(
                    id=binding,
                    workspace=scope.workspace,
                    account_id=str(scope.account_id),
                    owner_subject=scope.owner_subject,
                    session_generation=1,
                    ciphertext=b"opaque",
                    revision=1,
                    key_version="v1",
                    custody_state="prepared",
                )
            )
        store = SqlCommandStore(
            db, scope=scope, payload_cipher=CommandPayloadCipher(Fernet.generate_key())
        )
        tokens = RxTokens(b"k" * 32, BOT, "work")
        journal = RxOperations(store, tokens, b"signing", "work")
        payload = RxSend(direction="ru_to_rx", payload=RxPayload(kind="text", text="Hello"))
        preview = journal.preview(payload, [], None)
        operation, _ = journal.validate(preview["approval"], payload, [])
        changed = payload.model_copy(update={"payload": RxPayload(kind="text", text="Changed")})
        with pytest.raises(CommandRuntimeError, match="rx_approval_payload_changed"):
            journal.validate(preview["approval"], changed, [])
        with pytest.raises(CommandRuntimeError, match="rx_reference_invalid_or_expired"):
            RxTokens(b"k" * 32, BOT, "another-client").decode(preview["approval"])
        assert journal.random_ids(operation, 2) == journal.random_ids(operation, 2)
        assert len(set(journal.random_ids(operation, 2))) == 2
        assert await journal.reserve(operation, digest(payload, []), "ru_to_rx", 1, "text") is None
        running = await journal.reserve(operation, digest(payload, []), "ru_to_rx", 1, "text")
        assert running is not None and running["state"] == "running"
        await journal.finish(operation, state="unknown", code="rx_delivery_unknown")
        with pytest.raises(CommandRuntimeError, match="rx_delivery_reconciliation_required"):
            await journal.reserve(uuid4(), digest(payload, []), "ru_to_rx", 1, "text")
    finally:
        await engine.dispose()


def test_independent_rx_readback_does_not_guess_on_two_identical_messages():
    context = {"after_id": 100, "kind": "text", "text_digest": _text_digest("Independent")}
    incoming = {"message_id": 101, "direction": "rx_to_ru", "kind": "text", "text": "Independent"}
    older = {**incoming, "message_id": 99}
    assert RxBridge.match_rich([incoming, older], context) == [101]
    assert RxBridge.match_rich([{**incoming, "message_id": 102}, incoming], context) == []
