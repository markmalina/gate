import asyncio
import hashlib
import json
import os
from datetime import UTC, datetime
from uuid import uuid4

import httpx
import pytest
from app.api import mcp_routes
from app.api.deps import get_db_session
from app.api.mcp_watch_voice_work import OUTPUT_SCHEMA, SCOPE, TOOL_NAME
from app.api.routes import get_telegram_client
from app.core.config import Settings, get_settings
from app.core.mcp_oauth import McpOAuthError
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.watch_app_inbox import AppInboxClient
from app.infrastructure.watch_mark_transcript import watch_transcript_readback
from app.infrastructure.watch_mark_updates import publish_mark_update
from app.infrastructure.watch_voice_early_cards import card_values
from app.infrastructure.watch_voice_github import WatchVoiceError
from app.infrastructure.watch_voice_post_payment import continue_note
from app.infrastructure.watch_voice_recovery import recover_note
from app.models.domain import UNCLASSIFIED_PROJECT_ID
from app.models.watch_voice import WatchEarlyCard, WatchEarlyCursor, WatchVoiceNote, WatchWorkText
from fastapi import FastAPI
from jsonschema import Draft202012Validator, FormatChecker

from test_mcp_oauth import create_workspace_grant_tables
from test_watch_voice import database

OWNER = "test-owner"
WORKSPACE = "mark-personal"
ACCOUNT = "synthetic-account"
REVISION = "abc123"
MARK_URL = "https://github.com/markmalina/Diary/issues/42"


def arguments(event_id, text, *, revision=REVISION):
    return {
        "event_id": event_id, "revision": revision, "text": text,
        "transcript_sha256": hashlib.sha256(text.encode("utf-8")).hexdigest(),
    }


@pytest.fixture
async def setup(tmp_path, monkeypatch, anyio_backend):
    settings = Settings(
        GATE_MCP_ENABLED=True,
        MCP_AUTH_MODE="oauth",
        MCP_AUTHORIZATION_SERVER="https://issuer.example",
        MCP_PUBLIC_RESOURCE_URL="https://gate.example/mcp",
        MCP_OAUTH_JWKS_URL="https://issuer.example/keys",
        GATE_WORKSPACE_ID=WORKSPACE,
        GATE_WATCH_VOICE_WORKSPACE_KEY=WORKSPACE,
        GATE_WATCH_VOICE_DATA_GATE_APPROVED=True,
        GATE_WATCH_VOICE_WORK_MCP_ENABLED=True,
        GATE_WATCH_VOICE_WORK_OWNER_SUBJECT=OWNER,
        DROPBOX_CALL_ACCOUNT_ID=ACCOUNT,
    )
    now = datetime.now(UTC)
    source = {"id": "id:synthetic", "rev": REVISION, "server_modified": now.isoformat()}
    card = card_values(settings, source, now)
    event_id = card["id"]
    mcp_account_id = uuid4()

    async def authenticate(*, authorization, settings, required_scope):
        kind = authorization.removeprefix("Bearer ")
        permitted = frozenset({SCOPE, "gate:inbox:read"})
        if kind == "read":
            permitted -= {SCOPE}
        if required_scope not in permitted:
            raise McpOAuthError(error="insufficient_scope", description="Scope is absent")
        return Principal(
            "different-owner" if kind == "foreign" else OWNER, "oauth2", permitted,
            AccessScope(
                WORKSPACE, frozenset({mcp_account_id}), frozenset({UNCLASSIFIED_PROJECT_ID}),
            ),
        )

    monkeypatch.setattr(mcp_routes, "authenticate_mcp_oauth", authenticate)
    async with database(tmp_path) as factory:
        async with factory.begin() as session:
            accounts, projects, _ = await create_workspace_grant_tables(session)
            await session.execute(projects.insert(), {
                "id": UNCLASSIFIED_PROJECT_ID,
                "is_active": True,
            })
            await session.execute(accounts.insert(), {
                "id": mcp_account_id,
                "owner": WORKSPACE,
                "linked_project_id": UNCLASSIFIED_PROJECT_ID,
                "is_active": True,
                "read_enabled": True,
            })
            for model in (WatchEarlyCard, WatchWorkText):
                await session.run_sync(lambda sync, m=model: m.__table__.create(sync.connection()))
            session.add(WatchEarlyCursor(
                workspace_key=WORKSPACE, account_id=ACCOUNT, writer_mode="app_webhook",
                cutover_at=now,
            ))
            session.add(WatchEarlyCard(**{
                **card, "state": "saved", "issue_number": 42, "issue_url": MARK_URL,
            }))

        async def session():
            async with factory() as db:
                yield db

        app = FastAPI()
        app.include_router(mcp_routes.router)
        app.dependency_overrides[get_settings] = lambda: settings
        app.dependency_overrides[get_db_session] = session
        app.dependency_overrides[get_telegram_client] = lambda: object()
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="https://gate.example",
        ) as client:

            async def rpc(name=None, args=None, token="owner"):
                payload = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
                if name:
                    payload.update(method="tools/call", params={"name": name, "arguments": args})
                result = await client.post(
                    "/mcp", json=payload, headers={"Authorization": f"Bearer {token}"},
                )
                assert result.status_code == 200, result.text[:200]
                return result.json()["result"]

            yield rpc, factory, event_id, settings, source


@pytest.mark.anyio
async def test_exact_card_accepts_large_transcript_without_an_audio_archive(setup):
    rpc, factory, event_id, settings, _ = setup
    names = {tool["name"] for tool in (await rpc())["tools"]}
    assert TOOL_NAME in names
    text = "Синтетическая строка.\n" * 6000 + "\n"
    payload = arguments(event_id, text)
    initial = await rpc(TOOL_NAME, payload)
    receipt = initial["structuredContent"]
    Draft202012Validator(OUTPUT_SCHEMA, format_checker=FormatChecker()).validate(receipt)
    assert not initial["isError"] and not receipt["replay"]
    assert receipt["issue_url"] == MARK_URL and receipt["state"] == "saved"
    assert receipt["transcript_sha256"] == payload["transcript_sha256"]
    assert "Синтетическая строка" not in initial["content"][0]["text"]
    assert (await rpc(TOOL_NAME, payload))["structuredContent"] == {**receipt, "replay": True}
    conflict = await rpc(TOOL_NAME, arguments(event_id, "Другой текст."))
    assert conflict["structuredContent"]["error"] == "watch_voice_work_conflict"

    # Rollback of write admission keeps accepted data readable.
    settings.gate_watch_voice_work_mcp_enabled = False
    assert TOOL_NAME not in {tool["name"] for tool in (await rpc())["tools"]}
    args = {"task_id": f"watch-voice-source:id:synthetic:{REVISION}"}
    result = await rpc("gate_get_reply_context", args, token="read")
    protected = json.loads(result["content"][0]["text"])
    assert result["structuredContent"]["status"] == "watch_voice_transcribed"
    assert protected["event_id"] == event_id
    assert protected["transcript_origin"] == "work" and not protected["archive_available"]
    assert protected["transcript"] == text and protected["issue_url"] == MARK_URL
    audio = await rpc("gate_get_reply_context", {"task_id": f"watch-voice-file:{event_id}"})
    assert audio["structuredContent"]["error"] == "watch_voice_archive_empty"
    async with factory() as db:
        assert await db.get(WatchVoiceNote, event_id) is None
        card = await db.get(WatchEarlyCard, event_id)
        assert card.issue_number == 42 and card.mark_published_version == 0


@pytest.mark.anyio
async def test_work_fallback_updates_the_existing_issue_once(setup):
    rpc, factory, event_id, settings, source = setup
    selector = f"watch-voice-source:{source['id']}:{source['rev']}"
    expected = "Синтетический текст резервного маршрута."

    async with factory.begin() as session:
        card = await session.get(WatchEarlyCard, event_id)
        card.issue_url = "https://github.com/markmalina/mark/issues/42"
        body = card.body

    result = await rpc("gate_get_reply_context", {"task_id": selector}, token="read")
    early = json.loads(result["content"][0]["text"])
    assert early["event_id"] == event_id and early["issue_url"] == MARK_URL
    assert early["card_delivery"]["state"] == "saved" and early["transcript"] is None

    patches = []
    def respond(request):
        nonlocal body
        assert request.url.path.startswith("/repos/markmalina/Diary/issues/42")
        if request.url.path.endswith("/comments"):
            assert request.method == "GET"
            return httpx.Response(200, json=[])
        if request.method == "PATCH":
            body = json.loads(request.content)["body"]
            patches.append(body)
        else:
            assert request.method == "GET"
        return httpx.Response(200, json={
            "html_url": MARK_URL, "number": 42, "user": {"login": "writer[bot]"}, "body": body,
        })

    settings.gate_watch_mark_updates_enabled = True
    payload = arguments(event_id, expected)
    assert not (await rpc(TOOL_NAME, payload))["isError"]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        writer = AppInboxClient(http, "synthetic-token", app_slug="writer")
        scope = {"workspace_key": WORKSPACE, "account_id": ACCOUNT}
        assert await publish_mark_update(factory, writer, scope)
        assert (await rpc(TOOL_NAME, payload))["structuredContent"]["replay"]
        assert not await publish_mark_update(factory, writer, scope)
    assert len(patches) == 1
    assert watch_transcript_readback(event_id, body, []) == expected

    result = await rpc("gate_get_reply_context", {"task_id": selector}, token="read")
    readback = json.loads(result["content"][0]["text"])
    assert readback["transcript_origin"] == "work"
    assert readback["mark_publication"]["verified_version"] == 1
    async with factory() as session:
        assert await session.get(WatchVoiceNote, event_id) is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "expected"), [
        ("foreign", "watch_voice_work_scope_denied"),
        ("bad_digest", "watch_voice_work_digest_mismatch"),
        ("wrong_revision", "watch_voice_work_source_not_found"),
        ("extra_argument", "watch_voice_work_arguments_invalid"),
        ("queued", "watch_voice_work_source_busy"),
        ("uncertain", "watch_voice_work_source_busy"),
        ("running", "watch_voice_work_source_busy"),
        ("done", "watch_voice_work_source_busy"),
        ("rejected", None),
    ],
)
async def test_import_checks_owner_identity_source_and_automatic_state(setup, case, expected):
    rpc, factory, event_id, settings, source = setup
    payload = arguments(event_id, "Синтетический текст")
    if case == "bad_digest":
        payload["transcript_sha256"] = "0" * 64
    elif case == "wrong_revision":
        payload["revision"] = "def"
    elif case == "extra_argument":
        payload["issue_url"] = "https://foreign.example"
    elif case == "queued":
        async with factory.begin() as db:
            card = await db.get(WatchEarlyCard, event_id)
            card.archive_input = {"size": 3}
    elif case in ("uncertain", "running", "done", "rejected"):
        state = {"uncertain": "unknown", "running": "processing", "done": "transcribed"}
        now = datetime.now(UTC)
        async with factory.begin() as db:
            db.add(WatchVoiceNote(
                id=event_id, workspace_key=WORKSPACE, account_id=ACCOUNT,
                file_id=source["id"], revision=REVISION, source_path="/Alpha/Voice/test.m4a",
                filename="test.m4a", media_type="audio/mp4", data=b"abc", size_bytes=3,
                sha256=hashlib.sha256(b"abc").hexdigest(), dropbox_modified_at=now, received_at=now,
                transcription_state=state.get(case, "rejected"),
                transcript="Gate text" if case == "done" else None, duration_seconds=15,
            ))
    result = await rpc(TOOL_NAME, payload, token="foreign" if case == "foreign" else "owner")
    if expected:
        assert result["structuredContent"]["error"] == expected
        async with factory() as db:
            assert await db.get(WatchWorkText, event_id) is None
        return
    assert result["structuredContent"]["state"] == "saved"
    read = await rpc("gate_get_reply_context", {"task_id": f"watch-voice:{event_id}"})
    receipt = json.loads(read["content"][0]["text"])
    assert receipt["archive_available"] and receipt["automatic_transcription_state"] == "rejected"
    archived = await rpc("gate_get_reply_context", {"task_id": f"watch-voice-file:{event_id}"})
    assert not archived["isError"]

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request: pytest.fail(f"Unexpected recovery request: {request.method}"),
    )) as http:
        binding = {
            "event_id": event_id,
            "expected_audio_sha256": hashlib.sha256(b"abc").hexdigest(),
            "authorized_at": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        }
        for recovery in (recover_note, continue_note):
            with pytest.raises(WatchVoiceError, match="watch_voice_work_already_saved"):
                await recovery(settings, factory, http, binding, authorization_sha="a" * 40)


@pytest.mark.anyio
@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="PostgreSQL row locks")
async def test_concurrent_submissions_cannot_replace_the_first_text(setup):
    rpc, _, event_id, _, _ = setup
    results = await asyncio.gather(
        rpc(TOOL_NAME, arguments(event_id, "Первый вариант")),
        rpc(TOOL_NAME, arguments(event_id, "Второй вариант")),
    )
    assert sorted(result["isError"] for result in results) == [False, True]
    assert any(
        result["structuredContent"].get("error") == "watch_voice_work_conflict"
        for result in results
    )
