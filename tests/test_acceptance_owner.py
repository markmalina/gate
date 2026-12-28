"""Private acceptance boundary with signed fixture JWTs and in-memory Gate rows."""

import hashlib
from dataclasses import replace
from datetime import datetime
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from app.application.acceptance_plan import (
    AdmissionDenied,
    digest,
    executor,
)
from app.application.acceptance_plan import TestAction as Action
from app.application.acceptance_trial import NOTICE, render_trial, synthetic_text
from app.core import mcp_oauth
from app.core.mcp_oauth import McpOAuthError
from app.infrastructure import acceptance_owner as owner
from app.infrastructure.acceptance_identity import TrialLifetime, authenticate_trial
from app.models.domain import (
    DEFAULT_PROJECT_ID,
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    Account,
    Project,
    TelegramBusinessConnection,
    TelegramReceipt,
)
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import update

from test_mcp_oauth import StaticJwksClient, _claims, _settings
from test_owner_reply_readiness import _database, _principal, _seed


@pytest.fixture
def anyio_backend():
    return "asyncio"


SCOPES = "gate:inbox:read gate:messages:send"
PROOF = bytes(range(32))
RU, BY = TELEGRAM_MARK_RU_ACCOUNT_ID, TELEGRAM_MARK_BY_ACCOUNT_ID
ACTOR = replace(
    _principal(),
    auth_method="oauth2",
    oauth_client_id="work",
    oauth_issuer="https://auth.gate.example/",
    scopes=frozenset(SCOPES.split()),
)


@pytest.mark.anyio
async def test_trial_auth_uses_signed_client_before_normalization(monkeypatch):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    local = StaticJwksClient(key.public_key())
    monkeypatch.setattr(mcp_oauth, "_jwks_client", lambda _url: local)
    settings = _settings(GATE_MCP_ENABLED=True, GATE_WATCH_VOICE_WORK_OWNER_SUBJECT=ACTOR.subject)
    claims = _claims(
        scope=SCOPES,
        sub=ACTOR.subject,
        gate_account_ids=[str(RU), str(BY)],
        gate_project_ids=[str(DEFAULT_PROJECT_ID)],
    )

    lifetime = TrialLifetime()

    async def verify(changes):
        signed = jwt.encode({**claims, **changes}, key, algorithm="RS256")
        return await authenticate_trial(
            authorization="Bearer " + signed, settings=settings, lifetime=lifetime
        )

    for client in ({"azp": "work"}, {"client_id": "work"}, {"azp": "work", "client_id": "work"}):
        assert await verify(client) == ACTOR
        assert lifetime.expires == int(claims["exp"].timestamp())
    for changes in (
        {},
        {"azp": None, "client_id": "work"},
        {"azp": "work", "client_id": None},
        {"azp": "work", "client_id": "other"},
        {"azp": " work"},
        {"azp": 42},
        {"azp": "w" * 257},
        {"azp": "work", "sub": "other"},
        {"azp": "work", "gate_account_ids": [str(RU)]},
        {"azp": "work", "gate_project_ids": []},
        {"azp": "work", "gate_workspace_id": "other"},
        {"azp": "work", "scope": "gate:messages:send"},
    ):
        with pytest.raises(AdmissionDenied):
            await verify(changes)
    with pytest.raises(McpOAuthError):
        await verify({"azp": "work", "scope": "gate:inbox:read"})
    with pytest.raises(McpOAuthError):
        await authenticate_trial(authorization="Bearer not-a-jwt", settings=settings)
    for name in ("gate_account_ids", "gate_project_ids"):
        value = claims.pop(name)
        with pytest.raises(AdmissionDenied):
            await verify({"azp": "work"})
        claims[name] = value
    settings.mcp_auth_mode = "temporary_bearer"
    with pytest.raises(AdmissionDenied):
        await verify({"azp": "work"})


def _action(task, position):
    return Action(
        uuid4(),
        RU,
        DEFAULT_PROJECT_ID,
        20202,
        "synthetic-owner-ru-connection",
        digest("private-context"),
        hashlib.sha256(synthetic_text(task, position).encode()).hexdigest(),
    )


@pytest.fixture
async def boundary(monkeypatch):
    async with _database("sqlite") as session:
        seed = await _seed(session, backend="sqlite")
        await session.execute(update(Account).values(owner="mark-personal"))
        now = datetime(2026, 12, 27, 16, 0, 0)
        # PostgreSQL locking and mutations have their own integration suite.
        monkeypatch.setattr(owner.ledger, "_locked", AsyncMock(return_value=None))
        monkeypatch.setattr(owner.ledger, "activate", AsyncMock())
        monkeypatch.setattr(owner.ledger, "revoke", AsyncMock())
        monkeypatch.setattr(owner, "_now", AsyncMock(return_value=now))
        task = uuid4()
        actions = [_action(task, n) for n in range(1, 8)]
        snapshots = {a.draft: a for a in actions}
        monkeypatch.setattr(
            owner,
            "snapshot_text",
            AsyncMock(side_effect=lambda s, draft_id: snapshots[draft_id]),
        )
        args = {
            "task": task,
            "drafts": tuple(snapshots),
            "expires": int(now.timestamp()) + 1800,
        }
        yield session, seed, now, args


@pytest.mark.anyio
async def test_exact_finite_plan_and_rebuild(boundary):
    session, seed, _, args = boundary
    plan = await owner.prepare_trial(session, principal=ACTOR, proof=PROOF, **args)
    assert plan.installation == seed["connector"]
    assert plan.worker == executor(ACTOR, PROOF)
    assert plan.worker != executor(ACTOR, b"x" * 32)
    assert plan == await owner.rebuild_trial(session, worker=plan.worker, **args)
    preview = render_trial(plan)
    assert preview.count(NOTICE) == 1 and preview.count("RU → BY (20202)") == 7
    assert f"/gate_test {plan.fingerprint()}" in preview
    assert f"/gate_test_stop {plan.task}" in preview
    assert PROOF.hex() not in preview and plan.actions[0].connection not in preview
    for position in range(1, 8):
        assert synthetic_text(plan.task, position) in preview
    for position in (True, 0, 8):
        with pytest.raises(AdmissionDenied):
            synthetic_text(plan.task, position)
    for mismatch in (
        {"drafts": tuple(reversed(args["drafts"]))},
        {"drafts": args["drafts"] + (uuid4(),)},
        {"drafts": ()},
        {"drafts": (args["drafts"][0],) * 2},
        {"expires": args["expires"] + 1},
        {"expires": args["expires"] - 1800},
        {"task": uuid4()},
        {"principal": replace(ACTOR, auth_method="bearer")},
        {"proof": b"short"},
    ):
        with pytest.raises(AdmissionDenied):
            await owner.prepare_trial(
                session, **{"principal": ACTOR, "proof": PROOF, **args, **mismatch}
            )
    one = plan.actions[0]
    for changes in (
        {"payload_sha256": hashlib.sha256(b"arbitrary").hexdigest()},
        {"context": "free text"},
        {"project": uuid4()},
        {"operation": "business_file"},
        {"cost_micros": 1},
    ):
        with pytest.raises(AdmissionDenied):
            render_trial(replace(plan, actions=(replace(one, **changes),)))


@pytest.mark.anyio
@pytest.mark.parametrize(
    "change",
    [
        update(Account).where(Account.id == BY).values(telegram_user_id=40404),
        update(Account).where(Account.id == BY).values(owner="different"),
        update(Account).where(Account.id == RU).values(send_enabled=False),
        update(TelegramBusinessConnection).values(rights={"can_reply": False}),
        update(TelegramBusinessConnection).values(last_error="warning"),
        update(TelegramBusinessConnection).values(is_enabled=False),
        update(Project).values(is_active=False),
    ],
)
async def test_unavailable_pair_never_yields_plan(boundary, change):
    session, _, _, args = boundary
    await session.execute(change)
    with pytest.raises(AdmissionDenied):
        await owner.prepare_trial(session, principal=ACTOR, proof=PROOF, **args)


def _message(command, now):
    return {
        "message_id": 88,
        "date": int(now.timestamp()),
        "chat": {"type": "private", "id": 10101},
        "from": {"id": 10101, "is_bot": False},
        "text": command,
        "entities": [{"type": "bot_command", "offset": 0, "length": len(command.split()[0])}],
    }


@pytest.mark.anyio
async def test_owner_approval_is_the_exact_stored_bot_command(boundary):
    session, seed, now, args = boundary
    plan = await owner.prepare_trial(session, principal=ACTOR, proof=PROOF, **args)
    rid = seed["receipt"]
    msg = _message(f"/gate_test {plan.fingerprint()}", now)
    payload = {"update_id": 777, "message": msg}

    async def check(**overrides):
        changes = {"payload": payload, "received_at": now, **overrides}
        await session.execute(update(TelegramReceipt).values(**changes))
        return await owner.apply_owner_receipt(session, receipt_id=rid, plan=plan)

    for change in (
        {"date": msg["date"] - 900},
        {"date": msg["date"] + 1},
        {"text": "confirmed=true"},
        {"text": f"/gate_test_stop {plan.task}"},
        {"text": msg["text"] + " "},
        {"text": "/gate_test " + "a" * 64},
        {"chat": {"type": "group", "id": 10101}},
        {"from": {"id": 20202, "is_bot": False}},
        {"from": {"id": 10101, "is_bot": True}},
        {"forward_origin": {}},
        {"edit_date": 0},
        {"via_bot": {}},
        {"reply_to_message": {}},
        {"business_connection_id": "synthetic"},
        {"entities": [{"type": "text_link"}]},
    ):
        with pytest.raises(AdmissionDenied):
            await check(payload={**payload, "message": {**msg, **change}})
    for change in (
        {"payload": {**payload, "update_id": 888}},
        {"payload": {**payload, "business_message": msg}},
        {"payload": {"update_id": 777, "edited_message": msg}},
    ):
        with pytest.raises(AdmissionDenied):
            await check(**change)
    owner.ledger.activate.assert_not_awaited()
    assert await check() == "activated"
    owner.ledger.activate.assert_awaited_once_with(session, plan, rid)
    with pytest.raises(AdmissionDenied):
        await check(bot_key="telegram_alpha_group")


@pytest.mark.anyio
async def test_private_stop_without_drafts_or_active_business(boundary):
    session, seed, now, args = boundary
    task, rid = args["task"], seed["receipt"]
    await session.execute(update(TelegramBusinessConnection).values(is_enabled=False))
    await session.execute(update(Account).where(Account.id == BY).values(telegram_user_id=None))
    await session.execute(update(Account).values(send_enabled=False))
    msg = _message(f"/gate_test_stop {task}", now)
    await session.execute(
        update(TelegramReceipt).values(payload={"update_id": 777, "message": msg}, received_at=now)
    )
    with pytest.raises(AdmissionDenied):
        await owner.stop_trial(session, receipt_id=rid, task=uuid4())
    owner.ledger.revoke.assert_not_awaited()
    assert await owner.stop_trial(session, receipt_id=rid, task=task) == "revoked"
    owner.ledger.revoke.assert_awaited_once_with(session, task)
    owner.snapshot_text.assert_not_awaited()
    await session.execute(update(Account).where(Account.id == RU).values(telegram_user_id=12345))
    with pytest.raises(AdmissionDenied):
        await owner.stop_trial(session, receipt_id=rid, task=task)
