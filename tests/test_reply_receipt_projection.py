"""Read-only output must never mutate the authoritative receipt or send again."""

from dataclasses import replace
from uuid import uuid4

import pytest
from app.infrastructure.reply_sends import SqlTelegramReplySender, _AttemptSnapshot

from test_reply_formatting_send import _context


def _attempt(ctx, status):
    return _AttemptSnapshot(
        id=uuid4(), draft_id=ctx.draft_id, task_id=ctx.task_id,
        account_id=ctx.account_id, project_id=ctx.project_id, account_label=ctx.account_label,
        target_chat_id=ctx.target_chat_id, status=status,
        provider_message_id="17" if status == "sent" else None,
        error_code=None if status == "sent" else "test_error", error_detail=None,
    )


@pytest.mark.parametrize("status", ["sent", "unknown", "failed", "sending", "reserved"])
def test_plain_receipt_preserves_persisted_status(status):
    sender = SqlTelegramReplySender(session=None, telegram=None, settings=None)
    ctx = _context()
    attempt = _attempt(ctx, status)
    result = sender._attempt_result(attempt=attempt, context=ctx, idempotent_replay=True)
    assert result.status == status and result.sent == (status == "sent")
    assert result.attempt_id == attempt.id
    assert result.provider_message_id == attempt.provider_message_id
    assert result.error_code == attempt.error_code and result.idempotent_replay


def _media_context():
    return replace(_context(), media={
        "package_id": uuid4(), "mode": "album", "package_sha256": "a" * 64,
        "expected_message_count": 1, "snapshot": {"scope": {"draft_revision": 5}},
        "items": [{
            "ordinal": 1, "media_ref": "fixture", "output_sha256": "b" * 64,
            "size_bytes": 6, "data": b"binary",
            "caption_formatting_json": {"payload_sha256": "c" * 64},
        }],
    })


@pytest.mark.parametrize("status", ["reserved", "sending"])
def test_pending_media_is_unknown_without_exposing_binary(status):
    sender = SqlTelegramReplySender(session=None, telegram=None, settings=None)
    ctx = _media_context()
    result = sender._attempt_result(attempt=_attempt(ctx, status), context=ctx)
    assert result.status == "unknown" and not result.sent
    assert result.error_code == "media_receipt_pending"
    assert result.media["unknown_item_count"] == 1
    assert "data" not in result.media["items"][0]


def test_media_projection_is_detached_from_cached_evidence():
    sender = SqlTelegramReplySender(session=None, telegram=None, settings=None)
    ctx = _media_context()
    attempt = _attempt(ctx, "sent")
    sender._rich_receipt_context[attempt.id] = ("revision", "time")
    from app.application.reply_receipt import empty_media_receipt

    proof = empty_media_receipt(ctx.media, "sent")
    proof.update(attempt_id=str(attempt.id), confirmed_message_count=1, unknown_message_count=0,
                 confirmed_item_count=1, unknown_item_count=0, provider_message_ids=["17"])
    proof["items"][0].update(outcome="sent", provider_message_id="17")
    sender._media_receipts[ctx.media["package_id"]] = proof
    result = sender._attempt_result(attempt=attempt, context=ctx)
    result.media["items"][0]["outcome"] = "unknown"
    replay = sender._attempt_result(attempt=attempt, context=ctx, idempotent_replay=True)
    assert replay.sent and replay.status == "sent" and replay.provider_message_id == "17"
    assert replay.runtime_revision == "revision" and replay.reservation_time == "time"
    assert replay.media["items"][0]["outcome"] == "sent"


@pytest.mark.parametrize("unanswered", [False, True])
def test_conversation_policy_preserves_terminal_flags(unanswered):
    from app.application.reply_receipt import conversation_status

    for terminal in ("closed", "muted"):
        assert conversation_status(terminal, unanswered=unanswered) is None
    for active in ("open", "replied"):
        expected = "open" if unanswered else "replied"
        assert conversation_status(active, unanswered=unanswered) == expected


def test_changed_draft_never_receives_old_approval():
    from app.application.reply_receipt import draft_changed

    ctx = _context()
    same = dict(draft_text=ctx.draft_text, draft_status=ctx.draft_status, prompt_context={})
    assert not draft_changed(ctx, **same)
    assert draft_changed(ctx, **{**same, "draft_text": "changed"})
    assert draft_changed(ctx, **{**same, "draft_status": "edited"})
    media = replace(ctx, media={"sentinel": "package"})
    assert draft_changed(media, **same)
    current = {"_gate_media_package": "package"}
    assert not draft_changed(media, **{**same, "prompt_context": current})
