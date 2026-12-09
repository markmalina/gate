from __future__ import annotations

import base64
import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import httpx
import pytest
from app.api import ru_group_attachment as group_api
from app.api.deps import get_db_session
from app.api.routes import get_telegram_client
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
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
from telethon import utils
from telethon.errors import (
    ChatForwardsRestrictedError,
    FileIdInvalidError,
    FileReferenceExpiredError,
)
from telethon.tl import functions, types

_GROUP = 86753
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
    def __init__(self) -> None:
        self.protected = False
        self.left = False
        self.temporary = False
        self.document_id = 212
        self.returned_group = _GROUP
        self.downloads: list[int] = []
        self.closed: list[int] = []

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
            media=types.MessageMediaDocument(
                document=types.Document(
                    self.document_id, 144, b"file-reference", _NOW, "application/pdf", _SIZE, 2,
                    [types.DocumentAttributeFilename("Тест.pdf")],
                ),
                ttl_seconds=1 if self.temporary else None,
            ),
        )

    def iter_download(self, location, *, offset, request_size, limit):
        assert location.id == self.document_id
        self.downloads.append(offset)
        length = min(_SIZE - offset, MEDIA_BLOCK)
        block = _file_block(offset // MEDIA_BLOCK, length)
        chunks = (
            block[start:start + request_size] for start in range(0, length, request_size)
        )
        return TelegramBlocks(chunks, lambda: self.closed.append(offset))


def _tokens(subject: str = "owner") -> RxTokens:
    return RxTokens(b"q" * 32, 101, subject)


async def _read(telegram, query, tokens=None):
    return await read_group_attachment(
        telegram, query, tokens or _tokens(),
        owner_id=101, by_id=None, bot_id=None, group_peer_id=None,
    )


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
        ("protected", "group_attachment_protected"),
        ("temporary", "group_attachment_protected"),
        ("left", "group_attachment_access_denied"),
    ):
        setattr(telegram, flag, True)
        with pytest.raises(CommandRuntimeError, match=error):
            await _read(telegram, block)
        setattr(telegram, flag, False)
    telegram.returned_group += 1
    with pytest.raises(CommandRuntimeError, match="group_attachment_unavailable"):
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
        part = (await read_part(ATTACHMENT_PART_BYTES))["structuredContent"]
        assert part["size"] == _SIZE
        assert part["version"] == original.version
        assert part["offset"] == ATTACHMENT_PART_BYTES
        assert base64.b64decode(part["data"]) == _file_block(0, ATTACHMENT_PART_BYTES)
        tail = (await read_part(101 * MEDIA_BLOCK))["structuredContent"]
        assert base64.b64decode(tail["data"]) == _file_block(101, 17)
        assert (await read_part(1))["structuredContent"]["error"] == "invalid_arguments"


@pytest.mark.anyio
async def test_large_http_range_resumes_and_dropbox_commit_is_idempotent(monkeypatch, tmp_path):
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

    telegram = TelegramGroup()
    monkeypatch.setattr(group_api, "authenticate_mcp_oauth", authorize)
    original = await _read(
        telegram, GroupAttachmentQuery(message_link=f"https://t.me/demo_group/{_MESSAGE_ID}"),
    )
    media = GroupAttachment.model_validate(original.model_dump(exclude={"data", "offset"}))

    async def bridge(_client, _settings, _authorization, path, tool, query, **_kwargs):
        assert path == group_api.HISTORY_PATH
        assert tool == group_api.ATTACHMENT_READ
        result = await _read(telegram, query)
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
            response = await group_api.download_group_attachment(
                settings, reference=request.headers[ATTACHMENT_REF_HEADER],
                authorization=request.headers["Authorization"],
                byte_range=request.headers["Range"], if_match=request.headers["If-Match"],
            )
            return httpx.Response(
                response.status_code, headers=response.headers,
                stream=DropAfter(response.body_iterator, first_limit if offset == 0 else None),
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
        upload_hash.update(sha256(request.content).digest())
        if request.url.path.endswith("/start"):
            upload_offsets.append(0)
            return httpx.Response(200, json={"session_id": "session"})
        upload_offsets.append(params["cursor"]["offset"])
        if request.url.path.endswith("/finish"):
            assert params["commit"] == {
                "path": _DROPBOX_PATH, "mode": "add", "autorename": False,
                "strict_conflict": True, "mute": True,
            }
            uploads += 1
            stats = {
                ".tag": "file", "name": media.filename, "size": _SIZE,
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
        with pytest.raises(TransferError, match="group_attachment_interrupted"):
            await download_attachment(client, "gate", media, partial)
        assert 0 < partial.stat().st_size == first_limit < _SIZE
        await download_attachment(client, "gate", media, partial)
        assert starts == [0, first_limit]
        assert partial.stat().st_size == _SIZE
        with partial.open("rb") as stream:
            for index in range(102):
                expected = _file_block(index, min(MEDIA_BLOCK, _SIZE - index * MEDIA_BLOCK))
                assert stream.read(MEDIA_BLOCK) == expected

        dropbox = DropboxTransfer(client, "dropbox")
        receipt = await dropbox.copy(partial, media, "/Books")
        assert receipt["state"] == "verified_after_unknown"
        assert receipt["size_bytes"] == _SIZE
        assert receipt["filename"] == "Тест.pdf"
        assert receipt["dropbox_url"].startswith("https://www.dropbox.com/home/Books?preview=")
        assert upload_offsets == list(range(0, _SIZE, 4 * MEDIA_BLOCK))
        assert (await dropbox.copy(partial, media, "/Books"))["state"] == "already_present"
        assert uploads == 1
        assert stats is not None
        stats["content_hash"] = "0" * 64
        with pytest.raises(TransferError, match="dropbox_destination_conflict_or_mismatch"):
            await dropbox.copy(partial, media, "/Books")
        assert uploads == 1
