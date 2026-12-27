"""The effect of a scoped intent is independent of its local presentation."""

from dataclasses import replace
from itertools import product

import pytest
from app.application.delivery_outcome import (
    Dispatch,
    Effect,
    Projection,
    Receipt,
    classify_delivery,
)
from app.infrastructure.reply_sends import SqlTelegramReplySender

from test_reply_receipt_projection import _attempt, _media_context


@pytest.mark.parametrize("projection", list(Projection))
def test_complete_evidence_matrix(projection):
    # Covers stale local flags after a separately committed provider receipt.
    receipt_result = {
        Receipt.PARTIAL: Effect.PARTIAL,
        Receipt.ACCEPTED: Effect.CONFIRMED,
        Receipt.VERIFIED: Effect.VERIFIED,
    }
    dispatch_result = {
        Dispatch.NOT_STARTED: Effect.NOT_STARTED,
        Dispatch.RESERVED: Effect.PREPARED,
        Dispatch.POSSIBLE: Effect.UNKNOWN,
        Dispatch.REFUSED: Effect.REJECTED,
    }
    for receipt, dispatch in product(Receipt, Dispatch):
        result = classify_delivery(receipt, dispatch, projection)
        assert result.effect is receipt_result.get(receipt, dispatch_result[dispatch])
        assert result.accepted is (receipt in (Receipt.ACCEPTED, Receipt.VERIFIED))
        assert result.projection is projection


@pytest.mark.parametrize("slot", range(3))
def test_raw_wire_value_is_not_validated_evidence(slot):
    inputs = [Receipt.ACCEPTED, Dispatch.POSSIBLE, Projection.COMPLETE]
    inputs[slot] = inputs[slot].value
    with pytest.raises(ValueError, match="^invalid_delivery_evidence$"):
        classify_delivery(*inputs)


def test_partial_or_unmatched_ack_is_not_full_business_success():
    sender = SqlTelegramReplySender(session=None, telegram=None, settings=None)
    context = _media_context()
    attempt = replace(_attempt(context, "unknown"), provider_message_id="17")
    sender._media_receipts[context.media["package_id"]] = {
        "status": "unknown",
        "items": [{"outcome": "sent", "provider_message_id": "17"}, {"outcome": "unknown"}],
    }
    for replay in (False, True):
        read = sender._attempt_result(attempt=attempt, context=context, idempotent_replay=replay)
        assert not read.sent and read.status == "unknown"
        assert read.media["items"][0]["provider_message_id"] == "17"
        assert read.media["items"][1]["outcome"] == "unknown"


def test_short_album_ack_is_partial_without_guessing_positions():
    from app.application.reply_receipt import _delivery

    context = _media_context()
    context.media["expected_message_count"] = 3
    attempt = _attempt(context, "unknown")
    proof = {
        "attempt_id": str(attempt.id),
        "package_id": str(context.media["package_id"]),
        "package_sha256": context.media["package_sha256"],
        "expected_message_count": 3,
        "confirmed_message_count": 2,
        "provider_message_ids": ["742", "744"],
        "items": [{"outcome": "unknown"} for _ in range(3)],
    }
    assert _delivery(attempt, context, proof, False).effect is Effect.PARTIAL
    assert [item["outcome"] for item in proof["items"]] == ["unknown"] * 3
    for changes in (
        {"attempt_id": "other"}, {"package_id": "other"}, {"package_sha256": "other"},
        {"confirmed_message_count": True}, {"confirmed_message_count": 3},
        {"provider_message_ids": ["742", "742"]}, {"provider_message_ids": ["742", "0"]},
        {"expected_message_count": 4}, {"provider_message_ids": ["742"]},
    ):
        assert _delivery(attempt, context, proof | changes, False).effect is Effect.UNKNOWN
