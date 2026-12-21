"""Synthetic documents only. No account or real pack IDs required."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.api.emoji_catalog import for_markdown
from app.application.reply_drafts import SaveReplyDraftService
from app.application.telegram_emoji import ALTS, SET_NAME, catalog
from app.application.telegram_formatting import (
    FORMAT_KEY,
    FormattingError,
    compile_text,
    stored_preview,
)
from app.application.telegram_message_content import outgoing_emoji, read_telegram_emoji, rich_emoji
from app.application.telegram_rich import compile_rich, validate_provider_blocks
from app.infrastructure.reply_drafts import SqlReplyDraftWriter
from app.infrastructure.reply_sends import SqlTelegramReplySender
from app.personal_telegram.ru_formatting import native, observed
from app.personal_telegram.ru_text_contract import TextPrepare
from pydantic import ValidationError
from telethon.tl import types

from test_personal_ru_history import (
    BY,
    CONTROL_GROUP_TITLE,
    GROUP,
    OWNER,
    message,
    read,
    target,
)
from test_personal_ru_text import Telegram
from test_reply_formatting_send import RecordingTelegram
from test_reply_rich_send import RichTelegram, send
from test_reply_sends_postgres import (
    _command,
    _postgres_sessions,
    _save_draft_command,
    _seed_reply,
    _settings,
)

ID = "9007199254740993"
SPAN = {"type": "custom_emoji", "offset": 3, "length": 2, "custom_emoji_id": ID}


@pytest.fixture
def anyio_backend():
    return "asyncio"


def pack():
    return {"name": SET_NAME, "sticker_type": "custom_emoji", "stickers": [
        {"emoji": alt, "custom_emoji_id": str(int(ID) + i)}
        for i, alt in reversed(list(enumerate(ALTS.values())))
    ]}


@pytest.mark.anyio
async def test_resolve_only_requested_markdown_never_by_position():
    api = AsyncMock()
    api.get_sticker_set.return_value = {"ok": True, "result": pack()}
    params = {"text": "🚀 **:murmalina_heart:** :murmalina_signature:"}
    assert not await for_markdown(params, api)
    api.get_sticker_set.assert_not_called()
    names = await for_markdown({**params, "text_format": "markdown"}, api)
    api.get_sticker_set.assert_awaited_once_with(SET_NAME)
    draft = compile_text(params["text"], "markdown", emojis=names)
    assert draft.text == "🚀 💚 💌"
    assert draft.entities[1] == SPAN and draft.entities[2]["offset"] == 6
    assert stored_preview(draft.text, {FORMAT_KEY: draft.to_dict()}) == draft
    assert compile_text(params["text"]).text == params["text"]
    assert compile_text("`:murmalina_m:`", "markdown").entities[0]["type"] == "code"
    assert compile_text(":murmalina_m: :murmalina_heart_outline:", "markdown",
                        emojis=names).text == "Ⓜ️ 🤍"
    bad = pack()
    by_alt = {item["emoji"]: item for item in bad["stickers"]}
    bad["stickers"].append(by_alt["💌"])
    by_alt["Ⓜ️"]["needs_repainting"] = True
    assert set(catalog(bad)) == set(ALTS) - {"murmalina_signature", "murmalina_m"}
    with pytest.raises(FormattingError):
        compile_text(params["text"], "markdown", emojis=catalog(bad))


def test_rich_and_native_round_trip():
    draft = TextPrepare(request_key="x", peer_ref="x", text_format="rich_text", rich_text=[
        {"type": "paragraph", "runs": [{"text": "🚀 "},
            {"text": "💚", "marks": ["italic"], "custom_emoji_id": ID}]}])
    body, spans = draft.rendered
    assert body == "🚀 💚" and spans[0] == SPAN
    entities = native(spans)
    assert bytes(entities[0]) and entities[0].document_id == int(ID)
    assert observed(SimpleNamespace(entities=entities)) == spans
    node = {"type": "custom_emoji", "alternative_text": "💚", "custom_emoji_id": ID}
    rich = compile_rich({"schema_version": "gate.rich.v1", "blocks": [
        {"type": "paragraph", "text": ["🚀 ", {"type": "bold", "text": node}]}]})
    validate_provider_blocks(list(rich.blocks))
    assert rich_emoji({"blocks": list(rich.blocks)}) == (body, [SPAN])


@pytest.mark.parametrize("change", [
    {"custom_emoji_id": "0"}, {"custom_emoji_id": str(2**63)}, {"custom_emoji_id": 42},
    {"custom_emoji_id": None}, {"offset": 1}, {"length": 1}, {"offset": 0, "length": 5},
    {"type": "bold"},
])
def test_bad_entity(change):
    with pytest.raises(ValidationError):
        TextPrepare(request_key="x", peer_ref="x", text_format="entities",
                    text="🚀 💚", entities=[{**SPAN, **change}])


@pytest.mark.anyio
async def test_only_visible_custom_emoji_on_incoming_history():
    peer = types.PeerChat(GROUP)
    tg = Telegram()
    tg.rows = [message(7, peer, sender=types.PeerUser(BY), text="🚀 💚", entities=[
        types.MessageEntityTextUrl(0, 2, "https://example.org"), *native((SPAN,))])]
    ref = target(peer, "group", CONTROL_GROUP_TITLE, old_ref=True)
    item, = (await read(tg, peer_ref=ref, owner_view=True)).items
    assert [s.model_dump(exclude_none=True) for s in item.entities] == [SPAN]
    tg.rows[0].noforwards = True
    hidden, = (await read(tg, peer_ref=ref, owner_view=True)).items
    assert hidden.text is None and hidden.entities is None


def test_business_caption_requires_exact_receipt():
    msg = SimpleNamespace(telegram_update_id=2, telegram_message_id=3, chat_id=str(OWNER),
                          event_type="business_message", business_connection_id="fixture")
    raw = {"message_id": 3, "chat": {"id": OWNER}, "business_connection_id": "fixture",
           "caption": "🚀 💚", "caption_entities": [SPAN]}
    payload = {"update_id": 2, "business_message": raw}
    assert read_telegram_emoji(msg, raw["caption"], payload) == [SPAN]
    raw["message_id"] = 4
    assert read_telegram_emoji(msg, raw["caption"], payload) == []


@pytest.mark.anyio
@pytest.mark.parametrize("strip", [False, True])
async def test_business_frozen_preview_ack_and_replay(strip):
    class Echo(RecordingTelegram):
        async def send_formatted_message(self, **args):
            response = await super().send_formatted_message(**args)
            response["result"].update(text=args["text"], entities=[] if strip else args["entities"])
            return response

    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        async with sessions() as session:
            saved = await SaveReplyDraftService(SqlReplyDraftWriter(session)).execute(
                replace(_save_draft_command(seed, f"🚀 ![💚](tg://emoji?id={ID})"),
                        text_format="markdown"))
            await session.commit()
        assert saved.formatting.entities == (SPAN,)
        command = replace(_command(seed, saved.draft_id),
                          expected_payload_sha256=saved.formatting.payload_sha256)
        api = Echo()
        for _ in range(2):
            async with sessions() as session:
                result = await SqlTelegramReplySender(
                    session=session, telegram=api, settings=_settings(),
                ).send(command)
                assert result.status == ("unknown" if strip else "sent")
        assert len(api.calls) == 1


@pytest.mark.anyio
async def test_business_rich_emoji_ack_and_history():
    node = {"type": "custom_emoji", "alternative_text": "💚", "custom_emoji_id": ID}
    content = {"schema_version": "gate.rich.v1", "blocks": [
        {"type": "paragraph", "text": ["🚀 ", {"type": "bold", "text": node}]}]}
    async with _postgres_sessions() as sessions:
        seed = await _seed_reply(sessions)
        async with sessions() as session:
            draft = await SaveReplyDraftService(SqlReplyDraftWriter(session)).execute(
                replace(_save_draft_command(seed, ""), text_format="rich", rich_content=content))
            await session.commit()
        api = RichTelegram()
        command = replace(_command(seed, draft.draft_id),
                          expected_payload_sha256=draft.formatting.payload_sha256)
        assert (await send(sessions, api, command)).status == "sent"
        assert api.calls[0]["blocks"] == list(draft.formatting.blocks)
        payload = await RichTelegram().send_rich_message(**api.calls[0])
        row = SimpleNamespace(source="gate-approved-draft", event_type="telegram_business_reply",
                              chat_id=api.calls[0]["chat_id"], telegram_message_id=737,
                              business_connection_id=api.calls[0]["business_connection_id"],
                              payload=payload)
        assert outgoing_emoji(row, draft.text) == ("🚀 💚", [SPAN])
        row.telegram_message_id = 738
        assert outgoing_emoji(row, draft.text) == (draft.text, [])
