"""Authenticated product ingress and queue processing on the existing RU vault service."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import logging
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, replace
from typing import Any, ClassVar
from urllib.parse import urlsplit

from fastapi import APIRouter, FastAPI, HTTPException, Request
from pydantic import Field, SecretStr, ValidationError, model_validator
from pydantic_settings import SettingsConfigDict
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from app.api.mcp_results import read_mcp_payload
from app.api.personal_product_mcp import (
    BRIDGE_HEADER,
    BRIDGE_PATH,
    MCP_RESOURCE,
    PRODUCT_OWNER_SCOPE,
    PRODUCT_SCOPES,
    SAVED_BRIDGE_PATH,
    SEND_TOOL,
    valid_bridge_token,
)
from app.application.personal_telegram_transport import PersonalTelegramTransportError
from app.core.mcp_oauth import McpOAuthError, authenticate_mcp_oauth
from app.core.mcp_security import Principal
from app.infrastructure.database import database_runtime_lifespan
from app.personal_telegram.by_bridge import ByBridge, ByCall, GroupBridge
from app.personal_telegram.by_contract import (
    BY_BRIDGE_PATH,
    BY_INPUTS,
    DIRECTION,
    ByRead,
    ByResult,
    BySend,
)
from app.personal_telegram.by_telegram import OwnerTelegramDialog
from app.personal_telegram.cloud_worker import RuCloudWorker, TelethonRuntimeClient, WorkerExit
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_service import _result
from app.personal_telegram.command_store import (
    RuntimeBindingRow,
    RuntimeOperationRow,
    _operation_permit,
    _utc,
)
from app.personal_telegram.dialog_catalog import DIALOGS_PATH, DIALOGS_TOOL, DialogQuery
from app.personal_telegram.group_contract import GROUP_BRIDGE_PATH, GROUP_DIRECTION, GROUP_INPUTS
from app.personal_telegram.group_directory import (
    GROUP_DIRECTORY_INPUTS,
    GROUP_DIRECTORY_PATH,
    GroupLookup,
)
from app.personal_telegram.owner_media_bridge import OwnerMediaBridge
from app.personal_telegram.owner_media_contract import (
    OWNER_MEDIA_INPUTS,
    OWNER_MEDIA_PATH,
    OwnerMediaTarget,
)
from app.personal_telegram.ru_channels import CHANNEL_INPUTS, ChannelPostsQuery, ChannelSummaryQuery
from app.personal_telegram.ru_history import (
    HISTORY_PATH,
    HISTORY_TOOL,
    INBOX_TOOL,
    ChannelGrant,
    HistoryQuery,
    InboxQuery,
)
from app.personal_telegram.ru_text_bridge import RuTextBridge
from app.personal_telegram.ru_text_contract import (
    TEXT_INPUTS,
    TEXT_PATH,
    ForwardPrepare,
    TextExecute,
    TextPrepare,
    TextResult,
)
from app.personal_telegram.ru_text_journal import RuTextJournal
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_bridge import RxBridge, safe_code
from app.personal_telegram.rx_contract import (
    RX_BRIDGE_PATH,
    RX_INPUTS,
    RxInput,
    valid_work_file_host,
)
from app.personal_telegram.rx_operations import (
    DialogJournalScope,
    RxOperations,
    RxTokens,
    WorkFileOriginError,
)
from app.personal_telegram.rx_telegram import TelegramRx
from app.personal_telegram.s2_session_vault import require_s2_mount
from app.personal_telegram.s3_stage import (
    S3StageJournal,
    S3StageSettings,
    enrolled_runtime,
    run_stage,
)
from app.personal_telegram.saved_messages_dispatch import SavedMessagesApproval
from app.personal_telegram.saved_messages_history import (
    HISTORY_INPUTS,
    MEDIA_TOOL,
    SavedHistoryOutput,
    SavedHistoryQuery,
    SavedMediaPart,
)
from app.personal_telegram.saved_messages_read import (
    READ_INPUTS,
    SAVED_READ_SCOPE,
    SavedRead,
    SavedReadResult,
    SavedSearch,
)

router = APIRouter()
LOG = logging.getLogger(__name__)
REQUEST_KEY = "gate696-hello-world"
MESSAGE = "Hello World"
COMPETING_MODES = (
    "GATE_S2_BOOTSTRAP_COMMAND_STORE",
    "GATE_S2_RUNTIME_CANARY",
    "GATE_S2_WORK_STATUS_ACCEPTANCE",
    "GATE_S2_VERIFY_SAVED_SESSION",
)


class ProductSettings(S3StageSettings):
    model_config = SettingsConfigDict(
        env_prefix="GATE_PERSONAL_PRODUCT_", hide_input_in_errors=True
    )
    allow_production_resource: ClassVar[bool] = True
    bridge_token: SecretStr
    oauth_owner_subject: str | None = Field(
        default=None, min_length=1, max_length=256, pattern=r"^\S+$"
    )

    rx_bot_id: int | None = Field(default=None, gt=0, lt=2**63)
    rx_file_host: str = ""
    rx_operator_url: str = ""
    rx_operator_token: SecretStr = SecretStr("")
    by_peer_id: int | None = Field(default=None, gt=0, lt=2**63)
    by_username: str | None = Field(default=None, pattern=r"^[A-Za-z][A-Za-z0-9_]{3,31}$")
    group_peer_id: int | None = Field(default=None, gt=-(2**63), lt=0)
    dialog_catalog_enabled: bool = True
    ru_history_enabled: bool = True
    ru_text_enabled: bool = True
    ru_channel_grant: ChannelGrant | None = None

    @property
    def rx_file_hosts(self) -> tuple[str, ...]:
        if not self.rx_file_host:
            return ()
        return tuple(host.strip() for host in self.rx_file_host.split(","))

    @model_validator(mode="after")
    def validate_product(self) -> ProductSettings:
        if (
            self.resource != MCP_RESOURCE
            or self.workspace != "mark-personal"
            or not valid_bridge_token(self.bridge_token.get_secret_value())
            or not self.approval_ready
        ):
            raise ValueError("An exact Gate M product binding and approval are required")
        if not all(valid_work_file_host(host) for host in self.rx_file_hosts):
            raise ValueError("RX file hosts must be exact, supported hostnames")
        if (self.by_peer_id is None) != (self.by_username is None) or (
            self.by_peer_id is not None
            and self.by_peer_id in {self.expected_provider_owner, self.rx_bot_id}
        ):
            raise ValueError("BY requires an exact, separate human Telegram account")
        if self.group_peer_id is not None and self.by_peer_id is None:
            raise ValueError("The exact group requires the pinned BY owner")
        token = self.rx_operator_token.get_secret_value()
        if self.rx_operator_url or token:
            url = urlsplit(self.rx_operator_url)
            if (
                url.scheme != "https"
                or not re.fullmatch(r"[a-z0-9-]+\.up\.railway\.app", url.netloc)
                or url.path or url.query or url.fragment or not valid_bridge_token(token)
            ):
                raise ValueError("An exact Rich operator bridge and credential are required")
        return self

    def key(self, purpose: str) -> bytes:
        return super().key("gate-m-product/v1/" + purpose)


class ProductJournal(S3StageJournal):
    def authorize_product_scope(self, principal: Principal, operation_scope: str) -> Principal:
        if operation_scope in principal.scopes:
            return principal
        self.for_client(principal)
        self._principal(principal, PRODUCT_OWNER_SCOPE)
        # Translate the owner grant for this registered call only. The operation
        # still goes through its existing binding, delegation and approval checks.
        return replace(principal, scopes=frozenset({operation_scope}))

    async def find_operation(self) -> RuntimeOperationRow | None:
        async with self.store.sessions() as session:
            operation = await session.scalar(
                select(RuntimeOperationRow).where(
                    RuntimeOperationRow.binding_id == self.scope.binding_id,
                    RuntimeOperationRow.owner_subject == self.scope.owner_subject,
                    RuntimeOperationRow.client_namespace == self.client_namespace,
                    RuntimeOperationRow.request_key == REQUEST_KEY,
                    RuntimeOperationRow.capability == "send_text",
                    RuntimeOperationRow.peer_key == self.peer.key,
                )
            )
            return operation if isinstance(operation, RuntimeOperationRow) else None

    async def request(self, principal: Principal, *, send: bool) -> dict[str, Any]:
        self.for_client(principal)
        scope = PRODUCT_SCOPES[SEND_TOOL] if send else "gate:personal:jobs:read"
        self._principal(principal, scope)
        await self.check_binding()
        operation = await self.find_operation()
        if operation is not None:
            operation_ref = "operation_" + operation.id.hex
            if send and operation.state == "prepared":
                return await self.execute(principal=principal, operation_ref=operation_ref)
            # The caller already passed the send or read scope above. A replay
            # of the send tool needs no separate read scope for its own receipt.
            if send:
                result = await self.store.status(
                    operation.id, principal=principal, required_scope=scope
                )
                result_payload = _result(result)
                result_payload["replay"] = True
                return result_payload
            return await self.result(principal=principal, operation_ref=operation_ref)
        if not send:
            raise CommandRuntimeError("command_not_found")
        grant = self.require_approval()
        assert self.approval_ref is not None
        now = utc_now()
        await self.grants.install_approved_grant(grant, approval_ref=self.approval_ref, now=now)
        peer_ref = await self.issue_peer_reference(
            principal=principal, delegation=grant, peer=self.peer, now=now
        )
        prepared = await self.prepare(
            principal=principal,
            grant_ref="grant_" + grant.delegation_id.hex,
            peer_ref=peer_ref,
            request_key=REQUEST_KEY,
            text=MESSAGE,
        )
        return await self.execute(principal=principal, operation_ref=prepared["operation_ref"])

    async def connected(self) -> bool:
        async with self.store.sessions() as session:
            binding = await session.get(RuntimeBindingRow, self.scope.binding_id)
            if binding is None:
                return False
            expires = binding.lease_expires_at
            return bool(
                binding.health_state == "ready"
                and binding.lease_owner is not None
                and binding.last_verified_generation == binding.lease_generation
                and expires is not None
                and _utc(expires) > utc_now()
            )

    async def read_saved(
        self,
        principal: Principal,
        query: SavedSearch | SavedRead,
        config: ProductSettings,
        environment: Mapping[str, str],
    ) -> SavedReadResult:
        self.for_client(principal)
        self._principal(principal, SAVED_READ_SCOPE)
        await self.check_binding()
        return await self._read_worker(config, environment).read_once(query)

    async def read_history(
        self,
        principal: Principal,
        query: SavedHistoryQuery,
        config: ProductSettings,
        environment: Mapping[str, str],
        *,
        scope: str,
    ) -> SavedHistoryOutput:
        self.for_client(principal)
        self._principal(principal, scope)
        await self.check_binding()
        return await self._read_worker(config, environment).read_history_once(
            query, key=config.key("saved-history")
        )

    def _read_worker(
        self, config: ProductSettings, environment: Mapping[str, str]
    ) -> RuCloudWorker:
        runtime, application = enrolled_runtime(self, config, environment)
        return RuCloudWorker(
            store=self.store,
            cipher=runtime.cipher(),
            session_generation=1,
            expected_provider_user_id=runtime.expected_provider_owner,
            client_factory=lambda session: TelethonRuntimeClient(session, application),
            enabled=True,
            startup_timeout=7,
            disconnect_timeout=3,
        )


async def serve_queue(
    journal: ProductJournal,
    config: ProductSettings,
    environment: Mapping[str, str],
    stop: asyncio.Event,
    wake: asyncio.Event,
) -> None:
    grant = journal.require_approval()
    assert journal.approval_ref is not None
    while not stop.is_set() and utc_now() < grant.expires_at:
        wake.clear()
        try:
            async with asyncio.timeout(8):
                operation = await journal.find_operation()
            if operation is not None and (
                operation.state == "queued"
                or operation.error_code == "saved_message_readback_pending"
            ):
                readback_only = operation.error_code == "saved_message_readback_pending"
                permit = _operation_permit(operation) if readback_only else None
                if readback_only and permit is None:
                    raise CommandRuntimeError("saved_message_readback_scope_denied")
                approval = SavedMessagesApproval(
                    operation.id,
                    grant.delegation_id,
                    hashlib.sha256(MESSAGE.encode()).hexdigest(),
                    permit.expires_at if permit is not None else grant.expires_at,
                    journal.approval_ref,
                    permit.source_revision if permit is not None else config.source_revision,
                )

                async def managed_worker(worker: RuCloudWorker, seconds: float) -> WorkerExit:
                    attempt_stop = asyncio.Event()

                    async def follow_shutdown() -> None:
                        await stop.wait()
                        attempt_stop.set()

                    watcher = asyncio.create_task(follow_shutdown())
                    timer = asyncio.get_running_loop().call_later(seconds, attempt_stop.set)
                    try:
                        async with asyncio.timeout(seconds + 30):
                            return await worker.run_until(attempt_stop)
                    finally:
                        timer.cancel()
                        watcher.cancel()
                        with suppress(asyncio.CancelledError):
                            await watcher

                async with asyncio.timeout(360):
                    result = await run_stage(
                        "run-one",
                        config,
                        environment,
                        approval=approval,
                        readback_only=readback_only,
                        worker_runner=managed_worker,
                    )
                if result["state"] in {"failed", "blocked"}:
                    LOG.warning("Gate M RU worker unavailable")
            if operation is not None and (
                operation.state in {"succeeded", "rejected", "expired", "cancelled"}
                or (
                    operation.state == "unknown"
                    and operation.error_code != "saved_message_readback_pending"
                )
            ):
                return
        except (
            CommandRuntimeError,
            PersonalTelegramTransportError,
            SQLAlchemyError,
            ValidationError,
            TimeoutError,
            OSError,
        ):
            LOG.warning("Gate M RU queue temporarily unavailable")
        try:
            async with asyncio.timeout(3):
                await wake.wait()
        except TimeoutError:
            pass


@dataclass(frozen=True, slots=True)
class ProductRuntime:
    journal: ProductJournal
    config: ProductSettings
    wake: asyncio.Event
    environment: Mapping[str, str]


def load_product_settings(environment: Mapping[str, str]) -> ProductSettings:
    if environment.get("GATE_PERSONAL_PRODUCT_MANAGED_RELEASE") == "true":
        if environment.get("GATE_PERSONAL_PRODUCT_SOURCE_REVISION"):
            raise CommandRuntimeError("personal_product_release_mode_conflict")
        revision = environment.get("RAILWAY_GIT_COMMIT_SHA", "")
        if not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise CommandRuntimeError("s3_source_revision_mismatch")
        return ProductSettings(source_revision=revision)  # type: ignore[call-arg]
    return ProductSettings()  # type: ignore[call-arg]


@asynccontextmanager
async def product_lifespan(app: FastAPI, environment: Mapping[str, str]) -> AsyncIterator[None]:
    if environment.get("GATE_PERSONAL_PRODUCT_ENABLED") != "true":
        yield
        return
    if any(environment.get(key, "").lower() not in {"", "false"} for key in COMPETING_MODES):
        raise CommandRuntimeError("personal_product_competing_runtime")
    require_s2_mount(environment)
    config = load_product_settings(environment)
    config.require_source(environment)
    async with database_runtime_lifespan(config.database_url.get_secret_value()) as database:
        journal = ProductJournal(database.session_factory, config)
        async with asyncio.timeout(15):
            await journal.check_binding()
        stop = asyncio.Event()
        wake = asyncio.Event()
        app.state.personal_product = ProductRuntime(journal, config, wake, environment)
        task = asyncio.create_task(serve_queue(journal, config, environment, stop, wake))
        try:
            yield
        finally:
            stop.set()
            wake.set()
            try:
                async with asyncio.timeout(30):
                    await task
            except TimeoutError:
                LOG.warning("Gate M RU worker shutdown timed out")


@router.post(BRIDGE_PATH, include_in_schema=False)
@router.post(SAVED_BRIDGE_PATH, include_in_schema=False)
async def bridge(request: Request) -> dict[str, Any]:
    state = getattr(request.app.state, "personal_product", None)
    if not isinstance(state, ProductRuntime):
        raise HTTPException(404)
    journal, config, wake = state.journal, state.config, state.wake
    provided = request.headers.get(BRIDGE_HEADER, "")
    expected = config.bridge_token.get_secret_value()
    if not valid_bridge_token(provided) or not hmac.compare_digest(provided, expected):
        raise HTTPException(403)
    saved_read = request.url.path == SAVED_BRIDGE_PATH
    payload = await read_mcp_payload(request, limit=2048 if saved_read else 512)
    name = payload.get("tool")
    if (
        not isinstance(name, str)
        or name not in PRODUCT_SCOPES
        or saved_read != (name in READ_INPUTS or name in HISTORY_INPUTS)
    ):
        raise HTTPException(422)
    query: SavedSearch | SavedRead | SavedHistoryQuery | None = None
    if saved_read:
        if set(payload) != {"tool", "arguments"}:
            raise HTTPException(422)
        try:
            arguments = payload["arguments"]
            if name == MEDIA_TOOL and isinstance(arguments, dict) and "offset" in arguments:
                query = SavedMediaPart.model_validate(arguments)
            elif name in HISTORY_INPUTS:
                query = HISTORY_INPUTS[name].model_validate(arguments)
            else:
                query = READ_INPUTS[name].model_validate(arguments)
        except ValidationError:
            raise HTTPException(422) from None
    elif set(payload) != {"tool"}:
        raise HTTPException(422)
    try:
        async with asyncio.timeout(13 if saved_read else 10):
            operation_scope = PRODUCT_SCOPES[name]
            principal = await authenticate_mcp_oauth(
                authorization=request.headers.get("Authorization"),
                settings=config.oauth_settings(),
                required_scope=PRODUCT_OWNER_SCOPE,
                alternative_scope=operation_scope,
            )
            if config.oauth_owner_subject is not None:
                if principal.subject != config.oauth_owner_subject:
                    raise CommandRuntimeError("ru_scope_denied")
                # Use the existing vault and journal identity after admitting the signed subject.
                principal = replace(principal, subject=journal.scope.owner_subject)
            principal = journal.authorize_product_scope(principal, operation_scope)
            if isinstance(query, (SavedSearch, SavedRead)):
                saved = await journal.read_saved(principal, query, config, state.environment)
                return saved.model_dump(mode="json")
            if query is not None:
                history = await journal.read_history(
                    principal, query, config, state.environment, scope=operation_scope
                )
                return history.model_dump(mode="json")
            result = await journal.request(principal, send=name == SEND_TOOL)
            if name == SEND_TOOL:
                wake.set()
            result["runtime_connected"] = await journal.connected()
            return result
    except McpOAuthError:
        return {"error": "ru_scope_denied"}
    except CommandRuntimeError as exc:
        code = str(exc)
        return {"error": code if re.fullmatch(r"[a-z][a-z0-9_]{0,95}", code) else "ru_scope_denied"}
    except (
        OSError, PersonalTelegramTransportError, SQLAlchemyError, TimeoutError, ValidationError
    ):
        return {"error": "personal_worker_unavailable"}


@router.post(TEXT_PATH, include_in_schema=False)
@router.post(HISTORY_PATH, include_in_schema=False)
@router.post(DIALOGS_PATH, include_in_schema=False)
@router.post(GROUP_DIRECTORY_PATH, include_in_schema=False)
@router.post(OWNER_MEDIA_PATH, include_in_schema=False)
@router.post(GROUP_BRIDGE_PATH, include_in_schema=False)
@router.post(BY_BRIDGE_PATH, include_in_schema=False)
@router.post(RX_BRIDGE_PATH, include_in_schema=False)
async def dialog_bridge(request: Request) -> dict[str, Any]:
    state = getattr(request.app.state, "personal_product", None)
    if not isinstance(state, ProductRuntime):
        raise HTTPException(404)
    journal, config = state.journal, state.config
    provided = request.headers.get(BRIDGE_HEADER, "")
    if not valid_bridge_token(provided) or not hmac.compare_digest(
        provided, config.bridge_token.get_secret_value()
    ):
        raise HTTPException(403)
    payload = await read_mcp_payload(request, limit=72 * 1024)
    name = payload.get("tool")
    is_group = request.url.path == GROUP_BRIDGE_PATH
    if (
        (request.url.path in {DIALOGS_PATH, GROUP_DIRECTORY_PATH}
         and not config.dialog_catalog_enabled)
        or (request.url.path == HISTORY_PATH and not config.ru_history_enabled)
        or (request.url.path == TEXT_PATH and not config.ru_text_enabled)
    ):
        raise HTTPException(404)
    catalogs: dict[str, Mapping[str, type[RxInput]]] = {
        BY_BRIDGE_PATH: BY_INPUTS, GROUP_BRIDGE_PATH: GROUP_INPUTS, RX_BRIDGE_PATH: RX_INPUTS,
        OWNER_MEDIA_PATH: OWNER_MEDIA_INPUTS,
        DIALOGS_PATH: {DIALOGS_TOOL: DialogQuery},
        GROUP_DIRECTORY_PATH: GROUP_DIRECTORY_INPUTS,
        HISTORY_PATH: {HISTORY_TOOL: HistoryQuery, INBOX_TOOL: InboxQuery, **CHANNEL_INPUTS},
        TEXT_PATH: TEXT_INPUTS,
    }
    models = catalogs[request.url.path]
    if not isinstance(name, str) or name not in models or set(payload) != {"tool", "arguments"}:
        raise HTTPException(422)
    try:
        query = models[name].model_validate(payload["arguments"])
    except ValidationError:
        raise HTTPException(422) from None
    try:
        from telethon.errors import FloodWaitError, RPCError  # type: ignore[import-untyped]

        async with asyncio.timeout(25):
            principal = await authenticate_mcp_oauth(
                authorization=request.headers.get("Authorization"),
                settings=config.oauth_settings(),
                required_scope=PRODUCT_OWNER_SCOPE,
            )
            if config.oauth_owner_subject is not None:
                if principal.subject != config.oauth_owner_subject:
                    raise CommandRuntimeError("ru_scope_denied")
                principal = replace(principal, subject=journal.scope.owner_subject)
            journal.for_client(principal)
            namespace = journal.store._principal(principal, PRODUCT_OWNER_SCOPE)
            await journal.check_binding()
            worker = journal._read_worker(config, state.environment)
            if isinstance(query, DialogQuery):
                tokens = RxTokens(
                    base64.urlsafe_b64decode(config.key("dialog-catalog")),
                    config.expected_provider_owner, namespace,
                )
                try:
                    page = await worker.read_dialogs_once(
                        query, tokens, by_id=config.by_peer_id, bot_id=config.rx_bot_id,
                    )
                except FloodWaitError as exc:
                    return {"error": "dialog_catalog_rate_limited", "retry_after": exc.seconds}
                return page.model_dump(mode="json")
            if isinstance(query, GroupLookup):
                tokens = RxTokens(
                    base64.urlsafe_b64decode(config.key("dialog-catalog")),
                    config.expected_provider_owner, namespace,
                )
                try:
                    directory_page = await worker.read_group_directory_once(
                        name, query, tokens, by_id=config.by_peer_id,
                    )
                except FloodWaitError as exc:
                    return {"error": "group_directory_rate_limited", "retry_after": exc.seconds}
                return directory_page.model_dump(mode="json")
            if isinstance(query, (ChannelPostsQuery, ChannelSummaryQuery)):
                tokens = RxTokens(
                    base64.urlsafe_b64decode(config.key("dialog-catalog")),
                    config.expected_provider_owner, namespace,
                )
                try:
                    channels = await worker.read_ru_channels_once(
                        query, tokens, by_id=config.by_peer_id, bot_id=config.rx_bot_id,
                        channel_grant=config.ru_channel_grant,
                    )
                except FloodWaitError as exc:
                    return {"error": "history_rate_limited", "retry_after": exc.seconds}
                return channels.model_dump(mode="json")
            if isinstance(query, (HistoryQuery, InboxQuery)):
                tokens = RxTokens(
                    base64.urlsafe_b64decode(config.key("dialog-catalog")),
                    config.expected_provider_owner, namespace,
                )
                try:
                    page_history = await worker.read_ru_history_once(
                        query, tokens, by_id=config.by_peer_id, bot_id=config.rx_bot_id,
                    )
                except FloodWaitError as exc:
                    return {"error": "history_rate_limited", "retry_after": exc.seconds}
                return page_history.model_dump(mode="json")
            if isinstance(query, (TextPrepare, ForwardPrepare, TextExecute, TextResult)):
                def tokens_for(purpose: str) -> RxTokens:
                    return RxTokens(
                        base64.urlsafe_b64decode(config.key(purpose)),
                        config.expected_provider_owner, namespace,
                    )

                async def with_text[T](
                    action: Callable[[TelegramRuText], Awaitable[T]],
                ) -> T:
                    return await worker.ru_text_once(
                        action, by_id=config.by_peer_id, group_id=config.group_peer_id,
                    )

                text_journal = RuTextJournal(
                    journal.store, tokens_for("ru-text-approval"),
                    config.key("ru-text-random"), namespace,
                )
                try:
                    return await RuTextBridge(
                        text_journal, tokens_for("dialog-catalog"), with_text,
                        rx_id=config.rx_bot_id,
                    ).call(query)
                except FloodWaitError as exc:
                    return {"error": "ru_text_rate_limited", "retry_after": exc.seconds}
            if isinstance(query, OwnerMediaTarget):
                return await owner_media_call(config, journal, worker, namespace, name, query)
            if isinstance(query, (BySend, ByRead, ByResult)):
                if is_group:
                    group_id, by_id = config.group_peer_id, config.by_peer_id
                    if group_id is None or by_id is None:
                        raise CommandRuntimeError("group_peer_not_configured")
                    group_tokens = RxTokens(
                        base64.urlsafe_b64decode(config.key("group-tickets")), group_id, namespace,
                    )
                    group_scope = DialogJournalScope(
                        "group_owner_text", f"chat:{group_id}", "group_", {GROUP_DIRECTION: 2},
                    )
                    group_operations = RxOperations(
                        journal.store, group_tokens, config.key("group-random"), namespace,
                        group_scope,
                    )

                    async def with_group[T](
                        action: Callable[[OwnerTelegramDialog], Awaitable[T]],
                    ) -> T:
                        assert group_id is not None and by_id is not None
                        return await worker.group_once(action, peer_id=group_id, by_id=by_id)

                    return await GroupBridge(group_id, group_operations, with_group).call(query)
                peer_id, username = config.by_peer_id, config.by_username
                if peer_id is None or username is None:
                    raise CommandRuntimeError("by_peer_not_configured")
                tokens = RxTokens(
                    base64.urlsafe_b64decode(config.key("by-tickets")), peer_id, namespace,
                )
                dialog = DialogJournalScope(
                    "by_owner_text", f"user:{peer_id}", "by_", {DIRECTION: 1},
                )
                operations = RxOperations(
                    journal.store, tokens, config.key("by-random"), namespace, dialog,
                )

                async def with_by[T](action: Callable[[OwnerTelegramDialog], Awaitable[T]]) -> T:
                    assert peer_id is not None and username is not None
                    return await worker.by_once(action, peer_id=peer_id, username=username)

                return await ByBridge(peer_id, operations, with_by).call(query)
            if config.rx_bot_id is None:
                raise CommandRuntimeError("rx_peer_not_configured")
            tokens = RxTokens(
                base64.urlsafe_b64decode(config.key("rx-tickets")), config.rx_bot_id, namespace,
            )
            operations = RxOperations(
                journal.store, tokens, config.key("rx-random"), namespace,
                physical_peer_key=f"user:{config.rx_bot_id}",
            )

            async def with_telegram[T](action: Callable[[TelegramRx], Awaitable[T]]) -> T:
                assert config.rx_bot_id is not None
                return await worker.rx_once(
                    action, bot_id=config.rx_bot_id, encode=tokens.encode, decode=tokens.decode,
                )

            return await RxBridge(config, operations, with_telegram).call(name, query)
    except McpOAuthError:
        return {"error": "ru_scope_denied"}
    except WorkFileOriginError as exc:
        return {"error": safe_code(exc), "work_file_host": exc.host}
    except CommandRuntimeError as exc:
        return {"error": safe_code(exc)}
    except (OSError, SQLAlchemyError, TimeoutError, RPCError, ValueError):
        return {"error": "rx_worker_unavailable"}


async def owner_media_call(
    config: ProductSettings, journal: ProductJournal, worker: RuCloudWorker, namespace: str,
    name: str, query: OwnerMediaTarget,
) -> dict[str, Any]:
    by_id = config.by_peer_id
    if by_id is None:
        raise CommandRuntimeError("by_peer_not_configured")
    is_group = query.peer_id < 0
    peer_id = config.group_peer_id if is_group else by_id
    if peer_id is None or query.peer_id != peer_id:
        raise CommandRuntimeError("owner_media_peer_mismatch")

    async def with_dialog[T](action: Callable[[OwnerTelegramDialog], Awaitable[T]]) -> T:
        assert peer_id is not None and by_id is not None
        if is_group:
            return await worker.group_once(action, peer_id=peer_id, by_id=by_id)
        if config.by_username is None:
            raise CommandRuntimeError("by_peer_not_configured")
        return await worker.by_once(action, peer_id=by_id, username=config.by_username)

    wrapper: ByCall = with_dialog
    tokens = RxTokens(base64.urlsafe_b64decode(config.key("media-tickets")), peer_id, namespace)
    kind = "chat" if is_group else "user"
    direction = "ru_to_group_media" if is_group else "ru_to_by_media"
    dialog = DialogJournalScope(
        "owner_dialog_media", f"{kind}:{peer_id}", "media_", {direction: 30},
    )
    operations = RxOperations(journal.store, tokens, config.key("media-random"), namespace, dialog)
    bridge = OwnerMediaBridge(peer_id, operations, wrapper, config.rx_file_hosts)
    return await bridge.call(name, query)
