"""Resumable Work reads through the same authenticated session on both accounts."""

import base64
from hashlib import sha256
from time import time

import pytest
from app.personal_telegram.dialog_catalog import CatalogEntry, make_dialog_card
from app.personal_telegram.mtproto import Session
from app.personal_telegram.mtproto_parts import WorkPart, describe_ranges, validated_part
from app.personal_telegram.ru_group_attachment import (
    ATTACHMENT_PART_BYTES,
    GroupAttachment,
    GroupAttachmentPart,
    GroupAttachmentQuery,
)
from app.personal_telegram.ru_read_admission import RuReadAdmission
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.saved_messages_history import (
    MEDIA_BLOCK,
    SavedGet,
    SavedList,
    read_saved_history,
)

from test_ru_group_attachment import _MESSAGE_ID, _PERSON, TelegramPrivateDialog
from test_saved_messages_history import KEY, OWNER, SyntheticHistory, document, entry


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
async def test_resume_across_sizes_preserves_version_and_protection(account):
    data = bytes(range(251)) * 7550
    tg = TelegramPrivateDialog(original=data)
    refs = RxTokens(account.encode() * 16, OWNER, "test")
    peer = make_dialog_card(_PERSON, CatalogEntry(kind="person", folder="main", label=None),
                            refs, int(time()), access_hash=919)

    async def connect(action):
        return await action(TelegramRuText(tg, owner_id=OWNER, by_id=None, group_id=None))

    session = Session(account, OWNER, "test", refs, None, connect, RuReadAdmission(), ())
    query = GroupAttachmentQuery(peer_ref=peer.peer_ref, message_id=_MESSAGE_ID)
    meta = GroupAttachment(**await session.run("attachment", query, None))
    large, medium = describe_ranges(meta)["ranges"]
    assert large["bytes"] == MEDIA_BLOCK
    assert medium["bytes"] == 4 * ATTACHMENT_PART_BYTES

    async def read(ref, offset):
        q = GroupAttachmentPart(attachment_ref=ref, offset=offset)
        part = WorkPart(**await session.run("attachment_part", q, None))
        result = validated_part(q, part)
        assert result["version"] == meta.version
        raw = base64.b64decode(result["data"], validate=True)
        assert result["sha256"] == sha256(raw).hexdigest()
        assert raw == data[offset:offset + result["length"]]
        return result

    first = await read(meta.attachment_ref, 0)
    assert first["next_offset"] == ATTACHMENT_PART_BYTES
    tg.interrupted_offset = first["next_offset"]
    with pytest.raises(RuntimeError, match="interrupted"):
        await read(large["attachment_ref"], first["next_offset"])
    tg.interrupted_offset = None
    second = await read(large["attachment_ref"], first["next_offset"])
    assert second["length"] == MEDIA_BLOCK
    third = await read(medium["attachment_ref"], second["next_offset"])
    assert third["length"] == medium["bytes"]
    final = await read(large["attachment_ref"], third["next_offset"])
    assert final["eof"] and final["next_offset"] is None
    assert sum(x["length"] for x in (first, second, third, final)) == len(data)

    tg.document_id += 1
    with pytest.raises(RuntimeError, match="unavailable"):
        await read(large["attachment_ref"], 0)
    tg.protected = True
    with pytest.raises(RuntimeError, match="protected"):
        await read(large["attachment_ref"], 0)
    with pytest.raises(RuntimeError, match="invalid_or_expired"):
        await read("range8_bad", 0)
    assert len(tg.downloads) == 4


@pytest.mark.parametrize("offset,body", [(0, "!!!!"), (131072, "YWJj"), (0, "YQ==")])
def test_bad_part_rejected_before_publication(offset, body):
    query = GroupAttachmentPart(attachment_ref="range8_fake")
    with pytest.raises(ValueError):
        validated_part(query, WorkPart(
            data=body, size=131075, offset=offset, version="1" * 64,
        ))


@pytest.mark.anyio
@pytest.mark.parametrize("query", [SavedList(), SavedGet(message_id=7)])
@pytest.mark.parametrize("protected", [False, True])
async def test_saved_documents_use_owner_lookup_only(query, protected):
    media = document(data=b"payload", mime="application/octet-stream")
    media.document.attributes.clear()
    tg = SyntheticHistory([entry(7, media=media, protected=protected)])
    legacy = await tg.read(query)
    assert legacy.messages[0].media_status == "unsupported"
    result = await read_saved_history(tg.invoke, None, owner_id=OWNER, key=KEY,
                                      query=query, original_lookup=True)
    item = result.messages[0]
    assert item.media_status == ("protected" if protected else "lookup_required")
    assert item.attachment is None and not tg.downloads


def test_receiver_recovers_holes_without_trusting_length(tmp_path):
    import runpy
    from pathlib import Path

    script = Path(__file__).resolve().parents[1] / "scripts" / "mtproto_download.py"
    Receiver = runpy.run_path(str(script))["Receiver"]

    data = b"\0" * ATTACHMENT_PART_BYTES + b"last"
    version = "1" * 64
    directory = tmp_path / "parts"
    target = tmp_path / "output"
    receiver = Receiver(directory, "RU", version, len(data))

    def put(offset, length, account="RU"):
        part = WorkPart(data=base64.b64encode(data[offset:offset+length]).decode(),
                        size=len(data), offset=offset, version=version)
        request = GroupAttachmentPart(attachment_ref="original", offset=offset)
        receiver.put({"account": account, **validated_part(request, part)})

    put(ATTACHMENT_PART_BYTES, 4)
    receiver = Receiver(directory, "RU", version, len(data))
    assert list(receiver.missing()) == [0]
    with pytest.raises(FileNotFoundError):
        receiver.finish(target, None)
    with pytest.raises(ValueError):
        put(0, ATTACHMENT_PART_BYTES, "BY")
    with pytest.raises(ValueError):
        Receiver(directory, "RU", "2" * 64, len(data))
    put(0, ATTACHMENT_PART_BYTES)
    assert not list(receiver.missing())
    with pytest.raises(ValueError):
        receiver.finish(target, "0" * 64)
    assert not target.exists()
    assert receiver.finish(target, sha256(data).hexdigest()) == sha256(data).hexdigest()
    assert target.read_bytes() == data
    with pytest.raises(FileExistsError):
        receiver.finish(target, None)
    (directory / "0").write_bytes(b"bad")
    with pytest.raises(ValueError):
        list(receiver.missing())
