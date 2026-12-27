"""Owner Saved Messages links must resolve on the deployed ASGI route graph."""

from base64 import b64encode
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import httpx
import pytest
from app.api import mcp_metadata_routes, mcp_routes, mcp_transcription_routes
from app.api import personal_product_mcp as media
from app.core.config import Settings, get_settings
from app.core.mcp_oauth import McpOAuthError
from app.main import create_app
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.saved_messages_history import (
    MEDIA_BLOCK,
    MEDIA_TOOL,
    SAVED_MEDIA_SCOPE,
    SavedMediaPart,
    SavedMediaRequest,
)

REF = "1700000000." + "a" * 64
QUERY = SavedMediaRequest(message_id=7, attachment_ref=REF)
SIZE = MEDIA_BLOCK + 5
TARGET = f"{media.SAVED_MEDIA_PATH}/7/{REF}"
AUTH = "Bearer synthetic"


@pytest.fixture
def anyio_backend():
    return "asyncio"


def routes(router):
    for route in router.routes:
        nested = getattr(route, "original_router", None)
        if nested is None:
            yield route
        else:
            yield from routes(nested)


def mcp_posts(router):
    return [r.endpoint for r in routes(router) if r.path == "/mcp" and "POST" in r.methods]


def test_only_download_is_added_to_the_main_graph():
    app = create_app()
    posts = mcp_posts(app)
    assert posts == mcp_posts(mcp_metadata_routes.router) + mcp_posts(
        mcp_transcription_routes.router
    )
    assert posts and len(posts) == len(set(posts))
    assert mcp_routes.mcp_endpoint not in posts
    for target in (app, mcp_routes.router):
        found = [
            r
            for r in routes(target)
            if getattr(r, "endpoint", None) is mcp_routes.mcp_saved_media_download
        ]
        assert len(found) == 1
        assert found[0].methods == {"GET"} and not found[0].include_in_schema


@pytest.fixture
async def endpoint(monkeypatch):
    # No lifespan, database, Telegram adapter, OAuth server or network transport.
    app = create_app()
    settings = Settings(
        _env_file=None,
        GATE_ENV="production",
        GATE_MCP_ENABLED=True,
        MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=media.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN="x" * 43,
    )
    app.dependency_overrides[get_settings] = lambda: settings
    scope = SimpleNamespace(workspace_id="mark-personal", account_ids={TELEGRAM_MARK_RU_ACCOUNT_ID})
    auth = AsyncMock(return_value=SimpleNamespace(access_scope=scope))
    bridge = AsyncMock(side_effect=AssertionError("unexpected bridge access"))
    monkeypatch.setattr(media, "authenticate_mcp_oauth", auth)
    monkeypatch.setattr(media, "_bridge_call", bridge)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://synthetic.invalid"
    ) as client:
        yield client, settings, auth, bridge


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("disabled", 404),
        ("oauth", 401),
        ("workspace", 403),
        ("account", 403),
        ("ref", 404),
    ],
)
async def test_denial_before_media_lookup(endpoint, case, status):
    client, settings, auth, bridge = endpoint
    if case == "disabled":
        settings.gate_mcp_enabled = False
    if case == "oauth":
        auth.side_effect = McpOAuthError(error="invalid_token", description="fixture")
    if case == "workspace":
        auth.return_value.access_scope.workspace_id = "outside"
    if case == "account":
        auth.return_value.access_scope.account_ids = set()
    result = await client.get(
        TARGET + ("x" if case == "ref" else ""),
        headers={} if case == "oauth" else {"Authorization": AUTH},
    )
    assert result.status_code == status
    if case == "disabled":
        auth.assert_not_awaited()
    if case == "oauth":
        assert result.headers["www-authenticate"] == "Bearer"
    bridge.assert_not_awaited()


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("error", "status"),
    [
        ("saved_media_protected", 403),
        ("saved_media_reference_expired", 410),
    ],
)
async def test_bridge_refusal(endpoint, error, status):
    client, _, _, bridge = endpoint
    bridge.side_effect = None
    bridge.return_value = {"error": error}
    result = await client.get(TARGET, headers={"Authorization": AUTH})
    assert result.status_code == status
    assert error not in result.text and REF not in result.text


@pytest.mark.anyio
async def test_advertised_resource_link_obeys_range_and_oauth(endpoint):
    client, settings, auth, bridge = endpoint
    payload = {
        "message_id": 7,
        "offset": 0,
        "attachment": {
            "attachment_ref": REF,
            "size": SIZE,
            "mime_type": "audio/ogg",
            "kind": "voice",
        },
    }
    link = media._history_result(1, QUERY, payload)["result"]["content"][-1]
    assert link["type"] == "resource_link"
    path = urlsplit(link["uri"]).path
    assert path == TARGET
    part = SavedMediaPart(**QUERY.model_dump(), offset=SIZE - 5, length=5)
    bridge.side_effect = [
        payload,
        {**payload, "offset": part.offset, "data": b64encode(b"abcde")},
        payload,
    ]
    response = await client.get(path, headers={"Authorization": AUTH, "Range": "bytes=-5"})
    assert response.status_code == 206 and response.content == b"abcde"
    assert response.headers["content-range"] == f"bytes {SIZE - 5}-{SIZE - 1}/{SIZE}"
    assert response.headers["content-length"] == "5"
    assert response.headers["cache-control"] == "private, no-store"
    auth.assert_awaited_once_with(
        authorization=AUTH,
        settings=settings,
        required_scope=media.PRODUCT_OWNER_SCOPE,
        alternative_scope=SAVED_MEDIA_SCOPE,
    )
    assert [item.args for item in bridge.await_args_list] == [
        (settings, MEDIA_TOOL, AUTH, QUERY),
        (settings, MEDIA_TOOL, AUTH, part),
    ]
    failed = await client.get(path, headers={"Authorization": AUTH, "Range": f"bytes={SIZE}-"})
    assert failed.status_code == 416 and failed.headers["content-range"] == f"bytes */{SIZE}"
    assert bridge.await_count == 3
