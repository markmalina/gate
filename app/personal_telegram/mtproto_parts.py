"""Optional larger MTProto reads. An ordinary reference keeps its 128 KiB contract."""

import base64
from hashlib import sha256
from typing import Any

from pydantic import Field

from app.personal_telegram.ru_group_attachment import (
    ATTACHMENT_PART_BYTES,
    GroupAttachment,
    GroupAttachmentPart,
    GroupAttachmentPartData,
    GroupAttachmentRead,
)
from app.personal_telegram.saved_messages_history import MEDIA_BLOCK

# Framing selects a response size only. The worker must still authenticate the
# entire original token and check the exact message, version and protection.
_RANGES = {"range8_": MEDIA_BLOCK, "range4_": 4 * ATTACHMENT_PART_BYTES}


class WorkPart(GroupAttachmentPartData):
    data: str = Field(min_length=4, max_length=4 * ((MEDIA_BLOCK + 2) // 3))


def describe_ranges(meta: GroupAttachment) -> dict[str, Any]:
    result = meta.model_dump(mode="json")
    result["ranges"] = [
        {"bytes": length, "attachment_ref": prefix + meta.attachment_ref}
        for prefix, length in _RANGES.items()
        if len(meta.attachment_ref) + len(prefix) <= 3200 and meta.size > ATTACHMENT_PART_BYTES
    ]
    return result


def read_range(query: GroupAttachmentPart) -> GroupAttachmentRead:
    token = query.attachment_ref
    length = ATTACHMENT_PART_BYTES
    for prefix, maximum in _RANGES.items():
        if token.startswith(prefix):
            token = token.removeprefix(prefix)
            length = maximum
            break
    return GroupAttachmentRead(attachment_ref=token, offset=query.offset, length=length)


def validated_part(query: GroupAttachmentPart, part: WorkPart) -> dict[str, Any]:
    """Fail closed on a malformed, shifted or short response, including the final part."""
    request = read_range(query)
    chunk = base64.b64decode(part.data, validate=True)
    end = part.offset + len(chunk)
    if part.offset != query.offset or end != min(part.size, query.offset + request.length):
        raise ValueError("Invalid MTProto attachment range")
    return {
        **part.model_dump(mode="json"),
        "sha256": sha256(chunk).hexdigest(),
        "length": len(chunk),
        "next_offset": end if end < part.size else None,
        "eof": end == part.size,
    }
