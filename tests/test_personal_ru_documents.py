"""Verify exact RU document delivery, uncertain outcomes and partial retries."""

import asyncio
import subprocess
from datetime import timedelta
from io import BytesIO
from types import SimpleNamespace
from uuid import UUID

import httpx
import pytest
from app.api.personal_product_mcp import product_tools
from app.core.config import Settings
from app.personal_telegram import rx_operations
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import (
    CommandPayloadCipher,
    RuntimeOperationRow,
    SqlCommandStore,
)
from app.personal_telegram.ru_document_bridge import RuDocumentBridge
from app.personal_telegram.ru_document_journal import RuDocumentJournal
from app.personal_telegram.ru_text_contract import (
    DOCUMENT_EXECUTE,
    DOCUMENT_PREPARE,
    DOCUMENT_RESULT,
    VIDEO_EXECUTE,
    VIDEO_PREPARE,
    VIDEO_RESULT,
    DocumentExecute,
    DocumentPrepare,
    DocumentResult,
    VideoExecute,
    VideoPrepare,
    VideoResult,
)
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_contract import WorkFile
from app.personal_telegram.rx_operations import RxTokens
from pypdf import PdfWriter
from telethon.errors import ChatSendVideosForbiddenError
from telethon.tl import functions, types

from test_personal_by_dialog import journal as journal_fixture
from test_personal_command_grants_postgres import pg_grants as pg_grants_fixture
from test_personal_ru_history import BOT, BY, NOW, OWNER, message, target

journal = journal_fixture
pg_grants = pg_grants_fixture


@pytest.fixture
def anyio_backend():
    return "asyncio"


class DocumentTelegram:
    def __init__(self, peer_id=BOT):
        self.peer_id = peer_id
        self.uploads = {}
        self.documents = {}
        self.upload_requests = []
        self.sends = []
        self.history = []
        self.denied = False
        self.lose_response = False
        self.show_lost_send = True
        self.readback_available = True
        self.entered = asyncio.Event()
        self.proceed = asyncio.Event()
        self.proceed.set()

    async def get_entity(self, peer):
        bot = peer.user_id == BOT
        return types.User(
            peer.user_id, bot=bot, username="SyntheticTestBot" if bot else "SyntheticPerson",
            first_name="Synthetic", last_name="Contact",
        )

    async def get_messages(self, peer, *, ids=None, min_id=0, limit=1, offset_id=0):
        assert peer.user_id == self.peer_id
        if self.sends and not self.readback_available:
            raise TimeoutError
        if ids is not None:
            return next((row for row in self.history if row.id == ids), None)
        return [
            row for row in reversed(self.history)
            if row.id > min_id and (not offset_id or row.id < offset_id)
        ][:limit]

    async def upload_file(self, data, *, file_name):
        upload = types.InputFile(len(self.uploads) + 1, 1, file_name, "fixture")
        self.uploads[upload.id] = data
        return upload

    async def __call__(self, request):
        assert request.peer.user_id == self.peer_id
        if isinstance(request, functions.messages.UploadMediaRequest):
            assert bool(request.media.force_file) == (self.peer_id == BOT)
            self.upload_requests.append(request)
            doc_id = 100 + request.media.file.id
            document = types.Document(
                doc_id, 200, b"synthetic", NOW, request.media.mime_type,
                len(self.uploads[request.media.file.id]), 1, request.media.attributes,
            )
            self.documents[doc_id] = document
            return types.MessageMediaDocument(document=document)
        assert isinstance(request, functions.messages.SendMediaRequest)
        self.sends.append(request)
        self.entered.set()
        await self.proceed.wait()
        if self.denied:
            raise ChatSendVideosForbiddenError(request)
        document = self.documents[request.media.id.id]
        msg_id = 1000 + len(self.sends)
        if not self.lose_response or self.show_lost_send:
            self.history.append(message(
                msg_id, types.PeerUser(self.peer_id), sender=types.PeerUser(OWNER), out=True,
                text=request.message, media=types.MessageMediaDocument(document=document),
            ))
        if self.lose_response:
            raise TimeoutError
        return types.Updates(
            [types.UpdateMessageID(msg_id, request.random_id)], [], [], NOW, 1,
        )

    async def run(self, action):
        return await action(TelegramRuText(self, owner_id=OWNER, by_id=BY, group_id=None))


@pytest.fixture
def work_files(monkeypatch):
    files = []
    bodies = {}
    for index, name in enumerate(("Тест A.pdf", "Test B.pdf"), 1):
        filename = f"synthetic-{index}.pdf"
        writer = PdfWriter()
        writer.add_blank_page(80, 90 + index)
        data = BytesIO()
        writer.write(data)
        bodies[f"/{filename}"] = data.getvalue()
        files.append(WorkFile(
            download_url=f"https://files.oaiusercontent.com/{filename}?test=1",
            file_id=f"file_fixture{index}", file_name=name, mime_type="application/pdf",
        ))

    def respond(request):
        data = bodies.get(request.url.path)
        return httpx.Response(200, content=data) if data else httpx.Response(404)

    client = httpx.AsyncClient
    monkeypatch.setattr(rx_operations.httpx, "AsyncClient", lambda **kwargs: client(
        transport=httpx.MockTransport(respond), **kwargs,
    ))
    return files, bodies


def new_bridge(journal, *, video=False):
    tg = DocumentTelegram(BY if video else BOT)
    bridge = RuDocumentBridge(
        RuDocumentJournal(journal.store, RxTokens(b"a" * 32, OWNER, "owner"), b"stable", "owner"),
        RxTokens(b"k" * 32, OWNER, "owner"), tg.run, rx_id=BOT, file_hosts=(), video=video,
    )
    return tg, bridge


def prepare(files, *, key="docs-demo", captions=None):
    return DocumentPrepare(
        request_key=key, peer_ref=target(types.PeerUser(BOT), "bot"),
        files=files, captions=captions,
    )


def test_work_file_inputs_use_the_existing_owner_confirmation_surface():
    from app.api.personal_product_mcp import MCP_RESOURCE

    settings = Settings(
        _env_file=None, GATE_ENV="production", GATE_MCP_ENABLED=True,
        MCP_PUBLIC_RESOURCE_URL=MCP_RESOURCE, GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN="q" * 43,
        MCP_AUTH_MODE="oauth", MCP_AUTHORIZATION_SERVER="https://oauth.example",
        MCP_OAUTH_JWKS_URL="https://oauth.example/jwks.json",
    )
    tools = {tool["name"]: tool for tool in product_tools(settings)}
    for name in (DOCUMENT_PREPARE, DOCUMENT_EXECUTE, VIDEO_PREPARE, VIDEO_EXECUTE):
        assert tools[name]["_meta"]["openai/fileParams"] == ["files"]
        assert tools[name]["securitySchemes"] == [
            {"type": "oauth2", "scopes": ["gate:personal:owner"]},
        ]
    assert tools[DOCUMENT_EXECUTE]["annotations"]["openWorldHint"]
    assert tools[DOCUMENT_RESULT]["annotations"]["readOnlyHint"]
    assert tools[VIDEO_EXECUTE]["annotations"]["openWorldHint"]
    assert tools[VIDEO_RESULT]["annotations"]["readOnlyHint"]
    assert tools[VIDEO_PREPARE]["inputSchema"]["properties"]["files"]["maxItems"] == 1


@pytest.mark.anyio
async def test_single_pdf_receipt_and_bot_reply_are_distinct(journal, work_files):
    files, bodies = work_files
    tg, bridge = new_bridge(journal)
    draft = await bridge.call(prepare(files[:1]))
    assert draft["account"] == "RU" and draft["recipient"]["username"] == "SyntheticTestBot"
    assert not tg.uploads and not tg.sends
    item, = draft["items"]
    assert item["filename"] == "Тест A.pdf" and item["size"] == len(bodies["/synthetic-1.pdf"])
    assert item["caption"] == "" and item["delivery_status"] == "pending"
    operation = UUID(hex=draft["operation_id"].removeprefix("ru_text_"))
    async with bridge.journal.edit(operation) as (_, payload):
        payload["file_ids"] = [files[0].file_id]
    with pytest.raises(CommandRuntimeError, match="ru_document_files_changed"):
        await bridge.call(DocumentExecute(approval=draft["approval"], files=files[1:]))
    reupload = files[0].model_copy(update={"file_id": "file_new_upload"})
    execute = DocumentExecute(approval=draft["approval"], files=[reupload])
    sent = await bridge.call(execute)
    assert sent["telegram_message_ids"] == [1001]
    assert sent["bot_replies"] == {"status": "not_checked", "messages": []}
    repeat = await bridge.call(execute)
    assert repeat == sent and len(tg.sends) == 1
    tg.history.extend([
        message(1002, types.PeerUser(BOT), sender=types.PeerUser(BOT), text="Parsed fixture",
                reply_to=types.MessageReplyHeader(reply_to_msg_id=1001)),
        message(1003, types.PeerUser(BOT), sender=types.PeerUser(BOT), text="Unlinked"),
    ])
    with_replies = await bridge.call(DocumentResult(
        operation_id=sent["operation_id"], check_bot_replies=True,
    ))
    assert with_replies["telegram_message_ids"] == [1001]
    assert with_replies["bot_replies"]["messages"] == [
        {"telegram_message_id": 1002, "text": "Parsed fixture", "document_message_id": 1001},
        {"telegram_message_id": 1003, "text": "Unlinked", "document_message_id": None},
    ]


@pytest.mark.anyio
async def test_two_pdfs_send_in_order_and_retry_only_the_failed_document(journal, work_files):
    files, bodies = work_files
    tg, bridge = new_bridge(journal)
    query = prepare(files, captions=["Первая подпись", "Вторая подпись"])
    draft = await bridge.call(query)
    with pytest.raises(CommandRuntimeError, match="request_key_payload_conflict"):
        await bridge.call(prepare(files, captions=["Так нельзя", "Вторая подпись"]))
    reuploads = [
        file.model_copy(update={
            "file_id": f"file_execute_{index}",
            "download_url": file.download_url.replace("test=1", "test=2"),
        })
        for index, file in enumerate(files)
    ]
    repeated_draft = await bridge.call(query.model_copy(update={"files": reuploads}))
    assert repeated_draft["operation_id"] == draft["operation_id"]
    assert repeated_draft["items"] == draft["items"]
    data = bodies["/synthetic-2.pdf"]
    bodies["/synthetic-2.pdf"] = data[:-1] + bytes([data[-1] ^ 1])
    execute = DocumentExecute(approval=draft["approval"], files=reuploads)
    partial = await bridge.call(execute)
    assert partial["retryable"] and partial["telegram_message_ids"] == [1001]
    assert [item["delivery_status"] for item in partial["items"]] == ["delivered", "failed"]
    assert partial["items"][1]["error"] == "ru_document_files_changed"
    assert len(tg.uploads) == 1 and len(tg.sends) == 1
    bodies["/synthetic-1.pdf"] = b"the already delivered file is no longer available"
    bodies["/synthetic-2.pdf"] = data
    retry = execute.model_copy(update={"files": [
        file.model_copy(update={"file_id": f"file_retry_{index}"})
        for index, file in enumerate(reuploads)
    ]})
    finished = await bridge.call(retry)
    assert finished["state"] == "succeeded"
    assert finished["telegram_message_ids"] == [1001, 1002]
    assert [item["filename"] for item in finished["items"]] == ["Тест A.pdf", "Test B.pdf"]
    assert [request.message for request in tg.sends] == ["Первая подпись", "Вторая подпись"]
    assert len({request.random_id for request in tg.sends}) == 2
    assert await bridge.call(query.model_copy(update={"files": reuploads})) == finished
    assert await bridge.call(execute) == finished
    assert len(tg.uploads) == 2 and len(tg.sends) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("posted", [False, True])
async def test_unknown_send_uses_chat_history_and_never_resends(journal, work_files, posted):
    files, _ = work_files
    tg, bridge = new_bridge(journal)
    tg.lose_response = True
    tg.show_lost_send = posted
    tg.readback_available = False
    draft = await bridge.call(prepare(files[:1]))
    execute = DocumentExecute(approval=draft["approval"], files=files[:1])
    unknown = await bridge.call(execute)
    assert unknown["state"] == "unknown"
    assert not unknown["retryable"] and unknown["telegram_message_ids"] == []
    tg.readback_available = True
    result = await bridge.call(DocumentResult(operation_id=draft["operation_id"]))
    assert result["state"] == ("succeeded" if posted else "unknown")
    assert result["telegram_message_ids"] == ([1001] if posted else [])
    assert await bridge.call(execute) == result
    assert len(tg.sends) == 1


@pytest.mark.anyio
async def test_partial_retry_renews_an_expired_approval_for_the_same_batch(journal, work_files):
    files, bodies = work_files
    tg, bridge = new_bridge(journal)
    query = prepare(files)
    draft = await bridge.call(query)
    execute = DocumentExecute(approval=draft["approval"], files=files)
    missing = bodies.pop("/synthetic-2.pdf")
    assert (await bridge.call(execute))["telegram_message_ids"] == [1001]
    operation = UUID(hex=draft["operation_id"].removeprefix("ru_text_"))
    async with journal.store.sessions.begin() as db:
        row = await db.get(RuntimeOperationRow, operation)
        row.expires_at = utc_now() - timedelta(seconds=1)
    renewed = await bridge.call(query)
    assert renewed["operation_id"] == draft["operation_id"]
    assert renewed["telegram_message_ids"] == [1001]
    with pytest.raises(CommandRuntimeError, match="ru_text_approval_invalid"):
        await bridge.call(execute)
    bodies["/synthetic-2.pdf"] = missing
    receipt = await bridge.call(execute.model_copy(update={"approval": renewed["approval"]}))
    assert receipt["telegram_message_ids"] == [1001, 1002]
    assert len(tg.sends) == 2


@pytest.mark.anyio
async def test_postgres_concurrent_replay_has_one_sender(pg_grants, work_files):
    files, _ = work_files
    store = SqlCommandStore(
        pg_grants.sessions, scope=pg_grants.scope,
        payload_cipher=CommandPayloadCipher(pg_grants.key),
    )
    tg, bridge = new_bridge(SimpleNamespace(store=store))
    draft = await bridge.call(prepare(files[:1]))
    execute = DocumentExecute(approval=draft["approval"], files=files[:1])
    tg.proceed.clear()
    sending = asyncio.create_task(bridge.call(execute))
    try:
        await asyncio.wait_for(tg.entered.wait(), timeout=3)
        repeated = await bridge.call(execute)
        assert repeated["state"] == "running"
        assert len(tg.sends) == 1
    finally:
        tg.proceed.set()
        sent = await sending
    assert sent["telegram_message_ids"] == [1001]
    assert await bridge.call(execute) == sent
    assert len(tg.sends) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("has_audio", [False, True])
async def test_ru_video_is_native_and_has_a_durable_receipt(
    journal, work_files, tmp_path, has_audio,
):
    files, bodies = work_files
    path = tmp_path / "synthetic.mp4"
    audio = ["-f", "lavfi", "-i", "sine=frequency=440"] if has_audio else []
    subprocess.run(
        ["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=size=48x84",
         *audio, "-t", "1.2", "-c:v", "libx264", "-movflags", "+faststart", str(path)],
        check=True, timeout=15,
    )
    data = path.read_bytes()
    url_path = "/synthetic-1.pdf"
    bodies[url_path] = data
    file = files[0].model_copy(update={"file_name": "Проверка.mp4"})
    query = VideoPrepare(
        request_key="one-video", peer_ref=target(types.PeerUser(BY), "person"),
        files=[file], caption="Проверка видео в личном чате",
    )
    tg, bridge = new_bridge(journal, video=True)
    with pytest.raises(CommandRuntimeError, match="ru_video_person_required"):
        await bridge.call(query.model_copy(update={"peer_ref": target(types.PeerUser(BOT), "bot")}))
    draft = await bridge.call(query)
    assert draft["action"] == "video" and draft["account"] == "RU"
    assert draft["recipient"]["verified_owner_by"] is True
    (item,) = draft["items"]
    assert item["filename"] == "Проверка.mp4" and item["size"] == len(data)
    assert (item["width"], item["height"], item["duration"]) == (48, 84, 1.2)
    assert item["caption"] == query.caption and item["has_audio"] is has_audio
    assert not tg.uploads and not tg.sends
    with pytest.raises(CommandRuntimeError, match="request_key_payload_conflict"):
        await bridge.call(query.model_copy(update={"caption": "Другая подпись"}))
    execute = VideoExecute(approval=draft["approval"], files=[file])
    bodies[url_path] = data[:-1] + bytes([data[-1] ^ 1])
    with pytest.raises(CommandRuntimeError, match="request_key_payload_conflict"):
        await bridge.call(query)
    changed = await bridge.call(execute)
    assert changed["state"] == "rejected" and changed["error"] == "ru_document_files_changed"
    assert not tg.uploads and not tg.sends
    bodies[url_path] = data
    tg.lose_response = True
    tg.readback_available = False
    unknown = await bridge.call(execute)
    assert unknown["state"] == "unknown" and not unknown["retryable"]
    assert len(tg.sends) == 1
    (upload,) = tg.upload_requests
    assert upload.media.mime_type == "video/mp4"
    assert bool(upload.media.nosound_video) is not has_audio
    video = upload.media.attributes[1]
    assert isinstance(video, types.DocumentAttributeVideo) and video.supports_streaming
    assert bool(video.nosound) is not has_audio
    tg.readback_available = True
    result = await bridge.call(VideoResult(operation_id=draft["operation_id"]))
    assert result["state"] == "succeeded" and result["telegram_message_ids"] == [1001]
    assert tg.history[0].message == query.caption
    assert await bridge.call(execute) == result
    assert len(tg.sends) == 1


@pytest.mark.anyio
async def test_ru_video_rejects_bad_bytes_and_reports_telegram_video_denial(
    journal, work_files, monkeypatch,
):
    from app.personal_telegram import ru_document_bridge

    files, _ = work_files
    file = files[0].model_copy(update={"file_name": "synthetic.mp4"})
    query = VideoPrepare(
        request_key="invalid-video", peer_ref=target(types.PeerUser(BY), "person"), files=[file],
    )
    tg, bridge = new_bridge(journal, video=True)
    with pytest.raises(CommandRuntimeError, match="ru_video_mp4_unreadable"):
        await bridge.call(query)
    assert not tg.uploads and not tg.sends

    async def probe(_):
        return {"duration": 1.0, "width": 48, "height": 84, "has_audio": False,
                "supports_streaming": True}

    monkeypatch.setattr(ru_document_bridge, "probe_mp4", probe)
    draft = await bridge.call(query)
    tg.denied = True
    receipt = await bridge.call(VideoExecute(approval=draft["approval"], files=[file]))
    assert receipt["state"] == "rejected"
    assert receipt["error"] == "ru_video_chat_send_videos_forbidden"
    assert not receipt["telegram_message_ids"] and not tg.history


@pytest.mark.anyio
async def test_bot_reply_behind_outgoing_page_and_new_pause(journal, work_files, monkeypatch):
    from telethon.errors import FloodWaitError

    files, _ = work_files
    tg, bridge = new_bridge(journal)
    draft = await bridge.call(prepare(files[:1]))
    sent = await bridge.call(DocumentExecute(approval=draft["approval"], files=files[:1]))
    tg.history.append(message(1002, types.PeerUser(BOT), sender=types.PeerUser(BOT), text="ok"))
    tg.history.append(message(
        1003, types.PeerUser(BOT), sender=types.PeerUser(BOT), text="",
        media=types.MessageMediaPhoto(photo=types.PhotoEmpty(id=88)),
    ))
    tg.history.extend(message(i, types.PeerUser(BOT), out=True) for i in range(1004, 1060))
    check = DocumentResult(operation_id=sent["operation_id"], check_bot_replies=True)
    first = (await bridge.call(check))["bot_replies"]
    assert first["status"] == "partial"
    page = check.model_copy(update={"reply_cursor": first["next_cursor"]})
    second = (await bridge.call(page))["bot_replies"]
    assert [m["telegram_message_id"] for m in second["messages"]] == [1002, 1003]
    calls = []

    async def limited(*args, **kwargs):
        calls.append(1)
        raise FloodWaitError(None, capture=30)

    monkeypatch.setattr(tg, "get_messages", limited)
    for _ in range(2):
        receipt = await bridge.call(check)
        assert receipt["state"] == "succeeded"
        assert receipt["bot_replies"]["status"] == "paused"
    assert len(calls) == len(tg.sends) == 1
