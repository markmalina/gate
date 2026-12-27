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
