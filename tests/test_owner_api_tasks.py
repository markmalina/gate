"""Synthetic owner-only tests. No production transport, credentials or billing."""

import asyncio
import json
import ssl
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch

import app.owner_tasks as core
import httpx
import pytest
from app.api import owner_tasks as routes
from app.core.config import Settings
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.openai_transcription_wif import (
    TOKEN_EXCHANGE,
    TranscriptionWorkloadIdentity,
)
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID, UNCLASSIFIED_PROJECT_ID

NOW = int(time.time())
G = dict(
    policy=core.POLICY,
    organization="org-test123",
    checked_at=NOW - 30,
    expires_at=NOW + 7200,
    bonus_cents=7000,
    total_cents=7000,
    auto_reload=False,
    mode="smoke",
)
OWNER = Principal(
    "local-owner",
    "oauth2",
    frozenset({core.SCOPE}),
    AccessScope(
        "mark-personal",
        frozenset({TELEGRAM_MARK_RU_ACCOUNT_ID}),
        frozenset({UNCLASSIFIED_PROJECT_ID}),
    ),
)
MSG = {
    "from": {"id": 13, "is_bot": False},
    "chat": {"id": 13, "type": "private"},
    "message_id": 88,
    "text": "/api " + core.SMOKE["telegram"],
}


def settings(**overrides):
    args = dict(
        GATE_MCP_ENABLED=True,
        GATE_SEND_ENABLED=True,
        GATE_WORKSPACE_ID="mark-personal",
        GATE_WATCH_VOICE_WORK_OWNER_SUBJECT=OWNER.subject,
        TELEGRAM_BOT_USERNAME="gate_m_bot",
        OPENAI_API_KEY="",
        OPENAI_API_BASE_URL="https://api.openai.com/v1",
        GATE_OWNER_TASK_GRANT=json.dumps(G),
    )
    return Settings(**(args | overrides))


def answer(value):
    return {
        "status": "completed",
        "model": core.MODEL,
        "output": [
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": value}],
            }
        ],
        "usage": {
            "input_tokens": 200,
            "input_tokens_details": {"cached_tokens": 100},
            "output_tokens": 100,
        },
    }


class Ledger:
    def __init__(self):
        self.lock = asyncio.Lock()
        self.rows = []
        self.rollback = AsyncMock()

    @asynccontextmanager
    async def begin(self):
        async with self.lock:
            yield

    async def execute(self, query):
        m = Mock()
        m.all.return_value = [(13, 13, 13)]
        return m

    async def get(self, model, key):
        return next((row for row in self.rows if row.id == key), None)

    async def scalar(self, query):
        if "count(" in str(query):
            return sum(r.action == routes._CLAIM for r in self.rows)
        return next((1 for r in self.rows if r.action == routes._STOP), None)

    def add(self, row):
        self.rows.append(row)


def test_lock_and_defaults():
    root = Path(__file__).parents[1]
    lock = json.loads((root / "model-access.lock").read_text())["owner_tasks"]
    assert lock["version"] in (root / lock["policy"]).read_text()
    assert lock["model"] == core.MODEL and lock["endpoint"] == core.ENDPOINT
    assert lock["timeout_seconds"] == core.TIMEOUT and lock["automatic_retry_count"] == 0
    assert lock["max_input_bytes"] == core.MAX_BYTES
    assert lock["max_output_tokens"] == core.MAX_OUTPUT
    assert lock["max_response_bytes"] == core.MAX_RESPONSE
    assert lock["max_microusd"] == core.RESERVE and lock["paid_microusd"] == 0
    assert lock["feature_default"] is False and lock["store"] is False and not lock["tools"]
    assert not routes.configured(settings(GATE_OWNER_TASK_GRANT=""))
    assert not routes.configured(settings(OPENAI_API_BASE_URL="https://example.invalid"))
    assert not routes.configured(settings(GATE_WORKSPACE_ID="other"))
    assert not core.valid_task("я" * 12001)
    assert not core.valid_task(" ")
    assert core.command({"message": {"text": "/apiary"}}) is None
    assert core.command({"business_message": MSG}) is None
    assert core.command({"edited_message": MSG}) is None


@pytest.mark.parametrize(
    "change",
    [
        {"total_cents": 7001},
        {"checked_at": NOW + 1},
        {"mode": "paid"},
        {"policy": "gate-owner-tasks-v1"},
        {"expires_at": NOW + 60},
        {"auto_reload": True},
        {"bonus_cents": 0},
        {"checked_at": NOW - 3600},
        {"organization": "bad\nheader"},
        {"bonus_cents": True},
        {"bonus_cents": 500, "total_cents": 500},
    ],
)
def test_bad_billing_never_admitted(change):
    assert core.read_grant(json.dumps(G | change), NOW) is None


def test_private_route_only():
    for mutation in [
        {"from": {"id": 14, "is_bot": False}},
        {"chat": {"id": 13, "type": "group"}},
        {"forward_origin": {}},
        {"via_bot": {}},
        {"reply_to_message": {}},
        {"business_connection_id": "other"},
        {"from": {"id": 13, "is_bot": True}},
    ]:
        assert not core.private_owner(MSG | mutation, 13)
    assert not core.private_owner(MSG, 15)


def test_channels_and_replay():
    db, telegram, seen = Ledger(), AsyncMock(), []

    exchanges = []

    async def reply(req):
        if str(req.url) == TOKEN_EXCHANGE:
            assert req.method == "POST"
            assert "authorization" not in req.headers
            assert set(json.loads(req.content)) == {
                "grant_type", "subject_token_type", "identity_provider_id", "service_account_id"
            }
            exchanges.append(1)
            return httpx.Response(
                200, json={"access_token": "fixture", "expires_in": 300, "token_type": "Bearer"}
            )
        assert req.headers["Authorization"] == "Bearer fixture"
        assert str(req.url) == core.ENDPOINT and req.method == "POST"
        assert req.headers["OpenAI-Organization"] == G["organization"]
        payload = json.loads(req.content)
        seen.append(payload["input"])
        assert payload == {
            "model": core.MODEL,
            "input": seen[-1],
            "tools": [],
            "background": False,
            "store": False,
            "max_output_tokens": 4096,
            "service_tier": "default",
        }
        return httpx.Response(200, json=answer(seen[-1].split()[-1]))

    async def run():
        opts = settings()
        args = {"event": str(uuid.uuid4()), "task": core.SMOKE["work"]}
        for principal in (
            replace(OWNER, subject="other"),
            replace(OWNER, auth_method="bearer"),
            replace(OWNER, scopes=frozenset()),
        ):
            assert (await routes.work(1, args, principal, opts, db))["result"]["isError"]
        assert not seen
        results = await asyncio.gather(*(routes.work(i, args, OWNER, opts, db) for i in range(2)))
        assert sorted(r["result"]["isError"] for r in results) == [False, True]
        assert "WORK-43" in str(results)
        for _ in range(2):
            assert await routes.telegram_command({"message": MSG}, opts, db, telegram)
        assert not await routes.telegram_command({"message": {"text": "hello"}}, opts, db, telegram)
        assert seen == list(core.SMOKE.values())
        telegram.send_plain_message.assert_awaited_once_with(
            chat_id="13",
            text="TELEGRAM-43\n\n≈ $0.000533",
            reply_to_message_id=88,
        )
        assert "WORK-43" not in str([row.metadata_ for row in db.rows])

    context = ssl.create_default_context()
    identity = TranscriptionWorkloadIdentity(context, "test", "test")
    client = httpx.AsyncClient

    def transport(**kw):
        assert kw["verify"] is context
        assert kw["trust_env"] is False and kw["follow_redirects"] is False
        return client(transport=httpx.MockTransport(reply), **kw)

    with (
        patch.object(core, "transcription_workload_identity", return_value=identity),
        patch.object(httpx, "AsyncClient", side_effect=transport),
    ):
        asyncio.run(run())
    assert exchanges == [1]


def test_budget_race_and_failed_settlement():
    async def run():
        db = Ledger()
        grant = core.read_grant(
            json.dumps(G | {"mode": "smoke", "total_cents": 505, "bonus_cents": 505}), NOW
        )
        results = await asyncio.gather(
            routes._claim(db, grant, "work", "1"),
            routes._claim(db, grant, "telegram", "1"),
        )
        assert results.count(None) == results.count("bonus_reserve_exhausted") == 1
        assert await routes._claim(db, grant, "work", "1") == "duplicate_event"
        assert (
            await routes._claim(db, replace(grant, end=NOW), "work", "2")
            == "bonus_verification_required"
        )
        db = Ledger()
        with patch.object(
            core, "generate", return_value={"error": "provider_outcome_unknown"}
        ) as gen:
            assert "error" in await routes.execute(db, settings(), "work", "2", core.SMOKE["work"])
            r = await routes.execute(db, settings(), "telegram", "3", core.SMOKE["telegram"])
            assert r["error"] == "bonus_recheck_required"
            assert gen.await_count == 1

    asyncio.run(run())


def test_untrusted_response_and_no_retry(caplog):
    grant = core.read_grant(json.dumps(G), NOW)

    def fail(req):
        if str(req.url) == TOKEN_EXCHANGE:
            return httpx.Response(
                200, json={"access_token": "fixture", "expires_in": 300, "token_type": "Bearer"}
            )
        raise httpx.ReadTimeout("sensitive-example")

    obj = answer("ignored")
    obj["output"][0]["type"] = "function_call"
    with pytest.raises(ValueError):
        core.parse_answer(obj)
    identity = TranscriptionWorkloadIdentity(ssl.create_default_context(), "test", "test")
    with (
        patch.object(core, "transcription_workload_identity", return_value=identity),
        patch.object(
            httpx, "AsyncClient",
            return_value=httpx.AsyncClient(transport=httpx.MockTransport(fail)),
        ) as client,
    ):
        value = asyncio.run(core.generate("sensitive-example", grant))
        assert value == {"error": "provider_outcome_unknown"}
        assert client.call_count == 1
        assert "sensitive-example" not in caplog.text


def test_certificate_required_and_legacy_grant_blocked():
    grant = core.read_grant(json.dumps(G), NOW)
    assert core.read_grant(json.dumps({k: v for k, v in G.items() if k != "policy"}), NOW) is None
    with (
        patch.object(core, "transcription_workload_identity", return_value=None),
        patch.object(httpx, "AsyncClient") as client,
    ):
        assert asyncio.run(core.generate("only test", grant)) == {
            "error": "certificate_unavailable"
        }
        client.assert_not_called()


def test_rejection_does_not_expose_provider_body():
    grant = core.read_grant(json.dumps(G), NOW)
    identity = TranscriptionWorkloadIdentity(ssl.create_default_context(), "test", "test")
    requests = []

    def reject(req):
        requests.append(str(req.url))
        if str(req.url) == TOKEN_EXCHANGE:
            return httpx.Response(
                200, json={"access_token": "fixture", "expires_in": 300, "token_type": "Bearer"}
            )
        return httpx.Response(403, text="untrusted content")

    with (
        patch.object(core, "transcription_workload_identity", return_value=identity),
        patch.object(
            httpx, "AsyncClient",
            return_value=httpx.AsyncClient(transport=httpx.MockTransport(reject)),
        ),
    ):
        assert asyncio.run(core.generate("only test", grant)) == {"error": "provider_rejected_403"}
    assert requests == [TOKEN_EXCHANGE, core.ENDPOINT]


def test_owner_command_in_base_oauth_catalog():
    from app.api.mcp_routes import MCP_TOOL_SCOPES, mcp_tool_catalog

    opts = settings(MCP_AUTH_MODE="oauth")
    matches = [t for t in mcp_tool_catalog(opts) if t["name"] == core.NAME]
    assert len(matches) == 1
    assert MCP_TOOL_SCOPES[core.NAME] == core.SCOPE
    assert matches[0]["securitySchemes"] == [{"type": "oauth2", "scopes": [core.SCOPE]}]
    assert matches[0]["_meta"]["securitySchemes"] == matches[0]["securitySchemes"]
    assert not any(t["name"] == core.NAME for t in mcp_tool_catalog(settings()))
    disabled = settings(MCP_AUTH_MODE="oauth", GATE_OWNER_TASK_GRANT="")
    assert not any(t["name"] == core.NAME for t in mcp_tool_catalog(disabled))


def test_work_discovery_and_dispatch_through_production_router():
    from app.api import mcp_metadata_routes, mcp_routes, mcp_transcription_routes

    opts = settings(
        MCP_AUTH_MODE="oauth",
        MCP_AUTHORIZATION_SERVER="https://auth.gate.example",
        MCP_PUBLIC_RESOURCE_URL="https://gate.example/mcp",
        MCP_OAUTH_JWKS_URL="https://auth.gate.example/.well-known/jwks.json",
    )
    db = Ledger()

    async def call(method, params):
        return await mcp_transcription_routes.mcp_transcription_endpoint(
            payload={"jsonrpc": "2.0", "id": 7, "method": method, "params": params},
            settings=opts,
            session=db,
            telegram=None,
        )

    listed = asyncio.run(call("tools/list", {}))
    assert [t["name"] for t in listed["result"]["tools"]].count(core.NAME) == 1
    metadata = mcp_metadata_routes._mcp_metadata(settings=opts)
    assert metadata["write_tools"].count(core.NAME) == 1
    assert core.NAME not in metadata["personal_commands"]["tools"]
    args = {"event": str(uuid.uuid4()), "task": core.SMOKE["work"]}
    params = {"name": core.NAME, "arguments": args}
    with (
        patch.object(mcp_routes, "_require_mcp_principal", return_value=OWNER) as auth,
        patch.object(routes, "execute", return_value=core.parse_answer(answer("WORK-43"))) as run,
    ):
        result = asyncio.run(call("tools/call", params))
        assert not result["result"]["isError"]
        assert auth.await_args.kwargs["required_scope"] == core.SCOPE
        run.assert_awaited_once_with(db, opts, "work", args["event"], args["task"])


OBS_TIME = 1797555600  # 2026-12-17 UTC
HOURLY = dict(
    policy=routes.bonus.POLICY, mode="hourly", organization=G["organization"],
    enabled_at=OBS_TIME - 1000,
)
OBS = dict(
    route="work", event=str(uuid.uuid4()),
    organization=G["organization"], verified=True, auto_reload=False, linked_subscription=True,
    grant_date="2026-12-11", expires="2027-01-11", issued_cents=10000, available_grants=1,
    checked_at=OBS_TIME, bonus_cents=510, total_cents=510,
)


class HourlyLedger(Ledger):
    async def scalar(self, query):
        if query.column_descriptions[0]["expr"] is routes.AuditLog:
            return next((r for r in reversed(self.rows) if r.action == routes.bonus.ACTION), None)
        return await super().scalar(query)


@pytest.mark.parametrize("change", [
    {"route": "other"}, {"event": "invalid"}, {"event": None},
    {"checked_at": OBS_TIME - 121}, {"total_cents": 511}, {"checked_at": OBS_TIME + 1},
    {"bonus_cents": 500, "total_cents": 500}, {"linked_subscription": False},
    {"issued_cents": 9000}, {"auto_reload": True}, {"available_grants": True},
    {"available_grants": 2}, {"organization": "org-other"}, {"verified": False},
    {"grant_date": "2027-01-11", "expires": "2027-02-11"}, {"expires": "2027-02-11"},
    {"expires": "2027-01-12"}, {"other": 1}, {"grant_date": None}, {"verified": 1},
])
def test_hourly_invalid_snapshot(change):
    bonus = routes.bonus
    target = bonus.binding(json.dumps(HOURLY))
    assert target and bonus.observation(OBS, target, OBS_TIME)
    assert not bonus.observation(OBS | change, target, OBS_TIME)
    assert not bonus.binding(json.dumps(G))
    assert not core.read_grant(json.dumps(HOURLY), OBS_TIME)


def test_hourly_expiry_and_catalog():
    from datetime import UTC, datetime

    from app.api.mcp_routes import mcp_tool_catalog

    bonus = routes.bonus
    target = bonus.binding(json.dumps(HOURLY))
    opts = settings(GATE_OWNER_TASK_GRANT=json.dumps(HOURLY), MCP_AUTH_MODE="oauth")
    assert bonus.NAME in {t["name"] for t in mcp_tool_catalog(opts)}
    assert bonus.NAME not in {t["name"] for t in mcp_tool_catalog(settings())}
    snap = bonus.observation(OBS, target, OBS_TIME) | dict(ok=True, epoch=target.epoch)
    assert bonus.current(snap, target, OBS_TIME + 119, "work", OBS["event"])
    assert not bonus.current(snap, target, OBS_TIME + 120, "work", OBS["event"])
    assert not bonus.current(
        snap, replace(target, epoch=target.epoch + 1), OBS_TIME, "work", OBS["event"]
    )
    assert not bonus.current(snap, target, OBS_TIME, "telegram", OBS["event"])
    assert not bonus.current(snap, target, OBS_TIME, "work", str(uuid.uuid4()))
    assert not bonus.current(snap | {"key": None}, target, OBS_TIME, "work", OBS["event"])
    assert not core.read_grant(json.dumps(G | {"mode": "live"}), OBS_TIME)
    limit = int(datetime(2027, 1, 10, tzinfo=UTC).timestamp())
    assert not bonus.observation(OBS | {"checked_at": limit}, target, limit)
    feb = int(datetime(2027, 2, 14, tzinfo=UTC).timestamp())
    assert bonus.observation(
        OBS | dict(checked_at=feb, grant_date="2027-02-11", expires="2027-03-11"), target, feb
    )


def test_hourly_serialization_stop_and_revocation():
    db = HourlyLedger()
    opts = settings(GATE_OWNER_TASK_GRANT=json.dumps(HOURLY))
    target = routes.bonus.binding(json.dumps(HOURLY))

    async def sync(data, who=OWNER, config=opts):
        return (await routes.sync(1, data, who, config, db))["result"]

    async def run(clock):
        assert (await sync(OBS, replace(OWNER, subject="other")))["isError"]
        assert (await sync(OBS, replace(OWNER, auth_method="bearer")))["isError"]
        assert (await sync(OBS, config=settings()))["isError"]
        assert not db.rows
        denied = await routes.execute(db, opts, "work", "0", "test")
        assert denied["error"] == "bonus_verification_required"
        assert "verified" in str(await sync(OBS))
        assert "unchanged" in str(await sync(OBS))
        assert len(db.rows) == 1
        grant = routes.bonus.current(
            await routes.bonus.latest(db), target, OBS_TIME, "work", OBS["event"]
        )
        assert grant.allowance == 2 * core.RESERVE
        assert "suspended" in str(await sync({"verified": False}))
        assert await routes._claim(db, grant, "work", OBS["event"], target)
        clock.return_value += 1
        raised = OBS | dict(checked_at=clock.return_value, total_cents=550, bonus_cents=550)
        assert "suspended" in str(await sync(raised))
        clock.return_value += 1
        assert "verified" in str(await sync(OBS | dict(checked_at=clock.return_value)))
        with patch.object(core, "generate", AsyncMock(return_value={"answer": "local"})) as gen:
            async def submit(event):
                return await routes.execute(db, opts, "work", event, "test")

            results = await asyncio.gather(submit(OBS["event"]), submit(OBS["event"]))
            assert gen.await_count == 1
            assert {"error": "duplicate_event"} in results
            new = str(uuid.uuid4())
            assert (await submit(new))["error"] == "bonus_verification_required"
            clock.return_value += 1
            assert "verified" in str(await sync(
                OBS | dict(checked_at=clock.return_value, event=new)
            ))
            assert "answer" in await submit(new)
            clock.return_value += 1
            last = str(uuid.uuid4())
            assert "verified" in str(await sync(
                OBS | dict(checked_at=clock.return_value, event=last)
            ))
            assert (await submit(last))["error"] == "bonus_reserve_exhausted"
            assert gen.await_count == 2
        db.add(routes.AuditLog(actor="gate.owner_api", action=routes._STOP))
        clock.return_value += 1
        assert "suspended" in str(await sync(OBS | dict(checked_at=clock.return_value)))
        assert all("organization" not in (r.metadata_ or {}) for r in db.rows)

    with patch("time.time", return_value=OBS_TIME) as clock:
        asyncio.run(run(clock))


def test_ticket_does_not_spend_or_disclose_text_and_requires_matching_check():
    opts = settings(GATE_OWNER_TASK_GRANT=json.dumps(HOURLY))
    event = uuid.uuid4()
    update = {"update_id": 45, "message": MSG}
    receipt = routes.TelegramReceipt(
        id=event, bot_key="telegram_business", update_id=45, payload=update,
        received_at=datetime.fromtimestamp(OBS_TIME, UTC),
    )

    class Tickets(HourlyLedger):
        async def scalar(self, query):
            if query.column_descriptions[0]["expr"] is routes.TelegramReceipt:
                return receipt
            return await super().scalar(query)

        async def get(self, model, key):
            if model is routes.TelegramReceipt and key == event:
                return receipt
            return await super().get(model, key)

    async def run(clock, gen):
        db = Tickets()
        bot = AsyncMock()
        args = dict(event=str(event), telegram=True)

        async def resume(**extra):
            return (await routes.work(1, args | extra, OWNER, opts, db, bot))["result"]

        for _ in range(2):
            assert await routes.telegram_command(update, opts, db, bot)
        assert bot.send_plain_message.await_count == 1
        prompt = bot.send_plain_message.await_args.kwargs["text"]
        assert str(event) in prompt and core.SMOKE["telegram"] not in prompt
        assert (await resume())["isError"]
        assert (await resume(task="substitute"))["isError"]
        assert not gen.await_count
        check = OBS | dict(route="telegram", event=str(event))
        assert "verified" in str(await routes.sync(2, check, OWNER, opts, db))
        assert (await resume(event=str(uuid.uuid4())))["isError"]
        assert (await routes.work(1, args, replace(OWNER, subject="other"), opts, db, bot))[
            "result"
        ]["isError"]
        assert not gen.await_count
        reply = await resume()
        assert not reply["isError"] and "private_result" not in str(reply)
        assert gen.await_args.args[0] == core.SMOKE["telegram"]
        assert bot.send_plain_message.await_count == 2
        assert "private_result" in bot.send_plain_message.await_args.kwargs["text"]
        assert (await resume())["isError"]
        assert gen.await_count == 1
        assert bot.send_plain_message.await_count == 2
        clock.return_value += 901
        assert "verified" in str(await routes.sync(
            3, check | dict(checked_at=clock.return_value), OWNER, opts, db
        ))
        assert "ticket_unavailable" in str(await resume())
        assert gen.await_count == 1
        assert all(str(event) not in str(r.metadata_) for r in db.rows)

    with (
        patch("time.time", return_value=OBS_TIME) as clock,
        patch.object(
            core, "generate", return_value=core.parse_answer(answer("private_result"))
        ) as gen,
    ):
        asyncio.run(run(clock, gen))


def test_per_task_postgres_races():
    from app.core.config import get_settings
    from app.models.domain import Base
    from sqlalchemy import text
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    url = get_settings().database_url
    if not url:
        pytest.skip("DATABASE_URL needed for the PostgreSQL owner race")

    async def exercise(factory):
        opts = settings(GATE_OWNER_TASK_GRANT=json.dumps(HOURLY))
        update = dict(message=MSG, update_id=45)
        async with factory.begin() as s:
            row = routes.TelegramReceipt(
                bot_key="telegram_business", update_id=45, payload=update,
                received_at=datetime.fromtimestamp(OBS_TIME, UTC),
            )
            s.add(row)

        async def issue():
            async with factory() as s:
                return await routes._ticket(s, update)

        async def check(data):
            data = data | dict(total_cents=5000, bonus_cents=5000)
            async with factory() as s:
                result = await routes.sync(1, data, OWNER, opts, s)
                assert result["result"]["structuredContent"]["state"] == "verified"

        async def work():
            async with factory() as s:
                return await routes.execute(s, opts, "work", OBS["event"], "test")

        bot = AsyncMock()

        async def resume():
            async with factory() as s:
                return await routes._resume(row.id, opts, s, bot)

        clock = Mock()
        clock.time.return_value = OBS_TIME
        with (
            patch.object(routes, "time", clock),
            patch.object(routes.bonus, "time", clock),
            patch.object(routes, "_recipient", return_value=13),
            patch.object(core, "generate", return_value=core.parse_answer(answer("local"))) as gen,
        ):
            assert (await asyncio.gather(*(issue() for _ in range(10)))).count(row.id) == 1
            await check(OBS)
            results = await asyncio.gather(*(work() for _ in range(20)))
            assert sum(r.get("error") == "duplicate_event" for r in results) == 19
            assert gen.await_count == 1
            assert (await resume())["error"] == "bonus_verification_required"
            clock.time.return_value += 1
            await check(OBS | dict(
                route="telegram", event=str(row.id), checked_at=clock.time.return_value
            ))
            replies = await asyncio.gather(*(resume() for _ in range(10)))
            assert sum(r.get("delivered", False) for r in replies) == 1
            assert gen.await_count == 2 and bot.send_plain_message.await_count == 1

            # Only the reviewed Sol refusal is acknowledged. An identical later
            # refusal and financial stops still block a fresh Work event.
            async def add_stop(action, at):
                async with factory.begin() as s:
                    s.add(routes.AuditLog(
                        actor="gate.owner_api", action=action, created_at=at,
                        metadata_={"route": "work", "error": "agent_http_401"},
                    ))

            async def sol_claim():
                clock.time.return_value += 1
                event = str(uuid.uuid4())
                await check(OBS | dict(
                    event=event, checked_at=clock.time.return_value,
                ))
                target = routes.bonus.binding(json.dumps(HOURLY))
                async with factory() as s:
                    async with s.begin():
                        grant = routes.bonus.current(
                            await routes.bonus.latest(s), target, clock.time.return_value,
                            "work", event,
                        )
                    assert grant
                    return await routes._claim(s, grant, "work", event, target, use_agent=True)

            at = routes._ACK_WORK_401
            clock.time.return_value = int(at.timestamp()) + 2
            await add_stop(routes._SOL_STOP, at)
            assert await sol_claim() is None
            await add_stop(routes._SOL_STOP, at.replace(microsecond=at.microsecond + 1))
            assert await sol_claim() == "bonus_recheck_required"
            await add_stop(routes._STOP, at)
            clock.time.return_value += 1
            async with factory() as s:
                data = OBS | dict(checked_at=clock.time.return_value, event=str(uuid.uuid4()))
                result = await routes.sync(1, data, OWNER, opts, s)
                assert result["result"]["structuredContent"]["provider_stop"] is True
            assert gen.await_count == 2

    async def run():
        schema = "owner_check_" + uuid.uuid4().hex
        admin = create_async_engine(url)
        async with admin.begin() as connection:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
        engine = create_async_engine(
            url, connect_args={"server_settings": {"search_path": schema}},
            pool_size=4, max_overflow=0,
        )
        try:
            async with engine.begin() as connection:
                await connection.run_sync(Base.metadata.create_all)
            await exercise(async_sessionmaker(engine, expire_on_commit=False))
        finally:
            await engine.dispose()
            async with admin.begin() as connection:
                await connection.execute(text(f'DROP SCHEMA "{schema}" CASCADE'))
            await admin.dispose()

    asyncio.run(run())


def test_agent_work_only():
    from app import owner_agents

    db = HourlyLedger()
    opts = settings(GATE_OWNER_TASK_GRANT=json.dumps(HOURLY))
    target = routes.bonus.binding(json.dumps(HOURLY))

    async def sync(data, who=OWNER, config=opts):
        return (await routes.sync(1, data, who, config, db))["result"]

    async def run():
        assert (await sync(OBS, replace(OWNER, subject="other")))["isError"]
        assert (await sync(OBS, replace(OWNER, auth_method="bearer")))["isError"]
        assert (await sync(OBS, config=settings()))["isError"]

        assert not db.rows

        async def submit(event, who=OWNER):
            args = {"event": event, "task": "/agent-sol hello"}
            return (await routes.work(1, args, who, opts, db))["result"]

        assert (await submit(OBS["event"]))["isError"]

        assert "verified" in str(await sync(OBS))
        assert "unchanged" in str(await sync(OBS))
        assert len(db.rows) == 1

        grant = routes.bonus.current(
            await routes.bonus.latest(db), target, OBS_TIME, "work", OBS["event"]
        )
        assert grant.allowance == 2 * core.RESERVE

        result = {"answer": "SYNTH_OK", "model": "gpt-6.2-sol"}
        with (
            patch.object(owner_agents, "generate", AsyncMock(return_value=result)) as gen,
            patch.object(core, "generate", AsyncMock()) as mini,
        ):
            event = OBS["event"]
            assert (await submit(event, replace(OWNER, auth_method="bearer")))["isError"]
            assert (await submit(event))["structuredContent"] == result
            assert (await submit(event))["isError"]
            assert (await submit(str(uuid.uuid4())))["isError"]
            gen.assert_awaited_once_with("hello", grant)
            mini.assert_not_awaited()
        assert "SYNTH_OK" not in str([row.metadata_ for row in db.rows])

    with (
        patch("time.time", return_value=OBS_TIME),
        patch.object(owner_agents, "installed", return_value=True),
    ):
        asyncio.run(run())


def test_agent_session_strict_mock_transport():
    transport = httpx.MockTransport(
        lambda request: httpx.Response(
            200,
            headers={"content-type": "text/event-stream"},
            text="event: done\ndata: {}\n\n",
        )
    )
    from app import owner_agents

    key = "sk-" + "proj-" + "x" * 50
    with patch.dict("os.environ", GATE_AGENTS_API_KEY=key):
        instance = owner_agents._identity()
    assert instance is not None and key not in repr(instance)

    async def run():
        original = httpx.AsyncClient

        def client_factory(**kwargs):
            assert kwargs == dict(trust_env=False, follow_redirects=False, timeout=1.0)
            return original(transport=transport, **kwargs)

        with patch("httpx.AsyncClient", new=client_factory):
            async with instance.agent_session({"foo": "bar"}, 1.0) as response:
                assert "OpenAI-Organization" not in response.request.headers
                assert "OpenAI-Project" not in response.request.headers
                assert response.status_code == 200 and response.request.method == "POST"
                assert str(response.request.url) == "https://us.api.openai.com/v1/agents/sessions"
                assert response.request.headers["OpenAI-Beta"] == "agents=v1"
                assert response.request.headers["Accept"] == "text/event-stream"
                assert response.request.headers["Accept-Encoding"] == "identity"
                assert response.request.headers["Authorization"] == f"Bearer {key}"

    asyncio.run(run())


def test_stop_boundaries():
    lock = json.loads((Path(__file__).parents[1] / "model-access.lock").read_text())
    assert routes._ACK_WORK_401.isoformat() == lock["owner_agents"]["acknowledged_work_401_at"]
    assert routes._settlement("agent_http_401_key_rejected", True) == routes._SOL_STOP
    assert routes._settlement("provider_rejected_403", False) == routes._MINI_STOP
    assert routes._settlement("agent_http_403_insufficient_quota", True) == routes._STOP
    assert routes._settlement("agent_http_429", True) == routes._STOP
    assert routes._settlement("provider_outcome_unknown", False) == routes._STOP


def test_sol_rejection_stops_sol_but_keeps_mini_with_fresh_grant():
    from app import owner_agents

    class DatedLedger(HourlyLedger):
        async def scalar(self, query):
            params = query.compile().params
            actions = next((v for v in params.values() if isinstance(v, list)), [])
            if routes._STOP in actions:
                since = next(v for v in params.values() if isinstance(v, datetime))
                return next(
                    (r.id for r in self.rows if r.action in actions and r.created_at >= since),
                    None,
                )
            return await super().scalar(query)

        def add(self, row):
            row.id = row.id or uuid.uuid4()
            row.created_at = datetime.fromtimestamp(int(time.time()), UTC)
            super().add(row)

    opts = settings(GATE_OWNER_TASK_GRANT=json.dumps(HOURLY))
    db = DatedLedger()

    async def verify(config, event):
        data = OBS | dict(checked_at=int(time.time()), event=event)
        return (await routes.sync(1, data, OWNER, config, db))["result"]["structuredContent"]

    async def run(clock):
        original = OBS["event"]
        new = str(uuid.uuid4())
        assert (await verify(opts, original))["state"] == "verified"
        result = await routes.work(
            1, {"event": original, "task": "/agent-sol PRIVATE"}, OWNER, opts, db
        )
        assert result["result"]["structuredContent"]["error"] == "agent_http_403"
        clock.return_value += 1
        assert (await verify(opts, new))["state"] == "verified"
        blocked = await routes.execute(db, opts, "work", new, "/agent-sol PRIVATE")
        assert blocked["error"] == "bonus_recheck_required"
        clock.return_value += 1
        assert (await verify(opts, original))["state"] == "verified"
        replay = await routes.execute(db, opts, "work", original, "/agent-sol PRIVATE")
        assert replay["error"] == "duplicate_event"
        clock.return_value += 1
        assert (await verify(opts, new))["state"] == "verified"
        assert "answer" in await routes.execute(db, opts, "work", new, "PRIVATE")
        assert sum(r.action == routes._CLAIM for r in db.rows) == 2
        assert "PRIVATE" not in str([row.metadata_ for row in db.rows])

    with (
        patch("time.time", return_value=OBS_TIME) as clock,
        patch.object(owner_agents, "installed", return_value=True),
        patch.object(owner_agents, "generate", return_value={"error": "agent_http_403"}) as sol,
        patch.object(core, "generate", return_value={"answer": "PRIVATE"}) as mini,
    ):
        asyncio.run(run(clock))
        sol.assert_awaited_once()
        mini.assert_awaited_once()
