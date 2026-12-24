"""Partial uploads are retryable. Publishing and receipt recovery must never overlap."""

import asyncio
from hashlib import sha256
from uuid import UUID

import pytest
from app.personal_telegram import mtproto_media
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import RuntimeOperationRow
from app.personal_telegram.mtproto import Session
from app.personal_telegram.mtproto_contract import INPUTS
from app.personal_telegram.mtproto_transfer import MAX_BATCH, PART, WINDOW, upload_parts
from app.personal_telegram.ru_read_admission import RuReadAdmission
from app.personal_telegram.rx_telegram import Upload
from telethon.tl import functions, types

from test_mtproto_dual import store_for
from test_personal_by_dialog import journal as journal_fixture
from test_personal_ru_history import BY, OWNER, message, target, tokens
from test_personal_ru_text import Telegram

journal = journal_fixture
pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("size", [4185966, 4194304, 8 << 20, 10 << 20, (10 << 20) + 1,
                                  32 << 20, 50 << 20, MAX_BATCH])
async def test_exact_upload_and_lost_part(size):
    chunks = {}
    pending = peak = 0
    body = (bytes(range(251)) * (size // 251 + 1))[:size]

    async def client(req):
        nonlocal pending, peak
        pending += 1
        peak = max(peak, pending)
        await asyncio.sleep(0)
        pending -= 1
        assert isinstance(req, functions.upload.SaveBigFilePartRequest if size > 10 << 20
                          else functions.upload.SaveFilePartRequest)
        key = (req.file_id, req.file_part)
        assert 0 < len(req.bytes) <= PART
        if key in chunks:
            assert req.file_part == 1 and chunks[key] == req.bytes
        else:
            chunks[key] = req.bytes
            if req.file_part == 1:
                raise TimeoutError
        return True

    handle = await upload_parts(client, Upload("Тест.zip", "application/zip", "", body))
    assert handle.parts == (size + PART - 1) // PART
    assert b"".join(chunks[handle.id, i] for i in range(handle.parts)) == body
    assert peak == WINDOW
    assert bytes(handle)


class Stream:
    def __init__(self, data):
        self.data = data

    async def __aiter__(self):
        yield self.data

    async def close(self):
        pass


@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize("fault", [
    "lost", "readback", "ambiguous", "upload", "wrong_hash", "wrong_sender", "wrong_caption",
    "wrong_chat", "wrong_size", "legacy", "never_sent", "checkpoint",
])
async def test_recover(account, fault, journal, tmp_path, monkeypatch, caplog):
    content = b"private-fixture"
    name = "Печать.zip"
    checksum = sha256(content).hexdigest()

    async def files(query, hosts):
        return [Upload(name, "application/zip", checksum, content)]

    monkeypatch.setattr(mtproto_media, "download_work_files", files)
    if fault == "checkpoint":
        async def broken(*args):
            raise OSError("private-fixture")
        monkeypatch.setattr(mtproto_media.RuTextJournal, "checkpoint_media", broken)

    class Provider(Telegram):
        uploads = 0
        reads = 0

        async def upload_file(self, data, *, file_name):
            self.uploads += 1
            if fault == "upload" and self.uploads == 1:
                raise ConnectionResetError("private-fixture")
            return types.InputFile(1, 1, file_name, "fixture")

        async def get_messages(self, peer, *, ids=None, **kw):
            self.reads += 1
            if ids is not None:
                if fault == "readback" and self.reads == 2:
                    raise TimeoutError
                return await super().get_messages(peer, ids=ids)
            if kw["limit"] == 1:
                return self.rows[:1]
            return self.rows[2:]

        async def __call__(self, req):
            if isinstance(req, functions.users.GetFullUserRequest):
                full = types.UserFull(BY, types.PeerSettings(), types.PeerNotifySettings(), 0)
                return types.users.UserFull(full, [], [])
            if not isinstance(req, functions.messages.SendMediaRequest):
                return await super().__call__(req)
            self.sent.append(req)
            if fault == "never_sent":
                raise TimeoutError
            doc = types.Document(2, 1, b"x", utc_now(), "application/zip",
                                 len(content) + int(fault == "wrong_size"), 2,
                                 [types.DocumentAttributeFilename(name)])
            for i in range(2 if fault == "ambiguous" else 1):
                self.rows.append(message(
                    101 + i, types.PeerUser(BY if fault != "wrong_chat" else 999),
                    date=utc_now(), out=True, text="x" if fault == "wrong_caption" else "",
                    sender=types.PeerUser(BY if fault == "wrong_sender" else OWNER),
                    media=types.MessageMediaDocument(document=doc),
                ))
            if fault not in {"readback", "upload", "checkpoint"}:
                raise TimeoutError("private-fixture")
            return types.UpdateShortSentMessage(101, 1, 1, utc_now())

        def iter_download(self, *args, **kw):
            return Stream(b"X" * len(content) if fault == "wrong_hash" else content)

    provider = Provider()
    session = Session(account, OWNER, "test", tokens(), lambda _: b"k" * 32,
                      provider.run, RuReadAdmission(), ())
    async with store_for(account, tmp_path, journal) as store:
        async def run(name, **args):
            return await session.run(name, INPUTS[name](**args), store)

        args = dict(
            request_key="one", peer_ref=target(types.PeerUser(BY), "person"),
            payload={"kind": "document"},
            files=[{"download_url": "https://files.oaiusercontent.com/x?key=fixture",
                    "file_id": "file_fake", "file_name": name}],
        )
        draft = await run("media_prepare", **args)
        args["approval"] = draft["approval"]
        operation = draft["operation_id"]
        result = await run("media_execute", **args)
        assert "private-fixture" not in caplog.text and name not in caplog.text
        if fault == "upload":
            assert result["delivery_status"] == "not_sent" and result["retryable"]
            assert result["diagnostic"] == {"stage": "upload", "reason": "connection_lost"}
            assert not provider.sent
            assert (await run("media_execute", **args))["state"] == "succeeded"
            assert len(provider.sent) == 1
            return
        assert result["state"] == "unknown" and not result["retryable"]
        if fault == "legacy":
            key = UUID(hex=operation.removeprefix("ru_text_"))
            async with store.sessions.begin() as db:
                row = await db.get(RuntimeOperationRow, key)
                data = store._cipher.unseal(store.scope, key, row.payload_ciphertext)
                for field in ("target", "after_id", "armed_at"):
                    del data[field]
                row.payload_ciphertext = store._cipher.seal(store.scope, key, data)
        before = provider.reads
        assert await run("media_result", operation_id=operation, reconcile=False) == result
        assert provider.reads == before
        confirmed = await run("media_result", operation_id=operation, reconcile=True)
        assert provider.reads > before
        if fault in {"readback", "lost", "legacy", "checkpoint"}:
            assert confirmed["telegram_message_ids"] == [101], confirmed
            assert confirmed["delivery_status"] == "confirmed"
            check = await run("media_result", operation_id=operation, reconcile=True)
            assert check["reconciliation"]["sha256_verified"]
            assert await run("media_result", operation_id=operation) == confirmed
        else:
            assert confirmed["state"] == "unknown" and not confirmed["retryable"]
            assert confirmed["reconciliation"]["status"] == "unconfirmed"
        assert (await run("media_execute", **args))["state"] == confirmed["state"]
        assert len(provider.sent) == 1


@pytest.mark.parametrize("account", ["RU", "BY"])
async def test_album(account, journal, tmp_path, monkeypatch):
    docs = [
        Upload("Один.pdf", "application/pdf", sha256(b"1").hexdigest(), b"1"),
        Upload("Два.zip", "application/zip", sha256(b"2").hexdigest(), b"2"),
    ]

    async def files(query, hosts):
        return docs

    monkeypatch.setattr(mtproto_media, "download_work_files", files)

    class Album(Telegram):
        async def upload_file(self, data, *, file_name):
            return types.InputFile(int(data), 1, file_name, "fixture")

        async def get_messages(self, peer, *, ids=None, **kw):
            if ids is None:
                return self.rows[:1]
            return await super().get_messages(peer, ids=ids)

        async def __call__(self, req):
            if isinstance(req, functions.messages.UploadMediaRequest):
                handle = req.media.file
                document = types.Document(handle.id, 123, b"x", utc_now(), req.media.mime_type,
                                          1, 2, req.media.attributes)
                return types.MessageMediaDocument(document=document)
            if not isinstance(req, functions.messages.SendMultiMediaRequest):
                return await super().__call__(req)
            self.sent.append(req)
            updates = []
            for part in req.multi_media:
                i = part.media.id.id
                updates.append(types.UpdateMessageID(100 + i, part.random_id))
                doc = docs[i - 1]
                native = types.Document(i, 123, b"x", utc_now(), doc.mime_type, 1, 2,
                                        [types.DocumentAttributeFilename(doc.filename)])
                self.rows.append(message(
                    100 + i, types.PeerUser(BY), date=utc_now(), out=True, text=part.message,
                    grouped_id=12, media=types.MessageMediaDocument(document=native),
                ))
            return types.Updates(updates[::-1], [], [], utc_now(), 2)

    telegram = Album()
    session = Session(account, OWNER, "test", tokens(), lambda _: b"k" * 32,
                      telegram.run, RuReadAdmission(), ())
    async with store_for(account, tmp_path, journal) as store:
        args = dict(
            request_key="album", peer_ref=target(types.PeerUser(BY), "person"),
            payload={"kind": "album", "items": [
                {"kind": "document", "caption": "с подписью"}, {"kind": "document"},
            ]},
            files=[{"download_url": "https://files.oaiusercontent.com/x?key=fixture",
                    "file_id": "file_fake", "file_name": doc.filename} for doc in docs],
        )
        draft = await session.run("media_prepare", INPUTS["media_prepare"](**args), store)
        query = INPUTS["media_execute"](**args, approval=draft["approval"])
        error = "rx_untrusted_work_file"

        async def unavailable(*_):
            raise CommandRuntimeError(error)

        monkeypatch.setattr(mtproto_media, "download_work_files", unavailable)
        for error in ("rx_untrusted_work_file", "media_work_download_timeout",
                      "rx_work_file_size_limit", "rx_work_file_host_unconfigured"):
            failed = await session.run("media_execute", query, store)
            assert failed["delivery_status"] == "not_sent" and failed["state"] == "prepared"
            assert failed["diagnostic"] == {"stage": "work_download", "reason": error}
            assert failed["retryable"] == (error in {
                "rx_untrusted_work_file", "media_work_download_timeout",
            })
            assert failed["operation_id"] == draft["operation_id"]
            assert "approval" not in failed and not telegram.sent
        for change in ({"approval": "x" * 100}, {"peer_ref": target(types.PeerUser(77), "person")},
                       {"request_key": "wrong"}):
            with pytest.raises(CommandRuntimeError):
                await session.run("media_execute", query.model_copy(update=change), store)
        monkeypatch.setattr(mtproto_media, "download_work_files", files)
        receipt = await session.run("media_execute", query, store)
        assert receipt["telegram_message_ids"] == [101, 102], receipt
        assert await session.run("media_execute", query, store) == receipt
        # A stale link on replay must not turn a sent album into "not sent".
        monkeypatch.setattr(mtproto_media, "download_work_files", unavailable)
        assert await session.run("media_execute", query, store) == receipt
        assert len(telegram.sent) == 1
