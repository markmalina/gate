"""Separate verified OAuth boundary for the private #1008 trial."""

import hmac

from app.application.acceptance_plan import exact_trial_scope, require
from app.core.config import Settings
from app.core.mcp_oauth import authenticate_mcp_oauth
from app.core.mcp_security import Principal


def _check_client(claims: dict[str, object]) -> dict[str, object]:
    """Run after JWT validation and before client claims collapse into Principal."""
    client = claims.get("azp", claims.get("client_id"))
    subject = claims.get("sub")
    require(
        isinstance(subject, str)
        and bool(subject)
        and subject.strip() == subject
        and isinstance(client, str)
        and 0 < len(client) <= 256
        and client.isprintable()
        and client.strip() == client
        and all(claims.get(name, client) == client for name in ("azp", "client_id")),
        "trial_identity_denied",
    )
    return claims


async def authenticate_trial(*, authorization: str | None, settings: Settings) -> Principal:
    """No bearer fallback, inferred grants or execution proof from request arguments."""
    owner = settings.gate_watch_voice_work_owner_subject.get_secret_value()
    require(
        settings.mcp_auth_mode == "oauth"
        and settings.gate_mcp_enabled
        and bool(owner.strip())
        and settings.mcp_authorization_server.startswith("https://")
        and settings.mcp_public_resource_url.startswith("https://"),
        "trial_identity_unavailable",
    )
    principal = await authenticate_mcp_oauth(
        authorization=authorization,
        settings=settings,
        required_scope="gate:messages:send",
        claim_defaults=_check_client,
    )
    scope = principal.access_scope
    require(
        hmac.compare_digest(principal.subject.encode(), owner.encode())
        and "gate:inbox:read" in principal.scopes
        and exact_trial_scope(scope),
        "trial_identity_denied",
    )
    return principal
