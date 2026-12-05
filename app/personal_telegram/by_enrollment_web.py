"""Protected enrollment for the owner's separate Telegram BY account."""

from __future__ import annotations

import asyncio
import os
import re
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager, suppress
from pathlib import Path
from uuid import UUID

from cryptography.fernet import Fernet
from fastapi import FastAPI

from app.personal_telegram.cloud_worker import TelegramApplication
from app.personal_telegram.s2_enrollment_web import (
    Config,
    Enrollment,
    enrollment_router,
    health,
)
from app.personal_telegram.s2_session_vault import SERVICE_ID as RU_SERVICE_ID

VAULT = Path("/gate-by-vault")


def vault_is_mounted() -> bool:
    try:
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return False
    return any(len(parts) > 4 and parts[4] == str(VAULT) for parts in map(str.split, mounts))


def read_config(environment: Mapping[str, str]) -> Config | None:
    if environment.get("GATE_BY_ENROLLMENT_ENABLED") != "true":
        return None

    domain = environment.get("RAILWAY_PUBLIC_DOMAIN", "")
    phone = environment.get("GATE_BY_OWNER_PHONE", "")
    access = environment.get("GATE_BY_ENROLLMENT_ACCESS_KEY", "")
    if (
        not re.fullmatch(r"[a-z0-9-]+\.up\.railway\.app", domain)
        or not re.fullmatch(r"\+375[0-9]{9}", phone)
        or not re.fullmatch(r"[A-Za-z0-9_-]{43}", access)
        or environment.get("RAILWAY_ENVIRONMENT_NAME") != "staging"
        or environment.get("RAILWAY_VOLUME_MOUNT_PATH") != str(VAULT)
    ):
        return None

    try:
        project = UUID(environment["RAILWAY_PROJECT_ID"])
        service = UUID(environment["RAILWAY_SERVICE_ID"])
        if (
            project != UUID(environment["GATE_BY_ENROLLMENT_PROJECT_ID"])
            or service != UUID(environment["GATE_BY_ENROLLMENT_SERVICE_ID"])
            or service == UUID(RU_SERVICE_ID)
            or not vault_is_mounted()
        ):
            return None
        application = TelegramApplication(
            int(environment["GATE_BY_TELEGRAM_API_ID"]),
            environment["GATE_BY_TELEGRAM_API_HASH"],
        )
        application.validate()
        owner_id = int(environment["GATE_BY_EXPECTED_TELEGRAM_USER_ID"])
        if not 0 < owner_id < 2**63:
            return None
        cipher = Fernet(environment["GATE_BY_SESSION_KEY"].encode("ascii"))
    except (KeyError, ValueError, RuntimeError):
        return None

    return Config(
        application, phone[1:], access, cipher, f"https://{domain}", VAULT,
        account="BY", expected_owner_id=owner_id,
    )


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    config = read_config(os.environ)
    current = Enrollment(config) if config else None
    app.state.enrollment = current
    try:
        yield
    finally:
        if current and current.task and not current.task.done():
            current.task.cancel()
            with suppress(asyncio.CancelledError):
                await current.task


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.state.enrollment_account = "BY"
app.add_api_route("/health", health, methods=["GET"])
app.include_router(enrollment_router)
