"""Attachment commands for the enrolled BY and group dialogs."""

from typing import Annotated

from pydantic import Field, field_validator, model_validator

from app.personal_telegram.rx_contract import FILE_KINDS, MediaSend, MessageId, RxInput, RxOpen

OWNER_MEDIA_PATH = "/gate-m/personal/media"
OWNER_MEDIA_PREPARE = "gate_personal_owner_media_prepare"
OWNER_MEDIA_EXECUTE = "gate_personal_owner_media_execute"
OWNER_MEDIA_RESULT = "gate_personal_owner_media_result"
OWNER_MEDIA_FIND = "gate_personal_owner_media_find"
OWNER_MEDIA_OPEN = "gate_personal_owner_media_open"
OWNER_MEDIA_CHUNK = "gate_owner_media_view_chunk"
OwnerPeerId = Annotated[int, Field(strict=True, gt=-(2**63), lt=2**63)]


class OwnerMediaTarget(RxInput):
    peer_id: OwnerPeerId

    @field_validator("peer_id")
    @classmethod
    def exact_peer(cls, value: int) -> int:
        if not value:
            raise ValueError("Choose a nonzero Telegram peer ID")
        return value


class OwnerMediaSend(MediaSend, OwnerMediaTarget):
    @model_validator(mode="after")
    def media_only(self) -> "OwnerMediaSend":
        if self.payload.kind not in FILE_KINDS | {"album", "live_photo"}:
            raise ValueError("Choose a supported Work attachment or album")
        return self


class OwnerMediaExecute(OwnerMediaSend):
    # The encrypted approval can contain the displayed metadata of ten attachments.
    approval: str = Field(min_length=64, max_length=22000)


class OwnerMediaFind(OwnerMediaTarget):
    message_id: MessageId


class OwnerMediaOpen(RxOpen, OwnerMediaTarget):
    pass


class OwnerMediaResult(OwnerMediaTarget):
    operation_id: str = Field(pattern=r"^media_[0-9a-f]{32}$")


OWNER_MEDIA_INPUTS: dict[str, type[OwnerMediaTarget]] = {
    OWNER_MEDIA_PREPARE: OwnerMediaSend,
    OWNER_MEDIA_EXECUTE: OwnerMediaExecute,
    OWNER_MEDIA_RESULT: OwnerMediaResult,
    OWNER_MEDIA_FIND: OwnerMediaFind,
    OWNER_MEDIA_OPEN: OwnerMediaOpen,
    OWNER_MEDIA_CHUNK: OwnerMediaOpen,
}
