"""Delayed owner review and fixed execution budget, synthetic PostgreSQL only."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from app.api import mcp_routes
from app.api.deps import get_db_session
from app.application.acceptance_plan import MAX_SECONDS, REVIEW_SECONDS, TASK, AdmissionDenied
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure import acceptance_owner as owner
from app.infrastructure import acceptance_run as run
from app.infrastructure.acceptance_supervisor import TrialSupervisor
from app.models.domain import AuditLog, Conversation
from sqlalchemy import select, update

from test_acceptance_entry import settings
from test_acceptance_ledger import trial  # noqa: F401
from test_acceptance_path import OWNER, _drafts
from trial_http_support import application, call


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_review_is_not_the_spendable_plan(trial, request):  # noqa: F811
    factory, ids, ingress = await _drafts(trial, request)
    async with factory.begin() as s:
        now = await run._now(s)
        # Shift only the review preparation clock. Verify a fresh receipt
        # 45 minutes later against the original deadline and an older inbound.
        prepared = datetime.fromtimestamp(now, UTC) - timedelta(minutes=45)
        await s.execute(
            update(Conversation).values(last_inbound_at=prepared - timedelta(minutes=5))
        )
        with patch.object(owner, "_now", return_value=prepared):
            pending, preview = await run.prepare(s, OWNER, ids, review_expiry=now + 86400)
        plan = pending.plan
        assert plan.review_until == int(prepared.timestamp()) + REVIEW_SECONDS
        assert plan.expires == plan.review_until + 120
        assert pending.proof.hex() not in preview
        assert plan.bind(now + 2100).expires == now + 2100 + MAX_SECONDS
        assert plan.bind(plan.review_until - 1).expires == plan.expires
        with pytest.raises(AdmissionDenied, match="review_expired"):
            plan.bind(plan.review_until)
        assert plan.fingerprint() != replace(plan, review_until=0).fingerprint()
    await ingress(801, "/gate_test " + plan.fingerprint(), identity=20202)
    async with factory.begin() as s:
        assert await ledger._locked(s, TASK) is None
    await ingress(802, "/gate_test " + plan.fingerprint())
    await ingress(803, "/gate_test " + plan.fingerprint())
    async with factory.begin() as s:
        decision = await ledger._locked(s, TASK)
        active = await run.approved_execution(s, pending, decision)
        assert active.proof == pending.proof
        assert active.plan.review_until == 0
        assert now + MAX_SECONDS <= active.plan.expires <= await run._now(s) + MAX_SECONDS
        assert active.plan.expires < plan.expires
        assert active.plan.actions == plan.actions
        assert decision.metadata_ == {"plan": active.plan.fingerprint()}
        with pytest.raises(AdmissionDenied, match="approval_unavailable"):
            await ledger.reserve(s, plan, OWNER, pending.proof, plan.actions[0])
        with pytest.raises(AdmissionDenied, match="approval_unavailable"):
            await ledger.reserve(
                s,
                replace(active.plan, expires=active.plan.expires + 1),
                OWNER,
                active.proof,
                plan.actions[0],
            )
        await ledger.reserve(s, active.plan, OWNER, active.proof, plan.actions[0])
        await run.retire(s, plan)
        assert await s.get(AuditLog, run.retirement_id(plan.fingerprint())) is None


@pytest.mark.anyio
async def test_review_caps_and_state_changes(trial, request):  # noqa: F811
    factory, ids, ingress = await _drafts(trial, request)
    async with factory.begin() as s:
        now = await run._now(s)
        with pytest.raises(AdmissionDenied, match="review_unavailable"):
            await run.prepare(s, OWNER, ids, review_expiry=now + 120)
        pending, _ = await run.prepare(s, OWNER, ids, review_expiry=now + 86400)
        assert (
            now + REVIEW_SECONDS <= pending.plan.review_until <= await run._now(s) + REVIEW_SECONDS
        )
        last = datetime.now(UTC) - timedelta(hours=23)
        await s.execute(update(Conversation).values(last_inbound_at=last))
        limited, _ = await run.prepare(s, OWNER, ids, review_expiry=now + 86400)
        assert limited.plan.expires == int(last.timestamp()) + 86400
        assert limited.plan.review_until == limited.plan.expires - 120
    await ingress(811, "/gate_test " + pending.plan.fingerprint())
    async with factory.begin() as s:
        assert await ledger._locked(s, TASK) is None
        assert (
            await s.scalar(
                select(AuditLog.id).where(AuditLog.action == ledger._ACTOR + ".reserved")
            )
            is None
        )


@pytest.mark.anyio
async def test_owner_gets_only_coarse_status(monkeypatch):
    cfg = settings()
    supervisor = TrialSupervisor(None, cfg, None)
    status = AsyncMock(return_value="pending_here")
    monkeypatch.setattr(supervisor, "status", status)
    diagnostics = AsyncMock(return_value="ru_by=settled")
    monkeypatch.setattr(supervisor, "diagnostics", diagnostics)
    app = application(cfg, supervisor, None, None, "service")
    app.dependency_overrides[get_db_session] = lambda: object()
    actor = replace(OWNER, scopes=OWNER.scopes | {"gate:personal:owner", "gate:status:read"})
    auth = AsyncMock(return_value=actor)
    monkeypatch.setattr(mcp_routes, "authenticate_mcp_oauth", auth)
    monkeypatch.setattr(mcp_routes, "_resolve_workspace_principal", AsyncMock(return_value=actor))
    monkeypatch.setattr(
        mcp_routes, "build_status_snapshot", AsyncMock(return_value=({"ok": True}, {}))
    )
    monkeypatch.setattr(mcp_routes, "format_status_text", lambda *_: "fixture")
    result = await call(app, "gate_get_status", {})
    assert result["structuredContent"] == {"ok": True}
    assert "owner_trial_review: v2 pending_here" in str(result["content"])
    status.assert_awaited_once()
    diagnostics.assert_awaited_once()
    assert "owner_trial_preflight: read_only ru_by=settled" in str(result["content"])
    auth.return_value = replace(actor, subject="other")
    assert "owner_trial_review" not in str(await call(app, "gate_get_status", {}))
    status.assert_awaited_once()
    diagnostics.assert_awaited_once()
