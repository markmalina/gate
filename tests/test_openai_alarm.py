import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from app.application.telegram_voice_transcription import TranscriptionProviderError
from app.infrastructure import openai_project_budget as wallet
from app.infrastructure.openai_alarm import NOTICE, exhausted
from app.infrastructure.openai_report import openai_report
from app.models.billing import BillingBudgetReservationModel as Hold
from app.models.billing import OpenAIAction
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID, Account, TelegramBusinessConnection
from sqlalchemy import select

from test_billing_budget_postgres import postgres_sessions, seed_budget


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_exhausted_credit_only_on_specific_code():
    for code in ("rate_limit_exceeded", "insufficient_quota", "project_spend_limit_exceeded"):
        assert not exhausted(httpx.Response(429, json={"error": {"code": code}}))
    body = {"error": {"code": "credit_balance_exhausted"}}
    assert not exhausted(httpx.Response(500, json=body))
    assert not exhausted(httpx.Response(429, content=b"bad"))
    assert exhausted(httpx.Response(429, json=body))


@pytest.mark.anyio
async def test_alarm_single_private_send_rearm_and_daily_utc(monkeypatch):
    async with postgres_sessions() as sessions:
        await seed_budget(sessions)
        async with sessions.begin() as s:
            s.add(Account(id=TELEGRAM_MARK_RU_ACCOUNT_ID, alias="test", owner="test",
                          account_type="telegram", telegram_user_id=777))
            await s.flush()
            s.add(TelegramBusinessConnection(account_id=TELEGRAM_MARK_RU_ACCOUNT_ID,
                  business_connection_id="synthetic", telegram_user_id=777, user_chat_id=777))
        bot = AsyncMock()
        bot.send_plain_message.return_value = {"ok": True}
        budget = wallet.ProjectBudget(sessions, "mark-personal", bot)
        monkeypatch.setattr(wallet, "_runtime", budget)
        model = "gpt-4o-mini-transcribe"

        async def rejected():
            raise TranscriptionProviderError("openai_transcription_quota_unavailable",
                                             outcome_unknown=False, exhausted_credit=True)

        async def failure():
            with pytest.raises(TranscriptionProviderError):
                await wallet.metered_part(model, rejected)

        await asyncio.gather(failure(), failure())
        bot.send_plain_message.assert_awaited_once_with(chat_id="777", text=NOTICE)
        key = await budget.reserve(model, "speech")
        await budget.finish(key, "settled", 17000)
        await failure()
        assert bot.send_plain_message.await_count == 2
        yesterday = datetime.now(UTC) - timedelta(days=1)
        async with sessions.begin() as s:
            row = await s.get(Hold, key)
            row.created_at = yesterday
            assert list(await s.scalars(select(OpenAIAction.state))) == ["sent", "sent"]
        async with sessions() as s:
            result = await openai_report(s, "mark-personal", "synthetic")
            assert result["daily"][yesterday.date().isoformat()] == 17000
            assert sum(result["daily"].values()) == 17000
