"""No Telegram network. Real Bot API multipart, TL serialization, journals and PostgreSQL."""

import asyncio
import hashlib
import io
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from app.api import mtproto_mcp
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.business_stories import business_story
from app.models.domain import (
    TELEGRAM_MARK_BY_ACCOUNT_ID,
    TELEGRAM_MARK_RU_ACCOUNT_ID,
    Account,
    AuditLog,
    TelegramBusinessConnection,
)
from app.personal_telegram import story_contract
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.mtproto import Session
from app.personal_telegram.mtproto_contract import INPUTS
from app.personal_telegram.ru_read_admission import RuReadAdmission
from app.personal_telegram.rx_telegram import Upload
from app.personal_telegram.story_contract import StoryCheck, StoryExecute, StoryPrepare, StoryResult
from app.services.telegram import TelegramClient
from PIL import Image
from pydantic import SecretStr, ValidationError
from sqlalchemy import select
from telethon.tl import functions, types

from test_mtproto_dual import settings, store_for
from test_personal_by_dialog import journal as journal_fixture
from test_personal_ru_history import OWNER, tokens
from test_personal_ru_text import Telegram
from test_reply_sends_postgres import _postgres_sessions

journal = journal_fixture


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def picture(monkeypatch):
    buffer = io.BytesIO()
    Image.new("RGB", (1080, 1920), "blue").save(buffer, "JPEG")
    data = buffer.getvalue()
    file = Upload("test.jpg", "image/jpeg", hashlib.sha256(data).hexdigest(), data)

    async def download(items, hosts, *, limit):
        assert len(items) == 1 and limit == 10_000_000
        return [file]

    monkeypatch.setattr(story_contract, "load_work_files", download)
    return file


def inputs(route):
    return dict(
        request_key="story-test", route=route, kind="photo", caption="Test", hours=24,
        protect_content=True, audience="contacts" if route == "mtproto" else "telegram_default",
        files=[{"download_url": "https://example.invalid/never", "file_id": "file_fake"}],
    )


def approval(prepared):
    return dict(operation_id=prepared["operation_id"], approval=prepared["approval"],
                confirm_publication=True)


@pytest.mark.parametrize("route", ["business", "mtproto"])
def test_explicit_decision(route):
    args = inputs(route)
    for field in ("caption", "audience", "hours", "protect_content", "route"):
        with pytest.raises(ValidationError):
            StoryPrepare(**{k: v for k, v in args.items() if k != field})
    other = "contacts" if route == "business" else "telegram_default"
    with pytest.raises(ValidationError):
        StoryPrepare(**{**args, "audience": other})
    for flag in (False, 1, "true", None):
        with pytest.raises(ValidationError):
            StoryExecute(**args, operation_id="story_" + "1" * 32,
                         approval="a" * 90, confirm_publication=flag)


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize("lost", [False, True])
async def test_personal_story(journal, tmp_path, account, lost, picture):
    class Client(Telegram):
        uploads = 0

        async def upload_file(self, data, *, file_name):
            assert data == picture.data
            self.uploads += 1
            return types.InputFile(1, 1, file_name, "test")

        async def __call__(self, request):
            assert isinstance(request.peer, types.InputPeerSelf)
            if isinstance(request, functions.stories.CanSendStoryRequest):
                return types.stories.CanSendStoryCount(3)
            assert isinstance(request, functions.stories.SendStoryRequest)
            assert bytes(request) and request.caption == "Test" and request.period == 86400
            assert isinstance(request.privacy_rules[0], types.InputPrivacyValueAllowContacts)
            assert request.noforwards and not request.pinned
            self.sent.append(request)
            ack = types.UpdateStoryID(27, request.random_id + int(lost))
            return SimpleNamespace(updates=[ack])

    tg = Client()
    session = Session(account, OWNER, "test", tokens(), lambda _: b"s" * 32,
                      tg.run, RuReadAdmission(), ())
    async with store_for(account, tmp_path, journal) as store:
        async def run(name, **args):
            name = "story_" + name
            return await session.run(name, INPUTS[name](**args), store)

        args = inputs("mtproto")
        assert (await run("check", route="mtproto"))["remaining"] == 3
        prepared = await run("prepare", **args)
        assert prepared["preview"]["account"] == account
        assert prepared["preview"]["file"]["sha256"] == picture.sha256
        args.update(approval(prepared))
        with pytest.raises(CommandRuntimeError, match="story_approval_mismatch"):
            await run("execute", **{**args, "audience": "everyone"})
        assert not tg.sent and not tg.uploads
        receipt = await run("execute", **args)
        if lost:
            assert receipt["state"] == "unknown"
        else:
            assert receipt["state"] == "succeeded" and receipt["story_id"] == 27
        assert await run("execute", **args) == receipt
        assert await run("result", route="mtproto", operation_id=args["operation_id"]) == receipt
        assert len(tg.sent) == tg.uploads == 1


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize("lost", [False, True])
async def test_business_postgres(account, lost, picture):
    async with _postgres_sessions() as db:
        await business_case(db, account, lost, picture)


async def business_case(db, account, lost, picture):
    aid = uuid4()
    owner = 707 if account == "BY" else 606
    connection = "test-" + aid.hex
    right = False
    sent = []

    async def route(req):
        if req.url.path.endswith("/getBusinessConnection"):
            assert json.loads(req.content)["business_connection_id"] == connection
            body = {"id": connection, "user_chat_id": owner, "user": {"id": owner},
                    "is_enabled": True, "rights": {"can_reply": True, "can_manage_stories": right}}
        else:
            assert req.url.path.endswith("/postStory")
            assert picture.data in req.content and b"attach://story_file" in req.content
            assert b"86400" in req.content and connection.encode() in req.content
            sent.append(True)
            body = {"chat": {"id": owner + int(lost), "type": "private"}, "id": 29}
        return httpx.Response(200, json={"ok": True, "result": body})

    async with db.begin() as s:
        s.add(Account(id=aid, owner="mark-personal", alias=connection, telegram_user_id=owner,
                      account_type="personal"))
        await s.flush()
        s.add(TelegramBusinessConnection(account_id=aid, business_connection_id=connection,
                                         telegram_user_id=owner, user_chat_id=owner))
    async with httpx.AsyncClient(transport=httpx.MockTransport(route)) as http:
        bot = TelegramClient("fixture", http_client=http)

        async def run(query):
            async with db() as session:
                return await business_story(session, bot, account, aid, "test",
                                            b"s" * 32, query, ())

        args = inputs("business")
        assert (await run(StoryCheck(route="business")))["state"] == "blocked"
        right = True
        assert (await run(StoryCheck(route="business")))["state"] == "ready"
        draft = await run(StoryPrepare(**args))
        args.update(approval(draft))
        with pytest.raises(CommandRuntimeError, match="story_approval_mismatch"):
            await run(StoryExecute(**{**args, "caption": "changed"}))
        right = False
        execute = StoryExecute(**args)
        assert (await run(execute))["state"] == "blocked"
        assert not sent
        right = True
        await asyncio.gather(run(execute), run(execute))
        result = await run(StoryResult(route="business", operation_id=args["operation_id"]))
        assert result["state"] == ("unknown" if lost else "succeeded")
        if not lost:
            assert result["story_id"] == 29
        assert await run(execute) == result
        assert sent == [True]
        async with db() as s:
            rows = (await s.scalars(select(AuditLog).where(AuditLog.account_id == aid))).all()
            assert len(rows) == (2 if lost else 3)
            for row in rows:
                assert "Test" not in str(row.metadata_) and "https" not in str(row.metadata_)


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
async def test_owner_scope_and_switches(monkeypatch, account):
    config = settings().model_copy(update={
        "gate_watch_voice_work_owner_subject": SecretStr("owner"),
        "gate_workspace_id": "mark-personal",
    })
    other = TELEGRAM_MARK_BY_ACCOUNT_ID if account == "RU" else TELEGRAM_MARK_RU_ACCOUNT_ID

    async def auth(**kwargs):
        return Principal("owner", "oauth2", frozenset({"gate:personal:owner"}),
                         AccessScope("mark-personal", frozenset({other}), frozenset()))

    monkeypatch.setattr(mtproto_mcp, "authenticate_mcp_oauth", auth)
    for route in ("business", "mtproto"):
        response = await mtproto_mcp.call(config, 1, "gate_story_check",
                                          dict(account=account, route=route), "Bearer fixture")
        assert response["result"]["isError"]
    config.gate_send_enabled = False
    assert "gate_story_execute" not in {tool["name"] for tool in mtproto_mcp.tools(config)}


@pytest.mark.anyio
async def test_live_status_is_scoped_cached_and_read_only(monkeypatch):
    from app.api import story_readiness
    from app.api.mcp_registry import ToolCall

    config = settings().model_copy(update={
        "gate_watch_voice_work_owner_subject": SecretStr("owner"),
        "gate_workspace_id": "mark-personal", "deployment_sha": "a" * 40,
    })
    accounts = frozenset({TELEGRAM_MARK_RU_ACCOUNT_ID, TELEGRAM_MARK_BY_ACCOUNT_ID})
    scope = AccessScope("mark-personal", accounts, frozenset())
    calls = []

    async def probe(settings, identifier, name, args, auth, tg, session):
        calls.append((name, args["account"], args["route"]))
        return {"result": {"structuredContent": {"state": "ready", "remaining": 1}}}

    async def sample(subject):
        principal = Principal(subject, "oauth2", frozenset({"gate:personal:owner"}), scope)
        request = SimpleNamespace(headers={"Authorization": "Bearer synthetic"})
        return await story_readiness.owner_sample(
            ToolCall(1, {}, principal, config, object(), request, object())
        )

    monkeypatch.setattr(mtproto_mcp, "call", probe)
    monkeypatch.setattr(story_readiness, "_sample", None)
    assert not await sample("foreign")
    assert not calls
    value = await sample("owner")
    assert value.count("ready") == 4 and value == await sample("owner")
    assert not await sample("foreign")
    assert len(calls) == 4
    assert set(calls) == {("gate_story_check", account, route)
                          for account in ("RU", "BY") for route in ("business", "mtproto")}


def test_streaming_video_preparation(tmp_path):
    import subprocess

    from scripts.prepare_story import prepare

    source = tmp_path / "source.mp4"
    out = tmp_path / "story.mp4"
    subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "color=s=180x320:r=30",
                    "-t", "1.1", "-c:v", "libx264", "-movflags", "+faststart",
                    str(source)], check=True)
    with pytest.raises(ValueError):
        story_contract.video_info(source.read_bytes(), True)
    prepare(source, out)
    assert story_contract.video_info(out.read_bytes(), True) == {
        "width": 720, "height": 1280, "codec": "hevc", "duration": 1.1,
    }
    with pytest.raises(ValueError):
        prepare(source, out)
