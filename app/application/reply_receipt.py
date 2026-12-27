"""Reply receipt and state projections. No session or transport references."""

import hashlib
import json
from collections.abc import Mapping
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from uuid import UUID

from app.application.delivery_outcome import (
    Delivery,
    Dispatch,
    Projection,
    Receipt,
    classify_delivery,
)
from app.application.reply_sends import ReplyMedia, ReplySendResult
from app.application.telegram_formatting import CAPTION_FORMAT_KEY, FORMAT_KEY, FormattingPreview
from app.application.telegram_rich import RichPreview
from app.models.domain import ConversationStatus, SendAttemptStatus


@dataclass(frozen=True, slots=True)
class SendContextSnapshot:
    """Immutable send intent copied before any provider I/O."""

    draft_id: UUID
    draft_text: str
    draft_status: str
    draft_updated_at: datetime
    task_id: UUID
    task_status: str
    conversation_id: UUID
    conversation_business_connection_id: str | None
    conversation_last_inbound_at: datetime | None
    trigger_message_id: UUID
    trigger_business_connection_id: str | None
    target_chat_id: str
    account_id: UUID
    project_id: UUID
    account_alias: str
    account_label: str
    account_is_active: bool
    account_send_enabled: bool
    bot_id: UUID
    person_id: UUID | None
    account_telegram_user_id: int | None
    counterparty_display_name: str | None
    document_filename: str | None = None
    document_media_type: str | None = None
    document_size_bytes: int | None = None
    document_sha256: str | None = None
    document_caption: str | None = None
    document_data: bytes | None = None
    document_expires_at: datetime | None = None
    formatting: FormattingPreview | None = None
    dialog_snapshot: str | None = None
    dialog_revision: str | None = None
    media: ReplyMedia | None = None

    @property
    def origin_connection_id(self) -> str | None:
        return self.conversation_business_connection_id or self.trigger_business_connection_id


@dataclass(frozen=True, slots=True)
class AttemptSnapshot:
    id: UUID
    draft_id: UUID
    task_id: UUID
    account_id: UUID
    project_id: UUID
    account_label: str
    target_chat_id: str
    status: str
    provider_message_id: str | None
    error_code: str | None
    error_detail: str | None


def canonical_json_fingerprint(value: object) -> str:
    canonical = json.dumps(
        value,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _media_item_caption_digest(media: ReplyMedia, item: ReplyMedia) -> str:
    rich = media["snapshot"].get("rich")
    if not rich:
        return str(item["caption_formatting_json"]["payload_sha256"])
    target = f"attach://photo_{item['ordinal']}"
    for block in rich["blocks"]:
        children = (
            block.get("blocks", []) if block.get("type") in {"slideshow", "collage"} else [block]
        )
        for photo in children:
            if photo.get("type") == "photo" and photo["photo"]["media"] == target:
                return canonical_json_fingerprint(photo.get("caption"))
    raise RuntimeError("Saved photo caption identity disappeared")


def empty_media_receipt(media: ReplyMedia, status: str) -> ReplyMedia:
    return {
        "package_id": str(media["package_id"]),
        "mode": media["mode"],
        "schema_version": "gate.media.v1",
        "package_sha256": media["package_sha256"],
        "expected_message_count": media["expected_message_count"],
        "confirmed_message_count": 0,
        "unknown_message_count": media["expected_message_count"],
        "expected_item_count": len(media["items"]),
        "confirmed_item_count": 0,
        "unknown_item_count": len(media["items"]),
        "status": status,
        "provider_message_ids": [],
        "items": [
            {
                "position": item["ordinal"],
                "media_ref": item["media_ref"],
                "sha256": item["output_sha256"],
                "size_bytes": item["size_bytes"],
                "caption_sha256": _media_item_caption_digest(media, item),
                "outcome": "unknown",
                "provider_message_id": None,
                "provider_media_group_id": None,
            }
            for item in media["items"]
        ],
    }


def draft_changed(
    context: SendContextSnapshot, *, draft_text: str, draft_status: str, prompt_context: object,
) -> bool:
    key = CAPTION_FORMAT_KEY if context.document_sha256 is not None else FORMAT_KEY
    metadata = prompt_context if isinstance(prompt_context, dict) else {}
    formatting = context.formatting.to_dict() if context.formatting else None
    return (
        (context.media is not None
         and metadata.get("_gate_media_package") != context.media["sentinel"])
        or draft_text != context.draft_text
        or draft_status != context.draft_status
        or canonical_json_fingerprint(metadata.get(key)) != canonical_json_fingerprint(formatting)
    )


def conversation_status(status: str, *, unanswered: bool) -> str | None:
    """A terminal conversation retains both its status and requires_reply flag."""
    if status in {ConversationStatus.CLOSED.value, ConversationStatus.MUTED.value}:
        return None
    return ConversationStatus.OPEN.value if unanswered else ConversationStatus.REPLIED.value


def _bound_media(
    attempt: AttemptSnapshot,
    context: SendContextSnapshot,
    media: ReplyMedia | None,
) -> ReplyMedia | None:
    """A cache hit is not proof of an attempt, package or positional match."""
    package = context.media
    if not package or not isinstance(media, dict):
        return None
    if "attempt_id" not in media:
        # Before dialog snapshots the receipt was an empty, package-bound
        # template plus a single provider ID, without positional assignments.
        # The authoritative SENT attempt must corroborate that exact ID.
        provider = attempt.provider_message_id
        if (
            "context_snapshot" not in package["snapshot"]
            and attempt.status == SendAttemptStatus.SENT.value
            and isinstance(provider, str)
            and provider.isascii() and provider.isdecimal() and not provider.startswith("0")
        ):
            historical = empty_media_receipt(package, attempt.status)
            historical["provider_message_ids"] = [provider]
            if media == historical:
                return historical
        return None
    ids = media.get("provider_message_ids")
    count = media.get("confirmed_message_count")
    items = media.get("items")
    if (
        media.get("package_id") != str(package["package_id"])
        or media.get("attempt_id") != str(attempt.id)
        or media.get("package_sha256") != package["package_sha256"]
        or media.get("status") != attempt.status
        or type(media.get("expected_message_count")) is not int
        or media["expected_message_count"] != package["expected_message_count"]
        or type(count) is not int
        or not isinstance(ids, list)
        or len(ids) != count
        or not all(isinstance(i, str) and i.isascii() and i.isdecimal()
                   and not i.startswith("0") for i in ids)
        or len(set(ids)) != count
        or not isinstance(items, list)
        or len(items) != len(package["items"])
    ):
        return None
    # Compare against the approved snapshot, never the current ordinal in the DB.
    template = empty_media_receipt(package, attempt.status)
    for field in ("mode", "schema_version", "expected_item_count"):
        if media.get(field) != template[field]:
            return None
    if media.keys() - template.keys() - {
        "attempt_id", "runtime_revision", "reservation_time", "error_code"
    }:
        return None
    confirmed = 0
    unknown = 0
    for item, original in zip(items, template["items"], strict=True):
        if not isinstance(item, dict) or item.keys() != original.keys():
            return None
        if any(
            item[key] != value for key, value in original.items()
            if key not in {"outcome", "provider_message_id", "provider_media_group_id"}
        ):
            return None
        if item["outcome"] == "sent":
            if item["provider_message_id"] not in ids:
                return None
            confirmed += 1
        elif item["outcome"] in ("failed", "unknown") and item["provider_message_id"] is None:
            unknown += int(item["outcome"] == "unknown")
        else:
            return None
    if (
        media.get("confirmed_item_count") != confirmed
        or media.get("unknown_item_count") != unknown
    ):
        return None
    return media


def _delivery(
    attempt: AttemptSnapshot,
    context: SendContextSnapshot,
    media: ReplyMedia | None,
    rich_ambiguous: bool,
) -> Delivery:
    return _classify_bound(attempt, _bound_media(attempt, context, media), rich_ambiguous)


def _classify_bound(
    attempt: AttemptSnapshot, proof: ReplyMedia | None, rich_ambiguous: bool,
) -> Delivery:
    receipt = Receipt.NONE
    if attempt.status == SendAttemptStatus.SENT.value:
        receipt = Receipt.ACCEPTED
    elif attempt.status == SendAttemptStatus.UNKNOWN.value:
        if proof and (
            0 < proof["confirmed_message_count"] < proof["expected_message_count"]
            or 0 < proof["confirmed_item_count"] < proof["expected_item_count"]
        ):
            # A short response proves a subset without locating individual items.
            receipt = Receipt.PARTIAL
    dispatch = Dispatch.POSSIBLE
    if attempt.status == SendAttemptStatus.RESERVED.value and not rich_ambiguous:
        dispatch = Dispatch.RESERVED
    return classify_delivery(receipt, dispatch, Projection.UNOBSERVED)


def project_receipt(
    *,
    attempt: AttemptSnapshot,
    context: SendContextSnapshot,
    idempotent_replay: bool,
    rich_context: tuple[str, str] | None,
    media_receipts: Mapping[UUID, ReplyMedia],
) -> ReplySendResult:
    rich_ambiguous = (
        isinstance(context.formatting, RichPreview) or context.media is not None
    ) and attempt.status in {
        SendAttemptStatus.SENDING.value,
        SendAttemptStatus.RESERVED.value,
    }
    # SENT is the durable, route-validated full acknowledgement. A bare ID
    # on an UNKNOWN attempt may instead be evidence for reconciliation.
    media = media_receipts.get(context.media["package_id"]) if context.media else None
    media = _bound_media(attempt, context, media)
    delivery = _classify_bound(attempt, media, rich_ambiguous)
    return ReplySendResult(
        attempt_id=attempt.id,
        draft_id=attempt.draft_id,
        task_id=attempt.task_id,
        account_id=attempt.account_id,
        project_id=attempt.project_id,
        account_alias=context.account_alias,
        account_label=attempt.account_label,
        recipient_chat_id=attempt.target_chat_id,
        status=SendAttemptStatus.UNKNOWN.value if rich_ambiguous else attempt.status,
        sent=delivery.accepted,
        idempotent_replay=idempotent_replay,
        provider_message_id=attempt.provider_message_id,
        error_code=("media_receipt_pending" if context.media else "rich_receipt_pending")
        if rich_ambiguous
        else attempt.error_code,
        error_detail=("media_receipt_pending" if context.media else "rich_receipt_pending")
        if rich_ambiguous
        else attempt.error_detail,
        document_filename=context.document_filename,
        document_media_type=context.document_media_type,
        document_size_bytes=context.document_size_bytes,
        document_sha256=context.document_sha256,
        payload_sha256=context.media["package_sha256"]
        if context.media
        else (context.formatting.payload_sha256 if context.formatting else None),
        delivery_mode=context.media["mode"]
        if context.media
        else ("rich" if isinstance(context.formatting, RichPreview) else None),
        draft_revision=context.media["snapshot"]["scope"]["draft_revision"]
        if context.media is not None
        else (
            context.formatting.revision if isinstance(context.formatting, RichPreview) else None
        ),
        runtime_revision=rich_context[0] if rich_context else None,
        reservation_time=rich_context[1] if rich_context else None,
        media=(
            deepcopy(media)
            or empty_media_receipt(
                context.media, "unknown" if rich_ambiguous else attempt.status
            )
        )
        if context.media
        else None,
    )
