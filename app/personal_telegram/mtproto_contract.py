"""One owner tool catalogue. No default account and no account-specific operations."""

from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

from app.personal_telegram.dialog_catalog import DialogQuery
from app.personal_telegram.group_directory import GroupLookup
from app.personal_telegram.ru_channels import ChannelPostsQuery, ChannelSummaryQuery
from app.personal_telegram.ru_group_attachment import GroupAttachmentPart, GroupAttachmentQuery
from app.personal_telegram.ru_history import HistoryQuery, InboxQuery
from app.personal_telegram.ru_text_contract import TEXT_INPUTS, TextResult
from app.personal_telegram.rx_contract import MediaSend, RxInput
from app.personal_telegram.saved_messages_history import SavedGet, SavedList
from app.personal_telegram.story_contract import STORIES

PATH = "/gate-m/personal/mtproto"
PREFIX = "gate_mtproto_"
Account = Literal["RU", "BY"]


def search_arguments(name: str, arguments: Any, version: str | None) -> Any:
    """Enable resumable windows only for a compatible common bridge."""
    if (
        version == "2" and name in {"dialogs", "messages", "inbox"}
        and isinstance(arguments, dict) and "continue_scan" not in arguments
        and not any(arguments.get(k) for k in ("cursor", "message_link", "message_ref"))
        and not (name == "dialogs" and arguments.get("peer_ref"))
    ):
        return {**arguments, "continue_scan": True}
    return arguments


class Saved(RxInput):
    """Select the user's own Saved Messages without scanning the catalog."""


class MediaPrepare(MediaSend):
    peer_ref: str = Field(min_length=1, max_length=1600)
    request_key: str = Field(pattern=r"^[A-Za-z0-9._:-]{1,96}$")

    @model_validator(mode="after")
    def media_kind(self) -> "MediaPrepare":
        if self.payload.kind == "button":
            allowed = {"kind", "text", "button_message_id", "button_row", "button_column"}
            if (not {"button_row", "button_column"} <= self.payload.model_fields_set
                    or not self.payload.text.strip() or len(self.payload.text) > 256
                    or self.payload.model_dump(exclude_defaults=True).keys() - allowed):
                raise ValueError("Choose one exact label and position")
        if self.payload.kind == "text":
            raise ValueError("Use a text command or the dedicated bot route")
        if self.payload.kind == "album":
            if self.payload.entities or self.payload.preview:
                raise ValueError("Use plain text for a separate message before an album")
            if self.payload.text and (
                not self.payload.text.strip() or self.payload.reply_to is not None
                or len(self.payload.text.encode("utf-16-le")) > 8192
            ):
                raise ValueError("Choose a standalone plain message without a reply")
        return self


class MediaExecute(MediaPrepare):
    approval: str = Field(min_length=64, max_length=1400)


class MediaResult(TextResult):
    pass


READS: dict[str, type[BaseModel]] = {
    "saved": Saved,
    "saved_list": SavedList,
    "saved_get": SavedGet,
    "dialogs": DialogQuery,
    "messages": HistoryQuery,
    "inbox": InboxQuery,
    "members": GroupLookup,
    "common_groups": GroupLookup,
    "channel_posts": ChannelPostsQuery,
    "channel_summary": ChannelSummaryQuery,
    "attachment": GroupAttachmentQuery,
    "attachment_part": GroupAttachmentPart,
}
WRITES: dict[str, type[BaseModel]] = {
    **{key.removeprefix("gate_personal_ru_"): model for key, model in TEXT_INPUTS.items()},
    "media_prepare": MediaPrepare,
    "media_execute": MediaExecute,
    "media_result": MediaResult,
}
INPUTS: dict[str, type[BaseModel]] = {**READS, **WRITES, **STORIES}
TOOLS = {("gate_" if key in STORIES else PREFIX) + key: key for key in INPUTS}
