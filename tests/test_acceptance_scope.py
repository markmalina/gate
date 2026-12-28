"""Only the actual owner sees a coarse scope hint, not an account lookup."""

from dataclasses import replace
from unittest.mock import AsyncMock
from uuid import uuid4

import jwt
import pytest
from app.api import mcp_routes
from app.api.acceptance_scope import TrialScopeCheck
from app.application.acceptance_plan import AdmissionDenied
from app.core.mcp_oauth import authenticate_mcp_oauth
from app.infrastructure.acceptance_identity import authenticate_trial
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.product_contract import MCP_RESOURCE

from test_acceptance_entry import settings
from test_acceptance_path import OWNER
from test_mcp_oauth import _claims
from test_mcp_oauth import signing_key as signing_key  # noqa: F401


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.anyio
@pytest.mark.parametrize(("case", "reason"), [
    ("pair", "scope_matches"),
    ("ru", "signed_pair_missing"),
    ("unsigned", "explicit_grants_missing"),
    ("unsigned_project", "explicit_grants_missing"),
    ("neither", "explicit_grants_missing"),
    ("extras", "signed_scope_too_broad"),
    ("different", "signed_pair_missing"),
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
    if case in {"unsigned", "neither"}:
        grant = replace(grant, account_ids_restricted=False, account_ids=frozenset())
    if case in {"unsigned_project", "neither"}:
        grant = replace(grant, project_ids_restricted=False, project_ids=frozenset())
    if case in {"extras", "different"}:
        accounts = single.account_ids if case == "different" else grant.account_ids
        grant = replace(
            grant, account_ids=accounts | {uuid4()}, project_ids=grant.project_ids | {uuid4()},
        )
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
        signed, access_scope=single if case in {
            "inactive", "ru", "unsigned", "unsigned_project", "neither", "different"
        }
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
    details = {
        "pair": ("exact", "exact"),
        "inactive": ("exact", "exact"),
        "ru": ("partial", "exact"),
        "unsigned": ("missing", "exact"),
        "unsigned_project": ("exact", "missing"),
        "neither": ("missing", "missing"),
        "extras": ("extra", "extra"),
        "different": ("different", "extra"),
    }
    if case in details:
        accounts, projects = details[case]
        suffix += (
            f"\n- owner_trial_grants: accounts={accounts} projects={projects} "
            "account_key=default project_key=default"
        )
    assert result["content"] == [{"type": "text", "text": "fixture" + suffix}]
    auth.assert_awaited_once()
    assert auth.await_args.kwargs["required_scope"] == "gate:status:read"
    resolve.assert_awaited_once_with(session=session, principal=signed)
    assert snapshot.await_args.kwargs["principal"] is effective


@pytest.mark.anyio
@pytest.mark.parametrize("accounts", ["missing", "partial", "exact", "extra"])
@pytest.mark.parametrize("projects", ["missing", "exact", "extra"])
async def test_verified_claims_are_distinct_from_workspace_resolution(
    signing_key, accounts, projects,
):
    namespace = MCP_RESOURCE.removesuffix("/mcp") + "/claims/"
    config = settings().model_copy(update={
        "mcp_oauth_account_ids_claim": namespace + "account_ids",
        "mcp_oauth_project_ids_claim": "private-custom-key",
    })
    claims = _claims(
        sub=OWNER.subject, iss=config.mcp_authorization_server, aud=config.mcp_public_resource_url,
        azp="synthetic-client",
        scope=" ".join(OWNER.scopes | {"gate:personal:owner", "gate:status:read"}),
    )
    # Unrelated default keys in _claims must never substitute for configured keys.
    if accounts in {"exact", "extra"}:
        claims[config.mcp_oauth_account_ids_claim] = list(map(str, OWNER.access_scope.account_ids))
    elif accounts == "partial":
        claims[config.mcp_oauth_account_ids_claim] = [str(TELEGRAM_MARK_RU_ACCOUNT_ID)]
    if accounts == "extra":
        claims[config.mcp_oauth_account_ids_claim].append(str(uuid4()))
    if projects in {"exact", "extra"}:
        claims[config.mcp_oauth_project_ids_claim] = list(map(str, OWNER.access_scope.project_ids))
    if projects == "extra":
        claims[config.mcp_oauth_project_ids_claim].append(str(uuid4()))
    token = jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "test"})
    header = f"Bearer {token}"
    signed = await authenticate_mcp_oauth(
        authorization=header, settings=config, required_scope="gate:status:read",
    )
    effective = replace(signed, access_scope=OWNER.access_scope)
    if accounts == "partial":
        effective = replace(
            signed,
            access_scope=replace(OWNER.access_scope, account_ids=signed.access_scope.account_ids),
        )
    check = TrialScopeCheck()
    check.observe(config, signed, effective)
    assert check.grants == (
        f"accounts={accounts} projects={projects} account_key=runbook project_key=custom"
    )
    if accounts == projects == "exact":
        assert await authenticate_trial(authorization=header, settings=config) == signed
    else:
        with pytest.raises(AdmissionDenied):
            await authenticate_trial(authorization=header, settings=config)
    check.observe(config, signed, replace(effective, subject="other"))
    assert check.status_hint is check.grants is None
