"""Owner-only inputs for the pinned Telegram group."""

from typing import Annotated

from pydantic import Field, model_validator

from app.personal_telegram.by_contract import ByExecute, ByRead, ByResult, BySend, ByTarget

GROUP_BRIDGE_PATH = "/gate-m/personal/group"
GROUP_PREPARE = "gate_personal_group_prepare"
GROUP_EXECUTE = "gate_personal_group_execute"
GROUP_READ = "gate_personal_group_read"
GROUP_RESULT = "gate_personal_group_result"
GROUP_DIRECTION = "ru_to_group"
GroupId = Annotated[int, Field(strict=True, gt=-(2**63), lt=0)]


class GroupSend(BySend):
    peer_id: GroupId


class GroupExecute(ByExecute):
    peer_id: GroupId


class GroupRead(ByRead):
    peer_id: GroupId

    @model_validator(mode="after")
    def one_anchor(self) -> "GroupRead":
        if self.message_id is not None and self.after_id is not None:
            raise ValueError("Choose either message_id or after_id")
        return self


class GroupResult(ByResult):
    peer_id: GroupId
    operation_id: str = Field(pattern=r"^group_[0-9a-f]{32}$")


GROUP_INPUTS: dict[str, type[ByTarget]] = {
    GROUP_PREPARE: GroupSend,
    GROUP_EXECUTE: GroupExecute,
    GROUP_READ: GroupRead,
    GROUP_RESULT: GroupResult,
}
