"""Generate offline MCP response fixtures from Gate's real ASGI application."""

import argparse
import asyncio
import hashlib
import json
import os
import socket
from contextlib import AsyncExitStack
from pathlib import Path
from unittest.mock import patch
from uuid import UUID

import httpx
from app.api import mcp_routes, mcp_status, mtproto_mcp, owner_bonus, personal_product_mcp
from app.api.personal_command_mcp import PERSONAL_COMMAND_SCOPES
from app.core import mcp_oauth
from app.core.config import Settings, get_settings
from app.main import create_app
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from pydantic import SecretStr

import test_mcp_routes as ports

PROFILES = ("disabled", "read_only", "owner", "agent", "foreign", "legacy")
BASELINE = Path(__file__).with_name("mcp-v1.json")
TOKEN = "fixture-MCP-private-sentinel"
PROJECT = UUID("33333333-3333-3333-3333-333333333333")
SCOPES = [
    "gate:status:read",
    "gate:inbox:read",
    "gate:drafts:write",
    "gate:messages:send",
    "gate:agents:manage",
    "gate:personal:owner",
    "gate:personal:jobs:read",
    "gate:personal:jobs:cancel",
    "gate:personal:send_text",
]


def settings_for(profile):
    product = profile in ("owner", "agent", "foreign")
    settings = Settings(
        _env_file=None,
        GATE_MCP_ENABLED=profile != "disabled",
        GATE_ENV="production" if product else "development",
        GATE_SEND_ENABLED=product,
        MCP_AUTH_MODE="temporary_bearer" if profile == "legacy" else "oauth",
        MCP_AUTHORIZATION_SERVER="https://auth.example.invalid",
        MCP_PUBLIC_RESOURCE_URL=personal_product_mcp.MCP_RESOURCE,
        MCP_OAUTH_JWKS_URL="https://auth.example.invalid/jwks",
        MCP_READ_BEARER_TOKEN=TOKEN,
        MCP_READ_WORKSPACE_ID="mark-personal",
        MCP_READ_ACCOUNT_IDS=str(TELEGRAM_MARK_RU_ACCOUNT_ID),
        MCP_READ_PROJECT_IDS=str(PROJECT),
        GATE_PERSONAL_COMMAND_TOOLS_ENABLED=product,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("x" * 43 if product else ""),
        GATE_PERSONAL_BY_SENDER_BRIDGE_TOKEN=SecretStr("y" * 43 if product else ""),
    )
    if not product:
        return settings
    return settings.model_copy(
        update={
            "gate_workspace_id": "mark-personal",
            "gate_watch_voice_work_owner_subject": SecretStr("fixture-owner"),
            "gate_watch_voice_work_mcp_enabled": True,
            "gate_watch_voice_data_gate_approved": True,
            "gate_watch_voice_workspace_key": "mark-personal",
            "dropbox_call_account_id": "fixture",
            "gate_owner_task_grant": SecretStr(
                json.dumps(
                    {
                        "policy": owner_bonus.POLICY,
                        "mode": "hourly",
                        "organization": "org-fixture",
                        "enabled_at": 1,
                    }
                )
            ),
            **{
                f"gate_personal_{flag}_enabled": True
                for flag in (
                    "by_tools",
                    "group_tools",
                    "dialog_catalog",
                    "ru_history",
                    "ru_text",
                    "owner_media_tools",
                )
            },
        }
    )


def claims(profile, token, settings):
    assert token == TOKEN
    return {
        "sub": "fixture-" + profile,
        "iss": settings.mcp_authorization_server,
        "azp": "fixture-client",
        "scope": {"read_only": SCOPES[:2], "agent": SCOPES[1:3]}.get(profile, SCOPES),
        settings.mcp_oauth_workspace_claim: "elsewhere"
        if profile == "foreign"
        else "mark-personal",
        settings.mcp_oauth_account_ids_claim: [str(TELEGRAM_MARK_RU_ACCOUNT_ID)],
        settings.mcp_oauth_project_ids_claim: [str(PROJECT)],
    }


class EmptySession:
    """Only these synthetic account and project grants exist. Never opens a DB."""

    async def execute(self, statement):
        class Rows:
            def scalars(self):
                column = statement.column_descriptions[0]["expr"]
                if column is mcp_routes.Account.id:
                    params = statement.compile().params.values()
                    return [TELEGRAM_MARK_RU_ACCOUNT_ID] if "mark-personal" in params else []
                if column is mcp_routes.Project.id:
                    return [PROJECT]
                return []

            def all(self):
                return []

            def scalar_one(self):
                return 0

            def one_or_none(self):
                return None

        return Rows()

    async def scalar(self, statement):
        return 0

    async def rollback(self):
        pass


async def fake_bridge(request):
    if request.url.path == "/gate-m/personal/mtproto":
        assert json.loads(request.content) == {"tool": "saved", "arguments": {}}
        return httpx.Response(
            200,
            json={
                "account": "BY"
                if str(request.url).startswith(mtproto_mcp.BY_SENDER_ORIGIN)
                else "RU",
                "kind": "saved",
                "label": None,
                "folder": None,
                "peer_ref": "fixture-owner",
            },
        )
    return httpx.Response(503)


def set_ports(stack, denied, requests):
    def offline(*args, **kwargs):
        denied.append("network")
        raise AssertionError("MCP snapshot attempted network access")

    for name in ("connect", "connect_ex", "sendto"):
        stack.enter_context(patch.object(socket.socket, name, offline))
    stack.enter_context(patch.object(socket, "getaddrinfo", offline))

    async def transport(self, request):
        requests.append([request.method, request.url.host, request.url.path])
        return await fake_bridge(request)

    stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", transport))
    for name, stub in {
        "beta_katya_space_operational_status": ports._beta_katya_status,
        "beta_wedding_space_operational_status": ports._beta_wedding_status,
        "telegram_voice_operational_status": ports._voice_status,
        "telegram_business_text_parity_status": ports._parity_status,
        "historical_debt_diagnostics": ports._historical_debt_status,
        "owner_voice_archive_inventory": ports._voice_archive_inventory,
        "become_controlled_intake_status": ports._become_intake_status,
        "become_i4_recovery_status": ports._become_recovery_status,
        "become_quest_status": ports._become_quest_status,
        "probe_all_i4_connectivity": ports._become_connectivity,
    }.items():
        stack.enter_context(patch.object(mcp_status, name, stub))
    stack.enter_context(patch.object(owner_bonus, "record", return_value={"state": "suspended"}))


def response_record(response):
    assert response.status_code < 500
    return {
        "http": response.status_code,
        "challenge": response.headers.get_list("www-authenticate"),
        "body": response.json(),
    }


async def rpc(client, method, params=None, *, anonymous=False):
    request = {"jsonrpc": "2.0", "id": 1, "method": method}
    if params is not None:
        request["params"] = params
    headers = {} if anonymous else {"authorization": "Bearer " + TOKEN}
    return response_record(await client.post("/mcp", headers=headers, json=request))


def items(record, key):
    return record["body"].get("result", {}).get(key, [])


async def capture(profiles=PROFILES):
    result = {}
    denied = []
    requests = []
    async with AsyncExitStack() as stack:
        set_ports(stack, denied, requests)
        stack.enter_context(patch.dict(os.environ, {}, clear=True))
        names = {*mcp_routes.MCP_TOOL_SCOPES, *PERSONAL_COMMAND_SCOPES, "gate_nonexistent"}
        uris = {"ui://gate-m/missing.html", *mcp_routes.OWNER_MEDIA_UI_LEGACY_URIS}
        app = create_app()
        app.dependency_overrides[mcp_routes.get_db_session] = EmptySession
        app.dependency_overrides[mcp_routes.get_telegram_client] = ports.UnexpectedTelegramClient
        client = await stack.enter_async_context(
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="https://gate.example.invalid",
                trust_env=False,
            )
        )

        def use(profile):
            settings = settings_for(profile)
            app.dependency_overrides[get_settings] = lambda: settings

        for profile in profiles:
            use(profile)
            record = result[profile] = {}
            for path in ("/mcp/metadata", "/.well-known/oauth-protected-resource/mcp"):
                record[path] = response_record(await client.get(path))
            version = "2024-11-05" if profile == "legacy" else "2025-06-18"
            record["initialize"] = await rpc(client, "initialize", {"protocolVersion": version})
            for method in ("tools/list", "resources/list"):
                record[method] = await rpc(client, method)
            names.update(tool["name"] for tool in items(record["tools/list"], "tools"))
            uris.update(res["uri"] for res in items(record["resources/list"], "resources"))
        for profile in profiles:
            use(profile)
            record = result[profile]
            with patch.object(
                mcp_oauth,
                "_decode_access_token",
                lambda token, settings, p=profile: claims(p, token, settings),
            ):
                record["anonymous"] = await rpc(
                    client, "tools/call", {"name": "gate_get_status"}, anonymous=True
                )
                for uri in sorted(uris):
                    record["read/" + uri] = await rpc(client, "resources/read", {"uri": uri})
                record["by_saved"] = await rpc(
                    client,
                    "tools/call",
                    {
                        "name": "gate_mtproto_saved",
                        "arguments": {"account": "BY"},
                    },
                )
                for name in sorted(names):
                    args = {
                        "gate_mtproto_saved": {"account": "RU"},
                        "gate_emoji_catalog": {"offset": -1},
                    }.get(name, {})
                    record["call/" + name] = await rpc(
                        client,
                        "tools/call",
                        {
                            "name": name,
                            "arguments": args,
                        },
                    )

                record["simulated_bridge_requests"] = list(requests)
                if profile != "owner":
                    assert not requests
                requests.clear()
    assert not denied
    assert TOKEN.encode() not in encode(result)
    return result


def encode(value):
    return json.dumps(
        value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
    ).encode()


def digest(value):
    return hashlib.sha256(encode(value)).hexdigest()


def manifest(result):
    """Group identical digests by profile while keeping each changed item reviewable."""
    groups = {}
    for profile, records in result.items():
        values = {
            **records,
            **{"tool/" + tool["name"]: tool for tool in items(records["tools/list"], "tools")},
        }
        for name, value in values.items():
            groups.setdefault(name, {}).setdefault(digest(value), []).append(profile)
    return {
        name: {",".join(profiles): signature for signature, profiles in signatures.items()}
        for name, signatures in groups.items()
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--export", type=Path)
    mode.add_argument("--update", action="store_true")
    args = parser.parse_args()
    captured = asyncio.run(capture())
    if args.export:
        with args.export.open("xb") as target:
            target.write(encode(captured))
    else:
        BASELINE.write_bytes(
            (json.dumps(manifest(captured), indent=2, sort_keys=True) + "\n").encode()
        )
