"""Use the verified BY session inside its isolated volume."""

from __future__ import annotations

import asyncio
import base64
import hmac
import json
import os
import re
import secrets
import sqlite3
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from datetime import datetime
from hashlib import sha256
from typing import Any
from uuid import NAMESPACE_URL, uuid5

from cryptography.fernet import InvalidToken
from fastapi import APIRouter, HTTPException, Request
from pydantic import ValidationError

from app.application.personal_telegram_transport import PersonalTelegramTransportError
from app.core.config import Settings
from app.core.http_payload import read_mcp_payload
from app.core.mcp_oauth import McpOAuthError, authenticate_mcp_oauth
from app.models.domain import TELEGRAM_MARK_BY_ACCOUNT_ID, TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram import mtproto_large
from app.personal_telegram.by_journal import ByScope, by_store
from app.personal_telegram.by_reader_contract import (
    BY_READER_INPUTS,
    ByDialogsQuery,
    ByMessagesQuery,
)
from app.personal_telegram.by_sender_store import BySenderStore
from app.personal_telegram.command_scope import CommandRuntimeError, personal_client_namespace
from app.personal_telegram.dialog_catalog import read_dialog_catalog
from app.personal_telegram.local_runtime import _confirmed_message_id
from app.personal_telegram.mtproto import Session as MtSession
from app.personal_telegram.mtproto_contract import INPUTS as MT_INPUTS
from app.personal_telegram.mtproto_contract import PATH as MT_PATH
from app.personal_telegram.mtproto_contract import READS, search_arguments
from app.personal_telegram.ru_history import read_dialog_history
from app.personal_telegram.ru_read_admission import RuReadAdmission, RuReadLimited
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.rx_bridge import safe_code
from app.personal_telegram.rx_contract import valid_work_file_host
from app.personal_telegram.rx_operations import RxTokens
from app.personal_telegram.s2_enrollment_web import Config, verify_owner
from app.personal_telegram.s2_session_vault import read_session_envelope
from app.personal_telegram.sender_contract import (
    BY_SENDER_HEADER,
    BY_SENDER_PATH,
    BY_USERNAME_PATTERN,
    GATE_MCP_RESOURCE,
    OWNER_MAIN_RU,
    OWNER_SCOPE,
    SENDER_INPUTS,
    SenderExecute,
    SenderPrepare,
    SenderResult,
)

router = APIRouter()


class BySender:
    def __init__(
        self, config: Config, settings: Settings, token: str, owner: str, client_id: str,
    ) -> None:
        self.config = config
        self.settings = settings
        self.token = token
        self.owner = owner
        self.client_id = client_id
        self.store = BySenderStore(config.vault / "by-text.sqlite3", config.cipher, token)
        self.connection_blocked = False
        self.read_admission = RuReadAdmission(config.vault / ".by-read-cooldown")

    @classmethod
    def load(cls, config: Config, env: Mapping[str, str]) -> BySender:
        token = env.get("GATE_BY_SENDER_BRIDGE_TOKEN", "")
        owner = env.get("GATE_BY_SENDER_OAUTH_OWNER_SUBJECT", "")
        client_id = env.get("GATE_BY_SENDER_OAUTH_CLIENT_ID", "")
        issuer = env.get("GATE_BY_SENDER_OAUTH_ISSUER", "")
        jwks = env.get("GATE_BY_SENDER_OAUTH_JWKS_URL", "")
        if (
            config.account != "BY" or config.expected_owner_id is None
            or not config.envelope_path.is_file()
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", token)
            or not re.fullmatch(r"\S{1,256}", owner)
            or not re.fullmatch(r"\S{1,256}", client_id)
            or not issuer.startswith("https://") or not jwks.startswith("https://")
        ):
            raise CommandRuntimeError("by_sender_binding_incomplete")
        settings = Settings.model_validate({
            "GATE_MCP_ENABLED": True,
            "MCP_AUTH_MODE": "oauth",
            "MCP_AUTHORIZATION_SERVER": issuer,
            "MCP_PUBLIC_RESOURCE_URL": GATE_MCP_RESOURCE,
            "MCP_OAUTH_JWKS_URL": jwks,
            "MCP_OAUTH_WORKSPACE_CLAIM": env.get(
                "GATE_BY_SENDER_OAUTH_WORKSPACE_CLAIM", "gate_workspace_id",
            ),
            "MCP_OAUTH_ACCOUNT_IDS_CLAIM": env.get(
                "GATE_BY_SENDER_OAUTH_ACCOUNT_IDS_CLAIM", "gate_account_ids",
            ),
            "MCP_OAUTH_PROJECT_IDS_CLAIM": env.get(
                "GATE_BY_SENDER_OAUTH_PROJECT_IDS_CLAIM", "gate_project_ids",
            ),
            "GATE_BY_MAIN_RU_USERNAME": env.get("GATE_BY_MAIN_RU_USERNAME", ""),
            "GATE_BY_MAIN_RU_USER_ID": env.get("GATE_BY_MAIN_RU_USER_ID") or None,
            "GATE_BY_EXCLUDED_USERNAME": env.get("GATE_BY_EXCLUDED_USERNAME", ""),
            "GATE_BY_EXCLUDED_USER_ID": env.get("GATE_BY_EXCLUDED_USER_ID") or None,
            "GATE_BY_ACCOUNT_LABEL": env.get("GATE_BY_ACCOUNT_LABEL", ""),
            "GATE_BY_MAIN_RU_LABEL": env.get("GATE_BY_MAIN_RU_LABEL", ""),
        })
        return cls(config, settings, token, owner, client_id)

    async def authorize(self, request: Request) -> str:
        value = request.headers.get(BY_SENDER_HEADER, "")
        if not hmac.compare_digest(self.token.encode(), value.encode()):
            raise HTTPException(status_code=404)
        try:
            principal = await authenticate_mcp_oauth(
                authorization=request.headers.get("authorization"),
                settings=self.settings, required_scope=OWNER_SCOPE,
            )
        except McpOAuthError:
            raise HTTPException(status_code=403) from None
        if (
            principal.subject != self.owner
            or principal.oauth_client_id != self.client_id
            or principal.access_scope.workspace_id != "mark-personal"
            or not {TELEGRAM_MARK_RU_ACCOUNT_ID, TELEGRAM_MARK_BY_ACCOUNT_ID}.intersection(
                principal.access_scope.account_ids
            )
        ):
            raise HTTPException(status_code=403)
        return personal_client_namespace(principal)

    @asynccontextmanager
    async def connected(self, *, timeout: int = 18) -> AsyncIterator[Any]:
        from fcntl import LOCK_EX, LOCK_NB, flock

        from telethon import TelegramClient  # type: ignore[import-untyped]
        from telethon.sessions import StringSession  # type: ignore[import-untyped]

        if self.connection_blocked:
            raise CommandRuntimeError("by_sender_disconnect_unconfirmed")
        config = self.config
        lock = os.open(
            config.vault / ".by-sender.lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600,
        )
        try:
            try:
                flock(lock, LOCK_EX | LOCK_NB)
            except BlockingIOError:
                raise CommandRuntimeError("by_sender_busy") from None
            saved = read_session_envelope(
                config.envelope_path, config.cipher, api_id=config.application.api_id,
                session_ref=config.session_ref,
            )
            if saved.owner_user_id != config.expected_owner_id:
                raise CommandRuntimeError("by_sender_owner_mismatch")
            client = TelegramClient(
                StringSession(saved.session), config.application.api_id,
                config.application.api_hash,
                receive_updates=False, catch_up=False, auto_reconnect=False, request_retries=0,
                connection_retries=0, flood_sleep_threshold=0, timeout=5,
                device_model="Gate BY M",
            )
            try:
                async with asyncio.timeout(timeout):
                    await client.connect()
                    verify_owner(
                        await client.get_me(), config.phone,
                        expected_by_id=config.expected_owner_id,
                    )
                    yield client
            finally:
                try:
                    await asyncio.wait_for(client.disconnect(), timeout=6)
                    self.connection_blocked = bool(client.is_connected())
                except Exception:
                    self.connection_blocked = True
        finally:
            os.close(lock)

    async def read(
        self, namespace: str, query: ByDialogsQuery | ByMessagesQuery,
    ) -> dict[str, Any]:
        owner_id = self.config.expected_owner_id
        assert owner_id is not None
        tokens = RxTokens(
            hmac.digest(self.token.encode(), b"gate-by-account-read-v1", "sha256"),
            owner_id, namespace,
        )

        async def read_page() -> dict[str, Any]:
            async with self.connected() as client:
                if isinstance(query, ByDialogsQuery):
                    catalog = await read_dialog_catalog(
                        client, query, tokens, owner_id=owner_id, by_id=None, bot_id=None,
                        include_channel_names=True,
                    )
                    return {"account": "BY", **catalog.model_dump(mode="json")}
                history = await read_dialog_history(
                    client, query.history_query(), tokens, owner_id=owner_id,
                    by_id=self.settings.gate_by_main_ru_user_id, bot_id=None, owner_account="by",
                )
                return {"account": "BY", **history.model_dump(mode="json")}

        return await self.read_admission.run(read_page)

    async def shared(
        self, namespace: str, name: str, arguments: Any, file_hosts: tuple[str, ...],
    ) -> dict[str, Any]:
        owner = self.config.expected_owner_id
        assert owner is not None
        query = MT_INPUTS[name].model_validate(arguments)

        def key(purpose: str) -> bytes:
            return hmac.digest(self.token.encode(), ("mtproto-by-v1/" + purpose).encode(), "sha256")

        async def use_by[T](action: Callable[[TelegramRuText], Awaitable[T]]) -> T:
            seconds = mtproto_large.SESSION_SECONDS if mtproto_large.extended() else 26
            connection = (self.connected(timeout=seconds)
                          if name in {"media_execute", "media_result"} else self.connected())
            async with connection as client:
                tg = TelegramRuText(
                    client, owner_id=owner, by_id=self.settings.gate_by_main_ru_user_id,
                    group_id=None,
                )
                tg.excluded_id = self.settings.gate_by_excluded_user_id
                tg.excluded_username = self.settings.gate_by_excluded_username.get_secret_value()
                return await action(tg)

        session = MtSession(
            "BY", owner, namespace,
            RxTokens(hmac.digest(self.token.encode(), b"gate-by-account-read-v1", "sha256"),
                     owner, namespace),
            key, use_by, self.read_admission,
            file_hosts,
        )
        if name in READS:
            return await session.run(name, query, None)
        scope = ByScope(uuid5(NAMESPACE_URL, f"gate/mtproto/by/{owner}"),
                        sha256(self.owner.encode()).hexdigest())
        async with by_store(self.config.vault / "by-operations.sqlite3", scope,
                            base64.urlsafe_b64encode(key("journal"))) as store:
            return await session.run(name, query, store)

    async def resolve(self, client: Any, recipient: str) -> tuple[int, int]:
        from telethon import functions, types

        if recipient == "saved_messages":
            assert self.config.expected_owner_id is not None
            return self.config.expected_owner_id, 0
        main_ru_username = self.settings.gate_by_main_ru_username.get_secret_value()
        main_ru_id = self.settings.gate_by_main_ru_user_id
        username = recipient
        if recipient == OWNER_MAIN_RU:
            if not re.fullmatch(BY_USERNAME_PATTERN, main_ru_username) or main_ru_id is None:
                raise CommandRuntimeError("by_sender_main_ru_not_configured")
            username = main_ru_username
        excluded = self.settings.gate_by_excluded_username.get_secret_value()
        if username.casefold() == excluded.casefold():
            raise CommandRuntimeError("by_sender_recipient_excluded")
        result = await client(functions.contacts.ResolveUsernameRequest(username[1:]))
        for user in result.users:
            if (
                isinstance(result.peer, types.PeerUser)
                and isinstance(user, types.User)
                and user.id == result.peer.user_id
                and type(user.access_hash) is int and user.access_hash
                and not (user.deleted or user.is_self)
            ):
                if user.id == self.settings.gate_by_excluded_user_id:
                    raise CommandRuntimeError("by_sender_recipient_excluded")
                if (
                    main_ru_id is not None and username.casefold() == main_ru_username.casefold()
                    and user.id != main_ru_id
                ):
                    raise CommandRuntimeError("by_sender_recipient_changed")
                return user.id, user.access_hash
        raise CommandRuntimeError("by_sender_recipient_not_available")

    async def prepare(self, namespace: str, query: SenderPrepare) -> dict[str, Any]:
        assert query.recipient is not None
        recipient = query.recipient.casefold()
        async with self.connected() as client:
            peer_id, access_hash = await self.resolve(client, recipient)
        sender_id = self.config.expected_owner_id
        fingerprint = sha256(
            json.dumps([sender_id, recipient, peer_id, query.text], ensure_ascii=False).encode()
        ).hexdigest()
        row = self.store.prepare(
            namespace, query.request_key, fingerprint, secrets.randbelow(2**63 - 1) + 1,
            {
                "sender_id": sender_id, "recipient": recipient,
                "peer_id": peer_id, "access_hash": access_hash,
                "text": query.text,
            },
        )
        state = self.store.public(row)
        if state["state"] == "prepared":
            preview = {"account": "BY", "recipient": recipient, "text": query.text}
            if self.settings.gate_by_account_label:
                preview["account_label"] = self.settings.gate_by_account_label
            if recipient == OWNER_MAIN_RU:
                preview["recipient_username"] = (
                    self.settings.gate_by_main_ru_username.get_secret_value()
                )
                if self.settings.gate_by_main_ru_label:
                    preview["recipient_label"] = self.settings.gate_by_main_ru_label
            state.update(preview=preview, approval=self.store.approval(row))
        return state

    async def readback(
        self, client: Any, row: sqlite3.Row, draft: dict[str, Any],
    ) -> dict[str, Any]:
        from telethon import types

        peer = self.input_peer(draft)
        try:
            item = await client.get_messages(peer, ids=row["message_id"])
            if (
                isinstance(item, types.Message) and item.id == row["message_id"]
                and getattr(item.peer_id, "user_id", None) == draft["peer_id"]
                and item.message == draft["text"] and not item.media
                and (item.out or draft["recipient"] == "saved_messages")
                and isinstance(item.date, datetime) and item.date.utcoffset() is not None
            ):
                row = self.store.verify(row["operation_id"], item.date.isoformat())
        except Exception:
            # The acknowledgement already exists. Readback failure never permits a new send.
            pass
        return self.store.public(row)

    @staticmethod
    def input_peer(draft: dict[str, Any]) -> Any:
        from telethon import types

        if draft["recipient"] == "saved_messages":
            return types.InputPeerSelf()
        return types.InputPeerUser(draft["peer_id"], draft["access_hash"])

    async def execute(self, namespace: str, query: SenderExecute) -> dict[str, Any]:
        from telethon import functions

        row = self.store.authorized(namespace, query.approval.get_secret_value())
        public = self.store.public(row)
        if public["state"] != "prepared":
            return public
        draft = self.store.draft(row)
        if draft["sender_id"] != self.config.expected_owner_id:
            raise CommandRuntimeError("by_sender_owner_mismatch")
        operation = row["operation_id"]
        async with self.connected() as client:
            target, _ = await self.resolve(client, draft["recipient"])
            if target != draft["peer_id"]:
                raise CommandRuntimeError("by_sender_recipient_changed")
            request = functions.messages.SendMessageRequest(
                peer=self.input_peer(draft), message=draft["text"],
                random_id=row["random_id"], no_webpage=True,
            )
            armed = self.store.arm(namespace, operation)
            if armed is None:
                return self.store.public(self.store.result(namespace, operation))
            try:
                response = await client(request)
                confirmed = _confirmed_message_id(response, armed["random_id"])
                if confirmed is not None:
                    accepted = self.store.acknowledge(operation, confirmed)
                    return await self.readback(client, accepted, draft)
            except Exception:
                pass
            self.store.uncertain(operation)
            return self.store.public(self.store.result(namespace, operation))

    async def result(self, namespace: str, query: SenderResult) -> dict[str, Any]:
        row = self.store.result(namespace, query.operation_id)
        if row["state"] == "accepted":
            draft = self.store.draft(row)
            if draft["sender_id"] != self.config.expected_owner_id:
                raise CommandRuntimeError("by_sender_owner_mismatch")
            try:
                async with self.connected() as client:
                    return await self.readback(client, row, draft)
            except Exception:
                pass
        return self.store.public(row)


@router.post(MT_PATH, include_in_schema=False)
async def mtproto_by(request: Request) -> dict[str, Any]:
    runtime: BySender | None = getattr(request.app.state, "by_sender", None)
    if runtime is None:
        raise HTTPException(status_code=404)
    namespace = await runtime.authorize(request)
    body = await read_mcp_payload(request, limit=512 * 1024)
    name = body.get("tool")
    if not isinstance(name, str) or name not in MT_INPUTS or set(body) != {"tool", "arguments"}:
        raise HTTPException(status_code=422)
    try:
        async with asyncio.timeout(44):
            hosts = tuple(request.headers.get("X-Gate-Work-Hosts", "").split(","))
            if isinstance(body["arguments"], dict) and body["arguments"].get("files"):
                if not all(valid_work_file_host(host) for host in hosts):
                    raise HTTPException(422)
            body["arguments"] = search_arguments(
                name, body["arguments"], request.headers.get("X-Gate-Search-Window")
            )
            value = await mtproto_large.worker_call(
                name, runtime.shared(namespace, name, body["arguments"], hosts),
            )
            return {**value, "account": "BY"}
    except RuReadLimited as limited:
        return {"error": "mtproto_rate_limited", "retry_after": limited.retry_after}
    except CommandRuntimeError as exc:
        return {"error": safe_code(exc)}
    except Exception:
        return {"error": "mtproto_unavailable"}


@router.post(BY_SENDER_PATH, include_in_schema=False)
async def by_account(request: Request) -> dict[str, Any]:
    runtime: BySender | None = getattr(request.app.state, "by_sender", None)
    if runtime is None:
        raise HTTPException(status_code=404)
    namespace = await runtime.authorize(request)
    body = await read_mcp_payload(request, limit=32768)
    name = body.get("tool")
    if not isinstance(name, str):
        raise HTTPException(status_code=422)
    model = BY_READER_INPUTS.get(name) or SENDER_INPUTS.get(name)
    if model is None:
        raise HTTPException(status_code=422)
    try:
        query = model.model_validate(body.get("arguments"))
    except ValidationError:
        raise HTTPException(status_code=422) from None
    if isinstance(query, (ByDialogsQuery, ByMessagesQuery)):
        try:
            return await runtime.read(namespace, query)
        except RuReadLimited as exc:
            return {"error": "by_reader_rate_limited", "retry_after": exc.retry_after}
        except CommandRuntimeError as exc:
            return {"error": str(exc)}
        except Exception:
            return {"error": "by_reader_unavailable"}
    assert isinstance(query, (SenderPrepare, SenderExecute, SenderResult))
    if query.account != "BY":
        raise HTTPException(status_code=422)
    try:
        if isinstance(query, SenderPrepare):
            return await runtime.prepare(namespace, query)
        if isinstance(query, SenderExecute):
            return await runtime.execute(namespace, query)
        assert isinstance(query, SenderResult)
        return await runtime.result(namespace, query)
    except CommandRuntimeError as exc:
        return {"error": str(exc)}
    except (OSError, sqlite3.Error, InvalidToken, PersonalTelegramTransportError, ValueError):
        return {"error": "by_sender_unavailable"}
    except Exception:
        return {"error": "by_sender_provider_unavailable"}
