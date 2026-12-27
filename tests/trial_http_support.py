"""ASGI harness for both supported MCP entry points. No external transports."""

from types import SimpleNamespace

import httpx
from app.api import mcp_transcription_routes
from app.api.deps import get_db_session
from app.api.routes import get_telegram_client
from app.bootstrap.routing import install_routes
from app.core.config import get_settings
from fastapi import FastAPI


def application(config, supervisor, factory, telegram, profile):
    app = FastAPI()
    if profile == "service":
        install_routes(app)
    else:
        app.include_router(mcp_transcription_routes.router)
    app.state.owner_trial = supervisor
    app.state.database_runtime = SimpleNamespace(session_factory=factory)
    app.dependency_overrides[get_settings] = lambda: config
    app.dependency_overrides[get_telegram_client] = lambda: telegram
    app.dependency_overrides[get_db_session] = lambda: None
    return app


async def call(app, name, args):
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://test.invalid",
    ) as client:
        response = await client.post(
            "/mcp",
            headers={"Authorization": "Bearer synthetic"},
            json={"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                  "params": {"name": name, "arguments": args}},
        )
    response.raise_for_status()
    body = response.json()
    assert body["id"] == 4 and "error" not in body, body
    return body["result"]
