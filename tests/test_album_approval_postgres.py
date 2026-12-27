"""T27: exact media approval, frozen item identity and durable partial receipts."""

import pytest
from app.application.reply_drafts import ReplyDraftError
from app.application.reply_sends import ReplySendError
from app.infrastructure.reply_media import read_reply_media_preview
from app.models.domain import SendAttempt
from app.models.reply_media import ReplyMediaItem, ReplyMediaPackage
from sqlalchemy import func, select

from test_reply_media_transport import MediaTelegram, deliver, prepared
from test_reply_sends_postgres import _postgres_sessions, _seed_reply


@pytest.fixture
def anyio_backend():
    return "asyncio"


async def _swap(sessions):
    async with sessions.begin() as writer:
        first, second, _ = (await writer.scalars(
            select(ReplyMediaItem).order_by(ReplyMediaItem.ordinal)
        )).all()
        assert first.filename == second.filename and first.id != second.id
        first.ordinal = 4
        await writer.flush()
        second.ordinal = 1
        await writer.flush()
        first.ordinal = 2


@pytest.mark.anyio
@pytest.mark.parametrize("stage", ["approved", "probe"])
async def test_album_reorder_before_dispatch_blocks_preview_and_send(stage):
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        package, command = await prepared(sessions, seed)

        async def open_preview():
            async with sessions() as reader:
                return await read_reply_media_preview(reader, command.principal, package.package_id)

        initial = await open_preview()
        assert initial == await open_preview()
        assert [item.media_ref for item, _ in initial] == [i.media_ref for i in package.items]

        class Race(MediaTelegram):
            async def get_business_connection(self, *, business_connection_id):
                result = await super().get_business_connection(
                    business_connection_id=business_connection_id,
                )
                if stage == "probe":
                    await _swap(sessions)
                return result

        if stage == "approved":
            await _swap(sessions)
        provider = Race()
        with pytest.raises(ReplySendError):
            await deliver(sessions, provider, command)
        with pytest.raises(ReplyDraftError):
            await open_preview()
        assert not provider.calls
        assert len(provider.probes) == int(stage == "probe")
        async with sessions() as reader:
            assert await reader.scalar(select(func.count()).select_from(SendAttempt)) == 0


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["swap", "replace", "remove"])
async def test_album_ack_cannot_follow_new_ordinal_after_dispatch(change):
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        package, command = await prepared(sessions, seed)

        class Race(MediaTelegram):
            async def send_business_album(self, **kwargs):
                response = await super().send_business_album(**kwargs)
                if change == "swap":
                    await _swap(sessions)
                else:
                    async with sessions.begin() as writer:
                        first = await writer.scalar(select(ReplyMediaItem).where(
                            ReplyMediaItem.ordinal == 1,
                        ))
                        if change == "replace":
                            first.data = b"changed"
                            first.caption = "changed"
                        else:
                            await writer.delete(first)
                return response

        provider = Race()
        result = await deliver(sessions, provider, command)
        assert result.sent and result.media["provider_message_ids"] == ["742", "743", "744"]
        expected = {item.media_ref: str(742+i) for i, item in enumerate(package.items)}
        async with sessions() as reader:
            stored = await reader.get(ReplyMediaPackage, package.package_id)
            assert stored.receipt_json == result.media
            rows = (await reader.scalars(select(ReplyMediaItem))).all()
            assert len(rows) == (2 if change == "remove" else 3)
            if change != "swap":
                expected.pop(package.items[0].media_ref)
            for row in rows:
                if str(row.id) in expected:
                    assert row.receipt_json["media_ref"] == str(row.id)
                    assert row.provider_message_id == expected[str(row.id)]
                else:
                    assert not row.receipt_json and row.provider_message_id is None
        with pytest.raises(ReplySendError):
            await deliver(sessions, provider, command)
        assert len(provider.calls) == 1


@pytest.mark.anyio
async def test_album_partial_reply_preserves_known_ids_and_uncertain_positions():
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        package, command = await prepared(sessions, seed)
        provider = MediaTelegram("wrong_caption")
        partial = await deliver(sessions, provider, command)
        replay = await deliver(sessions, provider, command)
        assert partial.status == "unknown" and partial.media == replay.media
        assert replay.idempotent_replay and len(provider.calls) == 1
        assert partial.media["provider_message_ids"] == ["742", "743", "744"]
        assert [item["outcome"] for item in partial.media["items"]] == [
            "unknown", "sent", "sent",
        ]
        async with sessions() as reader:
            stored = await reader.get(ReplyMediaPackage, package.package_id)
            assert stored.receipt_json == partial.media
            rows = (await reader.scalars(select(ReplyMediaItem).order_by(
                ReplyMediaItem.ordinal,
            ))).all()
            assert [row.receipt_json for row in rows] == partial.media["items"]
            assert [row.provider_message_id for row in rows] == [None, "743", "744"]
