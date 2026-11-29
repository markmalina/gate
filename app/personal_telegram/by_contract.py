"""Owner-only inputs for the configured Telegram BY dialog."""

from typing import Annotated

from pydantic import Field, model_validator

from app.personal_telegram.rx_contract import FormatEntity, MessageId, RxInput, RxPayload

BY_BRIDGE_PATH = "/gate-m/personal/by"
BY_PREPARE = "gate_personal_by_prepare"
BY_EXECUTE = "gate_personal_by_execute"
BY_READ = "gate_personal_by_read"
BY_RESULT = "gate_personal_by_result"
DIRECTION = "ru_to_by"
UserId = Annotated[int, Field(strict=True, gt=0, lt=2**63)]


class ByTarget(RxInput):
    peer_id: UserId


class BySend(ByTarget):
    text: str = Field(min_length=1, max_length=4096)
    entities: list[FormatEntity] = Field(default_factory=list, max_length=50)
    link_preview: bool = False
    reply_to: MessageId | None = None

    def payload(self) -> RxPayload:
        return RxPayload(
            kind="text", text=self.text, entities=self.entities,
            preview=self.link_preview, reply_to=self.reply_to,
        )

    @model_validator(mode="after")
    def validate_payload(self) -> "BySend":
        self.payload()
        return self

class ByExecute(BySend):
    approval: str = Field(min_length=64, max_length=1400)


class ByRead(ByTarget):
    message_id: MessageId | None = None
    after_id: MessageId | None = None
    limit: int = Field(default=5, ge=1, le=10)

    @model_validator(mode="after")
    def one_anchor(self) -> "ByRead":
        if (self.message_id is None) == (self.after_id is None):
            raise ValueError("Choose exactly one of message_id and after_id")
        return self


class ByResult(ByTarget):
    operation_id: str = Field(pattern=r"^by_[0-9a-f]{32}$")


BY_INPUTS: dict[str, type[ByTarget]] = {
    BY_PREPARE: BySend,
    BY_EXECUTE: ByExecute,
    BY_READ: ByRead,
    BY_RESULT: ByResult,
}
