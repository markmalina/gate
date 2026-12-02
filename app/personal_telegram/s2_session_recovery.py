"""Operator-only activation of an owner-confirmed RU session on the existing volume."""

from __future__ import annotations

import asyncio
import json
import os
import re
import struct
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from cryptography.fernet import Fernet
from pydantic import ValidationError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.application.personal_telegram_transport import PersonalTelegramTransportError
from app.infrastructure.database import database_runtime_lifespan
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.command_store import CommandPayloadCipher, SqlCommandStore
from app.personal_telegram.product_bridge import (
    COMPETING_MODES,
    load_product_settings,
)
from app.personal_telegram.runtime_cli import RuntimeSettings
from app.personal_telegram.s2_session_vault import (
    RECOVERY_GENERATION,
    VAULT,
    read_recovery_session,
    recovery_session_ref,
)
from app.personal_telegram.s3_stage import enrolled_runtime


@dataclass(frozen=True, slots=True, repr=False)
class SessionRecovery:
    runtime: RuntimeSettings
    expected_generation: int

    @classmethod
    def read(cls, environment: Mapping[str, str]) -> SessionRecovery:
        generation = environment.get(RECOVERY_GENERATION, "")
        if (
            environment.get("GATE_PERSONAL_PRODUCT_ENABLED") != "false"
            or environment.get("GATE_PERSONAL_S3_STAGE_ENABLED", "").lower() not in {"", "false"}
            or any(environment.get(key, "").lower() not in {"", "false"} for key in COMPETING_MODES)
            or not re.fullmatch(r"[1-9][0-9]{0,9}", generation)
            or int(generation) >= 2**31 - 1
        ):
            raise CommandRuntimeError("ru_recovery_configuration_invalid")
        product = load_product_settings(environment)
        product.require_source(environment)
        runtime, _ = enrolled_runtime(product, environment)
        return cls(runtime, int(generation))

    @property
    def session_ref(self) -> str:
        return recovery_session_ref(self.runtime.binding_id, self.expected_generation)

    def require_owner(self, owner_id: int) -> None:
        if owner_id != self.runtime.expected_provider_owner:
            raise CommandRuntimeError("ru_recovery_owner_mismatch")

    def _store(self, sessions: async_sessionmaker[AsyncSession]) -> SqlCommandStore:
        return SqlCommandStore(
            sessions,
            scope=self.runtime.scope(),
            payload_cipher=CommandPayloadCipher(self.runtime.command_key.get_secret_value().encode()),
        )

    async def preflight(self) -> None:
        async with asyncio.timeout(5), database_runtime_lifespan(
            self.runtime.database_url.get_secret_value(),
        ) as database:
            await self._store(database.session_factory).require_recovery_ready(
                self.expected_generation, cipher=self.runtime.cipher(),
            )

    def _candidate(self, vault: Path, cipher: Fernet) -> str:
        from telethon.sessions import StringSession  # type: ignore[import-untyped]

        snapshot = read_recovery_session(
            vault, cipher, api_id=self.runtime.api_id,
            binding_id=self.runtime.binding_id, expected_generation=self.expected_generation,
        )
        self.require_owner(snapshot.owner_user_id)
        try:
            if StringSession(snapshot.session).auth_key is None:
                raise ValueError
        except (ValueError, TypeError, struct.error):
            raise CommandRuntimeError("ru_recovery_candidate_invalid") from None
        return snapshot.session

    async def activated(self, vault: Path, cipher: Fernet) -> bool:
        session_value = self._candidate(vault, cipher)
        async with asyncio.timeout(5), database_runtime_lifespan(
            self.runtime.database_url.get_secret_value(),
        ) as database:
            return await self._store(database.session_factory).recovery_activated(
                cipher=self.runtime.cipher(),
                session_value=session_value,
                expected_generation=self.expected_generation,
            )

    async def apply(self, vault: Path, cipher: Fernet) -> int:
        session_value = self._candidate(vault, cipher)
        async with asyncio.timeout(15), database_runtime_lifespan(
            self.runtime.database_url.get_secret_value(),
        ) as database:
            return await self._store(database.session_factory).replace_disconnected_session(
                cipher=self.runtime.cipher(),
                session_value=session_value,
                expected_generation=self.expected_generation,
            )


async def run(environment: Mapping[str, str]) -> dict[str, object]:
    recovery = SessionRecovery.read(environment)
    try:
        cipher = Fernet(environment["GATE_S2_SESSION_KEY"].encode("ascii"))
    except (KeyError, ValueError, UnicodeError):
        raise CommandRuntimeError("s2_vault_binding_invalid") from None
    generation = await recovery.apply(VAULT, cipher)
    return {"account": "RU", "state": "replaced", "session_generation": generation}


def main() -> None:
    try:
        outcome = asyncio.run(run(os.environ))
    except (CommandRuntimeError, PersonalTelegramTransportError) as exc:
        outcome = {"account": "RU", "state": "failed", "error_code": str(exc)}
    except (OSError, SQLAlchemyError, ValidationError, ValueError, TimeoutError):
        outcome = {"account": "RU", "state": "failed", "error_code": "ru_recovery_unavailable"}
    print(json.dumps(outcome, sort_keys=True))
    if outcome["state"] == "failed":
        raise SystemExit(1)


if __name__ == "__main__":
    main()
