"""Synthetic bot conversations for both owner sessions. No network effects."""

import pytest
from app.personal_telegram.bot_content import describe
from app.personal_telegram.mtproto import Session
from app.personal_telegram.mtproto_contract import INPUTS
from app.personal_telegram.ru_read_admission import RuReadAdmission
from telethon.tl import functions, types

from test_mtproto_dual import store_for
from test_personal_by_dialog import journal as journal_fixture
from test_personal_ru_history import BOT, OWNER, message, target, tokens
from test_personal_ru_text import Telegram

journal = journal_fixture


@pytest.fixture
def anyio_backend():
    return "asyncio"


class Menu(Telegram):
    def __init__(self, case):
        super().__init__()
        self.case = case
        self.bot = types.PeerUser(BOT)
        self.clicks = []
        self.selected = types.KeyboardButtonCallback("Next", b"private-data")
        markup = types.ReplyInlineMarkup
        if case == "text":
            self.selected = types.KeyboardButton("Next")
            markup = types.ReplyKeyboardMarkup
        if case == "password":
            self.selected.requires_password = True
        if case == "send":
            self.selected.data = b"gate:send:placeholder"
        if case == "url":
            self.selected = types.KeyboardButtonUrl("Next", "https://example.invalid")
        self.source = message(41, self.bot, sender=self.bot, text="Choose",
                              reply_markup=markup([types.KeyboardButtonRow([
                                  types.KeyboardButtonCallback("Next", b"first"), self.selected,
                              ])]))
        self.rows.append(self.source)

    async def get_messages(self, peer, *, ids=None, limit=None, min_id=0):
        if ids is not None:
            return await super().get_messages(peer, ids=ids)
        return [r for r in reversed(self.rows) if r.peer_id == self.bot and r.id > min_id][:limit]

    async def __call__(self, request):
        if isinstance(request, functions.users.GetFullUserRequest):
            full = types.UserFull(BOT, types.PeerSettings(), types.PeerNotifySettings(), 0)
            return types.users.UserFull(full, [], [])
        if not isinstance(request, functions.messages.GetBotCallbackAnswerRequest):
            return await super().__call__(request)
        self.clicks.append(request)
        assert request.msg_id == 41 and request.data == b"private-data"
        if self.case == "lost":
            raise TimeoutError
        if self.case == "edit":
            self.source.message = "Updated"
        if self.case == "response":
            self.rows.append(message(42, self.bot, sender=self.bot, text="Done"))
        if self.case == "concurrent":
            self.rows.append(message(42, self.bot, out=True, text="Manual"))
        return types.messages.BotCallbackAnswer(
            0, message="secret alert", url="https://example.invalid",
        )


@pytest.mark.anyio
@pytest.mark.parametrize("account", ["RU", "BY"])
@pytest.mark.parametrize("case", [
    "text", "notice", "response", "edit", "concurrent", "lost", "changed",
    "protected", "newer", "password", "send", "url",
])
async def test_selected_button(account, case, journal, tmp_path):
    tg = Menu(case)
    session = Session(account, OWNER, "test", tokens(), lambda _: b"r" * 32, tg.run,
                      RuReadAdmission(), ())
    async with store_for(account, tmp_path, journal) as store:
        async def run(name, **args):
            return await session.run(name, INPUTS[name](**args), store)

        params = dict(
            request_key="menu", peer_ref=target(tg.bot, "bot"),
            payload={"kind": "button", "text": "Next", "button_row": 0,
                     "button_column": 1, "button_message_id": 41},
        )
        if case in {"password", "send", "url"}:
            if case in {"password", "send"}:
                assert describe(tg.source, "", "").buttons[1].action == "stop"
            with pytest.raises(RuntimeError, match="separate_action"):
                await run("media_prepare", **params)
            assert not tg.sent and not tg.clicks
            return
        preview = await run("media_prepare", **params)
        assert preview["column"] == 1 and preview["source_message_id"] == 41
        assert "private-data" not in repr(preview)
        params["approval"] = preview["approval"]
        changed = dict(params, payload={**params["payload"], "button_column": 0})
        with pytest.raises(RuntimeError, match="payload_conflict"):
            await run("media_execute", **changed)
        if case == "changed":
            tg.selected.data = b"different"
        if case == "protected":
            tg.source.noforwards = True
        if case == "newer":
            tg.rows.append(message(42, tg.bot, sender=tg.bot, reply_markup=tg.source.reply_markup))
        receipt = await run("media_execute", **params)
        assert not receipt["retryable"]
        assert receipt == await run("media_execute", **params)
        assert receipt == await run(
            "media_result", operation_id=preview["operation_id"], reconcile=True,
        )
        if case in {"protected", "changed", "newer"}:
            assert receipt["state"] == "rejected" and not tg.sent and not tg.clicks
            return
        assert len(tg.clicks) + len(tg.sent) == 1
        if case == "lost":
            assert receipt["state"] == "unknown"
            return
        assert receipt["state"] == "succeeded", receipt
        outcome = receipt["button_outcome"]
        observation = outcome["observation"]
        assert "secret alert" not in repr(receipt) and "example.invalid" not in repr(receipt)
        if case == "text":
            assert tg.sent[0].message == "Next" and receipt["telegram_message_ids"] == [101]
        else:
            assert outcome["callback_acknowledged"] and outcome["url_withheld"]
            assert not receipt["telegram_message_ids"]
        if case == "notice":
            assert observation["status"] == "not_observed"
        if case == "edit":
            assert observation["source_changed"] and not observation["incoming_ids"]
        if case == "response":
            assert observation["incoming_ids"] == [42]
        if case == "concurrent":
            assert observation["status"] == "ambiguous"
