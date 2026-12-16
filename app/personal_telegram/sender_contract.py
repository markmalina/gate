"""Explicit source account selection for plain-text MTProto commands."""

from typing import Literal

from pydantic import Field, SecretStr, model_validator

from app.personal_telegram.rx_contract import RxInput

SENDER_PREPARE = "gate_personal_text_prepare"
SENDER_EXECUTE = "gate_personal_text_execute"
SENDER_RESULT = "gate_personal_text_result"
BY_SENDER_PATH = "/gate-m/personal/by-account-text"
BY_SENDER_ORIGIN = "https://gate-by-enrollment-staging.up.railway.app"
BY_SENDER_HEADER = "X-Gate-BY-Sender"
BY_SENDER_ENABLED = "GATE_BY_SENDER_ENABLED"
OWNER_SCOPE = "gate:personal:owner"
GATE_MCP_RESOURCE = "https://gate-production-bab1.up.railway.app/mcp"
OWNER_MAIN_RU = "owner_ru"
BY_USERNAME_PATTERN = r"@[A-Za-z][A-Za-z0-9_]{3,31}"
BY_RECIPIENT_PATTERN = rf"^(saved_messages|{OWNER_MAIN_RU}|{BY_USERNAME_PATTERN})$"


class SenderPrepare(RxInput):
    account: Literal["RU", "BY"]
    request_key: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,96}$")
    text: str = Field(min_length=1, max_length=4096, repr=False)
    peer_ref: str | None = Field(default=None, min_length=1, max_length=1600, repr=False)
    recipient: str | None = Field(
        default=None, pattern=BY_RECIPIENT_PATTERN,
    )

    @model_validator(mode="after")
    def exact_destination(self) -> "SenderPrepare":
        if self.account == "RU":
            valid = self.peer_ref is not None and self.recipient is None
        else:
            valid = self.recipient is not None and self.peer_ref is None
        if not valid:
            raise ValueError("Supply the destination for the selected account")
        if not self.text.strip() or len(self.text.encode("utf-16-le")) > 8192:
            raise ValueError("Supply text within the Telegram limit")
        return self


class SenderExecute(RxInput):
    account: Literal["RU", "BY"]
    approval: SecretStr = Field(min_length=64, max_length=1400)


class SenderResult(RxInput):
    account: Literal["RU", "BY"]
    operation_id: str = Field(pattern=r"^(ru|by)_text_[0-9a-f]{32}$")

    @model_validator(mode="after")
    def same_account(self) -> "SenderResult":
        if not self.operation_id.startswith(f"{self.account.lower()}_text_"):
            raise ValueError("The operation belongs to a different account")
        return self


SENDER_INPUTS: dict[str, type[RxInput]] = {
    SENDER_PREPARE: SenderPrepare,
    SENDER_EXECUTE: SenderExecute,
    SENDER_RESULT: SenderResult,
}
