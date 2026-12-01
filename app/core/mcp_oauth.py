"""OAuth access-token validation for the Gate MCP resource server."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Callable
from functools import lru_cache
from typing import Any
from uuid import UUID

import jwt
from jwt import PyJWKClient
from jwt.exceptions import InvalidTokenError, PyJWKClientError

from app.core.config import Settings
from app.core.mcp_security import AccessScope, Principal

ASYMMETRIC_JWT_ALGORITHMS = frozenset(
    {"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512"}
)


class McpOAuthError(Exception):
    """Safe OAuth error suitable for an MCP WWW-Authenticate challenge."""

    def __init__(self, *, error: str, description: str) -> None:
        super().__init__(description)
        self.error = error
        self.description = description


async def authenticate_mcp_oauth(
    *,
    authorization: str | None,
    settings: Settings,
    required_scope: str,
    claim_defaults: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    alternative_scope: str | None = None,
) -> Principal:
    """Validate a Gate OAuth access token and map its claims to an explicit principal."""

    token = _extract_bearer_token(authorization)
    if token is None:
        raise McpOAuthError(
            error="invalid_token",
            description="A valid Gate access token is required",
        )
    try:
        claims = await asyncio.to_thread(_decode_access_token, token, settings)
        if claim_defaults is not None:
            claims = claim_defaults(claims)
        return _principal_from_claims(
            claims=claims,
            settings=settings,
            required_scope=required_scope,
            alternative_scope=alternative_scope,
        )
    except McpOAuthError:
        raise
    except (InvalidTokenError, PyJWKClientError, OSError, ValueError) as exc:
        raise McpOAuthError(
            error="invalid_token",
            description="The Gate access token is invalid or expired",
        ) from exc


def _decode_access_token(token: str, settings: Settings) -> dict[str, Any]:
    algorithms = _allowed_algorithms(settings.mcp_oauth_allowed_algorithms)
    signing_key = _jwks_client(settings.mcp_oauth_jwks_url.strip()).get_signing_key_from_jwt(token)
    claims = jwt.decode(
        token,
        signing_key.key,
        algorithms=algorithms,
        audience=settings.mcp_public_resource_url.strip().rstrip("/"),
        issuer=settings.mcp_authorization_server.strip(),
        leeway=settings.mcp_oauth_clock_skew_seconds,
        options={
            "require": ["exp", "iat", "iss", "aud", "sub"],
            "verify_signature": True,
            "verify_exp": True,
            "verify_iat": True,
            "verify_nbf": True,
            "verify_iss": True,
            "verify_aud": True,
            "verify_sub": True,
        },
    )
    return dict(claims)


@lru_cache(maxsize=8)
def _jwks_client(jwks_url: str) -> PyJWKClient:
    if not jwks_url.startswith("https://"):
        raise ValueError("MCP_OAUTH_JWKS_URL must use HTTPS")
    return PyJWKClient(
        jwks_url,
        cache_keys=True,
        cache_jwk_set=True,
        lifespan=300,
        timeout=5,
    )


def _allowed_algorithms(value: str) -> list[str]:
    configured = [item.strip() for item in value.split(",") if item.strip()]
    if not configured or any(item not in ASYMMETRIC_JWT_ALGORITHMS for item in configured):
        raise ValueError("MCP OAuth algorithms must be an explicit asymmetric allow-list")
    return configured


def _principal_from_claims(
    *, claims: dict[str, Any], settings: Settings, required_scope: str,
    alternative_scope: str | None = None,
) -> Principal:
    scopes = _claim_scopes(claims)
    if required_scope not in scopes and alternative_scope not in scopes:
        raise McpOAuthError(
            error="insufficient_scope",
            description=f"The Gate access token requires scope {required_scope}",
        )

    subject = claims.get("sub")
    workspace_id = claims.get(settings.mcp_oauth_workspace_claim)
    if not isinstance(subject, str) or not subject.strip():
        raise ValueError("OAuth subject claim is missing")
    if not isinstance(workspace_id, str) or not workspace_id.strip():
        raise ValueError("OAuth workspace grant is missing")

    access_scope = AccessScope(
        workspace_id=workspace_id.strip(),
        account_ids=_optional_uuid_claim(
            claims.get(settings.mcp_oauth_account_ids_claim),
            claim_name=settings.mcp_oauth_account_ids_claim,
        ),
        project_ids=_optional_uuid_claim(
            claims.get(settings.mcp_oauth_project_ids_claim),
            claim_name=settings.mcp_oauth_project_ids_claim,
        ),
        account_ids_restricted=settings.mcp_oauth_account_ids_claim in claims,
        project_ids_restricted=settings.mcp_oauth_project_ids_claim in claims,
    )
    issuer = claims.get("iss")
    client = claims.get("azp", claims.get("client_id"))
    if required_scope.startswith("gate:personal:"):
        if (
            not isinstance(issuer, str)
            or not issuer
            or len(issuer) > 2048
            or not isinstance(client, str)
            or not client.strip()
            or len(client) > 256
            or client != client.strip()
            or ("azp" in claims and "client_id" in claims and claims["azp"] != claims["client_id"])
        ):
            raise ValueError("OAuth personal client identity is missing or ambiguous")
    return Principal(
        subject=subject.strip(),
        auth_method="oauth2",
        scopes=scopes,
        access_scope=access_scope,
        oauth_issuer=issuer if isinstance(issuer, str) else None,
        oauth_client_id=client if isinstance(client, str) else None,
    )


def _claim_scopes(claims: dict[str, Any]) -> frozenset[str]:
    values: list[str] = []
    for claim_name in ("scope", "scp"):
        claim = claims.get(claim_name)
        if isinstance(claim, str):
            values.extend(item for item in re.split(r"[\s,]+", claim) if item)
        elif isinstance(claim, list) and all(isinstance(item, str) for item in claim):
            values.extend(claim)
    return frozenset(values)


def _optional_uuid_claim(value: Any, *, claim_name: str) -> frozenset[UUID]:
    if value is None:
        return frozenset()
    return _uuid_claim(value, claim_name=claim_name)


def _uuid_claim(value: Any, *, claim_name: str) -> frozenset[UUID]:
    if isinstance(value, str):
        raw_values = [item for item in re.split(r"[\s,]+", value) if item]
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        raw_values = value
    else:
        raise ValueError(f"OAuth {claim_name} claim must contain UUID strings")
    try:
        return frozenset(UUID(item) for item in raw_values)
    except ValueError as exc:
        raise ValueError(f"OAuth {claim_name} claim must contain UUID strings") from exc


def _extract_bearer_token(authorization: str | None) -> str | None:
    if not authorization:
        return None
    scheme, separator, credential = authorization.partition(" ")
    if separator != " " or scheme.casefold() != "bearer" or not credential.strip():
        return None
    return credential.strip()
