from __future__ import annotations

import argparse
import base64
import json
import logging
from datetime import UTC, datetime
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from app.api import personal_product_mcp as product_api
from app.api import ru_group_attachment as group_api
from app.api.deps import get_db_session
from app.api.routes import get_telegram_client
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram import group_attachment_transfer as transfer
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.group_attachment_transfer import (
    DropboxTransfer,
    TransferError,
    download_attachment,
)
from app.personal_telegram.ru_group_attachment import (
    ATTACHMENT_PART_BYTES,
    ATTACHMENT_PART_TOOL,
    ATTACHMENT_PATH,
    ATTACHMENT_REF_HEADER,
    ATTACHMENT_TOOL,
    GroupAttachment,
    GroupAttachmentQuery,
    GroupAttachmentRead,
    parse_group_message_link,
    read_group_attachment,
)
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.saved_messages_history import MEDIA_BLOCK
from fastapi import HTTPException
from pydantic import SecretStr, ValidationError
from pypdf import PdfReader, PdfWriter
from telethon import utils
from telethon.client.downloads import DownloadMethods
from telethon.errors import (
    ChatForwardsRestrictedError,
    FileIdInvalidError,
    FileReferenceExpiredError,
)
from telethon.tl import functions, types

_GROUP = 86753
_PERSON = 194
_MESSAGE_ID = 63
_NOW = datetime(2026, 12, 9, tzinfo=UTC)
_SIZE = 101 * MEDIA_BLOCK + 17
_DROPBOX_PATH = "/Books/Тест.pdf"


def _file_block(index: int, length: int) -> bytes:
    return bytes([index % 256]) * length


class TelegramBlocks:
    def __init__(self, chunks, on_close):
        self.chunks = chunks
        self.on_close = on_close

    async def __aiter__(self):
        for chunk in self.chunks:
            yield chunk

    async def close(self):
        self.on_close()


class TelegramGroup:
    def __init__(self, original: bytes | None = None) -> None:
        self.protected = False
        self.message_protected = False
        self.left = False
        self.temporary = False
        self.document_id = 212
        self.returned_group = _GROUP
        self.downloads: list[int] = []
        self.closed: list[int] = []
        self.requested = []
        self.original = original
        self.size = _SIZE if original is None else len(original)

    async def get_input_entity(self, selector):
        if isinstance(selector, types.PeerChannel):
            # Private links for uncached dialogs need their real access hash.
            raise ValueError
        assert selector == "demo_group"
        return types.InputPeerChannel(_GROUP, 919)

    async def iter_dialogs(self, *, limit):
        assert limit == 400
        peer = types.InputPeerChannel(_GROUP, 919)
        yield SimpleNamespace(id=utils.get_peer_id(peer), input_entity=peer)

    async def __call__(self, request):
        assert isinstance(request, functions.channels.GetChannelsRequest)
        assert request.id == [types.InputChannel(_GROUP, 919)]
        return types.messages.Chats([
            types.Channel(
                _GROUP, "Test", types.ChatPhotoEmpty(), _NOW, megagroup=True,
                noforwards=self.protected, left=self.left,
            )
        ])

    async def get_messages(self, peer, *, ids):
        assert peer == types.InputPeerChannel(_GROUP, 919)
        if ids != _MESSAGE_ID:
            return types.MessageEmpty(ids)
        return types.Message(
            ids, types.PeerChannel(self.returned_group), date=_NOW,
            noforwards=self.message_protected,
            media=types.MessageMediaDocument(
                document=types.Document(
                    self.document_id, 144, b"file-reference", _NOW, "application/pdf", self.size, 2,
                    [types.DocumentAttributeFilename("Тест.pdf")],
                ),
                ttl_seconds=1 if self.temporary else None,
            ),
        )

    def iter_download(self, location, *, offset, request_size, limit):
        assert location.id == self.document_id
        self.downloads.append(offset)
        self.requested.append((offset, request_size * limit))
        length = min(self.size - offset, request_size * limit)
        block = (
            _file_block(offset // MEDIA_BLOCK, length) if self.original is None
            else self.original[offset:offset + length]
        )
        chunks = (
            block[start:start + request_size] for start in range(0, length, request_size)
        )
        return TelegramBlocks(chunks, lambda: self.closed.append(offset))


class TelegramPrivateDialog(TelegramGroup):
    unavailable = False
    outgoing = False
    wrong_peer = False
    interrupted_offset: int | None = None

    async def __call__(self, request):
        assert isinstance(request, functions.users.GetFullUserRequest)
        assert request.id == types.InputUser(_PERSON, 919)
        return SimpleNamespace(full_user=None if self.unavailable else types.UserFull(
            _PERSON, types.PeerSettings(), types.PeerNotifySettings(), 0,
            noforwards_peer_enabled=self.protected,
        ))

    async def get_messages(self, peer, *, ids):
        assert peer == types.InputPeerUser(_PERSON, 919)
        message = await super().get_messages(types.InputPeerChannel(_GROUP, 919), ids=ids)
        if isinstance(message, types.Message):
            message.peer_id = types.PeerUser(_PERSON + int(self.wrong_peer))
            message.out = self.outgoing
        return message

    def iter_download(self, location, *, offset, request_size, limit):
        if offset == self.interrupted_offset:
            def interrupted():
                yield b"partial block"
                raise OSError("synthetic transport interruption")

            return TelegramBlocks(interrupted(), lambda: None)
        return super().iter_download(
            location, offset=offset, request_size=request_size, limit=limit,
        )


def _tokens(subject: str = "owner") -> RxTokens:
    return RxTokens(b"q" * 32, 101, subject)


async def _read(telegram, query, tokens=None):
    return await read_group_attachment(
        telegram, query, tokens or _tokens(),
        owner_id=101, by_id=None, bot_id=None, group_peer_id=None,
    )


@pytest.mark.anyio
@pytest.mark.parametrize("padding", [0, 10_539_000, 11_367_000])
async def test_work_reads_and_resumes_original_private_pdf(monkeypatch, padding):
    pdf = PdfWriter()
    pdf.add_blank_page(width=96, height=96)
    if padding:
        pdf.add_attachment("synthetic.bin", (bytes(range(251)) * (padding // 251 + 1))[:padding])
    stream = BytesIO()
    pdf.write(stream)
    expected = stream.getvalue()
    telegram = TelegramPrivateDialog(expected)
    entry = {"kind": "person", "folder": "archive", "label": None}
    message_ref = _tokens().encode({
        "purpose": "ru-history-message-v1", "target": [_PERSON, entry, 919], "id": _MESSAGE_ID,
    })
    peer_ref = _tokens().encode({
        "purpose": "ru-dialog-peer-v1", "peer": _PERSON, "access_hash": 919, "entry": entry,
        "as_of": int(datetime.now(UTC).timestamp()),
    })

    async def authorize(**request):
        allowed = request["authorization"] == "Bearer owner"
        return SimpleNamespace(access_scope=SimpleNamespace(
            workspace_id="mark-personal",
            account_ids=[TELEGRAM_MARK_RU_ACCOUNT_ID] if allowed else [],
        ))

    async def bridge(_client, _settings, authorization, path, tool, query, **_kwargs):
        assert authorization == "Bearer owner" and path == group_api.HISTORY_PATH
        assert tool in {ATTACHMENT_TOOL, group_api.ATTACHMENT_READ}
        try:
            original = await _read(telegram, query)
        except CommandRuntimeError as exc:
            return httpx.Response(200, json={"error": str(exc)})
        return httpx.Response(200, json=original.model_dump(exclude_none=True))

    for api in (product_api, group_api):
        monkeypatch.setattr(api, "authenticate_mcp_oauth", authorize)
        monkeypatch.setattr(api, "_dialog_bridge_response", bridge)
    app = create_app()
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL="https://gate-production-bab1.up.railway.app/mcp",
        MCP_AUTHORIZATION_SERVER="https://auth.example.test/",
        MCP_OAUTH_JWKS_URL="https://auth.example.test/.well-known/jwks.json",
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("q" * 43),
    )
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db_session] = lambda: None
    app.dependency_overrides[get_telegram_client] = lambda: None
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://gate.example.test",
    ) as client:
        async def call(name, arguments, owner=True):
            reply = await client.post("/mcp", headers={
                "Authorization": "Bearer owner" if owner else "Bearer other",
            }, json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": name, "arguments": arguments},
            })
            assert reply.status_code == 200
            return reply.json()["result"]

        selectors = {"message_ref": message_ref}
        metadata = (await call(ATTACHMENT_TOOL, selectors))["structuredContent"]
        second = (await call(ATTACHMENT_TOOL, {
            "peer_ref": peer_ref, "message_id": _MESSAGE_ID,
        }))["structuredContent"]
        assert metadata["filename"] == "Тест.pdf" and metadata["size"] == len(expected)
        assert metadata["version"] == second["version"]
        assert telegram.downloads == []

        ref = {"attachment_ref": metadata["attachment_ref"]}
        assert (await call(ATTACHMENT_PART_TOOL, ref, owner=False))["isError"]
        for flag, error in (
            ("outgoing", "group_attachment_access_denied"),
            ("wrong_peer", "group_attachment_message_not_found"),
            ("protected", "group_attachment_protected_chat"),
            ("message_protected", "group_attachment_protected_message"),
            ("temporary", "group_attachment_protected_temporary"),
        ):
            setattr(telegram, flag, True)
            for name, args in ((ATTACHMENT_TOOL, selectors), (ATTACHMENT_PART_TOOL, ref)):
                assert (await call(name, args))["structuredContent"]["error"] == error
            setattr(telegram, flag, False)
        assert telegram.downloads == []

        received = bytearray()
        for offset in range(0, len(expected), ATTACHMENT_PART_BYTES):
            request = {**ref, "offset": offset}
            if offset == ATTACHMENT_PART_BYTES:
                telegram.interrupted_offset = offset
                failure = await call(ATTACHMENT_PART_TOOL, request)
                assert failure["structuredContent"]["error"] == "group_attachment_interrupted"
                assert len(received) == offset
                telegram.interrupted_offset = None
                telegram.unavailable = True
                denied = await call(ATTACHMENT_PART_TOOL, request)
                assert denied["structuredContent"]["error"] == "group_attachment_access_denied"
                assert offset not in telegram.downloads
                telegram.unavailable = False
            part = (await call(ATTACHMENT_PART_TOOL, request))["structuredContent"]
            assert (part["offset"], part["size"], part["version"]) == (
                len(received), len(expected), metadata["version"],
            )
            data = base64.b64decode(part["data"], validate=True)
            assert len(data) == min(ATTACHMENT_PART_BYTES, len(expected) - offset)
            received.extend(data)

    assert len(received) == len(expected)
    assert sha256(received).digest() == sha256(expected).digest()
    assert len(PdfReader(BytesIO(received)).pages) == 1
    assert telegram.downloads == list(range(0, len(expected), ATTACHMENT_PART_BYTES))


@pytest.mark.anyio
async def test_exact_document_requires_current_group_and_message_access():
    telegram = TelegramGroup()
    private_link = f"https://t.me/c/{_GROUP}/{_MESSAGE_ID}?thread=52"
    original = await _read(telegram, GroupAttachmentQuery(message_link=private_link))
    assert original.filename == "Тест.pdf"
    assert original.size > 100 * MEDIA_BLOCK
    assert not telegram.downloads

    public_link = f"https://t.me/demo_group/52/{_MESSAGE_ID}"
    public = await _read(telegram, GroupAttachmentQuery(message_link=public_link))
    assert public.version == original.version
    peer = utils.get_peer_id(types.PeerChannel(_GROUP))
    peer_ref = _tokens().encode({
        "purpose": "ru-dialog-peer-v1", "peer": peer,
        "as_of": int(datetime.now(UTC).timestamp()), "access_hash": 919,
        "entry": {"kind": "supergroup", "folder": "archive", "label": None},
    })
    for selector in ({"peer_id": peer}, {"peer_ref": peer_ref}):
        pair = await _read(telegram, GroupAttachmentQuery(message_id=_MESSAGE_ID, **selector))
        assert pair.version == original.version
    block = GroupAttachmentRead(attachment_ref=original.attachment_ref, offset=101 * MEDIA_BLOCK)
    last = await _read(telegram, block)
    assert base64.b64decode(last.data or "") == _file_block(101, 17)
    assert telegram.downloads == [101 * MEDIA_BLOCK]

    with pytest.raises(CommandRuntimeError, match="group_attachment_ref_invalid_or_expired"):
        await _read(telegram, block, _tokens("another-owner"))
    for flag, error in (
        ("protected", "group_attachment_protected_chat"),
        ("message_protected", "group_attachment_protected_message"),
        ("temporary", "group_attachment_protected_temporary"),
        ("left", "group_attachment_access_denied"),
    ):
        setattr(telegram, flag, True)
        with pytest.raises(CommandRuntimeError, match=f"^{error}$"):
            await _read(telegram, block)
        setattr(telegram, flag, False)
    telegram.returned_group += 1
    with pytest.raises(CommandRuntimeError, match="group_attachment_message_not_found"):
        await _read(telegram, block)
    telegram.returned_group = _GROUP
    telegram.document_id += 1
    with pytest.raises(CommandRuntimeError, match="group_attachment_unavailable"):
        await _read(telegram, block)
    assert telegram.downloads == telegram.closed == [101 * MEDIA_BLOCK]


@pytest.mark.anyio
async def test_telegram_rpc_errors_distinguish_protection_file_and_interruption(monkeypatch):
    telegram = TelegramGroup()
    original = await _read(
        telegram, GroupAttachmentQuery(message_link=f"https://t.me/demo_group/{_MESSAGE_ID}"),
    )
    block = GroupAttachmentRead(attachment_ref=original.attachment_ref, offset=0)
    for provider_error, expected_error in (
        (ChatForwardsRestrictedError, "group_attachment_protected"),
        (FileIdInvalidError, "group_attachment_unavailable"),
        (FileReferenceExpiredError, "group_attachment_interrupted"),
    ):
        def fail(*args, error=provider_error, **kwargs):
            raise error(None)

        monkeypatch.setattr(telegram, "iter_download", fail)
        with pytest.raises(CommandRuntimeError, match=expected_error):
            await _read(telegram, block)


@pytest.mark.parametrize("link", [
    "https://t.me.evil.invalid/demo_group/2",
    "https://t.me@evil.invalid/demo_group/2",
    "https://t.me/c/123/2?comment=63",
    "https://t.me/c/123/3/2?thread=4",
    "https://t.me/c/123/0",
    "https://web.telegram.org/k/#-123?message=40&thread=2",
    "https://web.telegram.org.evil.invalid/k/#-123?message=40",
])
def test_links_require_an_unambiguous_group_message(link):
    with pytest.raises(ValueError):
        parse_group_message_link(link)
    with pytest.raises(ValidationError):
        GroupAttachmentQuery(message_link=link)


class DropAfter(httpx.AsyncByteStream):
    def __init__(self, stream, limit=None):
        self.stream = stream
        self.limit = limit

    async def __aiter__(self):
        emitted = 0
        async for part in self.stream:
            if self.limit is not None and emitted + len(part) >= self.limit:
                yield part[:self.limit - emitted]
                raise httpx.RemoteProtocolError("test transport disconnected")
            emitted += len(part)
            yield part

    async def aclose(self):
        await self.stream.aclose()


@pytest.mark.anyio
async def test_production_app_mounts_owner_download_route(monkeypatch):
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL="https://gate-production-bab1.up.railway.app/mcp",
        MCP_AUTHORIZATION_SERVER="https://auth.example.test/",
        MCP_OAUTH_JWKS_URL="https://auth.example.test/.well-known/jwks.json",
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("q" * 43),
    )
    app = create_app()
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db_session] = lambda: None
    app.dependency_overrides[get_telegram_client] = lambda: None
    telegram = TelegramGroup()
    original = await _read(
        telegram, GroupAttachmentQuery(message_link=f"https://t.me/demo_group/{_MESSAGE_ID}"),
    )

    async def authorize(**request):
        if request["authorization"] is None:
            from app.core.mcp_oauth import McpOAuthError

            raise McpOAuthError(error="invalid_token", description="Bearer token required")
        return SimpleNamespace(access_scope=SimpleNamespace(
            workspace_id="mark-personal", account_ids=[TELEGRAM_MARK_RU_ACCOUNT_ID],
        ))

    async def bridge(_client, _settings, _authority, _path, _tool, query):
        out = await _read(telegram, query)
        return httpx.Response(200, json=out.model_dump(exclude_none=True))

    monkeypatch.setattr(group_api, "authenticate_mcp_oauth", authorize)
    monkeypatch.setattr(group_api, "_dialog_bridge_response", bridge)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://gate.example.test",
    ) as client:
        anonymous = await client.get(ATTACHMENT_PATH)
        assert anonymous.status_code == 401
        assert anonymous.headers["WWW-Authenticate"] == "Bearer"
        result = await client.get(ATTACHMENT_PATH, headers={
            "Authorization": "Bearer test",
            ATTACHMENT_REF_HEADER: original.attachment_ref,
            "Range": f"bytes={101 * MEDIA_BLOCK}-",
            "If-Match": f'"{original.version}"',
        })
        assert result.status_code == 206
        assert result.content == _file_block(101, 17)
        assert result.headers["Content-Length"] == "17"

        async def read_part(offset, *, authenticated=True):
            answer = await client.post("/mcp", headers=(
                {"Authorization": "Bearer test"} if authenticated else {}
            ), json={
                "jsonrpc": "2.0", "id": 1, "method": "tools/call",
                "params": {"name": ATTACHMENT_PART_TOOL, "arguments": {
                    "attachment_ref": original.attachment_ref, "offset": offset,
                }},
            })
            assert answer.status_code == 200
            return answer.json()["result"]

        assert (await read_part(0, authenticated=False))["isError"]
        result = await client.get(ATTACHMENT_PATH, headers={
            "Authorization": "Bearer test",
            ATTACHMENT_REF_HEADER: original.attachment_ref,
            "Range": f"bytes={MEDIA_BLOCK-3}-{MEDIA_BLOCK+4}",
        })
        assert result.status_code == 206 and result.content == bytes(3) + bytes([1]) * 5
        assert telegram.requested[-2:] == [
            (MEDIA_BLOCK - ATTACHMENT_PART_BYTES, ATTACHMENT_PART_BYTES),
            (MEDIA_BLOCK, ATTACHMENT_PART_BYTES),
        ]
        telegram.requested.clear()
        telegram.original = b"".join(
            bytes([index]) * ATTACHMENT_PART_BYTES for index in range(8)
        )
        received = bytearray()
        for offset in range(0, MEDIA_BLOCK, ATTACHMENT_PART_BYTES):
            part = (await read_part(offset))["structuredContent"]
            assert part["offset"] == offset
            received.extend(base64.b64decode(part["data"], validate=True))
        assert received == telegram.original
        assert telegram.requested == [
            (offset, ATTACHMENT_PART_BYTES)
            for offset in range(0, MEDIA_BLOCK, ATTACHMENT_PART_BYTES)
        ]
        telegram.original = None
        assert part["size"] == _SIZE
        assert part["version"] == original.version
        tail = (await read_part(101 * MEDIA_BLOCK))["structuredContent"]
        assert base64.b64decode(tail["data"]) == _file_block(101, 17)
        assert (await read_part(1))["structuredContent"]["error"] == "invalid_arguments"


@pytest.mark.anyio
@pytest.mark.parametrize("large", [False, True], ids=["pdf", "large-resume"])
async def test_http_download_and_verified_idempotent_dropbox_copy(monkeypatch, tmp_path, large):
    settings = Settings(
        gate_personal_command_tools_enabled=True,
        gate_personal_product_bridge_token=SecretStr("bridge_" + "a" * 40),
        mcp_auth_mode="oauth",
    )
    monkeypatch.setattr(group_api, "product_available", lambda settings: True)

    async def authorize(**request):
        allowed = request["authorization"] == "Bearer gate"
        return SimpleNamespace(access_scope=SimpleNamespace(
            workspace_id="mark-personal" if allowed else "other-workspace",
            account_ids=[TELEGRAM_MARK_RU_ACCOUNT_ID],
        ))

    pdf_bytes = BytesIO()
    pdf = PdfWriter()
    pdf.add_blank_page(width=96, height=96)
    pdf.write(pdf_bytes)
    telegram = TelegramGroup(None if large else pdf_bytes.getvalue())
    size = telegram.size
    monkeypatch.setattr(group_api, "authenticate_mcp_oauth", authorize)
    original = await _read(
        telegram, GroupAttachmentQuery(message_link=f"https://t.me/demo_group/{_MESSAGE_ID}"),
    )
    media = GroupAttachment.model_validate(original.model_dump(exclude={"data", "offset"}))

    async def bridge(_client, _settings, _authorization, path, tool, query, **_kwargs):
        assert path == group_api.HISTORY_PATH
        assert tool == group_api.ATTACHMENT_READ
        try:
            result = await _read(telegram, query)
        except CommandRuntimeError as exc:
            return httpx.Response(200, json={"error": str(exc)})
        return httpx.Response(200, json=result.model_dump(exclude_none=True))

    monkeypatch.setattr(group_api, "_dialog_bridge_response", bridge)
    starts = []
    first_limit = 3 * MEDIA_BLOCK + 256 * 1024
    stats: dict[str, Any] | None = None
    upload_offsets = []
    uploads = 0
    upload_hash = sha256()

    async def transport(request: httpx.Request) -> httpx.Response:
        nonlocal stats, uploads
        if request.url.path == ATTACHMENT_PATH:
            offset = int(request.headers["Range"][6:-1])
            starts.append(offset)
            try:
                response = await group_api.download_group_attachment(
                    settings, reference=request.headers[ATTACHMENT_REF_HEADER],
                    authorization=request.headers["Authorization"],
                    byte_range=request.headers["Range"], if_match=request.headers["If-Match"],
                )
            except HTTPException as exc:
                return httpx.Response(exc.status_code, json={"detail": exc.detail})
            return httpx.Response(
                response.status_code, headers=response.headers,
                stream=DropAfter(
                    response.body_iterator, first_limit if large and offset == 0 else None,
                ),
            )
        if request.url.path.endswith("/get_metadata"):
            assert json.loads(request.content)["path"] == _DROPBOX_PATH
            if stats is not None:
                return httpx.Response(200, json=stats)
            return httpx.Response(409, json={
                "error": {".tag": "path", "path": {".tag": "not_found"}},
            })
        assert request.headers["Authorization"] == "Bearer dropbox"
        params = json.loads(request.headers["Dropbox-API-Arg"])
        if not request.content:
            assert request.url.path.endswith("/append_v2")
            assert params["cursor"] == {"session_id": "session", "offset": 4 * MEDIA_BLOCK}
            return httpx.Response(409, json={
                "error": {".tag": "incorrect_offset", "correct_offset": 8 * MEDIA_BLOCK},
            })
        upload_hash.update(sha256(request.content).digest())
        if request.url.path.endswith("/start"):
            upload_offsets.append(0)
            return httpx.Response(200, json={"session_id": "session"})
        upload_offsets.append(params["cursor"]["offset"] if large else 0)
        if large and params["cursor"]["offset"] == 4 * MEDIA_BLOCK:
            raise httpx.ReadError("lost append response")
        if not large or request.url.path.endswith("/finish"):
            assert (params["commit"] if large else params) == {
                "path": _DROPBOX_PATH, "mode": "add", "autorename": False,
                "strict_conflict": True, "mute": True,
            }
            uploads += 1
            stats = {
                ".tag": "file", "name": media.filename, "size": size,
                "content_hash": upload_hash.hexdigest(), "path_display": _DROPBOX_PATH,
            }
            # Dropbox committed the object but the response was lost.
            raise httpx.ReadError("lost commit response")
        return httpx.Response(200, content="null")

    with pytest.raises(HTTPException) as denied:
        await group_api.download_group_attachment(
            settings, reference=media.attachment_ref, authorization="Bearer other",
            byte_range=None, if_match=None,
        )
    assert denied.value.status_code == 403
    assert not telegram.downloads

    partial: Path = tmp_path / "original.part"
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        telegram.message_protected = True
        with pytest.raises(TransferError, match="^group_attachment_protected_message$"):
            await download_attachment(client, "gate", media, partial)
        assert not partial.exists() and not telegram.downloads
        starts.clear()
        telegram.message_protected = False
        if large:
            with pytest.raises(TransferError, match="group_attachment_interrupted"):
                await download_attachment(client, "gate", media, partial)
            assert 0 < partial.stat().st_size == first_limit < size
        await download_attachment(client, "gate", media, partial)
        assert starts == ([0, first_limit] if large else [0])
        assert partial.stat().st_size == size
        if large:
            assert first_limit in telegram.downloads
        expected_hash = sha256()
        if large:
            with partial.open("rb") as stream:
                for index in range(102):
                    expected = _file_block(index, min(MEDIA_BLOCK, size - index * MEDIA_BLOCK))
                    assert stream.read(MEDIA_BLOCK) == expected
                    expected_hash.update(expected)
        else:
            expected_hash.update(pdf_bytes.getvalue())
            assert partial.read_bytes() == pdf_bytes.getvalue()
            assert len(PdfReader(partial).pages) == 1

        dropbox = DropboxTransfer(client, "dropbox")
        with pytest.raises(TransferError, match="group_attachment_sha256_mismatch"):
            await dropbox.copy(partial, media, "/Books", expected_sha256="0" * 64)
        assert uploads == 0
        if large:
            with pytest.raises(TransferError, match="dropbox_upload_unconfirmed"):
                await dropbox.copy(partial, media, "/Books")
            assert upload_offsets == [0, 4 * MEDIA_BLOCK]
            checkpoint, = tmp_path.glob(".dropbox-*.json")
            assert checkpoint.stat().st_mode & 0o777 == 0o600
            dropbox = DropboxTransfer(client, "dropbox")
        receipt = await dropbox.copy(
            partial, media, "/Books", expected_sha256=expected_hash.hexdigest(),
        )
        assert not list(tmp_path.glob(".dropbox-*.json"))
        assert receipt["state"] == "verified_after_unknown"
        assert receipt["size_bytes"] == size
        assert receipt["sha256"] == expected_hash.hexdigest()
        assert receipt["dropbox_content_hash"] == upload_hash.hexdigest()
        assert receipt["filename"] == "Тест.pdf"
        assert receipt["dropbox_url"].startswith("https://www.dropbox.com/home/Books?preview=")
        assert upload_offsets == list(range(0, size, 4 * MEDIA_BLOCK))
        assert (await dropbox.copy(partial, media, "/Books"))["state"] == "already_present"
        assert uploads == 1
        assert stats is not None
        stats["content_hash"] = "0" * 64
        with pytest.raises(TransferError, match="dropbox_destination_conflict_or_mismatch"):
            await dropbox.copy(partial, media, "/Books")
        assert uploads == 1


def _media(size):
    return GroupAttachment(
        message_id=_MESSAGE_ID, filename="Тест.pdf", mime_type="application/pdf", size=size,
        version="a" * 64, attachment_ref="initial",
    )


@pytest.mark.anyio
async def test_transfer_command_refreshes_after_disconnect_and_expiry(monkeypatch, tmp_path):
    payload = b"x" * (2 * ATTACHMENT_PART_BYTES) + b"tail"
    media = _media(len(payload))
    lookups, starts, commits = [], [], []
    remote = None

    async def transport(request):
        nonlocal remote
        if request.url.path == "/mcp":
            ref = f"ref{len(lookups)}"
            lookups.append(ref)
            return httpx.Response(200, json={"result": {
                "structuredContent": {**media.model_dump(), "attachment_ref": ref},
            }})
        if request.url.path == ATTACHMENT_PATH:
            ref = request.headers[ATTACHMENT_REF_HEADER]
            assert request.headers["If-Match"] == f'"{media.version}"'
            start = int(request.headers["Range"][6:-1])
            starts.append((ref, start))
            if ref == "ref1":
                return httpx.Response(410)
            return httpx.Response(206, headers={
                "ETag": f'"{media.version}"', "Content-Length": str(len(payload) - start),
                "Content-Range": f"bytes {start}-{len(payload)-1}/{len(payload)}",
            }, stream=httpx.ByteStream(payload[start:-4] if not start else payload[start:]))
        if request.url.path.endswith("/get_metadata"):
            if remote is None:
                return httpx.Response(409, json={
                    "error": {".tag": "path", "path": {".tag": "not_found"}},
                })
            return httpx.Response(200, json=remote)
        assert request.url.path.endswith("/upload")
        assert request.content == payload
        commits.append(request.content)
        remote = {
            ".tag": "file", "name": media.filename, "size": len(payload),
            "content_hash": sha256(sha256(payload).digest()).hexdigest(),
            "path_display": _DROPBOX_PATH,
        }
        return httpx.Response(200, json=remote)

    monkeypatch.setenv("GATE_M_OAUTH_TOKEN", "gate")
    monkeypatch.setenv("GATE_ATTACHMENT_DROPBOX_TOKEN", "dropbox")
    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient",
        lambda **kw: client_type(transport=httpx.MockTransport(transport), **kw),
    )
    args = argparse.Namespace(
        expected_sha256=sha256(payload).hexdigest(), message_ref=None, peer_ref=None,
        peer_id=None, message_id=None, message_link=f"https://t.me/demo_group/{_MESSAGE_ID}",
        work_dir=tmp_path, dropbox_folder="/Books",
    )
    assert (await transfer._run(args))["state"] == "uploaded"
    assert not (tmp_path / media.version / "original.part").exists()
    assert (await transfer._run(args))["state"] == "already_present"
    assert commits == [payload]
    assert len(lookups) == 5
    assert starts == [("ref0", 0), ("ref1", len(payload) - 4), ("ref2", len(payload) - 4)]
    remote["content_hash"] = "0" * 64
    with pytest.raises(TransferError, match="dropbox_destination_conflict"):
        await transfer._run(args)
    assert len(commits) == 1 and len(starts) == 3


@pytest.mark.anyio
@pytest.mark.parametrize(("status", "reason", "attempts"), [
    (403, "group_attachment_access_denied", 1),
    (429, "group_attachment_rate_limited", 1),
    (410, "group_attachment_changed", 1),
    (410, "group_attachment_ref_invalid_or_expired", 3),
])
async def test_refresh_stops_on_denial_version_change_or_budget(tmp_path, status, reason, attempts):
    media = _media(128)
    query = GroupAttachmentQuery(message_link=f"https://t.me/demo_group/{_MESSAGE_ID}")
    partial = tmp_path / "original.part"
    partial.write_bytes(b"prefix")
    transfer._save_prefix(partial, media, 6, sha256(b"prefix").hexdigest())
    reads = []

    async def transport(request):
        if request.method == "GET":
            reads.append(request.headers["Range"])
            return httpx.Response(status, json={})
        assert status == 410
        fresh = media.model_dump()
        fresh["attachment_ref"] = "new"
        if reason == "group_attachment_changed":
            fresh["version"] = "b" * 64
        return httpx.Response(200, json={"result": {"structuredContent": fresh}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(TransferError, match=reason):
            await transfer._download_with_refresh(client, "gate", query, media, partial)
    assert partial.read_bytes() == b"prefix"
    assert reads == ["bytes=6-"] * attempts


@pytest.mark.anyio
async def test_real_telethon_iterator_requests_each_range_once(monkeypatch):
    # Exercise Telethon's offset/limit handling. Only the network RPC is synthetic.
    class OfflineDownloads(DownloadMethods):
        _sender = object()
        session = SimpleNamespace(dc_id=2)
        _log = {DownloadMethods.__module__: logging.getLogger(__name__)}

        async def _call(self, sender, request):
            assert isinstance(request, functions.upload.GetFileRequest)
            calls.append((request.offset, request.limit))
            return SimpleNamespace(bytes=bytes([request.offset // ATTACHMENT_PART_BYTES])
                                   * request.limit)

    telegram = TelegramGroup()
    monkeypatch.setattr(telegram, "iter_download", OfflineDownloads().iter_download)
    original = await _read(
        telegram, GroupAttachmentQuery(message_link=f"https://t.me/demo_group/{_MESSAGE_ID}"),
    )
    calls = []
    for index in range(8):
        result = await _read(telegram, GroupAttachmentRead(
            attachment_ref=original.attachment_ref, offset=index * ATTACHMENT_PART_BYTES,
            length=ATTACHMENT_PART_BYTES,
        ))
        assert base64.b64decode(result.data) == bytes([index]) * ATTACHMENT_PART_BYTES
    assert calls == [(i * ATTACHMENT_PART_BYTES, ATTACHMENT_PART_BYTES) for i in range(8)]
    telegram.protected = True
    with pytest.raises(CommandRuntimeError, match="group_attachment_protected"):
        await _read(telegram, GroupAttachmentRead(
            attachment_ref=original.attachment_ref, offset=0, length=ATTACHMENT_PART_BYTES,
        ))
    assert len(calls) == 8


@pytest.mark.anyio
@pytest.mark.parametrize("reply", ["not_found", "unconfirmed", "overshoot", "same"])
async def test_session_resume_reconciles_cursor_before_sending(tmp_path, reply):
    source = tmp_path / "source"
    size = 8 * MEDIA_BLOCK + 17
    source.write_bytes(bytes(size))
    checkpoint = tmp_path / "state"
    cursor = {"session_id": "original", "offset": 4 * MEDIA_BLOCK}
    transfer._save_state(checkpoint, cursor)
    sent = []

    async def transport(request):
        fields = json.loads(request.headers["Dropbox-API-Arg"])
        if not request.content:
            assert fields == {"cursor": cursor}
            if reply == "same":
                return httpx.Response(200, content="null")
            if reply == "not_found":
                return httpx.Response(409, json={"error": {".tag": "not_found"}})
            if reply == "overshoot":
                return httpx.Response(409, json={
                    "error": {".tag": "incorrect_offset", "correct_offset": size + 1},
                })
            raise httpx.ReadError("session status unknown")
        if request.url.path.endswith("/start"):
            sent.append(0)
            return httpx.Response(200, json={"session_id": "replacement"})
        sent.append(fields["cursor"]["offset"])
        assert fields["cursor"]["session_id"] == (
            "replacement" if reply == "not_found" else "original"
        )
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        uploader = DropboxTransfer(client, "dropbox")
        if reply in {"unconfirmed", "overshoot"}:
            with pytest.raises(TransferError, match="upload_unconfirmed|session_offset_invalid"):
                await uploader._send(_DROPBOX_PATH, source, size, checkpoint)
            assert not sent and json.loads(checkpoint.read_text()) == cursor
        else:
            await uploader._send(_DROPBOX_PATH, source, size, checkpoint)
            expected = [4 * MEDIA_BLOCK, 8 * MEDIA_BLOCK]
            assert sent == ([0] if reply == "not_found" else []) + expected


@pytest.mark.anyio
async def test_failed_telethon_setup_preserves_interruption(monkeypatch):
    class BrokenConnection(DownloadMethods):
        session = SimpleNamespace(dc_id=1)
        _log = {DownloadMethods.__module__: logging.getLogger(__name__)}

        async def _borrow_exported_sender(self, dc_id):
            raise OSError("disconnected")

    telegram = TelegramGroup()
    monkeypatch.setattr(telegram, "iter_download", BrokenConnection().iter_download)
    original = await _read(
        telegram, GroupAttachmentQuery(message_link=f"https://t.me/demo_group/{_MESSAGE_ID}"),
    )
    with pytest.raises(CommandRuntimeError, match="group_attachment_interrupted"):
        await _read(telegram, GroupAttachmentRead(
            attachment_ref=original.attachment_ref, offset=0, length=ATTACHMENT_PART_BYTES,
        ))
