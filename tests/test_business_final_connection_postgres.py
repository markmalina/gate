"""A committed connection change must block the final send and every replay."""

from datetime import timedelta

import pytest
from app.application.reply_sends import ReplySendError
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.models.domain import SendAttempt, TelegramBusinessConnection
from sqlalchemy import select

from test_reply_sends_postgres import (
    _command,
    _LiteralRecordingTelegram,
    _postgres_sessions,
    _seed_reply,
    _settings,
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize("change", ["rights", "revoked", "reconnected", "peer", "timestamp"])
async def test_plain_connection_race_cannot_send_or_repeat_after_reservation(change):
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        command = _command(seed, seed.draft_ids[0])

        class Provider(_LiteralRecordingTelegram):
            probes = 0

            async def get_business_connection(self, *, business_connection_id):
                self.probes += 1
                return await super().get_business_connection(
                    business_connection_id=business_connection_id,
                )

        class Race(SqlTelegramReplySender):
            async def _admit_dispatch(self, **kwargs):
                async with sessions() as writer:
                    conn = await writer.scalar(select(TelegramBusinessConnection))
                    if change == "rights":
                        conn.rights = {"can_reply": False}
                    elif change in ("revoked", "reconnected"):
                        conn.is_enabled = False
                    elif change == "peer":
                        conn.telegram_user_id += 1
                    else:
                        conn.last_update_at += timedelta(seconds=1)
                    await writer.commit()
                    if change == "reconnected":
                        conn.is_enabled = True
                        await writer.commit()
                    assert conn.business_connection_id == seed.business_connection_id
                await super()._admit_dispatch(**kwargs)

        provider = Provider()
        async with sessions() as session:
            sender = Race(session=session, telegram=provider, settings=_settings())
            try:
                await sender.send(command)
            except ReplySendError as exc:
                assert exc.code == "send_context_changed"
            assert len(provider.plain_calls) == 0
        async with sessions() as session:
            replay = await SqlTelegramReplySender(
                session=session, telegram=provider, settings=_settings(),
            ).send(command)
            assert replay.idempotent_replay and not replay.sent
            assert replay.status == "failed" and replay.error_code == "send_context_changed"
            attempts = (await session.scalars(select(SendAttempt))).all()
            assert len(attempts) == 1 and attempts[0].id == replay.attempt_id
            assert attempts[0].status == "failed"
            assert attempts[0].provider_message_id is None
        assert provider.probes == 1 and not provider.plain_calls
