"""Explicit synthetic-only preview. Owner approval is a separate Telegram receipt."""

from typing import Protocol
from uuid import UUID

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.mcp_results import JsonObject, tool_error_result, tool_result
from app.application.acceptance_plan import exact_trial_scope, require
from app.application.acceptance_trial import MAX_TEXTS
from app.core.config import Settings
from app.core.config_profiles import BusinessSwitches, TelegramWorkers
from app.core.mcp_security import Principal
from app.infrastructure.acceptance_identity import TrialLifetime, authenticate_trial
from app.infrastructure.acceptance_supervisor import TrialSupervisor

NAME = "gate_prepare_owner_trial"


class Resolver(Protocol):
    async def __call__(self, *, session: AsyncSession, principal: Principal) -> Principal: ...


def configured(settings: Settings) -> bool:
    if not isinstance(settings, Settings):
        return False
    business = BusinessSwitches.from_settings(settings)
    workers = TelegramWorkers.from_settings(settings)
    return (
        settings.mcp_auth_mode == "oauth"
        and settings.gate_mcp_enabled
        and settings.gate_env == "production"
        # A supplied platform environment can veto the preview, never enable it.
        and settings.railway_environment_name in (None, "production")
        and settings.deployment_service == "gate"
        and settings.gate_workspace_id == "mark-personal"
        and business.enabled
        and business.ru
        and business.by
        and workers.telegram
        and workers.sequences
        and bool(settings.gate_watch_voice_work_owner_subject.get_secret_value().strip())
    )


async def verified_pair_reader(
    settings: Settings, authorization: str | None, active: Principal,
) -> bool:
    """Check the original signed grants as well as the resolved owner's scope."""
    if not configured(settings) or not exact_trial_scope(active.access_scope):
        return False
    try:
        signed = await authenticate_trial(authorization=authorization, settings=settings)
    except Exception:
        # Never expose credentials, verification failures or token contents.
        return False
    return (
        active.auth_method == signed.auth_method == "oauth2"
        and active == signed
        and {"gate:personal:owner", "gate:inbox:read", "gate:status:read",
             "gate:drafts:write", "gate:messages:send"} <= active.scopes
    )


def descriptors(settings: Settings) -> list[JsonObject]:
    if not configured(settings):
        return []
    security = [
        {
            "type": "oauth2",
            "scopes": [
                "gate:messages:send",
                "gate:inbox:read",
                "gate:drafts:write",
            ],
        }
    ]
    return [
        {
            "name": NAME,
            "title": "Prepare one Gate owner trial",
            "description": (
                "Owner only. Prepare a private Gate #1008 RU/BY synthetic Business series. "
                "Show the owner the exact preview. Never simulate or send the approval. "
                "A fresh private Telegram approval triggers up to seven texts and one notice."
            ),
            "inputSchema": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "draft_ids": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": MAX_TEXTS,
                        "uniqueItems": True,
                        "items": {"type": "string", "format": "uuid"},
                    }
                },
                "required": ["draft_ids"],
            },
            "annotations": {
                "readOnlyHint": False,
                "destructiveHint": True,
                "openWorldHint": True,
                "idempotentHint": False,
            },
            "securitySchemes": security,
            "_meta": {"securitySchemes": security},
        }
    ]


async def review_status(request: Request | None, principal: Principal) -> str | None:
    if request is None or not exact_trial_scope(principal.access_scope):
        return None
    supervisor = getattr(request.app.state, "owner_trial", None)
    if not isinstance(supervisor, TrialSupervisor):
        return None
    try:
        status = await supervisor.status()
        check = await supervisor.diagnostics()
        return f"{status}\n- owner_trial_preflight: read_only {check}"
    except Exception:
        return "unknown"


async def call(
    request: Request | None,
    request_id: object,
    settings: Settings,
    authorization: str | None,
    arguments: object,
    resolve: Resolver,
) -> JsonObject:
    try:
        require(configured(settings) and request is not None)
        assert request is not None
        supervisor = getattr(request.app.state, "owner_trial", None)
        require(isinstance(supervisor, TrialSupervisor))
        assert isinstance(supervisor, TrialSupervisor)
        require(type(arguments) is dict and arguments.keys() == {"draft_ids"})
        assert isinstance(arguments, dict)
        raw = arguments["draft_ids"]
        require(type(raw) is list and 1 <= len(raw) <= MAX_TEXTS)
        require(all(type(item) is str and len(item) == 36 for item in raw))
        drafts = tuple(UUID(item) for item in raw)
        require(len(set(drafts)) == len(drafts) and [str(d) for d in drafts] == raw)
        factory = request.app.state.database_runtime.session_factory

        lifetime = TrialLifetime()

        async def authenticate() -> Principal:
            # Keep the original signed restrictions. Active DB grants can only narrow them.
            require(configured(settings))
            signed = await authenticate_trial(
                authorization=authorization, settings=settings, lifetime=lifetime
            )
            async with factory() as session:
                active = await resolve(session=session, principal=signed)
            require(exact_trial_scope(active.access_scope))
            return active

        require(settings.telegram_bot_username == "gate_m_bot")
        preview = await supervisor.preview(drafts, authenticate, lifetime)
        return tool_result({"preview": preview}, preview, request_id)
    except Exception:
        return tool_error_result(
            request_id=request_id,
            code="trial_unavailable",
            message="Owner trial unavailable. Check grants and existing operations.",
        )
