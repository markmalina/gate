"""E3/T18. Recheck actual published parts, including loss during issue PATCH."""

from datetime import UTC, datetime, timedelta

import pytest
from app.core.config import Settings
from app.infrastructure.watch_mark_transcript import WatchMarkTranscript
from app.infrastructure.watch_mark_updates import publish_mark_update
from app.infrastructure.watch_voice_early_cards import card_values
from app.infrastructure.watch_voice_github import WatchVoiceError
from app.models.watch_voice import WatchEarlyCard, WatchVoiceNote, WatchWorkText
from app.worker import watch_webhook_transcription as worker
from sqlalchemy import event as sql_event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["middle", "tail", "lost_patch", "gap", "reordered"])
async def test_stored_transcript_verified_after_last_publication(case, monkeypatch):
    settings = Settings(GATE_WORKSPACE_ID="mark-personal", DROPBOX_CALL_ACCOUNT_ID="fixture")
    scope = {"workspace_key": "mark-personal", "account_id": "fixture"}
    now = datetime.now(UTC)
    source = {"id": "id:synthetic", "rev": "a", "server_modified": now.isoformat()}
    values = card_values(settings, source, now)
    event = values["id"]
    saved = "synthetic line\n" * 5200
    text = WatchMarkTranscript.from_text(event, saved)
    assert len(text.parts) >= 3
    engine = create_async_engine("sqlite+aiosqlite://")

    @sql_event.listens_for(engine.sync_engine, "connect")
    def register_lock(connection, _):
        connection.create_function("pg_advisory_xact_lock", 1, lambda _: None)

    def unexpected_identity(*args, **kwargs):
        raise AssertionError("a saved transcript must not reach STT admission")

    monkeypatch.setattr(worker, "transcription_workload_identity", unexpected_identity)
    admission = worker.TranscriptionAdmission("live", now - timedelta(seconds=1), ())
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        for cls in (WatchEarlyCard, WatchWorkText, WatchVoiceNote):
            await conn.run_sync(cls.__table__.create)
    async with factory.begin() as db:
        db.add(
            WatchEarlyCard(
                **{
                    **values,
                    "state": "saved",
                    "issue_number": 42,
                    "issue_url": "https://github.com/markmalina/Diary/issues/42",
                }
            )
        )
        db.add(
            WatchVoiceNote(
                id=event,
                **scope,
                file_id=source["id"],
                revision=source["rev"],
                source_path="/Alpha/Voice/fixture.m4a",
                filename="fixture.m4a",
                media_type="audio/mp4",
                size_bytes=3,
                sha256="fixture",
                data=b"abc",
                received_at=now,
                dropbox_modified_at=now,
                transcription_state="transcribed",
                transcript=saved,
                text_saved_at=now,
                webhook_archived=True,
                mark_publish_version=1,
            )
        )

    class Inbox:
        body = values["body"]
        patches = 0
        missing = case == "gap"

        async def watch_issue_body(self, number, event_id):
            assert (number, event_id) == (42, event)
            return self.body

        async def watch_issue_comments(self, number):
            assert number == 42
            parts = [text.part_body(i + 1) for i in range(len(text.parts))]
            if self.missing:
                del parts[-1 if case in {"tail", "lost_patch"} else 1]
            return parts[::-1], []

        async def update_watch_issue(self, number, body):
            assert number == 42
            self.patches += 1
            self.body = body
            self.missing = case not in {"reordered", "gap"}
            if case == "lost_patch":
                raise WatchVoiceError("github_watch_patch_unknown", unknown=True)

        async def post(self, **kwargs):
            raise AssertionError(
                "A gap after a later visible receipt cannot authorise another POST"
            )

    inbox = Inbox()
    try:
        assert await publish_mark_update(factory, inbox, scope)
        if case != "reordered":
            for _ in range(2):
                async with factory.begin() as db:
                    card = await db.get(WatchEarlyCard, event)
                    assert card.mark_published_version == 0 and card.mark_published_at is None
                    assert card.mark_update_error in {
                        "watch_mark_transcript_readback_failed",
                        "github_watch_patch_unknown",
                    }
                    card.mark_update_retry_at = None
                assert not await worker.drain_watch_transcription(
                    settings, factory, None, admission
                )
                assert await publish_mark_update(factory, inbox, scope)
            async with factory.begin() as db:
                card = await db.get(WatchEarlyCard, event)
                assert card.mark_published_version == 0 and card.mark_published_at is None
                card.mark_update_retry_at = None
            inbox.missing = False
            assert await publish_mark_update(factory, inbox, scope)
        assert not await publish_mark_update(factory, inbox, scope)
        async with factory() as db:
            card = await db.get(WatchEarlyCard, event)
            note = await db.get(WatchVoiceNote, event)
            assert card.mark_published_version == 1 and card.mark_published_at is not None
            assert card.mark_update_error is None and inbox.patches == 1
            assert note.transcript == saved and note.transcription_state == "transcribed"
    finally:
        await engine.dispose()
