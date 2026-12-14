"""Owner MTProto acceptance fixtures, including an unconfigured peer and lost styles."""

import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.ru_formatting import format_error, native, observed
from app.personal_telegram.ru_text_contract import TextExecute, TextPrepare, TextResult
from jsonschema import Draft202012Validator
from pydantic import ValidationError
from telethon.tl import functions, types

from test_personal_ru_text import (
    BY,
    GROUP,
    NOW,
    OWNER,
    Telegram,
    TelegramRuText,
    bridge,
    prepare,
    read,
    target,
)
from test_personal_ru_text import anyio_backend as anyio_backend
from test_personal_ru_text import journal as journal


def examples():
    guide = Path("docs/runbooks/MTPROTO_RU_FORMATTING.md").read_text()
    return [json.loads(body) for body in re.findall(r"```json\n(.*?)\n```", guide, re.S)]


def fragment(body, span):
    start = span["offset"] * 2
    return body.encode("utf-16-le")[start:start + span["length"] * 2].decode("utf-16-le")


class OtherGroup(Telegram):
    async def run(self, action):
        return await action(TelegramRuText(self, owner_id=OWNER, by_id=BY, group_id=-9999))

    async def get_entity(self, peer):
        if isinstance(peer, types.InputPeerChannel):
            return types.Channel(
                peer.channel_id, "Тест", types.ChatPhotoEmpty(), NOW, megagroup=True,
                default_banned_rights=types.ChatBannedRights(None, send_plain=self.forbidden),
            )
        return await super().get_entity(peer)

    forbidden = False



@pytest.mark.anyio
@pytest.mark.parametrize("index", [0, 1, 2])
async def test_documented_calls_through_telegram_and_exact_history(journal, index):
    tg = OtherGroup()
    ru = bridge(journal.store, tg)
    args = examples()[index]
    Draft202012Validator(TextPrepare.model_json_schema()).validate(args)
    args["peer_ref"] = target(types.PeerChat(GROUP), "group")
    draft = await ru.call(TextPrepare(**args))
    assert draft["display_name"] and draft["account"] == "RU"
    assert draft["target_ref"] == args["peer_ref"] and draft["topic_id"] is None
    assert ru.journal.tokens.decode(draft["approval"])["purpose"] == "ru-text-v2"
    assert not tg.sent
    call = TextExecute(approval=draft["approval"])
    receipt = await ru.call(call)
    assert receipt["state"] == "succeeded"
    assert await bridge(journal.store, tg).call(call) == receipt
    assert len(tg.sent) == 1
    assert bytes(tg.sent[0])  # Native TL serialization, not just dict equality.
    page = await read(tg, message_ref=receipt["message_ref"], owner_view=True)
    item, = page.items
    assert item.text == draft["text"] and "**" not in item.text
    tg.rows[-1].noforwards = True
    hidden, = (await read(tg, message_ref=receipt["message_ref"], owner_view=True)).items
    assert hidden.text is None and hidden.entities is None
    spans = [e.model_dump(exclude_none=True) for e in item.entities]
    assert spans == draft["entities"]
    if index == 0:
        assert [fragment(item.text, e) for e in spans if e["type"] == "bold"] == [
            "Первый этап 🚀", "Второй этап ✅",
        ]
        assert item.text.count("\n- ") == 2 and item.text.count("\n2. ") == 1
    if index != 2:
        assert "\n\n" in item.text
        assert [(fragment(item.text, e), e.get("url")) for e in spans if e["type"] != "bold"] == [
            ("курсив", None), ("ссылка", "https://example.org/"),
        ]
    else:
        assert fragment(item.text, spans[0]) == "Тест"


@pytest.mark.anyio
async def test_supergroup_revoked_rights_and_peer_substitution(journal):
    tg = OtherGroup()
    ru = bridge(journal.store, tg)
    query = prepare("super", types.PeerChannel(90), "supergroup", None,
                    text_format="markdown", text="**Слово**")
    draft = await ru.call(query)
    with pytest.raises(CommandRuntimeError, match="payload_conflict"):
        await ru.call(prepare("super", types.PeerChannel(91), "supergroup", None,
                              text_format="markdown", text=query.text))
    with pytest.raises(CommandRuntimeError, match="payload_conflict"):
        await ru.call(prepare("super", types.PeerChannel(90), "supergroup", None,
                              text_format="markdown", text="*Слово*"))
    tg.forbidden = True
    rejected = await ru.call(TextExecute(approval=draft["approval"]))
    assert rejected["error"] == "ru_text_write_forbidden" and not tg.sent
    with pytest.raises(CommandRuntimeError, match="write_forbidden"):
        await ru.call(query.model_copy(update={"request_key": "denied"}))
    assert not tg.sent


@pytest.mark.anyio
async def test_supergroup_format_mismatch_reconciles_without_resend(journal):
    tg = OtherGroup()
    ru = bridge(journal.store, tg)
    draft = await ru.call(prepare("lost", types.PeerChannel(90), "supergroup", None,
                                  text_format="markdown", text="**Тест**"))
    tg.readback_lost = True
    execute = TextExecute(approval=draft["approval"])
    assert (await ru.call(execute))["state"] == "unknown"
    tg.readback_lost = False
    tg.rows[-1].entities = [types.MessageEntityItalic(0, 4)]
    result = TextResult(operation_id=draft["operation_id"], reconcile=True)
    assert (await ru.call(result))["state"] == "unknown"
    assert (await ru.call(execute))["state"] == "unknown"
    tg.rows[-1].entities = [types.MessageEntityBold(0, 4)]
    success = await ru.call(result)
    assert success["state"] == "succeeded" and success["message_ref"]
    assert len(tg.sent) == 1 and tg.sent[0].peer.channel_id == 90


@pytest.mark.parametrize("fields,reason", [
    ({"text_format": "rich_text", "rich_text": [{"type": "table", "runs": []}]}, "0.type"),
    ({"text_format": "rich_text", "text": "fallback"}, "blocks alone"),
    ({"text_format": "markdown", "text": "**незакрытый"}, "closed"),
    ({"text_format": "entities", "text": "🚀", "entities": [
        {"type": "bold", "offset": 1, "length": 1}]}, "Unicode"),
    ({"text_format": "entities", "text": "abc", "entities": [
        {"type": "bold", "offset": 0, "length": 2},
        {"type": "italic", "offset": 1, "length": 2}]}, "cross"),
    ({"text_format": "rich_text", "rich_text": [
        {"type": "paragraph", "runs": [{"text": "test", "url": "file:///test"}]}]}, "HTTP"),
    ({"text_format": "markdown", "text": "🚀" * 2049}, "4096"),
])
def test_bad_format_rejected_before_io(fields, reason):
    with pytest.raises(ValidationError) as error:
        TextPrepare(request_key="x", peer_ref="opaque", **fields)
    assert reason in format_error(error.value)


def test_native_mapping_and_literal_mode():
    assert prepare("literal", text="**это текст**").rendered == ("**это текст**", ())
    spans = tuple({"type": kind, "offset": i, "length": 1} for i, kind in enumerate([
        "bold", "italic", "underline", "strikethrough", "spoiler", "code", "blockquote", "pre",
    ]))
    assert observed(SimpleNamespace(entities=native(spans))) == spans

@pytest.mark.anyio
async def test_optional_pair_guard_catches_new_member_outside_enrolled_group(journal):
    tg = OtherGroup()
    ru = bridge(journal.store, tg)
    draft = await ru.call(prepare("pair", types.PeerChat(GROUP), "group", None,
                                  require_owner_pair=True, text_format="markdown"))
    tg.only_owners = False
    result = await ru.call(TextExecute(approval=draft["approval"]))
    assert result["error"] == "group_membership_changed" and not tg.sent


@pytest.mark.anyio
async def test_changed_forum_topic_cannot_be_sent(journal):
    from app.personal_telegram.ru_history import message_reference, target_from_peer_ref

    peer = types.PeerChannel(90)

    class Forum(OtherGroup):
        title = "Тема"

        async def get_entity(self, destination):
            chat = await super().get_entity(destination)
            chat.forum = True
            return chat

        async def __call__(self, request):
            if isinstance(request, functions.messages.GetForumTopicsByIDRequest):
                assert request.topics == [9]
                return SimpleNamespace(topics=[types.ForumTopic(
                    9, NOW, peer, self.title, 1, 9, 0, 0, 0, 0, 0, 0, types.PeerUser(BY),
                    types.PeerNotifySettings(),
                )])
            return await super().__call__(request)

    tg = Forum()
    tg.rows.append(types.MessageService(
        9, peer, date=NOW, action=types.MessageActionTopicCreate("Тема", 1),
    ))
    ru = bridge(journal.store, tg)
    ref = target(peer, "supergroup")
    topic = message_reference(ru.refs, target_from_peer_ref(ref, ru.refs), 9)
    draft = await ru.call(TextPrepare(request_key="topic", peer_ref=ref, topic_ref=topic,
                                      text_format="markdown", text="**Пример**"))
    assert draft["topic_id"] == 9 and draft["topic_title"] == "Тема"
    tg.title = "Другая тема"
    result = await ru.call(TextExecute(approval=draft["approval"]))
    assert result["error"] == "ru_text_topic_changed" and not tg.sent
