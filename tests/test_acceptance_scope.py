"""Only the actual owner sees a coarse scope hint, not an account lookup."""

from dataclasses import replace
from unittest.mock import AsyncMock

import pytest
from app.api import mcp_routes
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID

from test_acceptance_entry import settings
from test_acceptance_path import OWNER


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(("case", "reason"), [
    ("pair", "scope_matches"),
    ("ru", "signed_pair_missing"),
    ("unsigned", "explicit_grants_missing"),
    ("unsigned_project", "explicit_grants_missing"),
    ("inactive", "effective_pair_missing"),
    ("no_draft", "action_scope_missing"),
    ("no_project", None),
    ("inconsistent_project", None),
    ("other", None),
    ("other_workspace", None),
    ("reader", None),
    ("disabled", None),
])
async def test_trial_scope_only_in_owner_status_text(monkeypatch, case, reason):
    config = settings()
    grant = OWNER.access_scope
    single = replace(grant, account_ids=frozenset({TELEGRAM_MARK_RU_ACCOUNT_ID}))
    scopes = OWNER.scopes | {"gate:personal:owner", "gate:status:read"}
    if case == "ru":
        grant = single
    if case == "unsigned":
        grant = replace(grant, account_ids_restricted=False, account_ids=frozenset())
    if case == "unsigned_project":
        grant = replace(grant, project_ids_restricted=False, project_ids=frozenset())
    if case in {"no_project", "inconsistent_project"}:
        grant = replace(grant, project_ids=frozenset())
    if case == "other_workspace":
        grant = replace(grant, workspace_id="other")
    if case == "no_draft":
        scopes = scopes - {"gate:drafts:write"}
    if case == "reader":
        scopes = scopes - {"gate:personal:owner"}
    if case == "disabled":
        config = config.model_copy(update={"gate_account_by_send_enabled": False})
    signed = replace(
        OWNER, access_scope=grant, scopes=scopes,
        subject="other" if case == "other" else OWNER.subject,
    )
    effective = replace(
        signed, access_scope=single if case in {"inactive", "ru", "unsigned", "unsigned_project"}
        else OWNER.access_scope if case == "inconsistent_project" else grant,
    )
    auth = AsyncMock(return_value=signed)
    resolve = AsyncMock(return_value=effective)
    snapshot = AsyncMock(return_value=({"ok": True}, {}))
    monkeypatch.setattr(mcp_routes, "authenticate_mcp_oauth", auth)
    monkeypatch.setattr(mcp_routes, "_resolve_workspace_principal", resolve)
    monkeypatch.setattr(mcp_routes, "build_status_snapshot", snapshot)
    monkeypatch.setattr(mcp_routes, "format_status_text", lambda *_: "fixture")
    session = object()
    response = await mcp_routes.mcp_endpoint(
        payload={"jsonrpc": "2.0", "id": 8, "method": "tools/call",
                 "params": {"name": "gate_get_status"}},
        authorization="Bearer synthetic", settings=config, session=session, telegram=None,
    )
    result = response["result"]
    assert result["structuredContent"] == {"ok": True}
    suffix = f"\n- owner_trial_scope: {reason}" if reason else ""
    assert result["content"] == [{"type": "text", "text": "fixture" + suffix}]
    auth.assert_awaited_once()
    assert auth.await_args.kwargs["required_scope"] == "gate:status:read"
    resolve.assert_awaited_once_with(session=session, principal=signed)
    assert snapshot.await_args.kwargs["principal"] is effective
