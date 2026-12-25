"""T09 on the shared owner operation path with actual Telethon TL types."""

import asyncio
from datetime import timedelta
from uuid import UUID, uuid4

import pytest
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import CommandPayloadCipher, SqlCommandStore
from app.personal_telegram.dialog_catalog import BY_LABEL, CONTROL_GROUP_TITLE
from app.personal_telegram.ru_text_contract import ForwardPrepare, TextExecute, TextResult
from app.personal_telegram.rx_operations import DialogJournalScope, RxOperations
from telethon import utils
from telethon.errors import ChatForwardsRestrictedError, FloodWaitError
from telethon.tl import functions, types

from test_personal_ru_history import BOT, BY, GROUP, NOW, OWNER, message, read, target
from test_personal_ru_text import Telegram, bridge
from test_personal_ru_text import journal as journal_fixture
from test_personal_ru_text import pg_grants as pg_grants_fixture

journal = journal_fixture
pg_grants = pg_grants_fixture
SOURCE = types.PeerChat(GROUP)
BY_PEER = types.PeerUser(BY)


@pytest.fixture
def anyio_backend():
    return "asyncio"


class ForwardTelegram(Telegram):
    def __init__(self):
        super().__init__()
        self.rows.extend([
            message(13, SOURCE, sender=types.PeerUser(OWNER), text="RU control", out=True),
            message(14, SOURCE, sender=BY_PEER, text="Second BY control"),
        ])
        self.forwards = []
        self.hide = set()
        self.omit_mapping = set()
        self.reverse_delivery = False
        self.before_send = None

    async def __call__(self, request):
        if not isinstance(request, functions.messages.ForwardMessagesRequest):
            return await super().__call__(request)
        self.calls.append(request)
        self.forwards.append(request)
        self.entered.set()
        await self.proceed.wait()
        if self.before_send:
            await self.before_send(request)
        assert not request.drop_author
        destination = utils.get_peer(self.peer_id(request.to_peer))
        numbers = list(range(101, 101 + len(request.id)))
        if self.reverse_delivery:
            numbers.reverse()
        updates = []
        for position, source_id in enumerate(request.id):
            original = await super().get_messages(request.from_peer, ids=source_id)
            number = numbers[position]
            self.rows.append(message(
                number, destination, text=original.message, out=True, media=original.media,
                fwd_from=types.MessageFwdHeader(original.date, from_id=original.from_id),
            ))
            if source_id not in self.omit_mapping:
                updates.append(types.UpdateMessageID(number, request.random_id[position]))
        return types.Updates(list(reversed(updates)), [], [], NOW, 1)

    async def get_messages(self, peer, *, ids):
        if isinstance(ids, list):
            self.calls.append((peer, tuple(ids)))
            return [
                await super(ForwardTelegram, self).get_messages(peer, ids=identifier)
                for identifier in reversed(ids) if identifier not in self.hide
            ]
        return await super().get_messages(peer, ids=ids)


async def draft_for(telegram, ids, *, key="forward", destination=BY_PEER, kind="person"):
    source = await read(telegram, peer_ref=target(SOURCE, "group", CONTROL_GROUP_TITLE))
    refs = {item.message_id: item.message_ref for item in source.items}
    title = {BY: BY_LABEL, -GROUP: CONTROL_GROUP_TITLE}.get(utils.get_peer_id(destination))
    return ForwardPrepare(
        request_key=key, peer_ref=target(destination, kind, title),
        message_refs=[refs[identifier] for identifier in ids],
    )


@pytest.mark.anyio
@pytest.mark.parametrize("ids", [[13], [14, 12]])
async def test_native_forward_keeps_selection_order_origin_and_receipt(journal, ids):
    telegram = ForwardTelegram()
    ru = bridge(journal.store, telegram)
    query = await draft_for(telegram, ids)
    draft = await ru.call(query)
    assert draft["action"] == "forward"
    assert draft["source_label"] == CONTROL_GROUP_TITLE and draft["label"] == BY_LABEL
    assert [item["source_message_id"] for item in draft["items"]] == ids
    assert "text" not in draft
    if len(ids) == 2:
        reversed_query = query.model_copy(update={"message_refs": query.message_refs[::-1]})
        with pytest.raises(CommandRuntimeError, match="request_key_payload_conflict"):
            await ru.call(reversed_query)

    async def persisted_before_send(request):
        operation = UUID(hex=draft["operation_id"].removeprefix("ru_text_"))
        row = await ru.journal.lookup(operation)
        assert row.attempt_id == operation
        assert [element["random_id"] for element in ru.journal.meta(row)["elements"]] == (
            request.random_id
        )

    telegram.before_send = persisted_before_send
    execute = TextExecute(approval=draft["approval"])
    receipt = await ru.call(execute)
    expected_ids = list(range(101, 101 + len(ids)))
    assert receipt["state"] == "succeeded" and receipt["telegram_message_ids"] == expected_ids
    assert [(item["source_message_id"], item["telegram_message_id"]) for item in receipt["items"]
            ] == list(zip(ids, expected_ids, strict=True))
    sent = telegram.forwards[0]
    assert sent.from_peer == types.InputPeerChat(GROUP) and sent.to_peer.user_id == BY
    assert sent.id == ids and len(set(sent.random_id)) == len(ids)
    originals = {row.id: row for row in telegram.rows if row.peer_id == SOURCE}
    delivered = [row for row in telegram.rows if row.id in expected_ids]
    assert [(row.message, row.fwd_from.from_id) for row in delivered] == [
        (originals[identifier].message, originals[identifier].from_id) for identifier in ids
    ]
    restarted = bridge(journal.store, telegram)
    assert await restarted.call(query) == receipt
    assert await restarted.call(execute) == receipt
    result = TextResult(operation_id=draft["operation_id"], reconcile=True)
    assert await restarted.call(result) == receipt
    assert len(telegram.forwards) == 1 and not telegram.sent


@pytest.mark.anyio
@pytest.mark.parametrize("problem,code", [
    ("invalid_ref", "history_message_ref_invalid_or_expired"),
    ("wrong_peer", "ru_forward_source_peer_mismatch"),
    ("duplicate", "ru_forward_duplicate_source"),
    ("deleted", "history_message_not_found"),
    ("protected", "ru_forward_protected"),
    ("edited", "ru_forward_source_changed"),
    ("provider_protected", "ru_forward_protected"),
])
async def test_invalid_or_changed_sources_do_not_copy_text(journal, problem, code):
    telegram = ForwardTelegram()
    ru = bridge(journal.store, telegram)
    query = await draft_for(telegram, [12])
    if problem in {"invalid_ref", "wrong_peer", "duplicate"}:
        if problem == "invalid_ref":
            refs = ["fabricated"]
        elif problem == "wrong_peer":
            other = (await read(telegram, peer_ref=query.peer_ref)).items[0].message_ref
            refs = [*query.message_refs, other]
        else:
            refs = query.message_refs * 2
        with pytest.raises(CommandRuntimeError, match=code):
            await ru.call(query.model_copy(update={"message_refs": refs}))
    else:
        draft = await ru.call(query)
        original = next(row for row in telegram.rows if row.id == 12)
        if problem == "deleted":
            telegram.rows.remove(original)
        elif problem == "protected":
            original.noforwards = True
        elif problem == "edited":
            original.message += " edited"
        else:
            async def reject(request):
                raise ChatForwardsRestrictedError(request)
            telegram.before_send = reject
        receipt = await ru.call(TextExecute(approval=draft["approval"]))
        assert receipt["state"] == "rejected" and receipt["error"] == code
        assert receipt["items"][0]["state"] == "rejected"
    assert len(telegram.forwards) == int(problem == "provider_protected")
    assert not telegram.sent


@pytest.mark.anyio
@pytest.mark.parametrize("failure", ["readback", "mapping", "out_of_order"])
async def test_partial_receipt_and_reconcile_without_resend(journal, failure):
    telegram = ForwardTelegram()
    ru = bridge(journal.store, telegram)
    draft = await ru.call(await draft_for(telegram, [12, 14]))
    if failure == "readback":
        telegram.hide.add(102)
    elif failure == "mapping":
        telegram.omit_mapping.add(14)
    else:
        telegram.reverse_delivery = True
    execute = TextExecute(approval=draft["approval"])
    receipt = await ru.call(execute)
    assert receipt["state"] == "unknown"
    assert receipt["items"][0]["state"] == "succeeded"
    if failure != "out_of_order":
        assert receipt["telegram_message_ids"] == [101]
        assert receipt["items"][1]["state"] == "unknown"
    else:
        assert receipt["error"] == "ru_forward_order_unconfirmed"
    assert await ru.call(execute) == receipt

    telegram.hide.clear()
    after = bridge(journal.store, telegram)
    result = await after.call(TextResult(operation_id=draft["operation_id"], reconcile=True))
    if failure == "readback":
        assert result["state"] == "succeeded" and result["telegram_message_ids"] == [101, 102]
    else:
        assert result == receipt
        other = await after.call(await draft_for(telegram, [13], key="other"))
        with pytest.raises(CommandRuntimeError, match="ru_text_reconciliation_required"):
            await after.call(TextExecute(approval=other["approval"]))
    assert len(telegram.forwards) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("scenario", ["rx_quiz", "group_album"])
async def test_legacy_unknown_fences_forward_destination(journal, scenario):
    telegram = ForwardTelegram()
    ru = bridge(journal.store, telegram)
    if scenario == "rx_quiz":
        legacy = RxOperations(journal.store, journal.tokens, b"x", "legacy")
        direction, kind = "ru_to_rx", "quiz"
        request = await draft_for(telegram, [12], destination=types.PeerUser(BOT), kind="bot")
    else:
        legacy = RxOperations(
            journal.store, journal.tokens, b"x", "legacy",
            DialogJournalScope("owner_dialog_media", f"chat:-{GROUP}", "media_", {"album": 2}),
        )
        direction, kind = "album", "album"
        request = await draft_for(telegram, [12], destination=SOURCE, kind="group")
    operation = uuid4()
    await legacy.reserve(operation, "f" * 64, direction, 1, kind)
    original = await legacy.finish(operation, state="unknown", code="legacy_delivery_unknown")
    draft = await ru.call(request)
    with pytest.raises(CommandRuntimeError, match="ru_text_reconciliation_required"):
        await ru.call(TextExecute(approval=draft["approval"]))
    assert await legacy.get(operation) == original
    assert not telegram.forwards


@pytest.mark.anyio
async def test_forward_reconcile_rate_limit_is_persisted(journal):
    telegram = ForwardTelegram()
    ru = bridge(journal.store, telegram)
    draft = await ru.call(await draft_for(telegram, [12, 14]))
    telegram.hide.add(102)
    await ru.call(TextExecute(approval=draft["approval"]))
    result = TextResult(operation_id=draft["operation_id"], reconcile=True)

    async def flood(action):
        raise FloodWaitError(None, capture=60)

    ru.with_telegram = flood
    receipt = await ru.call(result)
    assert receipt["error"] == "ru_text_flood_wait" and receipt["state"] == "unknown"
    assert receipt["items"][0]["state"] == "succeeded"
    ru.with_telegram = telegram.run
    telegram.hide.clear()
    before = len(telegram.calls)
    assert await ru.call(result) == receipt
    assert len(telegram.calls) == before


@pytest.mark.anyio
async def test_postgres_concurrent_forward_claim_only_sends_once(pg_grants):
    store = SqlCommandStore(
        pg_grants.sessions, scope=pg_grants.scope,
        payload_cipher=CommandPayloadCipher(pg_grants.key),
    )
    telegram = ForwardTelegram()
    ru = bridge(store, telegram)
    draft = await ru.call(await draft_for(telegram, [12, 14]))
    execute = TextExecute(approval=draft["approval"])
    token = await store.acquire_owner(now=utc_now(), ttl=timedelta(seconds=30))

    async def run(action):
        try:
            return await telegram.run(action)
        finally:
            await store.release_disconnected_owner(token)

    ru.with_telegram = run
    telegram.proceed.clear()
    running = asyncio.create_task(ru.call(execute))
    try:
        await asyncio.wait_for(telegram.entered.wait(), timeout=5)
        replay = await asyncio.wait_for(ru.call(execute), timeout=5)
        assert replay["state"] == "running" and replay["operation_id"] == draft["operation_id"]
    finally:
        telegram.proceed.set()
        receipt = await running
    assert receipt["state"] == "succeeded" and len(telegram.forwards) == 1


@pytest.mark.anyio
@pytest.mark.parametrize("fault", ["ok", "expired", "protected", "replaced", "wrong_copy"])
async def test_forward_documents(fault, journal):
    telegram = ForwardTelegram()
    ru = bridge(journal.store, telegram)
    source = next(row for row in telegram.rows if row.id == 14)
    source.message = ""
    source.media = types.MessageMediaDocument(document=types.Document(
        222, 42, b"secret-ref", NOW, "application/zip", 53, 2,
        [types.DocumentAttributeFilename("synthetic.zip")],
    ))
    query = await draft_for(telegram, [13, 14])
    with pytest.raises(CommandRuntimeError, match="ru_forward_text_required"):
        await ru.call(query)
    ru.preview_destination = True
    if fault == "expired":
        source.media.ttl_seconds = 8
        with pytest.raises(CommandRuntimeError, match="ru_forward_protected"):
            await ru.call(query)
        return
    draft = await ru.call(query)
    assert draft["items"][1]["document"] == {
        "filename": "synthetic.zip", "size": 53, "mime_type": "application/zip",
    }
    assert "secret-ref" not in repr(draft)
    source.media.document.file_reference = b"refreshed"
    if fault == "protected":
        source.noforwards = True
    if fault == "replaced":
        source.media.document.id += 1
    if fault == "wrong_copy":
        async def switch(_):
            source.media.document.id += 1
        telegram.before_send = switch
    execute = TextExecute(approval=draft["approval"])
    receipt = await ru.call(execute)
    assert receipt["state"] == {
        "ok": "succeeded", "protected": "rejected", "replaced": "rejected",
        "wrong_copy": "unknown",
    }[fault]
    assert await ru.call(execute) == receipt
    assert len(telegram.forwards) == int(fault in {"ok", "wrong_copy"})
