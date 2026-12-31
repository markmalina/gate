"""One long-lived RU connection with an optional single-operation dispatcher."""

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Protocol

from app.application.personal_telegram_transport import ProviderOutcome, ProviderSendReceipt
from app.personal_telegram import mtproto_large
from app.personal_telegram.by_telegram import TelegramBy
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import LeaseToken, SqlCommandStore
from app.personal_telegram.dialog_catalog import DialogPage, DialogQuery, read_dialog_catalog
from app.personal_telegram.group_directory import (
    GroupDirectoryPage,
    GroupLookup,
    read_group_directory,
)
from app.personal_telegram.group_telegram import TelegramOwnerGroup
from app.personal_telegram.local_runtime import _confirmed_message_id
from app.personal_telegram.ru_channels import ChannelPage, ChannelQuery, read_ru_channels
from app.personal_telegram.ru_group_attachment import (
    GroupAttachmentQuery,
    GroupAttachmentRead,
    GroupAttachmentReadback,
    read_group_attachment,
)
from app.personal_telegram.ru_history import (
    ChannelGrant,
    HistoryPage,
    HistoryQuery,
    HistoryTarget,
    InboxPage,
    InboxQuery,
    ResolvedHistory,
    _resolve_subscription,
    read_ru_history,
    read_ru_inbox,
    resolve_history_target,
)
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.rx_telegram import Decode, Encode, TelegramRx
from app.personal_telegram.saved_messages_dispatch import SavedMessagesDispatcher
from app.personal_telegram.saved_messages_history import (
    SavedHistoryOutput,
    SavedHistoryQuery,
    media_chunk_size,
    read_saved_history,
)
from app.personal_telegram.saved_messages_read import SavedRead, SavedReadResult, SavedSearch
from app.personal_telegram.saved_messages_read import read_saved_messages as query_saved_messages
from app.personal_telegram.session_persistence import SessionCipher, open_encrypted_session


class RuntimeClient(Protocol):
    async def connect(self) -> None: ...
    async def is_user_authorized(self) -> bool: ...
    async def owner_id(self) -> int: ...
    async def send_saved_message(self, text: str, random_id: int) -> ProviderSendReceipt: ...
    async def verify_saved_message(
        self, message_id: int, *, owner_id: int, text: str
    ) -> datetime: ...
    async def read_saved(
        self, query: SavedSearch | SavedRead, *, owner_id: int
    ) -> SavedReadResult: ...
    async def read_history(
        self, query: SavedHistoryQuery, *, owner_id: int, key: bytes
    ) -> SavedHistoryOutput: ...
    async def disconnect(self) -> None: ...
    def is_connected(self) -> bool: ...


@dataclass(frozen=True, slots=True, repr=False)
class TelegramApplication:
    api_id: int
    api_hash: str

    def validate(self) -> None:
        if (
            type(self.api_id) is not int
            or self.api_id <= 0
            or not re.fullmatch(r"[0-9a-fA-F]{32}", self.api_hash)
        ):
            raise CommandRuntimeError("telegram_application_unavailable")


class TelethonRuntimeClient:
    """Private client port for owner verification and dispatch to its own Saved Messages."""

    def __init__(
        self, session: Any, application: TelegramApplication, *, receive_updates: bool = False,
    ) -> None:
        application.validate()
        from telethon import TelegramClient  # type: ignore[import-untyped]

        self._client = TelegramClient(
            session,
            application.api_id,
            application.api_hash,
            receive_updates=receive_updates,
            sequential_updates=receive_updates,
            catch_up=receive_updates,
            auto_reconnect=False,
            request_retries=0,
            connection_retries=1,
            flood_sleep_threshold=0,
            timeout=5,
        )

    async def connect(self) -> None:
        await self._client.connect()

    def listen(self, handler: Callable[[Any], Awaitable[None]]) -> None:
        from telethon.events import NewMessage  # type: ignore[import-untyped]

        async def on_message(event: Any) -> None:
            await handler(event.message)

        self._client.add_event_handler(on_message, NewMessage(incoming=True))

    def bind_update_state(
        self, positions: list[tuple[int, Any]], channels: dict[int, int],
        save: Callable[[int, Any], Awaitable[None]],
    ) -> None:
        self._client.session.bind_update_state(positions, channels, save)

    async def resolve_event_target(
        self, target: HistoryTarget, *, owner_id: int, by_id: int | None, bot_id: int | None,
        grant: ChannelGrant | None, group_peer_id: int | None,
    ) -> ResolvedHistory:
        if target.entry.kind == "channel":
            return await _resolve_subscription(self._client, target, owner_id, by_id, bot_id, grant)
        return await resolve_history_target(
            self._client, target, owner_id, by_id, bot_id, group_peer_id=group_peer_id,
        )

    async def event_history(
        self, dialog: ResolvedHistory, *, after: int, limit: int, latest: bool = False,
    ) -> list[Any]:
        return [message async for message in self._client.iter_messages(
            dialog.peer, min_id=after, limit=limit, reverse=not latest,
        )]

    async def is_user_authorized(self) -> bool:
        return bool(await self._client.is_user_authorized())

    async def owner_id(self) -> int:
        owner = await self._client.get_me()
        if owner is None or not isinstance(owner.id, int):
            raise CommandRuntimeError("telegram_owner_unavailable")
        return int(owner.id)

    async def send_saved_message(self, text: str, random_id: int) -> ProviderSendReceipt:
        from telethon import functions, types

        request = functions.messages.SendMessageRequest(
            peer=types.InputPeerSelf(),
            message=text,
            random_id=random_id,
            no_webpage=True,
        )
        response = await self._client(request)
        message_id = _confirmed_message_id(response, random_id)
        if message_id is None:
            return ProviderSendReceipt(ProviderOutcome.UNKNOWN, None, None)
        return ProviderSendReceipt(ProviderOutcome.SENT, f"telegram_{message_id}", True)

    async def verify_saved_message(self, message_id: int, *, owner_id: int, text: str) -> datetime:
        from telethon import functions, types

        if not 0 < message_id < 2**31:
            raise CommandRuntimeError("saved_message_id_invalid")
        response = await self._client(
            functions.messages.GetMessagesRequest(id=[types.InputMessageID(message_id)])
        )
        messages = getattr(response, "messages", None)
        if not isinstance(messages, list) or len(messages) != 1:
            raise CommandRuntimeError("saved_message_readback_unavailable")
        message = messages[0]
        if not isinstance(message, types.Message):
            raise CommandRuntimeError("saved_message_readback_mismatch")
        message_date = message.date
        saved_peer = message.saved_peer_id
        sender = message.from_id
        own_saved_dialog = isinstance(saved_peer, types.PeerUser) and saved_peer.user_id == owner_id
        own_sender = sender is None or (
            isinstance(sender, types.PeerUser) and sender.user_id == owner_id
        )
        if (
            message.id != message_id
            or not isinstance(message.peer_id, types.PeerUser)
            or message.peer_id.user_id != owner_id
            or not (own_saved_dialog or (saved_peer is None and message.out is True))
            or not own_sender
            or message.fwd_from is not None
            or message.message != text
            or not isinstance(message_date, datetime)
            or message_date.utcoffset() is None
        ):
            raise CommandRuntimeError("saved_message_readback_mismatch")
        return message_date

    async def read_saved(
        self, query: SavedSearch | SavedRead, *, owner_id: int
    ) -> SavedReadResult:
        return await query_saved_messages(self._client, owner_id=owner_id, query=query)

    async def read_history(
        self, query: SavedHistoryQuery, *, owner_id: int, key: bytes
    ) -> SavedHistoryOutput:
        return await read_saved_history(
            self._client, self._download_saved_media, owner_id=owner_id, key=key, query=query
        )

    async def read_dialogs(
        self, query: DialogQuery, tokens: RxTokens, *, owner_id: int,
        by_id: int | None, bot_id: int | None, group_peer_id: int | None,
    ) -> DialogPage:
        return await read_dialog_catalog(
            self._client, query, tokens, owner_id=owner_id, by_id=by_id, bot_id=bot_id,
            group_peer_id=group_peer_id,
        )

    async def read_group_directory(
        self, tool: str, query: GroupLookup, tokens: RxTokens, *, owner_id: int,
        by_id: int | None, group_peer_id: int | None,
    ) -> GroupDirectoryPage:
        return await read_group_directory(
            self._client, tool, query, tokens, owner_id=owner_id, by_id=by_id,
            group_peer_id=group_peer_id,
        )

    async def read_ru_channels(
        self, query: ChannelQuery, tokens: RxTokens, *, owner_id: int,
        by_id: int | None, bot_id: int | None, channel_grant: ChannelGrant | None,
    ) -> ChannelPage:
        return await read_ru_channels(
            self._client, query, tokens, owner_id=owner_id, by_id=by_id, bot_id=bot_id,
            channel_grant=channel_grant,
        )

    async def read_ru_history(
        self, query: HistoryQuery | InboxQuery, tokens: RxTokens, *, owner_id: int,
        by_id: int | None, bot_id: int | None, group_peer_id: int | None,
    ) -> HistoryPage | InboxPage:
        if isinstance(query, InboxQuery):
            return await read_ru_inbox(
                self._client, query, tokens, owner_id=owner_id, by_id=by_id, bot_id=bot_id,
                group_peer_id=group_peer_id,
            )
        return await read_ru_history(
            self._client, query, tokens, owner_id=owner_id, by_id=by_id, bot_id=bot_id,
            group_peer_id=group_peer_id,
        )

    async def group_attachment(
        self, query: GroupAttachmentQuery | GroupAttachmentRead, tokens: RxTokens, *,
        owner_id: int, by_id: int | None, bot_id: int | None, group_peer_id: int | None,
    ) -> GroupAttachmentReadback:
        return await read_group_attachment(
            self._client, query, tokens, owner_id=owner_id, by_id=by_id,
            bot_id=bot_id, group_peer_id=group_peer_id,
        )

    @asynccontextmanager
    async def _download_saved_media(
        self, document: Any, offset: int, length: int
    ) -> AsyncIterator[AsyncIterator[bytes]]:
        chunk_size = media_chunk_size()
        chunks = self._client.iter_download(
            document,
            offset=offset,
            request_size=chunk_size,
            limit=(length + chunk_size - 1) // chunk_size,
        )
        try:
            yield chunks
        finally:
            await chunks.close()

    def ru_text(self, *, owner_id: int, by_id: int | None, group_id: int | None) -> TelegramRuText:
        return TelegramRuText(self._client, owner_id=owner_id, by_id=by_id, group_id=group_id)

    def rx(self, *, owner_id: int, bot_id: int, encode: Encode, decode: Decode) -> TelegramRx:
        return TelegramRx(self._client, owner_id, bot_id, encode, decode)

    def by(self, *, owner_id: int, peer_id: int, username: str) -> TelegramBy:
        return TelegramBy(self._client, owner_id, peer_id, username)

    def owner_group(self, *, owner_id: int, peer_id: int, by_id: int) -> TelegramOwnerGroup:
        return TelegramOwnerGroup(self._client, owner_id, peer_id, by_id)

    async def disconnect(self) -> None:
        await self._client.disconnect()

    def is_connected(self) -> bool:
        return bool(self._client.is_connected())


@dataclass(frozen=True, slots=True)
class WorkerExit:
    state: str
    code: str | None = None


class RuCloudWorker:
    def __init__(
        self,
        *,
        store: SqlCommandStore,
        cipher: SessionCipher,
        expected_provider_user_id: int,
        client_factory: Callable[[Any], RuntimeClient],
        enabled: bool = False,
        saved_messages: SavedMessagesDispatcher | None = None,
        lease_ttl: timedelta = timedelta(seconds=30),
        heartbeat_seconds: float = 5,
        startup_timeout: float = 10,
        disconnect_timeout: float = 10,
        clock: Callable[[], datetime] = utc_now,
        on_demand_lock: asyncio.Lock | None = None,
    ) -> None:
        store.scope.validate()
        if (
            type(expected_provider_user_id) is not int
            or expected_provider_user_id <= 0
            or not 5 <= lease_ttl.total_seconds() <= 300
            or not 0 < heartbeat_seconds <= lease_ttl.total_seconds() / 3
            or not 0 < startup_timeout < lease_ttl.total_seconds() / 2
            or disconnect_timeout <= 0
        ):
            raise CommandRuntimeError("worker_configuration_invalid")
        self.store = store
        self.cipher = cipher
        self.expected_owner = expected_provider_user_id
        self.client_factory = client_factory
        self.enabled = enabled
        self.saved_messages = saved_messages
        self.ttl = lease_ttl
        self.heartbeat = heartbeat_seconds
        self.startup_timeout = startup_timeout
        self.disconnect_timeout = disconnect_timeout
        self.clock = clock
        self._on_demand_lock = on_demand_lock if on_demand_lock is not None else asyncio.Lock()
        self._shared: tuple[RuntimeClient, LeaseToken] | None = None
        self._shared_lock = asyncio.Lock()
        self.shared_mode = False
        self._read_connect_timeout: float | None = None

    def interactive_reader(self) -> RuCloudWorker:
        """Only for the 25s/44s read bridges. Keep the same session owner and lock."""
        from copy import copy

        if (
            self.shared_mode or self.startup_timeout != 7 or self.disconnect_timeout != 3
            or self.ttl != timedelta(seconds=30)
        ):
            return self
        reader = copy(self)
        # 12s verified startup + 7s legacy read + 3s cleanup. MTProto reads
        # already supply their own operation limit within the longer bridge.
        reader._read_connect_timeout = 12
        return reader

    async def run_until(self, stop: asyncio.Event) -> WorkerExit:
        if not self.enabled:
            return WorkerExit("disabled")
        token = await self.store.acquire_owner(now=self.clock(), ttl=self.ttl)
        client: RuntimeClient | None = None
        result = WorkerExit("disconnected")
        try:

            async def startup() -> None:
                nonlocal client
                session = await self._open_session(token)
                if self.saved_messages is not None and (
                    stop.is_set() or self.clock() >= self.saved_messages.approval.expires_at
                ):
                    raise CommandRuntimeError("saved_messages_approval_inactive")
                client = self.client_factory(session)
                await self._connect_verified(client)
                await self.store.renew_owner(
                    token, now=self.clock(), ttl=self.ttl, health="ready", verified=True
                )

            await asyncio.wait_for(startup(), self.startup_timeout)
            while not stop.is_set():
                if self.saved_messages is not None:
                    if client is None or not client.is_connected():
                        raise CommandRuntimeError("telegram_connection_lost")
                    status = await self.saved_messages.dispatch_once(
                        self.store,
                        token,
                        verified_owner_id=self.expected_owner,
                        send=client.send_saved_message,
                        verify=client.verify_saved_message,
                        clock=self.clock,
                        stop=stop,
                    )
                    if status is not None and status.error_code != "saved_message_readback_pending":
                        break
                    if self.clock() >= self.saved_messages.approval.expires_at:
                        break
                try:
                    await asyncio.wait_for(stop.wait(), self.heartbeat)
                except TimeoutError:
                    if client is None or not client.is_connected():
                        raise CommandRuntimeError("telegram_connection_lost") from None
                    await self.store.renew_owner(
                        token,
                        now=self.clock(),
                        ttl=self.ttl,
                        health="ready",
                    )
        except CommandRuntimeError as exc:
            result = WorkerExit("failed", str(exc))
        except asyncio.CancelledError:
            raise
        except Exception:
            result = WorkerExit("failed", "telegram_runtime_failed")
        finally:
            # Even an expired lease cannot authorize replacement while this
            # process may still have a live TCP connection. Failed cleanup keeps
            # ownership latched for a separate reviewed termination operation.
            cleanup = await self._disconnect_and_release(client, token)
            if not cleanup:
                result = WorkerExit("blocked", "session_disconnect_unconfirmed")
        return result

    async def read_once(self, query: SavedSearch | SavedRead) -> SavedReadResult:
        return await self._run_read(
            lambda client: client.read_saved(query, owner_id=self.expected_owner)
        )

    async def read_history_once(
        self, query: SavedHistoryQuery, *, key: bytes
    ) -> SavedHistoryOutput:
        return await self._run_read(
            lambda client: client.read_history(query, owner_id=self.expected_owner, key=key)
        )

    async def read_dialogs_once(
        self, query: DialogQuery, tokens: RxTokens, *, by_id: int | None, bot_id: int | None,
        group_peer_id: int | None,
    ) -> DialogPage:
        from telethon.errors import RPCError  # type: ignore[import-untyped]

        async def call(client: RuntimeClient) -> DialogPage:
            if not isinstance(client, TelethonRuntimeClient):
                raise CommandRuntimeError("dialog_catalog_worker_unavailable")
            return await client.read_dialogs(
                query, tokens, owner_id=self.expected_owner, by_id=by_id, bot_id=bot_id,
                group_peer_id=group_peer_id,
            )

        return await self._run_read(call, passthrough=(RPCError,))

    async def read_group_directory_once(
        self, tool: str, query: GroupLookup, tokens: RxTokens, *, by_id: int | None,
        group_peer_id: int | None,
    ) -> GroupDirectoryPage:
        from telethon.errors import RPCError

        async def call(client: RuntimeClient) -> GroupDirectoryPage:
            if not isinstance(client, TelethonRuntimeClient):
                raise CommandRuntimeError("group_directory_worker_unavailable")
            return await client.read_group_directory(
                tool, query, tokens, owner_id=self.expected_owner, by_id=by_id,
                group_peer_id=group_peer_id,
            )

        return await self._run_read(call, passthrough=(RPCError,))

    async def read_ru_channels_once(
        self, query: ChannelQuery, tokens: RxTokens, *, by_id: int | None, bot_id: int | None,
        channel_grant: ChannelGrant | None,
    ) -> ChannelPage:
        from telethon.errors import RPCError

        async def call(client: RuntimeClient) -> ChannelPage:
            if not isinstance(client, TelethonRuntimeClient):
                raise CommandRuntimeError("history_worker_unavailable")
            return await client.read_ru_channels(
                query, tokens, owner_id=self.expected_owner, by_id=by_id, bot_id=bot_id,
                channel_grant=channel_grant,
            )

        return await self._run_read(call, passthrough=(RPCError,))

    async def read_ru_history_once(
        self, query: HistoryQuery | InboxQuery, tokens: RxTokens, *,
        by_id: int | None, bot_id: int | None, group_peer_id: int | None,
    ) -> HistoryPage | InboxPage:
        from telethon.errors import RPCError

        async def call(client: RuntimeClient) -> HistoryPage | InboxPage:
            if not isinstance(client, TelethonRuntimeClient):
                raise CommandRuntimeError("history_worker_unavailable")
            return await client.read_ru_history(
                query, tokens, owner_id=self.expected_owner, by_id=by_id, bot_id=bot_id,
                group_peer_id=group_peer_id,
            )

        return await self._run_read(call, passthrough=(RPCError,))

    async def group_attachment_once(
        self, query: GroupAttachmentQuery | GroupAttachmentRead, tokens: RxTokens, *,
        by_id: int | None, bot_id: int | None, group_peer_id: int | None,
    ) -> GroupAttachmentReadback:
        from telethon.errors import RPCError

        async def call(client: RuntimeClient) -> GroupAttachmentReadback:
            if not isinstance(client, TelethonRuntimeClient):
                raise CommandRuntimeError("group_attachment_interrupted")
            return await client.group_attachment(
                query, tokens, owner_id=self.expected_owner, by_id=by_id,
                bot_id=bot_id, group_peer_id=group_peer_id,
            )

        try:
            return await self._run_read(call, passthrough=(RPCError, TimeoutError, OSError))
        except (TimeoutError, OSError):
            raise CommandRuntimeError("group_attachment_interrupted") from None

    async def ru_text_once[T](
        self, action: Callable[[TelegramRuText], Awaitable[T]], *,
        by_id: int | None, group_id: int | None,
        operation_timeout: float | None = None,
    ) -> T:
        from telethon.errors import RPCError

        async def call(client: RuntimeClient) -> T:
            if not isinstance(client, TelethonRuntimeClient):
                raise CommandRuntimeError("ru_text_worker_unavailable")
            telegram = client.ru_text(owner_id=self.expected_owner, by_id=by_id, group_id=group_id)
            return await action(telegram)

        if mtproto_large.extended():
            if self.shared_mode:
                # The shared loop renews its own lease. Verify again immediately
                # before arming after a long upload, not just at connection time.
                async def guarded(client: RuntimeClient, token: LeaseToken) -> T:
                    if not isinstance(client, TelethonRuntimeClient):
                        raise CommandRuntimeError("ru_text_worker_unavailable")
                    telegram = client.ru_text(owner_id=self.expected_owner, by_id=by_id,
                                              group_id=group_id)
                    telegram.before_publish = lambda: self.store.check_owner(
                        token, now=self.clock(),
                    )
                    return await action(telegram)

                async with asyncio.timeout(mtproto_large.SESSION_SECONDS):
                    return await self.shared_call(guarded)
            # This is a per-request temporary worker. Keep the same on-demand lock
            # and never modify the shared worker's lease or another request's TTL.
            from copy import copy

            isolated = copy(self)
            isolated.ttl = timedelta(seconds=mtproto_large.CLAIM_SECONDS)
            # Background transfers have 40 s of lease margin for startup and cleanup.
            # The interactive 3 s disconnect deadline is too short after an upload.
            isolated.disconnect_timeout = max(isolated.disconnect_timeout, 12.0)
            return await isolated._run_read(
                call, passthrough=(RPCError,), operation_timeout=mtproto_large.SESSION_SECONDS,
            )

        return await self._run_read(
            call, passthrough=(RPCError,), operation_timeout=operation_timeout,
        )

    async def rx_once[T](
        self, function: Callable[[TelegramRx], Awaitable[T]], *, bot_id: int,
        encode: Encode, decode: Decode,
    ) -> T:
        from telethon.errors import RPCError

        async def call(client: RuntimeClient) -> T:
            if not isinstance(client, TelethonRuntimeClient):
                raise CommandRuntimeError("rx_worker_unavailable")
            telegram = client.rx(
                owner_id=self.expected_owner, bot_id=bot_id, encode=encode, decode=decode,
            )
            try:
                await telegram.resolve()
            except RPCError as error:
                if error.message == "USERNAME_NOT_OCCUPIED":
                    raise CommandRuntimeError("rx_peer_mismatch") from None
                raise
            return await function(telegram)

        return await self._run_read(call, passthrough=(RPCError,))

    async def by_once[T](
        self, function: Callable[[TelegramBy], Awaitable[T]], *, peer_id: int, username: str,
    ) -> T:
        from telethon.errors import RPCError

        async def call(client: RuntimeClient) -> T:
            if not isinstance(client, TelethonRuntimeClient):
                raise CommandRuntimeError("by_worker_unavailable")
            dialog = client.by(owner_id=self.expected_owner, peer_id=peer_id, username=username)
            try:
                await dialog.resolve()
            except RPCError as error:
                if error.message in {"USERNAME_NOT_OCCUPIED", "USERNAME_INVALID"}:
                    raise CommandRuntimeError("by_peer_mismatch") from None
                raise
            return await function(dialog)

        return await self._run_read(call, passthrough=(RPCError,))

    async def group_once[T](
        self, function: Callable[[TelegramOwnerGroup], Awaitable[T]], *, peer_id: int, by_id: int,
    ) -> T:
        from telethon.errors import RPCError

        async def call(client: RuntimeClient) -> T:
            if not isinstance(client, TelethonRuntimeClient):
                raise CommandRuntimeError("group_worker_unavailable")
            dialog = client.owner_group(owner_id=self.expected_owner, peer_id=peer_id, by_id=by_id)
            try:
                await dialog.resolve()
            except RPCError as error:
                if error.message in {"CHAT_ID_INVALID", "PEER_ID_INVALID", "USER_NOT_PARTICIPANT"}:
                    raise CommandRuntimeError("group_membership_unavailable") from None
                raise
            return await function(dialog)

        return await self._run_read(call, passthrough=(RPCError,))

    async def _run_read[T](
        self, operation: Callable[[RuntimeClient], Awaitable[T]],
        *, passthrough: tuple[type[Exception], ...] = (), operation_timeout: float | None = None,
    ) -> T:
        if not self.enabled or self.saved_messages is not None:
            raise CommandRuntimeError("saved_messages_read_disabled")
        # A temporary session must finish its action and disconnect within its renewed lease.
        if operation_timeout is not None:
            operation_timeout = min(
                operation_timeout, self.ttl.total_seconds() - self.disconnect_timeout,
            )
        if self.shared_mode:
            try:
                async with asyncio.timeout(operation_timeout or self.startup_timeout):
                    return await self.shared_call(lambda client, _: operation(client))
            except CommandRuntimeError:
                raise
            except Exception as exc:
                if isinstance(exc, passthrough):
                    raise
                raise CommandRuntimeError("saved_messages_read_unavailable") from None
        try:
            async with asyncio.timeout(self.startup_timeout + self.disconnect_timeout):
                await self._on_demand_lock.acquire()
        except TimeoutError:
            raise CommandRuntimeError("session_owner_unavailable") from None
        try:
            return await self._run_with_temporary_owner(
                operation, passthrough=passthrough, operation_timeout=operation_timeout,
            )
        finally:
            self._on_demand_lock.release()

    async def _run_with_temporary_owner[T](
        self, operation: Callable[[RuntimeClient], Awaitable[T]], *,
        passthrough: tuple[type[Exception], ...], operation_timeout: float | None,
    ) -> T:
        token = await self.store.acquire_owner(now=self.clock(), ttl=self.ttl)
        client: RuntimeClient | None = None
        phase = "session"
        if self._read_connect_timeout is not None and operation_timeout is None:
            operation_timeout = self.startup_timeout
        try:
            startup = self._read_connect_timeout or self.startup_timeout
            async with asyncio.timeout(startup) as deadline:
                client = self.client_factory(await self._open_session(token))
                phase = "connect_verified"
                await self._connect_verified(client)
                phase = "renew"
                await self.store.renew_owner(
                    token, now=self.clock(), ttl=self.ttl, health="ready", verified=True
                )
                if operation_timeout is not None:
                    deadline.reschedule(asyncio.get_running_loop().time() + operation_timeout)
                phase = "operation"
                result = await operation(client)
                phase = "complete"
                await self.store.renew_owner(token, now=self.clock(), ttl=self.ttl, health="ready")
                return result
        except CommandRuntimeError:
            raise
        except Exception as exc:
            if isinstance(exc, passthrough):
                raise
            if self._read_connect_timeout is not None:
                logging.getLogger(__name__).warning(
                    "ru_read_phase=%s reason=%s", phase,
                    "timeout" if isinstance(exc, TimeoutError) else "unavailable",
                )
            raise CommandRuntimeError("saved_messages_read_unavailable") from None
        finally:
            if not await self._disconnect_and_release(client, token):
                raise CommandRuntimeError("session_disconnect_unconfirmed")

    async def _open_session(self, token: LeaseToken) -> Any:
        session = await open_encrypted_session(
            scope=self.store.scope,
            cipher=self.cipher,
            repository=self.store,
        )
        await self.store.renew_owner(token, now=self.clock(), ttl=self.ttl, health="connecting")
        return session

    async def shared_call[T](
        self, operation: Callable[[RuntimeClient, LeaseToken], Awaitable[T]],
    ) -> T:
        async with self._shared_lock:
            state = self._shared
            if state is None or not state[0].is_connected():
                raise CommandRuntimeError("telegram_connection_unavailable")
            client, token = state
            await self.store.check_owner(token, now=self.clock())
            result = await operation(client, token)
            await self.store.check_owner(token, now=self.clock())
            return result

    async def run_shared(
        self, stop: asyncio.Event,
        configure: Callable[[RuntimeClient, LeaseToken], Awaitable[None]],
        follow: Callable[[], Coroutine[Any, Any, None]],
    ) -> None:
        token = await self.store.acquire_owner(now=self.clock(), ttl=self.ttl)
        client: RuntimeClient | None = None
        follow_task: asyncio.Task[None] | None = None
        try:
            async with asyncio.timeout(self.startup_timeout):
                client = self.client_factory(await self._open_session(token))
                await configure(client, token)
                await self._connect_verified(client)
                await self.store.renew_owner(
                    token, now=self.clock(), ttl=self.ttl, health="ready", verified=True,
                )
            self._shared = client, token
            follow_task = asyncio.create_task(follow())
            while not stop.is_set():
                try:
                    await asyncio.wait_for(stop.wait(), self.heartbeat)
                except TimeoutError:
                    if follow_task.done():
                        await follow_task
                        raise CommandRuntimeError("telegram_updates_stopped") from None
                    if not client.is_connected():
                        raise CommandRuntimeError("telegram_connection_lost") from None
                    await self.store.renew_owner(
                        token, now=self.clock(), ttl=self.ttl, health="ready",
                    )
        finally:
            self._shared = None
            if follow_task is not None:
                follow_task.cancel()
            try:
                async with self._shared_lock:
                    if not await self._disconnect_and_release(client, token):
                        raise CommandRuntimeError("session_disconnect_unconfirmed")
            finally:
                if follow_task is not None:
                    await asyncio.gather(follow_task, return_exceptions=True)

    async def _connect_verified(self, client: RuntimeClient) -> None:
        await client.connect()
        if not await client.is_user_authorized():
            raise CommandRuntimeError("ru_session_login_required")
        if await client.owner_id() != self.expected_owner:
            raise CommandRuntimeError("ru_session_owner_mismatch")

    async def _disconnect_and_release(
        self,
        client: RuntimeClient | None,
        token: LeaseToken,
    ) -> bool:
        try:
            if client is not None:
                await asyncio.wait_for(client.disconnect(), self.disconnect_timeout)
                if client.is_connected():
                    return False
            await asyncio.wait_for(
                self.store.release_disconnected_owner(token),
                self.disconnect_timeout,
            )
            return True
        except Exception:
            return False
