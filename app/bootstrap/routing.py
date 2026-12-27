"""Mount routers in the established Telegram and MCP precedence order."""

from fastapi import FastAPI

from app.api.alpha_admin_routes import router as alpha_admin_router
from app.api.beta_checkpoint_routes import router as beta_checkpoint_router
from app.api.contact_snapshot_routes import router as contact_snapshot_router
from app.api.dropbox_call_routes import router as dropbox_call_router
from app.api.health_routes import router as health_router
from app.api.mcp_metadata_routes import router as mcp_metadata_router
from app.api.mcp_routes import saved_media_router
from app.api.mcp_transcription_routes import router as mcp_router
from app.api.owner_one_off_transcription import router as owner_one_off_transcription_router
from app.api.routes import router
from app.api.ru_group_attachment import router as ru_group_attachment_router
from app.api.sprint12_routes import router as sprint12_router
from app.api.telegram_ingress import include_telegram_ingress
from app.api.watch_voice_routes import router as watch_voice_router
from app.bootstrap.access_log import install_access_log_policy


def install_routes(app: FastAPI) -> None:
    install_access_log_policy()
    app.include_router(health_router)
    app.include_router(contact_snapshot_router)
    app.include_router(dropbox_call_router)
    app.include_router(mcp_metadata_router)
    app.include_router(mcp_router)
    app.include_router(saved_media_router)
    app.include_router(ru_group_attachment_router)
    app.include_router(owner_one_off_transcription_router)
    app.include_router(alpha_admin_router)
    app.include_router(beta_checkpoint_router)
    app.include_router(watch_voice_router)
    include_telegram_ingress(app)
    app.include_router(sprint12_router)
    app.include_router(router)
