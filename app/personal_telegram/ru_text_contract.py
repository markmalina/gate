"""Owner commands for sending through an exact RU Telegram dialog."""

from typing import Annotated

from pydantic import Field, PrivateAttr, model_validator

from app.core.owner_trial_command import owner_approval
from app.personal_telegram.ru_formatting import Entities, RichBlock, TextEntity, TextFormat, render
from app.personal_telegram.rx_contract import RxInput, WorkFile

TEXT_PATH = "/gate-m/personal/ru-text"
TEXT_PREPARE = "gate_personal_ru_text_prepare"
TEXT_EXECUTE = "gate_personal_ru_text_execute"
TEXT_RESULT = "gate_personal_ru_text_result"
FORWARD_PREPARE = "gate_personal_ru_forward_prepare"
DOCUMENT_PREPARE = "gate_personal_ru_document_prepare"
DOCUMENT_EXECUTE = "gate_personal_ru_document_execute"
DOCUMENT_RESULT = "gate_personal_ru_document_result"
VIDEO_PREPARE = "gate_personal_ru_video_prepare"
VIDEO_EXECUTE = "gate_personal_ru_video_execute"
VIDEO_RESULT = "gate_personal_ru_video_result"
VIDEO_EXECUTE_TIMEOUT = 44
VIDEO_SESSION_TIMEOUT = 24


class TextPrepare(RxInput):
    request_key: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,96}$")
    peer_ref: str = Field(min_length=1, max_length=1600)
    text_format: TextFormat = "plain"
    text: str | None = Field(default=None, min_length=1, max_length=65536)
    entities: list[TextEntity] | None = Field(default=None, min_length=1, max_length=100)
    rich_text: list[RichBlock] | None = Field(default=None, min_length=1, max_length=100)
    require_owner_pair: bool = Field(default=False, strict=True)
    _rendered: tuple[str, Entities] = PrivateAttr()
    reply_to: str | None = Field(default=None, min_length=1, max_length=3200)
    topic_ref: str | None = Field(default=None, min_length=1, max_length=3200)

    @model_validator(mode="after")
    def one_anchor(self) -> "TextPrepare":
        if self.reply_to is not None and self.topic_ref is not None:
            raise ValueError("The reply supplies its own topic")
        self._rendered = render(self.text_format, self.text, self.entities, self.rich_text)
        if owner_approval(self._rendered[0].strip()):
            raise ValueError("Owner confirmation requires a private message from the owner")
        return self

    @property
    def rendered(self) -> tuple[str, Entities]:
        return self._rendered


class ForwardPrepare(RxInput):
    request_key: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,96}$")
    peer_ref: str = Field(min_length=1, max_length=1600)
    message_refs: list[Annotated[str, Field(min_length=1, max_length=3200)]] = Field(
        min_length=1, max_length=10,
    )


class TextExecute(RxInput):
    approval: str = Field(min_length=64, max_length=1400)


class TextResult(RxInput):
    operation_id: str = Field(pattern=r"^ru_text_[0-9a-f]{32}$")
    reconcile: bool = False


class DocumentPrepare(RxInput):
    request_key: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,96}$")
    peer_ref: str = Field(min_length=1, max_length=1600)
    files: list[WorkFile] = Field(min_length=1, max_length=10)
    captions: list[Annotated[str, Field(max_length=1024)]] | None = Field(
        default=None, max_length=10,
    )

    @model_validator(mode="after")
    def validate_captions(self) -> "DocumentPrepare":
        if self.captions is not None and (
            len(self.captions) != len(self.files)
            or any(len(caption.encode("utf-16-le")) > 2048 for caption in self.captions)
        ):
            raise ValueError("Supply one valid caption per file, using an empty string as needed")
        return self


class DocumentExecute(TextExecute):
    files: list[WorkFile] = Field(min_length=1, max_length=10)


class DocumentResult(TextResult):
    reconcile: bool = True
    check_bot_replies: bool = False
    reply_cursor: str | None = Field(default=None, min_length=1, max_length=1400)


class VideoPrepare(RxInput):
    request_key: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,96}$")
    peer_ref: str = Field(min_length=1, max_length=1600)
    files: list[WorkFile] = Field(min_length=1, max_length=1)
    caption: str = Field(default="", max_length=1024)

    @model_validator(mode="after")
    def validate_caption(self) -> "VideoPrepare":
        if len(self.caption.encode("utf-16-le")) > 2048:
            raise ValueError("Caption exceeds the Telegram length limit")
        return self


class VideoExecute(DocumentExecute):
    files: list[WorkFile] = Field(min_length=1, max_length=1)


class VideoResult(TextResult):
    reconcile: bool = True


VIDEO_INPUTS: dict[str, type[RxInput]] = {
    VIDEO_PREPARE: VideoPrepare,
    VIDEO_EXECUTE: VideoExecute,
    VIDEO_RESULT: VideoResult,
}


TEXT_INPUTS: dict[str, type[RxInput]] = {
    TEXT_PREPARE: TextPrepare,
    FORWARD_PREPARE: ForwardPrepare,
    TEXT_EXECUTE: TextExecute,
    TEXT_RESULT: TextResult,
    DOCUMENT_PREPARE: DocumentPrepare,
    DOCUMENT_EXECUTE: DocumentExecute,
    DOCUMENT_RESULT: DocumentResult,
    **VIDEO_INPUTS,
}
