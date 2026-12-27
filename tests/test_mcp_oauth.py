from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from uuid import UUID

import jwt
import pytest
from app.api import mcp_routes, mcp_transcription_routes
from app.api.deps import get_db_session
from app.api.routes import get_telegram_client
from app.core import mcp_oauth
from app.core.config import Settings, get_settings
from app.core.mcp_oauth import McpOAuthError, authenticate_mcp_oauth
from app.core.mcp_security import Principal
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from sqlalchemy import Boolean, Column, MetaData, String, Table, Uuid
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

ACCOUNT_ID = "22222222-2222-2222-2222-222222222222"
PROJECT_ID = "33333333-3333-3333-3333-333333333333"
ISSUER = "https://auth.gate.example/"
AUDIENCE = "https://gate.example/mcp"
CLAIM_PREFIX = "https://gate.example/claims"
SECOND_ACCOUNT = str(UUID(int=2))
OTHER_ACCOUNT = str(UUID(int=3))
UNREADABLE_ACCOUNT = str(UUID(int=4))
INACTIVE_ACCOUNT = str(UUID(int=5))
SECOND_PROJECT = str(UUID(int=12))
OTHER_PROJECT = str(UUID(int=13))
ROUTED_PROJECT = str(UUID(int=14))
INACTIVE_PROJECT = str(UUID(int=15))


class StaticJwksClient:
    def __init__(self, public_key: Any) -> None:
        self.public_key = public_key

    def get_signing_key_from_jwt(self, _token: str) -> SimpleNamespace:
        return SimpleNamespace(key=self.public_key)


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture
def signing_key(monkeypatch: pytest.MonkeyPatch) -> Any:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    client = StaticJwksClient(private_key.public_key())
    monkeypatch.setattr(mcp_oauth, "_jwks_client", lambda _url: client)
    return private_key


def _settings(**overrides: Any) -> Settings:
    values: dict[str, Any] = {
        "MCP_AUTH_MODE": "oauth",
        "MCP_AUTHORIZATION_SERVER": ISSUER,
        "MCP_PUBLIC_RESOURCE_URL": AUDIENCE,
        "MCP_OAUTH_JWKS_URL": f"{ISSUER}.well-known/jwks.json",
    }
    values.update(overrides)
    return Settings(**values)


def _claims(**overrides: Any) -> dict[str, Any]:
    now = datetime.now(tz=UTC)
    values: dict[str, Any] = {
        "iss": ISSUER,
        "aud": AUDIENCE,
        "sub": "user-123",
        "iat": now,
        "nbf": now - timedelta(seconds=1),
        "exp": now + timedelta(minutes=5),
        "scope": "gate:status:read gate:inbox:read",
        "gate_workspace_id": "mark-personal",
        "gate_account_ids": [ACCOUNT_ID],
        "gate_project_ids": [PROJECT_ID],
    }
    values.update(overrides)
    return values


@pytest.mark.anyio
async def test_valid_jwt_maps_verified_claims_to_explicit_principal(signing_key: Any) -> None:
    token = jwt.encode(_claims(), signing_key, algorithm="RS256", headers={"kid": "test"})

    principal = await authenticate_mcp_oauth(
        authorization=f"Bearer {token}",
        settings=_settings(),
        required_scope="gate:inbox:read",
    )

    assert principal.subject == "user-123"
    assert principal.auth_method == "oauth2"
    assert principal.access_scope.workspace_id == "mark-personal"
    assert {str(item) for item in principal.access_scope.account_ids} == {ACCOUNT_ID}
    assert {str(item) for item in principal.access_scope.project_ids} == {PROJECT_ID}


@pytest.mark.anyio
@pytest.mark.parametrize(
    "claim_overrides",
    [
        {"iss": "https://attacker.example"},
        {"aud": "https://other.example/mcp"},
        {"exp": datetime.now(tz=UTC) - timedelta(minutes=2)},
    ],
)
async def test_invalid_registered_claims_fail_closed(
    signing_key: Any, claim_overrides: dict[str, Any]
) -> None:
    token = jwt.encode(
        _claims(**claim_overrides),
        signing_key,
        algorithm="RS256",
        headers={"kid": "test"},
    )

    with pytest.raises(McpOAuthError) as exc_info:
        await authenticate_mcp_oauth(
            authorization=f"Bearer {token}",
            settings=_settings(),
            required_scope="gate:inbox:read",
        )

    assert exc_info.value.error == "invalid_token"


@pytest.mark.anyio
async def test_missing_tool_scope_returns_insufficient_scope(signing_key: Any) -> None:
    token = jwt.encode(
        _claims(scope="gate:status:read"),
        signing_key,
        algorithm="RS256",
        headers={"kid": "test"},
    )

    with pytest.raises(McpOAuthError) as exc_info:
        await authenticate_mcp_oauth(
            authorization=f"Bearer {token}",
            settings=_settings(),
            required_scope="gate:inbox:read",
        )

    assert exc_info.value.error == "insufficient_scope"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "claim_overrides",
    [
        {"gate_workspace_id": ""},
        {"gate_account_ids": ["not-a-uuid"]},
        {"gate_project_ids": ["not-a-uuid"]},
    ],
)
async def test_incomplete_access_grants_fail_closed(
    signing_key: Any, claim_overrides: dict[str, Any]
) -> None:
    token = jwt.encode(
        _claims(**claim_overrides),
        signing_key,
        algorithm="RS256",
        headers={"kid": "test"},
    )

    with pytest.raises(McpOAuthError) as exc_info:
        await authenticate_mcp_oauth(
            authorization=f"Bearer {token}",
            settings=_settings(),
            required_scope="gate:inbox:read",
        )

    assert exc_info.value.error == "invalid_token"


@pytest.mark.anyio
async def test_workspace_only_token_defers_grants_to_gate_database(signing_key: Any) -> None:
    claims = _claims()
    claims.pop("gate_account_ids")
    claims.pop("gate_project_ids")
    token = jwt.encode(claims, signing_key, algorithm="RS256", headers={"kid": "test"})

    principal = await authenticate_mcp_oauth(
        authorization=f"Bearer {token}",
        settings=_settings(),
        required_scope="gate:inbox:read",
    )

    assert principal.access_scope.workspace_id == "mark-personal"
    assert principal.access_scope.account_ids == frozenset()
    assert principal.access_scope.project_ids == frozenset()
    assert not principal.access_scope.account_ids_restricted
    assert not principal.access_scope.project_ids_restricted


async def create_workspace_grant_tables(session: AsyncSession) -> tuple[Table, Table, Table]:
    """Create the columns used by the workspace resolver in a disposable test database."""
    metadata = MetaData()
    accounts = Table(
        "accounts",
        metadata,
        Column("id", Uuid, primary_key=True),
        Column("owner", String),
        Column("linked_project_id", Uuid),
        Column("is_active", Boolean),
        Column("read_enabled", Boolean),
    )
    projects = Table(
        "projects", metadata, Column("id", Uuid, primary_key=True), Column("is_active", Boolean)
    )
    messages = Table("messages", metadata, Column("account_id", Uuid), Column("project_id", Uuid))
    for name in ("reply_tasks", "reply_drafts"):
        Table(name, metadata, Column("account_id", Uuid), Column("project_id", Uuid))
    connection = await session.connection()
    await connection.run_sync(metadata.create_all)
    return accounts, projects, messages


@pytest.fixture
async def workspace_session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with async_sessionmaker(engine)() as session:
            accounts, projects, messages = await create_workspace_grant_tables(session)
            await session.execute(
                accounts.insert(),
                [
                    {
                        "id": UUID(account),
                        "owner": owner,
                        "linked_project_id": UUID(project),
                        "is_active": active,
                        "read_enabled": readable,
                    }
                    for account, owner, project, active, readable in (
                        (ACCOUNT_ID, "mark-personal", PROJECT_ID, True, True),
                        (SECOND_ACCOUNT, "mark-personal", SECOND_PROJECT, True, True),
                        (OTHER_ACCOUNT, "synthetic-other", OTHER_PROJECT, True, True),
                        (UNREADABLE_ACCOUNT, "mark-personal", OTHER_PROJECT, True, False),
                        (INACTIVE_ACCOUNT, "mark-personal", OTHER_PROJECT, False, True),
                    )
                ],
            )
            await session.execute(
                projects.insert(),
                [
                    {"id": UUID(project), "is_active": project != INACTIVE_PROJECT}
                    for project in (
                        PROJECT_ID,
                        SECOND_PROJECT,
                        OTHER_PROJECT,
                        ROUTED_PROJECT,
                        INACTIVE_PROJECT,
                    )
                ],
            )
            await session.execute(
                messages.insert(),
                [
                    {"account_id": UUID(ACCOUNT_ID), "project_id": UUID(project)}
                    for project in (ROUTED_PROJECT, INACTIVE_PROJECT)
                ],
            )
            yield session
    finally:
        await engine.dispose()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("workspace", "restrictions", "expected"),
    [
        pytest.param(
            "mark-personal",
            {},
            ({ACCOUNT_ID, SECOND_ACCOUNT}, {PROJECT_ID, SECOND_PROJECT, ROUTED_PROJECT}),
            id="workspace-only",
        ),
        pytest.param(
            "synthetic-other", {}, ({OTHER_ACCOUNT}, {OTHER_PROJECT}), id="other-workspace-only"
        ),
        pytest.param("mark-personal", {"account_ids": []}, None, id="empty-accounts"),
        pytest.param("mark-personal", {"project_ids": []}, None, id="empty-projects"),
        pytest.param(
            "mark-personal", {"account_ids": [], "project_ids": []}, None, id="both-empty"
        ),
        pytest.param(
            "mark-personal",
            {"account_ids": [], "project_ids": [PROJECT_ID]},
            None,
            id="empty-accounts-with-project",
        ),
        pytest.param(
            "mark-personal",
            {"account_ids": [ACCOUNT_ID], "project_ids": []},
            None,
            id="empty-projects-with-account",
        ),
        pytest.param("mark-personal", {"account_ids": None}, None, id="explicit-null"),
        pytest.param("mark-personal", {"project_ids": ""}, None, id="empty-legacy-string"),
        pytest.param(
            "mark-personal",
            {"account_ids": [ACCOUNT_ID, OTHER_ACCOUNT, INACTIVE_ACCOUNT, UNREADABLE_ACCOUNT]},
            ({ACCOUNT_ID}, {PROJECT_ID, ROUTED_PROJECT}),
            id="accounts-only",
        ),
        pytest.param(
            "mark-personal",
            {"project_ids": [ROUTED_PROJECT, OTHER_PROJECT, INACTIVE_PROJECT]},
            ({ACCOUNT_ID, SECOND_ACCOUNT}, {ROUTED_PROJECT}),
            id="projects-only",
        ),
        pytest.param(
            "mark-personal",
            {"account_ids": [ACCOUNT_ID], "project_ids": [PROJECT_ID]},
            ({ACCOUNT_ID}, {PROJECT_ID}),
            id="full-valid-grant",
        ),
        pytest.param(
            "mark-personal",
            {
                "account_ids": [ACCOUNT_ID, OTHER_ACCOUNT],
                "project_ids": [PROJECT_ID, SECOND_PROJECT, OTHER_PROJECT],
            },
            ({ACCOUNT_ID}, {PROJECT_ID}),
            id="full-grant-intersected",
        ),
        pytest.param(
            "synthetic-other",
            {"account_ids": [ACCOUNT_ID], "project_ids": [PROJECT_ID]},
            None,
            id="full-grant-without-workspace-overlap",
        ),
        pytest.param(
            "mark-personal",
            {"account_ids": [ACCOUNT_ID], "project_ids": [SECOND_PROJECT]},
            None,
            id="project-unreachable-from-effective-accounts",
        ),
    ],
)
async def test_common_mcp_resolves_signed_workspace_grants(
    signing_key: Any,
    workspace_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
    workspace: str,
    restrictions: dict[str, Any],
    expected: tuple[set[str], set[str]] | None,
) -> None:
    settings = _settings(
        GATE_MCP_ENABLED=True,
        MCP_OAUTH_WORKSPACE_CLAIM=f"{CLAIM_PREFIX}/workspace_id",
        MCP_OAUTH_ACCOUNT_IDS_CLAIM=f"{CLAIM_PREFIX}/account_ids",
        MCP_OAUTH_PROJECT_IDS_CLAIM=f"{CLAIM_PREFIX}/project_ids",
    )
    claims = _claims(scope="gate:status:read", azp="synthetic-client")
    for name in ("gate_workspace_id", "gate_account_ids", "gate_project_ids"):
        claims.pop(name)
    claims[f"{CLAIM_PREFIX}/workspace_id"] = workspace
    claims.update({f"{CLAIM_PREFIX}/{name}": value for name, value in restrictions.items()})
    token = jwt.encode(claims, signing_key, algorithm="RS256")
    seen: list[Principal] = []
    options = []

    async def status_snapshot(*, principal: Principal, **_kwargs: Any) -> tuple[dict, list]:
        seen.append(principal)
        options.append(_kwargs["include_call_receipts"])
        return {}, []

    app = FastAPI()
    app.include_router(mcp_transcription_routes.router)
    app.dependency_overrides[get_settings] = lambda: settings
    app.dependency_overrides[get_db_session] = lambda: workspace_session
    app.dependency_overrides[get_telegram_client] = lambda: None
    monkeypatch.setattr(mcp_routes, "build_status_snapshot", status_snapshot)
    monkeypatch.setattr(mcp_routes, "format_status_text", lambda *_args: "synthetic status")
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://gate.example"
    ) as client:
        response = await client.post(
            "/mcp",
            headers={"Authorization": f"Bearer {token}"},
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "gate_get_status"},
            },
        )

    assert response.status_code == 200
    result = response.json()["result"]
    if expected is None:
        assert result["isError"] is True
        assert 'error="insufficient_scope"' in result["_meta"]["mcp/www_authenticate"][0]
        assert not seen
        return

    assert result["isError"] is False
    (principal,) = seen
    scope = principal.access_scope
    assert scope.workspace_id == workspace
    assert (
        {str(value) for value in scope.account_ids},
        {str(value) for value in scope.project_ids},
    ) == expected
    assert principal.oauth_issuer == ISSUER
    assert principal.oauth_client_id == "synthetic-client"
    assert options == [False]
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="https://gate.example"
    ) as client:
        for value in (True, False, None, "", 1, "true", {}):
            reply = await client.post(
                "/mcp", headers={"Authorization": f"Bearer {token}"},
                json={
                    "jsonrpc": "2.0", "id": 2, "method": "tools/call",
                    "params": {
                        "name": "gate_get_status", "arguments": {"include_call_receipts": value}
                    },
                },
            )
            if type(value) is bool:
                assert reply.json()["result"]["isError"] is False
            else:
                assert reply.json()["error"]["code"] == -32602
    assert options == [False, True, False]
    assert all(item.access_scope == scope for item in seen)


@pytest.mark.anyio
async def test_symmetric_algorithms_are_never_accepted() -> None:
    token = jwt.encode(_claims(), "a" * 64, algorithm="HS256")

    with pytest.raises(McpOAuthError) as exc_info:
        await authenticate_mcp_oauth(
            authorization=f"Bearer {token}",
            settings=_settings(MCP_OAUTH_ALLOWED_ALGORITHMS="HS256"),
            required_scope="gate:inbox:read",
        )

    assert exc_info.value.error == "invalid_token"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "client_claims", [{}, {"azp": True}, {"client_id": " "}, {"azp": "work", "client_id": "other"}]
)
async def test_personal_scope_requires_unambiguous_verified_client(signing_key, client_claims):
    token = jwt.encode(
        _claims(scope="gate:personal:send_text", **client_claims),
        signing_key,
        algorithm="RS256",
        headers={"kid": "test"},
    )
    with pytest.raises(McpOAuthError) as error:
        await authenticate_mcp_oauth(
            authorization=f"Bearer {token}",
            settings=_settings(),
            required_scope="gate:personal:send_text",
        )
    assert error.value.error == "invalid_token"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "client_claims", [{"azp": "work"}, {"client_id": "work"}, {"azp": "work", "client_id": "work"}]
)
async def test_personal_principal_keeps_signed_issuer_and_client(signing_key, client_claims):
    token = jwt.encode(
        _claims(scope="gate:personal:send_text", **client_claims),
        signing_key,
        algorithm="RS256",
        headers={"kid": "test"},
    )
    principal = await authenticate_mcp_oauth(
        authorization=f"Bearer {token}",
        settings=_settings(),
        required_scope="gate:personal:send_text",
    )
    assert principal.oauth_issuer == ISSUER and principal.oauth_client_id == "work"
