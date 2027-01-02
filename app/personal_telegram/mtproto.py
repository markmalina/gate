"""One MTProto execution path. Only transport, vault and installation policy vary."""

import hashlib
import hmac
from collections.abc import Callable
from dataclasses import dataclass
from time import time
from typing import Any

from pydantic import BaseModel

from app.personal_telegram.by_journal import ByStore
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.command_store import SqlCommandStore
from app.personal_telegram.dialog_catalog import (
    SAVED_LABEL,
    CatalogEntry,
    DialogQuery,
    make_dialog_card,
    read_dialog_catalog,
)
from app.personal_telegram.group_directory import (
    COMMON_GROUPS_TOOL,
    MEMBERS_TOOL,
    GroupLookup,
    read_group_directory,
)
from app.personal_telegram.mtproto_contract import (
    READS,
    Account,
    MediaPrepare,
    MediaResult,
    Saved,
)
from app.personal_telegram.mtproto_media import send_media
from app.personal_telegram.mtproto_parts import read_range
from app.personal_telegram.ru_channels import (
    ChannelPostsQuery,
    ChannelSummaryQuery,
    read_ru_channels,
)
from app.personal_telegram.ru_document_bridge import RuDocumentBridge
from app.personal_telegram.ru_document_journal import RuDocumentJournal
from app.personal_telegram.ru_group_attachment import (
    GroupAttachmentPart,
    GroupAttachmentQuery,
    read_group_attachment,
)
from app.personal_telegram.ru_history import (
    ChannelGrant,
    HistoryQuery,
    InboxQuery,
    OwnerAccount,
    read_dialog_history,
    read_ru_inbox,
)
from app.personal_telegram.ru_read_admission import RuReadAdmission
from app.personal_telegram.ru_text_bridge import RuTextBridge, WithTelegramText
from app.personal_telegram.ru_text_contract import (
    DocumentExecute,
    DocumentPrepare,
    DocumentResult,
    ForwardPrepare,
    TextExecute,
    TextPrepare,
    TextResult,
    VideoPrepare,
    VideoResult,
)
from app.personal_telegram.ru_text_journal import RuTextJournal
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.saved_messages_history import SavedGet, SavedList, read_saved_history
from app.personal_telegram.stories import run_story
from app.personal_telegram.story_contract import StoryCheck


@dataclass(frozen=True)
class Session:
    account: Account
    owner: int
    namespace: str
    refs: RxTokens
    key: Callable[[str], bytes]
    connect: WithTelegramText
    admission: RuReadAdmission
    hosts: tuple[str, ...]
    bot: int | None = None
    grant: ChannelGrant | None = None

    async def read(self, name: str, query: BaseModel, tg: TelegramRuText) -> dict[str, Any]:
        client, refs = tg.client, self.refs
        author: OwnerAccount = "by" if self.account == "BY" else "ru"
        if tg.owner_id != self.owner:
            raise CommandRuntimeError("mtproto_owner_mismatch")
        page: BaseModel
        if isinstance(query, Saved):
            page = make_dialog_card(self.owner, CatalogEntry(
                kind="saved", folder=None, label=SAVED_LABEL,
            ), refs, int(time()))
        elif isinstance(query, (SavedGet, SavedList)):
            page = await read_saved_history(
                client, None, owner_id=self.owner,
                key=hmac.digest(self.key("saved"), self.namespace.encode(), "sha256"), query=query,
                original_lookup=True,
            )
        elif isinstance(query, DialogQuery):
            page = await read_dialog_catalog(
                client, query, refs, owner_id=self.owner,
                by_id=tg.by_id if self.account == "RU" else None,
                bot_id=self.bot, group_peer_id=tg.group_id, include_channel_names=True,
            )
        elif isinstance(query, GroupLookup):
            page = await read_group_directory(
                client, MEMBERS_TOOL if name == "members" else COMMON_GROUPS_TOOL, query, refs,
                owner_id=self.owner, by_id=tg.by_id, group_peer_id=tg.group_id,
            )
            result = page.model_dump(mode="json")
            if self.account == "BY":
                for item in result["items"]:
                    if item.get("account") in {"RU", "BY"}:
                        item["account"] = "BY" if item["account"] == "RU" else "RU"
            return result
        elif isinstance(query, (ChannelPostsQuery, ChannelSummaryQuery)):
            page = await read_ru_channels(
                client, query, refs, owner_id=self.owner, by_id=tg.by_id, bot_id=self.bot,
                channel_grant=self.grant, owner_account=author,
            )
        elif isinstance(query, HistoryQuery):
            page = await read_dialog_history(
                client, query, refs, owner_id=self.owner, by_id=tg.by_id, bot_id=self.bot,
                group_peer_id=tg.group_id, owner_account=author,
            )
        elif isinstance(query, InboxQuery):
            page = await read_ru_inbox(
                client, query, refs, owner_id=self.owner, by_id=tg.by_id, bot_id=self.bot,
                group_peer_id=tg.group_id, owner_account=author, owner_view=True,
            )
        elif isinstance(query, (GroupAttachmentPart, GroupAttachmentQuery)):
            attachment = await read_group_attachment(
                client, read_range(query) if isinstance(query, GroupAttachmentPart) else query,
                refs, owner_id=self.owner, by_id=tg.by_id, bot_id=self.bot,
                group_peer_id=tg.group_id, owner_media=True,
            )
            if isinstance(query, GroupAttachmentPart):
                return attachment.model_dump(include={"data", "version", "size", "offset"})
            return attachment.model_dump(exclude_none=True)
        else:
            raise CommandRuntimeError("mtproto_query_invalid")
        return page.model_dump(mode="json", exclude={"account"})

    async def run(
        self, name: str, query: BaseModel, store: SqlCommandStore | ByStore | None,
    ) -> dict[str, Any]:
        if name in READS:
            return await self.admission.run(
                lambda: self.connect(lambda tg: self.read(name, query, tg))
            )
        if store is None or isinstance(store, ByStore) != (self.account == "BY"):
            raise CommandRuntimeError("mtproto_journal_mismatch")
        family = "text" if name == "forward_prepare" else name.split("_")[0]
        def namespace(route: str) -> str:
            return hashlib.sha256(
                f"mtproto:v1:{self.account}:{route}:{self.namespace}".encode()
            ).hexdigest()

        scope = namespace(family)
        tickets = RxTokens(self.key("approval"), self.owner, scope)
        random_key = self.key("random")
        if isinstance(query, (DocumentPrepare, DocumentExecute, DocumentResult,
                              VideoPrepare, VideoResult)):
            return await RuDocumentBridge(
                RuDocumentJournal(store, tickets, random_key, scope), self.refs, self.connect,
                rx_id=self.bot, file_hosts=self.hosts, video=family == "video",
            ).call(query)
        journal = RuTextJournal(store, tickets, random_key, scope)
        if isinstance(query, StoryCheck):
            return await run_story(query, self.owner, journal, self.connect,
                                   self.admission, self.hosts)
        # Expose only opaque references resolvable by this same account and client.
        journal.result_routes = {namespace(route): route + "_result"
                                 for route in ("text", "media", "document", "video")}
        if isinstance(query, (MediaPrepare, MediaResult)):
            return await send_media(query, journal, self.refs, self.connect, self.hosts, self.bot)
        if isinstance(query, (TextPrepare, ForwardPrepare, TextExecute, TextResult)):
            return await RuTextBridge(
                journal, self.refs, self.connect, rx_id=self.bot, preview_destination=True,
            ).call(query)
        raise CommandRuntimeError("mtproto_query_invalid")
