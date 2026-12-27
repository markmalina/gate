"""One approval, real admission + wire adapters, no external sockets."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import httpx
import pytest
from app.application.acceptance_plan import NOTICE, TASK
from app.application.acceptance_trial import synthetic_text
from app.core.config import Settings
from app.infrastructure.acceptance_dispatch import dispatch
from app.models.canonical import Dialog
from app.models.domain import SendAttempt
from app.services.telegram import TelegramClient
from sqlalchemy import select, update

from test_acceptance_ledger import trial  # noqa: F401
from test_acceptance_path import OWNER, prepared  # noqa: F401
from test_acceptance_text import _ack, _probe
from test_owner_reply_readiness import _seed_agent


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "prepared,mode",
    [(7, "ok"), (2, "stop"), (2, "role"), (2, "agent"), (2, "lost")],
    indirect=["prepared"],
)
async def test_dispatch(prepared, mode):  # noqa: F811
    factory, execution, ingress = prepared
    await ingress(902, "/gate_test " + execution.plan.fingerprint())
    settings = Settings(
        _env_file=None,
        GATE_SEND_ENABLED=True,
        GATE_ACCOUNT_RU_SEND_ENABLED=True,
        TELEGRAM_BOT_USERNAME="gate_m_bot",
    )
    writes, waits, checks = [], [], []
    connection = execution.plan.actions[0].connection

    async def transport(request):
        payload = json.loads(request.content)
        assert request.method == "POST"
        if request.url.path.endswith("/getBusinessConnection"):
            return httpx.Response(200, json=await _probe(payload["business_connection_id"]))
        assert request.url.path.endswith("/sendMessage")
        writes.append(payload)
        if mode == "lost":
            raise httpx.ReadTimeout("simulated lost response")
        body = _ack(payload["text"])
        body["result"]["message_id"] += len(writes)
        if "business_connection_id" not in payload:
            body["result"] = {
                "message_id": 510,
                "text": NOTICE,
                "chat": {"type": "private", "id": 10101},
            }
        return httpx.Response(200, json=body)

    async def wait(seconds):
        waits.append(seconds)
        if mode == "stop":
            await ingress(903, f"/gate_test_stop {TASK}")
        async with factory.begin() as s:
            # Advance only the synthetic row's elapsed time in this throwaway schema.
            await s.execute(
                update(SendAttempt).values(finished_at=datetime.now(UTC) - timedelta(seconds=61))
            )
            if mode == "agent":
                dialog = (await s.scalars(select(Dialog))).one()
                ids = {k: uuid4() for k in ("definition", "revision", "deployment", "installation")}
                await _seed_agent(
                    s,
                    dict(
                        ids,
                        workspace=dialog.workspace_id,
                        connector=dialog.connector_id,
                        dialog=dialog.id,
                    ),
                )

    async def auth():
        checks.append(True)
        if mode == "role" and waits:
            return replace(OWNER, scopes=OWNER.scopes - {"gate:messages:send"})
        return OWNER

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        telegram = TelegramClient("fixture", "https://test.invalid", http_client=client)

        async def send():
            return await dispatch(
                factory, execution, settings, telegram, authenticate=auth, wait=wait
            )

        outcome = await send()
        assert outcome == {"ok": "sent", "lost": "unknown"}.get(mode, "blocked")
        count = 7 if mode == "ok" else 1
        assert waits == [60] * (6 if mode == "ok" else 0 if mode == "lost" else 1)
        if mode == "ok":
            assert len(checks) == 16  # Before and after each pair of network probes.
        assert await send() == "blocked"
        expected = [
            dict(chat_id="20202", business_connection_id=connection, text=synthetic_text(TASK, i))
            for i in range(1, count + 1)
        ]
        if mode == "ok":
            expected.append(dict(chat_id="10101", text=NOTICE))
        assert writes == expected
        async with factory.begin() as s:
            rows = (await s.scalars(select(SendAttempt.status))).all()
            assert rows == (["unknown"] if mode == "lost" else ["sent"] * count)
