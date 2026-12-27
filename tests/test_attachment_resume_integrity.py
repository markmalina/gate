"""No external calls. A local prefix is evidence only for the exact saved source."""

from hashlib import sha256
from unittest.mock import AsyncMock

import httpx
import pytest
from app.personal_telegram import group_attachment_transfer as transfer
from app.personal_telegram.group_attachment_transfer import (
    DropboxTransfer,
    TransferError,
    download_attachment,
)

from test_ru_group_attachment import _media


@pytest.fixture
def anyio_backend():
    return "asyncio"


def _range(media, start, body):
    return httpx.Response(
        206,
        headers={
            "ETag": f'"{media.version}"',
            "Content-Length": str(media.size - start),
            "Content-Range": f"bytes {start}-{media.size - 1}/{media.size}",
        },
        stream=httpx.ByteStream(body),
    )


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["prefix", "version", "size", "message", "filename", "mime"])
async def test_resume_rejects_modified_prefix_or_binding(tmp_path, change):
    source = b"abc123"
    media = _media(len(source))
    partial = tmp_path / "original.part"
    starts = []

    async def transport(request):
        starts.append(request.headers["Range"])
        return _range(media, 0, source[:3]) if len(starts) == 1 else _range(media, 3, source[3:])

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(TransferError, match="group_attachment_interrupted"):
            await download_attachment(client, "test", media, partial)
        assert partial.read_bytes() == source[:3]
        if change == "prefix":
            partial.write_bytes(b"xbc")
        else:
            media = media.model_copy(
                update={
                    "version": {"version": "b" * 64},
                    "size": {"size": len(source) + 1},
                    "message": {"message_id": media.message_id + 1},
                    "filename": {"filename": "new.pdf"},
                    "mime": {"mime_type": "application/zip"},
                }[change]
            )
        with pytest.raises(TransferError, match="checkpoint"):
            await download_attachment(client, "test", media, partial)
        assert starts == ["bytes=0-"]


@pytest.mark.anyio
async def test_full_size_never_waives_integrity_check(tmp_path):
    source = b"abc123"
    media = _media(len(source))
    partial = tmp_path / "original.part"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: _range(media, 0, source))
    ) as client:
        await download_attachment(client, "test", media, partial)
        partial.write_bytes(b"xbc123")
        with pytest.raises(TransferError, match="checkpoint"):
            await download_attachment(client, "test", media, partial)
        dropbox = DropboxTransfer(client, "test")
        dropbox._stat = AsyncMock(return_value=None)
        with pytest.raises(TransferError, match="checkpoint"):
            await dropbox.copy(partial, media, "/test")
        dropbox._stat.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("size", [transfer._BLOCK - 1, transfer._BLOCK, transfer._BLOCK + 1])
async def test_checkpoint_exact_block_boundaries(tmp_path, size):
    source = b"x" * size
    media = _media(size)
    partial = tmp_path / "original.part"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: _range(media, 0, source))
    ) as client:
        await download_attachment(client, "test", media, partial)
        await download_attachment(client, "test", media, partial)
        assert partial.read_bytes() == source
        checkpoint = transfer._prefix_path(partial)
        assert checkpoint.stat().st_mode & 0o777 == 0o600
        data = checkpoint.read_text()
        assert sha256(source).hexdigest() in data
        assert media.attachment_ref not in data and media.filename not in data


@pytest.mark.anyio
async def test_legacy_or_forged_prefix_needs_fresh_read(tmp_path):
    media = _media(6)
    partial = tmp_path / "original.part"
    partial.write_bytes(b"xbc")
    transport = AsyncMock(return_value=_range(media, 3, b"123"))
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(TransferError, match="checkpoint"):
            await download_attachment(client, "test", media, partial)
        transfer._prefix_path(partial).write_text("{}")
        with pytest.raises(TransferError, match="checkpoint"):
            await download_attachment(client, "test", media, partial)
    transport.assert_not_called()
    assert partial.read_bytes() == b"xbc"


@pytest.mark.anyio
async def test_crash_before_commit_reloads_only_unconfirmed_tail(tmp_path, monkeypatch):
    payload = b"a" * transfer._BLOCK + b"finish"
    media = _media(len(payload))
    partial = tmp_path / "original.part"
    starts = []

    async def transport(request):
        start = int(request.headers["Range"][6:-1])
        starts.append(start)
        return _range(media, start, payload[start:])

    save = transfer._save_prefix

    def crash(path, source, offset, digest):
        if offset == len(payload):
            raise OSError("synthetic checkpoint failure")
        save(path, source, offset, digest)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        monkeypatch.setattr(transfer, "_save_prefix", crash)
        with pytest.raises(OSError):
            await download_attachment(client, "test", media, partial)
        assert partial.read_bytes() == payload
        with partial.open("r+b") as output:
            output.seek(transfer._BLOCK)
            output.write(b"broken")
        monkeypatch.setattr(transfer, "_save_prefix", save)
        await download_attachment(client, "test", media, partial)
        assert starts == [0, transfer._BLOCK]
        assert partial.read_bytes() == payload


@pytest.mark.anyio
async def test_change_during_pre_upload_metadata_probe_cannot_be_sent(tmp_path):
    payload = b"x" * 2048
    media = _media(len(payload))
    partial = tmp_path / "original.part"
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: _range(media, 0, payload))
    ) as client:
        await download_attachment(client, "test", media, partial)
        dropbox = DropboxTransfer(client, "test")

        async def change(path):
            partial.write_bytes(b"y" * len(payload))
            return None

        dropbox._stat = change
        dropbox._upload = AsyncMock()
        with pytest.raises(TransferError, match="checkpoint_mismatch"):
            await dropbox.copy(partial, media, "/test")
        dropbox._upload.assert_not_called()


@pytest.mark.anyio
@pytest.mark.parametrize("reason", ["revoked", "changed"])
async def test_access_rechecked_after_download_before_dropbox(tmp_path, monkeypatch, reason):
    from argparse import Namespace

    payload = b"abc123"
    media = _media(len(payload))
    calls = []

    async def transport(request):
        calls.append(request.url.path)
        if request.url.path == "/mcp":
            if len(calls) > 1 and reason == "revoked":
                return httpx.Response(403)
            data = media.model_dump()
            if len(calls) > 1:
                data["version"] = "c" * 64
            return httpx.Response(200, json={"result": {"structuredContent": data}})
        assert request.url.path == transfer.ATTACHMENT_PATH
        return _range(media, 0, payload)

    monkeypatch.setenv("GATE_M_OAUTH_TOKEN", "synthetic")
    monkeypatch.setenv("GATE_ATTACHMENT_DROPBOX_TOKEN", "synthetic")
    client_type = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: client_type(transport=httpx.MockTransport(transport), **kw),
    )
    args = Namespace(
        expected_sha256=None,
        message_ref=None,
        peer_ref=None,
        peer_id=None,
        message_id=None,
        message_link=f"https://t.me/demo_group/{media.message_id}",
        work_dir=tmp_path,
        dropbox_folder="/test",
    )
    expected = "access_denied" if reason == "revoked" else "changed"
    with pytest.raises(TransferError, match=expected):
        await transfer._run(args)
    assert calls == ["/mcp", transfer.ATTACHMENT_PATH, "/mcp"]


@pytest.mark.anyio
async def test_irregular_http_chunks_keep_exact_checkpoint_boundaries(tmp_path, monkeypatch):
    size = 2 * transfer._BLOCK + 7
    media = _media(size)
    partial = tmp_path / "input.part"
    observed = []
    save = transfer._save_prefix

    def observe(path, binding, offset, digest):
        observed.append(offset)
        save(path, binding, offset, digest)

    class Uneven(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b"a" * 7
            yield b"b" * (size - 7)

    async def transport(request):
        result = _range(media, 0, b"")
        result.stream = Uneven()
        return result

    monkeypatch.setattr(transfer, "_save_prefix", observe)
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        await download_attachment(client, "test", media, partial)
    assert observed == [0, transfer._BLOCK, 2 * transfer._BLOCK, size]
    assert partial.read_bytes() == b"a" * 7 + b"b" * (size - 7)
