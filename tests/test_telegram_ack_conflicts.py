"""Synthetic, no sockets. Mixed Telegram evidence must remain unknown."""

from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from app.application.acceptance_plan import NOTICE
from app.application.telegram_ack import text_receipt_matches
from app.infrastructure.acceptance_run import Notice
from app.infrastructure.reply_sends import _assess_media_provider_result, _delivery_failure
from app.services.telegram import TelegramClient


@pytest.mark.parametrize(
    "body,status",
    [
        ({"ok": True, "error_code": 403}, 200),
        ({"ok": True, "parameters": {"retry_after": 15}}, 200),
        ({"ok": True, "error_code": 400}, 400),
        ({"ok": False, "error_code": 400}, 400),
    ],
)
def test_mixed_envelope_cannot_prove_success_or_safe_failure(body, status):
    packet = {**body, "result": {"message_id": 1}}
    with pytest.raises(RuntimeError) as error:
        TelegramClient._parse_telegram_response(httpx.Response(status, json=packet))
    assert _delivery_failure(error.value)[0] == "unknown"


@pytest.mark.parametrize(
    "change",
    [
        {"document": {}},
        {"photo": []},
        {"media_group_id": "unexpected"},
        {"reply_markup": {}},
        {"caption": "extra"},
        {"from": {"id": 99, "is_bot": False}},
        {"entities": [{"type": "italic", "offset": 0, "length": 4}]},
        {"entities": [{"type": "bold", "offset": False, "length": 4}]},
    ],
)
def test_text_rejects_mismatched_sender_shape_and_explicit_format(change):
    assert not text_receipt_matches(
        {"message_id": 1, **change},
        chat_id="22",
        business_connection_id="owner",
        text="test",
        sender_id=11,
        entities=({"type": "bold", "offset": 0, "length": 4},),
    )


def test_legacy_and_auto_detected_url_are_not_contradictions():
    for message in (
        {"message_id": 1},
        {"message_id": 1, "entities": [{"type": "url", "offset": 0, "length": 15}]},
    ):
        assert text_receipt_matches(
            message, chat_id="22", business_connection_id="owner", text="https://example"
        )


@pytest.mark.parametrize(
    "bad", [{"chat": {"id": 22, "type": "group"}}, {"from": {"id": 99, "is_bot": False}}]
)
def test_album_shape_matches_private_business_owner(bad):
    media = dict(
        mode="album",
        expected_message_count=2,
        package_id="p",
        package_sha256="a" * 64,
        snapshot={},
        items=[
            dict(
                ordinal=i,
                media_ref=str(i),
                output_sha256=str(i) * 64,
                size_bytes=7,
                caption="",
                caption_entities=[],
                caption_formatting_json={"payload_sha256": "0" * 64},
            )
            for i in [1, 2]
        ],
    )
    ctx = SimpleNamespace(target_chat_id="22", account_telegram_user_id=11, media=media)
    msgs = [
        dict(
            message_id=i,
            chat={"id": 22, "type": "private"},
            business_connection_id="owner",
            media_group_id="g",
            photo=[{"file_id": str(i), "file_unique_id": str(i), "width": 3, "height": 4}],
        )
        for i in [51, 52]
    ]
    assert _assess_media_provider_result({"ok": True, "result": msgs}, ctx, "owner")["complete"]
    msgs[0].update(bad)
    assert not _assess_media_provider_result({"ok": True, "result": msgs}, ctx, "owner")["complete"]


def test_private_notice_rejects_contradictory_evidence():
    notice = Notice(uuid4(), 22)
    result = {"message_id": 1, "chat": {"id": 22, "type": "private"}, "text": NOTICE}
    assert notice.confirmed({"ok": True, "result": result})
    assert not notice.confirmed({"ok": True, "result": result, "error_code": 400})
    assert not notice.confirmed({"ok": True, "result": {**result, "document": {}}})
