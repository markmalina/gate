from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.api import personal_sender_mcp as mcp
from app.core.config import Settings
from app.core.mcp_security import AccessScope, Principal
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram import by_sender_worker as worker
from app.personal_telegram.by_sender_worker import BySender
from app.personal_telegram.cloud_worker import TelegramApplication
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.s2_enrollment_web import Config
from app.personal_telegram.sender_contract import (
    SENDER_EXECUTE,
    SENDER_PREPARE,
    SenderExecute,
    SenderPrepare,
    SenderResult,
)
from cryptography.fernet import Fernet
from pydantic import ValidationError


@pytest.mark.anyio
@pytest.mark.parametrize("failure", [None, "readback", "dispatch"])
async def test_by_saved_message_never_dispatches_twice(tmp_path: Path, failure: str | None) -> None:
    from telethon import types

    date = datetime.now(UTC)
    outgoing = []
    checked = []
    config = Config(
        TelegramApplication(17, "a" * 32), "", "A" * 43, Fernet(Fernet.generate_key()),
        "https://fixture-by.up.railway.app", tmp_path, account="BY", expected_owner_id=123,
    )
    saved_counts = 0

    class Telegram:
        async def __call__(self, request):
            assert isinstance(request.peer, types.InputPeerSelf)
            assert request.message == "Gate BY fixture"
            outgoing.append(request.random_id)
            if failure == "dispatch":
                raise ConnectionError
            return types.UpdateShortSentMessage(
                id=44, pts=1, pts_count=1, date=date, out=True,
            )

        async def get_messages(self, peer, *, ids):
            nonlocal saved_counts
            assert isinstance(peer, types.InputPeerSelf)
            checked.append(ids)
            saved_counts += 1
            if failure == "readback" and saved_counts == 1:
                raise TimeoutError
            return types.Message(
                id=44, peer_id=types.PeerUser(123), date=date, message="Gate BY fixture",
            )

    class FixtureSender(BySender):
        @asynccontextmanager
        async def connected(self):
            yield Telegram()

    def sender():
        return FixtureSender(config, Settings(), "T" * 43, "fixture-owner", "fixture-client")

    runtime = sender()
    query = SenderPrepare(
        account="BY", recipient="saved_messages", request_key="one", text="Gate BY fixture",
    )
    draft = await runtime.prepare("fixture", query)
    assert draft["preview"] == {
        "account": "BY", "recipient": "saved_messages", "text": "Gate BY fixture",
    }
    assert not outgoing
    with pytest.raises(CommandRuntimeError, match="by_sender_approval_invalid"):
        await runtime.execute(
            "fixture",
            SenderExecute.model_validate({
                "account": "BY", "approval": draft["approval"][:-1] + "!",
            }),
        )
    assert not outgoing
    command = SenderExecute.model_validate({"account": "BY", "approval": draft["approval"]})
    initial = await runtime.execute("fixture", command)
    if failure == "dispatch":
        assert initial["state"] == "unknown" and initial["sent"] is None
    elif failure == "readback":
        assert initial["state"] == "accepted" and initial["telegram_message_id"] == 44
    else:
        assert initial["state"] == "verified" and initial["telegram_message_id"] == 44

    restarted = sender()
    replay = await restarted.execute("fixture", command)
    assert replay == initial
    looked_up = await restarted.result(
        "fixture", SenderResult(account="BY", operation_id=draft["operation_id"]),
    )
    if failure == "dispatch":
        assert looked_up["state"] == "unknown" and not checked
        assert not (await restarted.prepare("fixture", query.model_copy(
            update={"request_key": "another-key"},
        ))).get("approval")
    else:
        assert looked_up["readback_verified"] is True
        assert set(checked) == {44}
    assert len(outgoing) == 1
    assert b"Gate BY fixture" not in (tmp_path / "by-text.sqlite3").read_bytes()


@pytest.mark.anyio
async def test_ru_selection_uses_existing_ru_draft(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings.model_validate({
        "GATE_ENV": "production",
        "GATE_MCP_ENABLED": True,
        "MCP_AUTH_MODE": "oauth",
        "MCP_PUBLIC_RESOURCE_URL": "https://gate-production-bab1.up.railway.app/mcp",
        "GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN": "A" * 43,
        "GATE_PERSONAL_BY_SENDER_BRIDGE_TOKEN": "B" * 43,
    })
    calls = []

    async def route(_settings, request_id, name, args, authorization):
        calls.append((request_id, name, args, authorization))
        return {"routed": True}

    monkeypatch.setattr(mcp, "dialog_product_call", route)
    result = await mcp.sender_call(
        settings, 1, SENDER_PREPARE,
        {"account": "RU", "request_key": "fixture", "peer_ref": "peer_fixture", "text": "Hi"},
        "Bearer fixture",
    )
    assert result == {"routed": True}
    assert calls == [(1, "gate_personal_ru_text_prepare", {
        "request_key": "fixture", "peer_ref": "peer_fixture", "text": "Hi",
    }, "Bearer fixture")]
    assert {x["name"] for x in mcp.sender_tools(settings)} >= {SENDER_PREPARE, SENDER_EXECUTE}


def test_sender_rejects_mixed_account_references() -> None:
    with pytest.raises(ValidationError):
        SenderPrepare(
            account="BY", request_key="one", peer_ref="peer_from_ru",
            recipient="saved_messages", text="fixture",
        )
    with pytest.raises(ValidationError):
        SenderResult(account="RU", operation_id="by_text_" + "1" * 32)


@pytest.mark.anyio
async def test_by_worker_pins_oauth_client_and_owner(tmp_path, monkeypatch) -> None:
    from fastapi import HTTPException

    config = Config(
        TelegramApplication(17, "a" * 32), "", "A" * 43, Fernet(Fernet.generate_key()),
        "https://fixture-by.up.railway.app", tmp_path, account="BY", expected_owner_id=123,
    )
    runtime = BySender(config, Settings(), "T" * 43, "fixture-owner", "fixture-client")
    subject = "other-user"

    async def authenticate(**_kwargs):
        return Principal(
            subject, "oauth2", frozenset({"gate:personal:owner"}),
            AccessScope("mark-personal", frozenset({TELEGRAM_MARK_RU_ACCOUNT_ID}), frozenset()),
            oauth_issuer="https://fixture.invalid", oauth_client_id="fixture-client",
        )

    monkeypatch.setattr(worker, "authenticate_mcp_oauth", authenticate)
    request = SimpleNamespace(headers={
        "X-Gate-BY-Sender": "T" * 43, "authorization": "Bearer fixture",
    })
    with pytest.raises(HTTPException) as denied:
        await runtime.authorize(request)
    assert denied.value.status_code == 403
    subject = "fixture-owner"
    assert await runtime.authorize(request)


@pytest.mark.anyio
async def test_by_pins_main_ru_and_rejects_excluded_peer_before_dispatch(tmp_path) -> None:
    from telethon import functions, types

    config = Config(
        TelegramApplication(17, "a" * 32), "", "A" * 43, Fernet(Fernet.generate_key()),
        "https://fixture-by.up.railway.app", tmp_path, account="BY", expected_owner_id=123,
    )
    targets = {"main_fixture": 234, "backup_alias": 345}

    class Telegram:
        async def __call__(self, request):
            assert isinstance(request, functions.contacts.ResolveUsernameRequest)
            peer_id = targets[request.username]
            return SimpleNamespace(
                peer=types.PeerUser(peer_id), users=[types.User(id=peer_id, access_hash=42)],
            )

    class FixtureSender(BySender):
        @asynccontextmanager
        async def connected(self):
            yield Telegram()

    settings = Settings.model_validate({
        "GATE_BY_MAIN_RU_USERNAME": "@main_fixture",
        "GATE_BY_MAIN_RU_USER_ID": 234,
        "GATE_BY_EXCLUDED_USERNAME": "@backup_fixture",
        "GATE_BY_EXCLUDED_USER_ID": 345,
        "GATE_BY_ACCOUNT_LABEL": "BY fixture",
        "GATE_BY_MAIN_RU_LABEL": "RU fixture",
    })
    runtime = FixtureSender(config, settings, "T" * 43, "fixture-owner", "fixture-client")
    draft = await runtime.prepare("fixture", SenderPrepare(
        account="BY", recipient="owner_ru", request_key="main", text="fixture",
    ))
    assert mcp.ByPreview.model_validate(draft["preview"]).recipient_username == "@main_fixture"
    assert draft["preview"]["recipient_label"] == "RU fixture"
    for recipient in ("@BACKUP_FIXTURE", "@backup_alias"):
        with pytest.raises(CommandRuntimeError, match="by_sender_recipient_excluded"):
            await runtime.prepare("fixture", SenderPrepare(
                account="BY", recipient=recipient, request_key="backup", text="fixture",
            ))

    targets["main_fixture"] = 456
    with pytest.raises(CommandRuntimeError, match="by_sender_recipient_changed"):
        await runtime.execute("fixture", SenderExecute.model_validate({
            "account": "BY", "approval": draft["approval"],
        }))
