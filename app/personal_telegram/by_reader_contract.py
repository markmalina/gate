"""Owner-only reads from the separate Telegram BY session."""

from typing import Literal

from pydantic import AwareDatetime, Field, model_validator

from app.personal_telegram.dialog_catalog import DialogPage, DialogQuery
from app.personal_telegram.ru_history import (
    Author,
    Direction,
    HistoryPage,
    HistoryQuery,
    MessageKind,
)
from app.personal_telegram.rx_contract import RxInput

BY_DIALOGS = "gate_personal_by_dialogs"
BY_MESSAGES = "gate_personal_by_messages"


class ByDialogsQuery(DialogQuery):
    owner_view: Literal[True] = True


class ByMessagesQuery(RxInput):
    peer_ref: str | None = Field(default=None, min_length=1, max_length=1600)
    message_ref: str | None = Field(default=None, min_length=1, max_length=3200)
    cursor: str | None = Field(default=None, min_length=1, max_length=18000)
    from_at: AwareDatetime | None = Field(default=None, alias="from")
    until: AwareDatetime | None = None
    text: str | None = Field(default=None, min_length=1, max_length=160)
    author: Author | None = None
    direction: Direction | None = None
    kind: MessageKind | None = None
    order: Literal["newest_first", "oldest_first"] = "newest_first"
    count: int = Field(default=100, ge=1, le=200)
    page_size: int = Field(default=10, ge=1, le=20)

    def history_query(self) -> HistoryQuery:
        fields = self.model_dump(by_alias=True, exclude_unset=True)
        if self.cursor is None:
            fields["owner_view"] = True
        return HistoryQuery.model_validate(fields)

    @model_validator(mode="after")
    def validate_history_query(self) -> "ByMessagesQuery":
        self.history_query()
        return self


class ByDialogPage(DialogPage):
    account: Literal["BY"]


class ByHistoryPage(HistoryPage):
    account: Literal["BY"]


BY_READER_INPUTS: dict[str, type[ByDialogsQuery] | type[ByMessagesQuery]] = {
    BY_DIALOGS: ByDialogsQuery,
    BY_MESSAGES: ByMessagesQuery,
}
BY_READER_OUTPUTS: dict[str, type[ByDialogPage] | type[ByHistoryPage]] = {
    BY_DIALOGS: ByDialogPage,
    BY_MESSAGES: ByHistoryPage,
}
