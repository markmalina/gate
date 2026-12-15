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

from app.personal_telegram.by_sender_worker import BySender
from app.personal_telegram.by_sender_worker import router as sender_router
from app.personal_telegram.cloud_worker import TelegramApplication
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.s2_enrollment_web import (
    BY_PHONE,
    LOG,
    Config,
    Enrollment,
    enrollment_router,
    health,
    verify_saved_session,
)
from app.personal_telegram.s2_session_vault import SERVICE_ID as RU_SERVICE_ID
from app.personal_telegram.sender_contract import BY_SENDER_ENABLED

VAULT = Path("/gate-by-vault")
ENABLED = "GATE_BY_ENROLLMENT_ENABLED"
VERIFY_SAVED_SESSION = "GATE_BY_VERIFY_SAVED_SESSION"


def vault_is_mounted() -> bool:
    try:
        mounts = Path("/proc/self/mountinfo").read_text().splitlines()
    except OSError:
        return False
    return any(len(parts) > 4 and parts[4] == str(VAULT) for parts in map(str.split, mounts))


def read_config(environment: Mapping[str, str]) -> Config | None:
    if (
        environment.get(ENABLED) != "true"
        and not environment.get(VERIFY_SAVED_SESSION)
        and environment.get(BY_SENDER_ENABLED) != "true"
    ):
        return None

    domain = environment.get("RAILWAY_PUBLIC_DOMAIN", "")
    phone = environment.get("GATE_BY_OWNER_PHONE", "")
    access = environment.get("GATE_BY_ENROLLMENT_ACCESS_KEY", "")
    if (
        not re.fullmatch(r"[a-z0-9-]+\.up\.railway\.app", domain)
        or phone and not BY_PHONE.fullmatch(phone)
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
    enrollment_enabled = os.getenv(ENABLED) == "true"
    current = Enrollment(config) if config and enrollment_enabled else None
    app.state.enrollment = current
    if enrollment_enabled:
        if current is None:
            LOG.info("s2_by_enrollment_configuration_missing")
        elif current.enrolled:
            LOG.info("s2_by_saved_session_present")
        else:
            LOG.info("s2_by_enrollment_ready")
    run_id = os.getenv(VERIFY_SAVED_SESSION, "")
    app.state.by_sender = None
    if os.getenv(BY_SENDER_ENABLED) == "true":
        if config is not None and not enrollment_enabled and not run_id:
            try:
                app.state.by_sender = BySender.load(config, os.environ)
            except (CommandRuntimeError, ValueError):
                LOG.warning("by_sender_binding_incomplete")
            else:
                LOG.info("by_sender_route_ready")
        else:
            LOG.warning("by_sender_competing_mode_or_binding_incomplete")
    probe = (
        asyncio.create_task(verify_saved_session(config, run_id)) if config and run_id else None
    )
    try:
        yield
    finally:
        if current and current.task and not current.task.done():
            current.task.cancel()
            with suppress(asyncio.CancelledError):
                await current.task
        if probe is not None and not probe.done():
            probe.cancel()
            with suppress(asyncio.CancelledError):
                await probe


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.state.enrollment_account = "BY"
app.add_api_route("/health", health, methods=["GET"])
app.include_router(enrollment_router)
app.include_router(sender_router)
