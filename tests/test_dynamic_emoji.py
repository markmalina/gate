"""A new sixth artwork enters the set without a Gate release. No live credentials."""

import asyncio
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from app.api import emoji_tools, mcp_routes, mtproto_mcp
from app.api.emoji_catalog import for_markdown
from app.application.telegram_emoji import ALTS, SET_NAME, parse_pack
from app.application.telegram_formatting import FormattingError, compile_text
from app.core.mcp_security import AccessScope, Principal
from app.infrastructure.emoji_bindings import bindings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID, Account
from app.personal_telegram.sender_contract import OWNER_SCOPE
from jsonschema import Draft202012Validator
from pydantic import SecretStr

from test_custom_emoji import pack
from test_mtproto_dual import settings
from test_reply_sends_postgres import _postgres_sessions, _seed_reply

NEW = "9007199254741008"
OTHER = "9007199254741009"
NAME = "murmalina_sun_2"
ALT = "🌤️"
SOURCE = f"🚀 :{NAME}:!"
OWNER = Principal(
    "owner", "oauth2", frozenset({OWNER_SCOPE, "gate:drafts:write"}),
    AccessScope("mark-personal", frozenset({TELEGRAM_MARK_RU_ACCOUNT_ID}), frozenset()),
)


@pytest.fixture
def anyio_backend():
    return "asyncio"


def config():
    return settings().model_copy(update={
        "gate_watch_voice_work_owner_subject": SecretStr("owner"),
    })


def api_with_art():
    data = pack()
    data["stickers"].insert(0, {"emoji": ALT, "custom_emoji_id": NEW})
    api = AsyncMock()
    api.get_sticker_set.return_value = {"ok": True, "result": data}
    return api, data


def test_discovery():
    tools = {t["name"]: t for t in mcp_routes.mcp_tool_catalog(config())}
    for name in emoji_tools.TOOLS:
        Draft202012Validator.check_schema(tools[name]["inputSchema"])
        assert tools[name]["annotations"]["readOnlyHint"] == (name == emoji_tools.LIST)
        assert tools[name]["securitySchemes"][0]["scopes"] == [OWNER_SCOPE]
    assert not emoji_tools.tools(settings())


@pytest.mark.anyio
async def test_live_tokens_and_ambiguous_fallback():
    api, data = api_with_art()
    text = f"**:murmalina_🌤:** :murmalina_id_{NEW}:"
    params = {"text_format": "markdown", "text": text}
    names = await for_markdown(params, api)
    api.get_sticker_set.assert_awaited_once_with(SET_NAME)
    draft = compile_text(text, "markdown", emojis=names)
    assert draft.text == ALT + " " + ALT
    assert [(e["offset"], e["length"]) for e in draft.entities
            if e["type"] == "custom_emoji"] == [(0, 3), (4, 3)]
    data["stickers"].append({"emoji": "🌤", "custom_emoji_id": OTHER})
    data["stickers"].reverse()
    names = await for_markdown(params, api)
    assert names[f"murmalina_id_{NEW}"] == (ALT, NEW)
    assert "murmalina_🌤" not in names
    with pytest.raises(FormattingError):
        compile_text(text, "markdown", emojis=names)
    view = emoji_tools.inventory(parse_pack(data), {}, 0)
    assert view["count"] == 7
    assert all(i["symbol_token"] is None for i in view["items"]
               if i["custom_emoji_id"] in (NEW, OTHER))
    assert draft.text == ALT + " " + ALT
    assert compile_text(text).text == text
    api.get_sticker_set.side_effect = RuntimeError("offline")
    assert await for_markdown(params, api) == {}


@pytest.mark.parametrize("bad", [
    {"is_video": True}, {"is_animated": True}, {"needs_repainting": True},
    {"custom_emoji_id": 123}, {"custom_emoji_id": str(2**63)}, {"emoji": "text"},
])
def test_bad_entry_does_not_replace_a_name(bad):
    _, data = api_with_art()
    data["stickers"][0].update(bad)
    live = parse_pack(data)
    assert live.skipped == 1
    assert live.resolve(NAME, {NAME: NEW}) is None
    assert set(ALTS) == {n for n in ALTS if live.resolve(n, {})}


@pytest.mark.anyio
async def test_guard_before_lookup():
    api, _ = api_with_art()
    args = {"name": NAME, "custom_emoji_id": NEW}
    for denied in (
        replace(OWNER, subject="other"), replace(OWNER, auth_method="bearer"),
        replace(OWNER, scopes=frozenset()),
        replace(OWNER, access_scope=replace(OWNER.access_scope, workspace_id="other")),
        replace(OWNER, access_scope=replace(OWNER.access_scope, account_ids=frozenset())),
    ):
        for tool in emoji_tools.TOOLS:
            result = await emoji_tools.call(tool, 1, args, denied, config(), None, api)
            assert result["result"]["structuredContent"]["error"] == "owner_required"
    for extra in ({"name": "murmalina_heart"}, {"name": "murmalina_id_123"},
                  {"name": "other"}, {"custom_emoji_id": 123}, {"new_set": "other"}):
        r = await emoji_tools.call(emoji_tools.BIND, 1, args | extra, OWNER, config(), None, api)
        assert r["result"]["structuredContent"]["error"] == "invalid_binding"
    api.get_sticker_set.assert_not_called()


@pytest.mark.anyio
async def test_postgres_owner_catalog_and_both_routes(monkeypatch):
    api, data = api_with_art()
    cfg = config()
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        async with sessions.begin() as s:
            s.add(Account(id=TELEGRAM_MARK_RU_ACCOUNT_ID, alias="ru", owner="mark-personal",
                          account_type="personal", linked_project_id=seed.project_id))
        principal = replace(OWNER, access_scope=replace(
            OWNER.access_scope, account_ids=frozenset({TELEGRAM_MARK_RU_ACCOUNT_ID,
                                                       seed.account_id}),
            project_ids=frozenset({seed.project_id}),
        ))
        for module in (mtproto_mcp, mcp_routes):
            monkeypatch.setattr(module, "authenticate_mcp_oauth", AsyncMock(return_value=principal))

        async def call(tool, **args):
            async with sessions() as session:
                envelope = await mcp_routes.mcp_endpoint(
                    payload={"id": 1, "method": "tools/call",
                             "params": {"name": tool, "arguments": args}},
                    authorization="Bearer fixture", settings=cfg, session=session, telegram=api,
                )
                return envelope["result"]["structuredContent"]

        async def register(key, name=NAME):
            return await call(emoji_tools.BIND, name=name, custom_emoji_id=key)

        assert (await register(OTHER))["error"] == "emoji_unavailable"
        assert (await register(NEW))["state"] == "created"
        assert (await register(NEW))["state"] == "unchanged"
        data["stickers"].append({"emoji": ALT, "custom_emoji_id": OTHER})
        assert (await register(OTHER))["error"] == "emoji_name_taken"
        attempts = await asyncio.gather(register(NEW, NAME+"b"), register(OTHER, NAME+"b"))
        assert {a.get("error", a.get("state")) for a in attempts} == {"created", "emoji_name_taken"}
        async with sessions() as session:
            assert (await bindings(session))[NAME] == NEW
        listed = await call(emoji_tools.LIST)
        assert any(NAME in row["names"] for row in listed["items"])
        assert listed["count"] == 7 and listed["next_offset"] is None
        assert (await call(emoji_tools.LIST, offset=7))["items"] == []
        params = {"text_format": "markdown", "text": SOURCE}
        result = await call("gate_save_reply_draft", task_id=str(seed.task_id),
                            expected_context_snapshot=seed.context_snapshot, **params)
        assert result["text"] == f"🚀 {ALT}!"
        assert NEW in str(result)
        client = AsyncMock()
        client.__aenter__.return_value = client
        monkeypatch.setattr(mtproto_mcp, "httpx", SimpleNamespace(AsyncClient=Mock(
            return_value=client)))
        for account in ("RU", "BY"):
            client.post.return_value = Mock(json=lambda account=account: {
                "account": account, "operation_id": "ru_text_" + "a"*32, "state": "prepared",
            })
            reply = await call("gate_mtproto_text_prepare", account=account, request_key="test",
                               peer_ref="fixture", **params)
            assert reply["state"] == "prepared"
            forwarded = client.post.await_args.kwargs["json"]["arguments"]
            assert forwarded["text_format"] == "entities"
            assert forwarded["text"] == result["text"]
            assert forwarded["entities"] == [{"type": "custom_emoji", "offset": 3,
                                                "length": 3, "custom_emoji_id": NEW}]
        data["stickers"].pop(0)
        assert NAME in (await call(emoji_tools.LIST))["unavailable_names"]
        missing = await call("gate_mtproto_text_prepare", account="RU", request_key="after",
                             peer_ref="fixture", **params)
        assert missing["error"] == "emoji_unavailable"
        assert client.post.await_count == 2
