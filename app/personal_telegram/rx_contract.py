"""Input contracts for the fixed owner RU dialog with RX."""

import re
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

RX = "@ErexoBot"
RX_BRIDGE_PATH = "/gate-m/personal/rx"
RX_HISTORY = "gate_personal_rx_history"
RX_OPEN = "gate_personal_rx_open_file"
RX_CHUNK = "gate_rx_media_view_chunk"
RX_PREPARE = "gate_personal_rx_prepare"
RX_EXECUTE = "gate_personal_rx_execute"
RX_RESULT = "gate_personal_rx_result"
MAX_UPLOAD = 18 * 1024 * 1024
MAX_MEDIA = 100 * 1024 * 1024
_WORK_FILE_HOST = re.compile(
    r"(?:[a-z0-9][a-z0-9-]*\.)+"
    r"(?:blob\.core\.windows\.net|oaiusercontent\.com|s3(?:\.[a-z0-9-]+)?\.amazonaws\.com)"
)


def valid_work_file_host(host: str) -> bool:
    return len(host) <= 253 and _WORK_FILE_HOST.fullmatch(host) is not None


MessageId = Annotated[int, Field(gt=0, lt=2**31)]
Kind = Literal[
    "text",
    "photo",
    "video",
    "video_note",
    "voice",
    "audio",
    "document",
    "animation",
    "sticker",
    "album",
    "location",
    "live_location",
    "live_photo",
    "venue",
    "contact",
    "poll",
    "quiz",
    "dice",
    "button",
]
FILE_KINDS = {
    "photo",
    "video",
    "video_note",
    "voice",
    "audio",
    "document",
    "animation",
    "sticker",
}


class RxInput(BaseModel):
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)


class WorkFile(RxInput):
    download_url: str = Field(min_length=12, max_length=4096, repr=False)
    file_id: str = Field(pattern=r"^file[_-][A-Za-z0-9_-]{3,240}$")
    mime_type: str | None = Field(default=None, max_length=128)
    file_name: str | None = Field(default=None, max_length=180)


class RxHistory(RxInput):
    message_id: MessageId | None = None
    after_id: MessageId | None = None
    cursor: str | None = Field(default=None, max_length=1400)
    search: str | None = Field(default=None, min_length=1, max_length=200)
    edited_after: int | None = Field(default=None, gt=0)
    limit: int = Field(default=5, ge=1, le=10)

    @model_validator(mode="after")
    def validate_selection(self) -> "RxHistory":
        if self.message_id is not None and (
            self.after_id is not None or self.cursor is not None or self.search is not None
        ):
            raise ValueError("Choose an exact ID or a page")
        if self.edited_after is not None and self.message_id is None:
            raise ValueError("Edit check requires a message ID")
        return self


class RxOpen(RxInput):
    message_id: MessageId
    attachment_ref: str = Field(max_length=1400)
    offset: int = Field(default=0, ge=0, le=MAX_MEDIA)


class FormatEntity(RxInput):
    type: Literal["bold", "italic", "code", "pre", "blockquote", "spoiler", "text_link"]
    offset: int = Field(ge=0, le=4096)
    length: int = Field(gt=0, le=4096)
    url: str | None = Field(default=None, max_length=1000)
    language: str | None = Field(default=None, pattern=r"^[\w+.-]{0,40}$")


class RxItem(RxInput):
    kind: Literal["photo", "video", "audio", "document"]
    caption: str = Field(default="", max_length=1024)
    duration: int = Field(default=0, ge=0, le=86400)
    width: int = Field(default=0, ge=0, le=16384, exclude_if=lambda value: value == 0)
    height: int = Field(default=0, ge=0, le=16384, exclude_if=lambda value: value == 0)


class RxPayload(RxInput):
    kind: Kind
    text: str = Field(default="", max_length=4096)
    entities: list[FormatEntity] = Field(default_factory=list, max_length=50)
    preview: bool = False
    reply_to: MessageId | None = None
    duration: int = Field(default=0, ge=0, le=86400)
    width: int = Field(default=0, ge=0, le=16384)
    height: int = Field(default=0, ge=0, le=16384)
    items: list[RxItem] = Field(default_factory=list, max_length=10)
    latitude: float | None = Field(default=None, ge=-90, le=90)
    longitude: float | None = Field(default=None, ge=-180, le=180)
    title: str = Field(default="", max_length=128)
    address: str = Field(default="", max_length=256)
    phone: str = Field(default="", max_length=25)
    first_name: str = Field(default="", max_length=128)
    last_name: str = Field(default="", max_length=128)
    options: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(
        default_factory=list, max_length=12
    )
    correct_option: int | None = Field(default=None, ge=0, le=11)
    live_period: int = Field(default=60, ge=60, le=86400)
    emoji: Literal["🎲", "🎯", "🏀", "⚽", "🎳", "🎰"] = "🎲"
    button_message_id: MessageId | None = None
    button_row: int = Field(default=0, ge=0, le=20)
    button_column: int = Field(default=0, ge=0, le=20)

    @model_validator(mode="after")
    def validate_content(self) -> "RxPayload":
        if self.kind == "text" and not self.text.strip():
            raise ValueError("Text is required")
        if (
            self.kind in {"photo", "video", "voice", "audio", "document", "animation"}
            and len(self.text) > 1024
        ):
            raise ValueError("The caption exceeds 1024 characters")
        if self.kind in {"video_note", "sticker"} and (self.text or self.entities):
            raise ValueError("This format has no caption")
        if self.kind in {"location", "live_location", "venue"} and (
            self.latitude is None or self.longitude is None
        ):
            raise ValueError("Latitude and longitude are required")
        if self.kind == "venue" and not (self.title and self.address):
            raise ValueError("Title and address are required")
        if self.kind == "contact" and not (self.first_name and self.phone):
            raise ValueError("Name and phone are required")
        if self.kind in {"poll", "quiz"} and (
            not 1 <= len(self.text) <= 300
            or len(self.options) < 2
            or (
                self.kind == "quiz"
                and (self.correct_option is None or self.correct_option >= len(self.options))
            )
        ):
            raise ValueError("Poll question, options and quiz answer are required")
        if self.kind == "button" and self.button_message_id is None:
            raise ValueError("Choose the source message and button")
        if self.kind == "album":
            types = {part.kind for part in self.items}
            if len(self.items) < 2 or not (
                types <= {"photo", "video"} or types in ({"audio"}, {"document"})
            ):
                raise ValueError("Use 2–10 photos/videos or an album of one type")
        utf16 = self.text.encode("utf-16-le")
        for entity in self.entities:
            first = entity.offset * 2
            last = first + entity.length * 2
            if last > len(utf16):
                raise ValueError("Entity outside the UTF-16 text")
            utf16[:first].decode("utf-16-le")
            utf16[first:last].decode("utf-16-le")
            if entity.type == "text_link" and not (
                entity.url and entity.url.startswith(("https://", "http://"))
            ):
                raise ValueError("An HTTP(S) link is required")
        return self


class MediaSend(RxInput):
    payload: RxPayload
    files: list[WorkFile] = Field(default_factory=list, max_length=10)

    @model_validator(mode="after")
    def validate_files(self) -> "MediaSend":
        kind = self.payload.kind
        needed = {"album": len(self.payload.items), "live_photo": 2}.get(
            kind,
            int(kind in FILE_KINDS),
        )
        if len(self.files) != needed:
            raise ValueError("This operation does not match the supplied files or direction")
        return self


class RxSend(MediaSend):
    direction: Literal["ru_to_rx", "rx_to_ru"]

    @model_validator(mode="after")
    def validate_direction(self) -> "RxSend":
        if self.payload.kind == "button" and self.direction != "ru_to_rx":
            raise ValueError("This operation does not match the supplied files or direction")
        return self


class RxExecute(RxSend):
    approval: str = Field(min_length=64, max_length=1400)


class RxResult(RxInput):
    operation_id: str = Field(pattern=r"^rx_[a-f0-9]{32}$")


RX_INPUTS: dict[str, type[RxInput]] = {
    RX_HISTORY: RxHistory,
    RX_OPEN: RxOpen,
    RX_CHUNK: RxOpen,
    RX_PREPARE: RxSend,
    RX_EXECUTE: RxExecute,
    RX_RESULT: RxResult,
}
