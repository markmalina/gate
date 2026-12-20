"""Exercise the Work MCP entry point and the Telegram BY worker together."""

from contextlib import asynccontextmanager
from datetime import UTC, datetime
from types import SimpleNamespace

import httpx
import pytest
from app.api import mcp_routes, personal_sender_mcp
from app.core.config import Settings, get_settings
from app.core.mcp_security import AccessScope, Principal
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram import by_sender_worker
from app.personal_telegram.by_reader_contract import BY_DIALOGS, BY_MESSAGES
from app.personal_telegram.by_sender_worker import BySender
from app.personal_telegram.cloud_worker import TelegramApplication
from app.personal_telegram.dialog_catalog import CatalogEntry, make_dialog_card
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.s2_enrollment_web import Config
from app.personal_telegram.sender_contract import BY_SENDER_ORIGIN, GATE_MCP_RESOURCE, OWNER_SCOPE
from cryptography.fernet import Fernet
from fastapi import FastAPI
from jsonschema import Draft202012Validator
from telethon.tl import functions, types


@pytest.mark.anyio
async def test_by_catalog_to_history_uses_owner_session(tmp_path, monkeypatch):
    owner, contact, access_hash = 101, 202, 303
    token = "B" * 43
    date = datetime.now(UTC)
    peer = types.PeerUser(contact)
    notify = types.PeerNotifySettings()
    dialog = types.Dialog(peer, 30, 0, 0, 0, 0, 0, 0, notify)
    rows = [
        types.Message(30, peer, date=date, message="Synthetic outgoing", out=True),
        types.Message(29, peer, date=date, message="Synthetic incoming"),
        types.Message(28, peer, date=date, message="Restricted message", noforwards=True),
    ]
    provider_calls = []
    protected_chat = False

    class Telegram:
        async def __call__(self, request):
            provider_calls.append(type(request))
            if isinstance(request, functions.messages.GetDialogsRequest):
                assert request.folder_id in {0, 1}
                if request.folder_id == 0:
                    return types.messages.Dialogs([], [], [], [])
                user = types.User(
                    contact, access_hash=access_hash, first_name="Synthetic Person",
                    username="synthetic_chat",
                )
                return types.messages.Dialogs([dialog], rows[:1], [], [user])
            if isinstance(request, functions.users.GetFullUserRequest):
                assert request.id == types.InputUser(contact, access_hash)
                return SimpleNamespace(full_user=types.UserFull(
                    contact, types.PeerSettings(), notify, 0,
                    noforwards_peer_enabled=protected_chat,
                ))
            assert isinstance(request, functions.messages.GetHistoryRequest)
            assert request.peer == types.InputPeerUser(contact, access_hash)
            eligible = [row for row in rows if not request.offset_id or row.id < request.offset_id]
            return types.messages.Messages(eligible[:request.limit], [], [], [])

        async def get_messages(self, selected, *, ids):
            assert selected == types.InputPeerUser(contact, access_hash)
            return next(row for row in rows if row.id == ids)

    class ConnectedBy(BySender):
        @asynccontextmanager
        async def connected(self):
            yield Telegram()

    settings = Settings.model_validate({
        "GATE_ENV": "production", "GATE_MCP_ENABLED": True, "MCP_AUTH_MODE": "oauth",
        "MCP_PUBLIC_RESOURCE_URL": GATE_MCP_RESOURCE,
        "MCP_AUTHORIZATION_SERVER": "https://fixture.invalid",
        "MCP_OAUTH_JWKS_URL": "https://fixture.invalid/jwks",
        "GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN": "A" * 43,
        "GATE_PERSONAL_BY_SENDER_BRIDGE_TOKEN": token,
        "GATE_SEND_ENABLED": False,
    })
    config = Config(
        TelegramApplication(17, "a" * 32), "", "A" * 43, Fernet(Fernet.generate_key()),
        BY_SENDER_ORIGIN, tmp_path, account="BY", expected_owner_id=owner,
    )
    by_app = FastAPI()
    by_app.include_router(by_sender_worker.router)
    runtime = ConnectedBy(config, settings, token, "fixture-owner", "fixture-client")
    by_app.state.by_sender = runtime
    work_app = FastAPI()
    work_app.include_router(mcp_routes.router)
    work_app.dependency_overrides[get_settings] = lambda: settings
    work_app.dependency_overrides[mcp_routes.get_db_session] = object
    work_app.dependency_overrides[mcp_routes.get_telegram_client] = object
    client_id = "fixture-client"

    async def authenticate(**kwargs):
        assert kwargs["required_scope"] == OWNER_SCOPE
        assert kwargs["authorization"] == "Bearer fixture"
        return Principal(
            "fixture-owner", "oauth2", frozenset({OWNER_SCOPE}),
            AccessScope("mark-personal", frozenset({TELEGRAM_MARK_RU_ACCOUNT_ID}), frozenset()),
            oauth_issuer="https://fixture.invalid", oauth_client_id=client_id,
        )

    monkeypatch.setattr(by_sender_worker, "authenticate_mcp_oauth", authenticate)
    monkeypatch.setattr(personal_sender_mcp, "authenticate_mcp_oauth", authenticate)
    monkeypatch.setattr(personal_sender_mcp, "httpx", SimpleNamespace(
        AsyncClient=lambda **kwargs: httpx.AsyncClient(
            transport=httpx.ASGITransport(app=by_app), **kwargs,
        ), HTTPError=httpx.HTTPError,
    ))

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=work_app), base_url="http://fixture.invalid",
    ) as work:
        async def call(method, params=None):
            response = await work.post("/mcp", json={
                "jsonrpc": "2.0", "id": 1, "method": method, "params": params,
            }, headers={"Authorization": "Bearer fixture"})
            assert response.status_code == 200
            return response.json()["result"]

        tools = {tool["name"]: tool for tool in (await call("tools/list"))["tools"]}
        assert all(tools[name]["annotations"]["readOnlyHint"] for name in (BY_DIALOGS, BY_MESSAGES))

        async def invoke(name, **args):
            result = await call("tools/call", {"name": name, "arguments": args})
            payload = result["structuredContent"]
            Draft202012Validator(tools[name]["outputSchema"]).validate(payload)
            return payload

        first = await invoke(BY_DIALOGS, query="@synthetic_chat")
        assert first["account"] == "BY" and first["items"] == [] and first["coverage"] == "more"
        catalog = await invoke(BY_DIALOGS, cursor=first["next_cursor"])
        [match] = catalog["items"]
        assert match["folder"] == "archive" and match["display_name"] == "Synthetic Person"
        assert "Synthetic outgoing" not in str(catalog)

        history = await invoke(BY_MESSAGES, peer_ref=match["peer_ref"], page_size=1)
        [outgoing] = history["items"]
        assert (history["account"], outgoing["author"], outgoing["text"]) == (
            "BY", "by", "Synthetic outgoing",
        )
        later = await invoke(BY_MESSAGES, cursor=history["next_cursor"], page_size=2)
        assert [(row["author"], row["text"], row["protected"]) for row in later["items"]] == [
            ("other", "Synthetic incoming", False), ("other", None, True),
        ]
        protected_chat = True
        exact = await invoke(BY_MESSAGES, message_ref=outgoing["message_ref"])
        assert exact["items"][0]["text"] is None and exact["items"][0]["protected"] is True

        ru_ref = make_dialog_card(
            contact, CatalogEntry(kind="person", folder="main", label=None),
            RxTokens(b"r" * 32, owner, "fixture"), int(date.timestamp()), access_hash=access_hash,
        ).peer_ref
        before = len(provider_calls)
        denied = await invoke(BY_MESSAGES, peer_ref=ru_ref)
        assert denied["error"] == "dialog_peer_ref_invalid_or_expired"
        client_id = "other-oauth-client"
        rejected = await invoke(BY_MESSAGES, peer_ref=match["peer_ref"])
        assert rejected["error"] == "by_reader_scope_denied"
        assert len(provider_calls) == before
