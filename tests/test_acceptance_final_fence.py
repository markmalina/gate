"""Final D2/H2 fences. All effects stay in the local test schema and fake transport."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from app.application.acceptance_plan import NOTICE, AdmissionDenied
from app.infrastructure import acceptance_ledger as ledger
from app.infrastructure import acceptance_run as run
from app.infrastructure.acceptance_dispatch import dispatch
from app.infrastructure.acceptance_text import _check_live, _Owner
from app.models.domain import DEFAULT_PROJECT_ID, AuditLog, Message, Project, SendAttempt
from sqlalchemy import event, select, update

from test_acceptance_entry import settings
from test_acceptance_ledger import trial  # noqa: F401
from test_acceptance_path import OWNER, prepared  # noqa: F401
from test_acceptance_text import _ack, _probe


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
async def test_conflicting_business_probe_never_confirms_permissions():
    owner = _Owner(10101, "synthetic-owner-ru-connection", "RU")
    good = await _probe(owner.connection)
    for name, value in (
        ("error_code", 403),
        ("description", "denied"),
        ("parameters", {"retry_after": 10}),
    ):
        with pytest.raises(AdmissionDenied):
            _check_live(owner, {**good, name: value})


@pytest.mark.anyio
@pytest.mark.parametrize("kind", ["text", "notice", "project", "projection"])
async def test_trial_admission_and_receipt_fences(prepared, kind):  # noqa: F811
    factory, execution, ingress = prepared
    await ingress(902, "/gate_test " + execution.plan.fingerprint())
    config = settings()
    calls = []
    probes = []

    async def probe(*, business_connection_id):
        probes.append(business_connection_id)
        if kind == "project" and len(probes) == 4:
            async with factory.begin() as s:
                await s.execute(
                    update(Project).where(Project.id == DEFAULT_PROJECT_ID).values(is_active=False)
                )
        return await _probe(business_connection_id)

    async def send(**params):
        calls.append(params["text"])
        if params["text"] == NOTICE:
            return {
                "ok": True,
                "result": {
                    "message_id": 901,
                    "chat": {"id": 10101, "type": "private"},
                    "text": NOTICE,
                },
            }
        return _ack(params["text"])

    async def authenticate():
        if (kind == "text" and len(probes) >= 2) or (kind == "notice" and len(probes) >= 4):
            return replace(OWNER, scopes=OWNER.scopes - {"gate:drafts:write"})
        return OWNER

    def fail_projection(mapper, conn, target):
        if target.source == "gate-approved-draft":
            raise RuntimeError("simulated local projection error")

    wire = AsyncMock()
    wire.get_business_connection.side_effect = probe
    wire.send_plain_message.side_effect = send
    if kind == "projection":
        event.listen(Message, "before_insert", fail_projection)
    try:
        outcome = await dispatch(factory, execution, config, wire, authenticate=authenticate)
    finally:
        if kind == "projection":
            event.remove(Message, "before_insert", fail_projection)
    assert len(calls) == (0 if kind == "text" else 1)
    assert NOTICE not in calls
    async with factory() as s:
        rows = (await s.scalars(select(SendAttempt))).all()
        assert len(rows) == len(calls)
        if rows:
            assert rows[0].status == "sent" and rows[0].provider_message_id is not None
        if kind == "projection":
            draft = execution.plan.actions[0].draft
            assert (await s.get(AuditLog, ledger._id("result", draft))).action.endswith(".sent")
            assert (await s.get(AuditLog, ledger._id("projection", draft))).action.endswith(
                ".projection_pending"
            )
            assert outcome == "sent_projection_pending"
        else:
            assert outcome == "blocked"
    if kind in {"projection", "project"}:
        async with factory.begin() as s:
            with pytest.raises(AdmissionDenied):
                await run.reserve_notice(s, execution, OWNER)
