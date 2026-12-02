"""Explicit staging composition for one owner-approved RU Saved Messages operation."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any, ClassVar, Literal
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import Field, ValidationError, model_validator
from pydantic_settings import SettingsConfigDict
from sqlalchemy import func, select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.personal_telegram_transport import PersonalTelegramTransportError
from app.core.mcp_security import Principal
from app.infrastructure.database import database_runtime_lifespan
from app.infrastructure.personal_telegram_fence import SqlPersonalTelegramSendFence
from app.models.domain import Account
from app.personal_telegram.cloud_worker import (
    RuCloudWorker,
    TelegramApplication,
    TelethonRuntimeClient,
    WorkerExit,
)
from app.personal_telegram.command_scope import (
    CommandDelegation,
    CommandRuntimeError,
    PeerIdentity,
    oauth_client_namespace,
    utc_now,
)
from app.personal_telegram.command_store import (
    RuntimeBindingRow,
    RuntimeOperationRow,
    _operation_permit,
    _utc,
)
from app.personal_telegram.runtime_cli import RuntimeSettings, require_s2_database, run_worker
from app.personal_telegram.s2_session_vault import open_runtime_s2_session
from app.personal_telegram.saved_messages_dispatch import (
    SavedMessagesApproval,
    SavedMessagesDispatcher,
)
from app.personal_telegram.work_stage import StageJournal, StageSettings

S3_MIGRATION = "0128_gate_personal_readback"


class S3StageSettings(StageSettings):
    model_config = SettingsConfigDict(
        env_prefix="GATE_PERSONAL_S3_STAGE_", hide_input_in_errors=True
    )
    allow_unarmed: ClassVar[bool] = True
    approval_error: ClassVar[str] = "s3_exact_approval_required"

    enabled: bool = False
    expected_provider_owner: int = Field(gt=0, lt=2**63)
    source_revision: str = Field(pattern=r"^[a-f0-9]{40}$")

    @model_validator(mode="after")
    def validate_s3(self) -> S3StageSettings:
        if (
            self.environment != "staging"
            or self.file_host
            or self.s2_status_url
            or urlsplit(self.resource).hostname
            in {
                "gate-mtproto-s1-staging.up.railway.app",
                "gate-ru-enrollment-staging.up.railway.app",
            }
        ):
            raise ValueError("S3 requires the dedicated staging route")
        try:
            require_s2_database(self.database_url.get_secret_value())
        except CommandRuntimeError:
            raise ValueError("S3 requires the isolated RU staging database") from None
        if (
            self.approval_ref is not None
            and re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", self.approval_ref) is None
        ):
            raise ValueError("S3 approval reference is invalid")
        return self

    def key(self, purpose: str) -> bytes:
        return super().key("s3/" + purpose)

    def require_enabled(self) -> None:
        if not self.enabled:
            raise CommandRuntimeError("s3_stage_disabled")

    def require_source(self, environment: Mapping[str, str]) -> None:
        if environment.get("RAILWAY_GIT_COMMIT_SHA") != self.source_revision:
            raise CommandRuntimeError("s3_source_revision_mismatch")


def load_s3_stage() -> S3StageSettings:
    if os.environ.get("GATE_PERSONAL_S3_STAGE_ENABLED") != "true":
        raise CommandRuntimeError("s3_stage_disabled")
    config = S3StageSettings()  # type: ignore[call-arg]
    config.require_source(os.environ)
    return config


class S3StageJournal(StageJournal):
    def __init__(self, sessions: async_sessionmaker[AsyncSession], config: S3StageSettings) -> None:
        config.require_enabled()
        grant = None
        if config.approval_ready:
            grant_id, expires_at, _ = config.approval_bundle()
            grant = CommandDelegation(
                grant_id,
                config.scope(),
                oauth_client_namespace(config.issuer, config.client_id),
                frozenset({"send_text"}),
                frozenset({PeerIdentity("self", config.expected_provider_owner).key}),
                expires_at,
            )
        super().__init__(
            sessions,
            config,
            peer=PeerIdentity("self", config.expected_provider_owner),
            grant=grant,
            allow_unarmed=True,
        )
        self.approval_ref = config.approval_ref
        self.source_revision = config.source_revision
        self.approval_ready = config.approval_ready

    async def readiness(self, *, principal: Principal) -> dict[str, Any]:
        result = await super().readiness(principal=principal)
        result["blockers"][0] = "s3_separate_operator_worker_required"
        result["approval_ready"] = self.approval_ready
        if not self.approval_ready:
            result["blockers"] = [
                blocker for blocker in result["blockers"] if blocker != "exact_approval_required"
            ]
            result["blockers"].append("s3_exact_approval_required")
        return result

    def require_approval(self) -> CommandDelegation:
        if not self.approval_ready or self.grant is None or self.approval_ref is None:
            raise CommandRuntimeError("s3_exact_approval_required")
        return self.grant

    async def prepare(self, **kwargs: Any) -> dict[str, Any]:
        await self.check_binding()
        self.require_approval()
        return await super().prepare(**kwargs)

    async def execute(self, **kwargs: Any) -> dict[str, Any]:
        await self.check_binding()
        self.require_approval()
        return await super().execute(**kwargs)

    async def cancel(self, **kwargs: Any) -> dict[str, Any]:
        await self.check_binding()
        self.require_approval()
        return await super().cancel(**kwargs)

    async def check_binding(self) -> None:
        async with self.store.sessions() as session:
            heads = (await session.scalars(text("SELECT version_num FROM alembic_version"))).all()
            if list(heads) != [S3_MIGRATION]:
                raise CommandRuntimeError("s3_stage_schema_mismatch")
            binding = await session.scalar(
                select(RuntimeBindingRow.id).where(
                    RuntimeBindingRow.id == self.scope.binding_id,
                    RuntimeBindingRow.account_id == str(self.scope.account_id),
                    RuntimeBindingRow.workspace == self.scope.workspace,
                    RuntimeBindingRow.owner_subject == self.scope.owner_subject,
                    RuntimeBindingRow.custody_state == "prepared",
                )
            )
            if binding is None:
                raise CommandRuntimeError("s3_prepared_binding_required")
            account = await session.scalar(
                select(Account.id).where(
                    Account.id == self.scope.account_id,
                    Account.telegram_user_id == self.peer.provider_id,
                    func.lower(Account.owner).in_(("mark", "mark-personal")),
                    Account.is_active.is_(True),
                    Account.send_enabled.is_(True),
                )
            )
            if account is None:
                raise CommandRuntimeError("s3_account_pin_mismatch")

    async def check_queued(
        self, approval: SavedMessagesApproval, *, readback_only: bool = False
    ) -> datetime:
        grant = self.require_approval()
        now = utc_now()
        if (
            approval.approval_ref != self.approval_ref
            or (not readback_only and approval.source_revision != self.source_revision)
        ):
            raise CommandRuntimeError("s3_permit_scope_mismatch")
        if not now < approval.expires_at <= grant.expires_at:
            raise CommandRuntimeError("s3_approval_window_invalid")
        async with self.store.sessions.begin() as session:
            row = await session.get(RuntimeOperationRow, approval.operation_id)
            if (
                row is None
                or row.binding_id != self.scope.binding_id
                or row.owner_subject != self.scope.owner_subject
                or row.client_namespace != grant.client_namespace
                or row.delegation_id != approval.delegation_id
                or row.delegation_id != grant.delegation_id
                or row.capability != "send_text"
                or row.peer_key != self.peer.key
                or not (
                    (not readback_only and row.state == "queued")
                    or (
                        row.state == "unknown"
                        and row.error_code == "saved_message_readback_pending"
                    )
                )
                or _utc(row.expires_at) <= now
            ):
                raise CommandRuntimeError("s3_approved_operation_not_queued")
            payload = self.payload_cipher.unseal(self.scope, row.id, row.payload_ciphertext)
            message = payload.get("text")
            if (
                set(payload) != {"text"}
                or not isinstance(message, str)
                or hashlib.sha256(message.encode()).hexdigest() != approval.text_sha256
            ):
                raise CommandRuntimeError("s3_approved_text_mismatch")
            await self.grants.for_operation(
                session,
                owner_subject=row.owner_subject,
                client_namespace=row.client_namespace,
                delegation_id=row.delegation_id,
                capability=row.capability,
                peer=self.peer,
                now=now,
                approval_ref=approval.approval_ref,
            )
            if readback_only:
                if row.attempt_id is None or _operation_permit(row) != approval.permit():
                    raise CommandRuntimeError("saved_message_readback_scope_denied")
                return min(approval.expires_at, _utc(row.expires_at))
        permit_deadline = await self.store.install_permit(
            approval.operation_id,
            permit=approval.permit(),
            now=now,
        )
        return min(permit_deadline, approval.expires_at, _utc(row.expires_at))


async def run_stage(
    action: Literal["validate", "preflight", "provision", "run-one"],
    config: S3StageSettings,
    environment: Mapping[str, str],
    *,
    approval: SavedMessagesApproval | None = None,
    readback_only: bool = False,
    worker_runner: Callable[[RuCloudWorker, float], Awaitable[WorkerExit]] = run_worker,
    expected_session_generation: int | None = None,
) -> dict[str, Any]:
    config.require_enabled()
    config.require_source(environment)
    if action == "validate":
        return {
            "account": "RU",
            "state": "configuration_valid",
            "source_revision": config.source_revision,
            "approval_ready": config.approval_ready,
            "provider_calls": 0,
        }
    if action in {"provision", "run-one"}:
        config.approval_bundle()
    if action == "run-one":
        if approval is None:
            raise CommandRuntimeError("s3_exact_operation_required")
        if environment.get("GATE_PERSONAL_RUNTIME_ENABLED") != "true":
            raise CommandRuntimeError("s3_worker_disabled")
    dsn = config.database_url.get_secret_value()
    async with database_runtime_lifespan(dsn) as db:
        journal = S3StageJournal(db.session_factory, config)
        journal.store.expected_session_generation = expected_session_generation
        await journal.check_binding()
        if action == "preflight":
            return {
                "account": "RU",
                "state": "journal_ready",
                "source_revision": config.source_revision,
                "approval_ready": config.approval_ready,
                "provider_calls": 0,
            }
        if action == "provision":
            grant = journal.require_approval()
            assert journal.approval_ref is not None
            await journal.grants.install_approved_grant(
                grant, approval_ref=journal.approval_ref, now=utc_now()
            )
            return {
                "account": "RU",
                "state": "grant_prepared",
                "source_revision": config.source_revision,
                "approval_ready": True,
                "provider_calls": 0,
            }
        if approval is None:
            raise CommandRuntimeError("s3_exact_operation_required")
        deadline = await journal.check_queued(approval, readback_only=readback_only)
        runtime, application = enrolled_runtime(config, environment)
        seconds = min(300, (deadline - utc_now()).total_seconds())
        if seconds <= 0:
            raise CommandRuntimeError("s3_approval_window_invalid")
        worker = RuCloudWorker(
            store=journal.store,
            cipher=runtime.cipher(),
            expected_provider_user_id=runtime.expected_provider_owner,
            client_factory=lambda session: TelethonRuntimeClient(session, application),
            enabled=True,
            startup_timeout=min(10, seconds),
            saved_messages=SavedMessagesDispatcher(
                approval,
                SqlPersonalTelegramSendFence(db.session_factory, enabled=True),
                readback_only=readback_only,
            ),
        )
        outcome = await worker_runner(worker, seconds)
        return {
            "account": "RU",
            "state": outcome.state,
            "error_code": outcome.code,
            "source_revision": config.source_revision,
        }


def enrolled_runtime(
    config: S3StageSettings, environment: Mapping[str, str]
) -> tuple[RuntimeSettings, TelegramApplication]:
    vault = open_runtime_s2_session(environment)
    runtime = RuntimeSettings(expected_provider_owner=vault.owner_user_id)  # type: ignore[call-arg]
    if (
        not runtime.enabled
        or runtime.scope() != config.scope()
        or runtime.database_url.get_secret_value() != config.database_url.get_secret_value()
        or vault.api_id != runtime.api_id
        or vault.owner_user_id != config.expected_provider_owner
    ):
        raise CommandRuntimeError("s3_worker_binding_mismatch")
    application = TelegramApplication(runtime.api_id, runtime.api_hash.get_secret_value())
    application.validate()
    return runtime, application


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("validate", "preflight", "provision", "run-one"))
    parser.add_argument("--operation-ref")
    parser.add_argument("--text-sha256")
    parser.add_argument("--expires-at")
    parser.add_argument("--approval-ref")
    parser.add_argument("--source-revision")
    args = parser.parse_args()
    try:
        config = load_s3_stage()
        approval = None
        if args.action == "run-one":
            if (
                args.operation_ref is None
                or re.fullmatch(r"operation_[0-9a-f]{32}", args.operation_ref) is None
                or args.text_sha256 is None
                or args.expires_at is None
                or args.approval_ref is None
                or args.source_revision is None
            ):
                raise CommandRuntimeError("s3_exact_operation_required")
            grant_id, _, _ = config.approval_bundle()
            approval = SavedMessagesApproval(
                UUID(hex=args.operation_ref.removeprefix("operation_")),
                grant_id,
                args.text_sha256,
                datetime.fromisoformat(args.expires_at),
                args.approval_ref,
                args.source_revision,
            )
        outcome = asyncio.run(run_stage(args.action, config, os.environ, approval=approval))
    except (CommandRuntimeError, PersonalTelegramTransportError) as exc:
        outcome = {"account": "RU", "state": "failed", "error_code": str(exc)}
    except (SQLAlchemyError, ValidationError, OSError, ValueError, TimeoutError):
        outcome = {"account": "RU", "state": "failed", "error_code": "s3_configuration_failed"}
    print(json.dumps(outcome, sort_keys=True))
    if outcome.get("state") in {"failed", "blocked"}:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
