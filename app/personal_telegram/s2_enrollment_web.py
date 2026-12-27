"""One-owner, one-time MTProto enrollment on the isolated S2 stand."""

from __future__ import annotations

import asyncio
import io
import json
import logging
import os
import re
import secrets
import sys
from collections import deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from importlib import import_module
from math import ceil
from pathlib import Path
from time import monotonic
from typing import Any, Literal
from urllib.parse import parse_qs

from cryptography.fernet import Fernet
from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from sqlalchemy.exc import SQLAlchemyError
from telethon import TelegramClient  # type: ignore[import-untyped]
from telethon.errors import (  # type: ignore[import-untyped]
    FloodWaitError,
    PasswordHashInvalidError,
    PhoneCodeExpiredError,
    PhoneCodeInvalidError,
    SessionPasswordNeededError,
)
from telethon.sessions import StringSession  # type: ignore[import-untyped]
from telethon.tl.types.auth import (  # type: ignore[import-untyped]
    SentCode,
    SentCodeTypeApp,
    SentCodeTypeEmailCode,
    SentCodeTypeSms,
)

from app.application.personal_telegram_transport import PersonalTelegramTransportError
from app.personal_telegram.cloud_session import SCHEMA
from app.personal_telegram.cloud_worker import TelegramApplication
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.product_bridge import product_lifespan
from app.personal_telegram.product_bridge import router as product_router
from app.personal_telegram.runtime_cli import run as runtime_run
from app.personal_telegram.s2_lifecycle_canary import (
    run_s2_lifecycle_canary,
    start_s2_status_worker,
    stop_s2_status_worker,
)
from app.personal_telegram.s2_session_recovery import SessionRecovery
from app.personal_telegram.s2_session_vault import (
    ENVELOPE,
    RECOVERY_GENERATION,
    SESSION_REF,
    VAULT,
    BySessionLease,
    by_session_lock,
    read_s2_session,
    read_session_envelope,
    require_s2_mount,
)

COOKIE = "__Host-gate-s2"
BY_PHONE = re.compile(r"\+375[0-9]{9}")
BY_ATTEMPT_WINDOW_SECONDS = 600
MAX_ENROLLMENT_ATTEMPTS = 4
RECOVERY_CHECK_INTERVAL = 5
LOG = logging.getLogger("uvicorn.error")
HEADERS = {
    "Cache-Control": "no-store, private",
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; form-action 'self'; "
        "base-uri 'none'; frame-ancestors 'none'; style-src 'unsafe-inline'"
    ),
    # Document form POSTs need their same-origin Origin header for CSRF checks.
    "Referrer-Policy": "same-origin",
    "X-Content-Type-Options": "nosniff",
    "X-Robots-Tag": "noindex, nofollow",
}
STYLE = (
    "html{color-scheme:light dark}body{font:17px system-ui;max-width:36rem;"
    "margin:3rem auto;padding:1.25rem}input,button{font:inherit;padding:.5rem;"
    "margin:.5rem 0}img{width: min(90%,320px);display:block;background:white}"
)
ACCESS = (
    '<form method="post" action="/unlock"><label>Ключ доступа к стенду'
    '<br><input name="access" type="password" required autocomplete="off" maxlength="128">'
    "</label><br><button>Открыть</button></form>"
)
START = (
    '<form method="post" action="/start-code"><button>Войти по коду</button></form>'
    '<form method="post" action="/start"><button>Показать QR</button></form>'
)
BY_START_WITH_PHONE = (
    '<form method="post" action="/start-code"><label>Номер Telegram BY'
    '<br><input name="phone" type="tel" autocomplete="tel" placeholder="+375…" '
    'required maxlength="13"></label><br><button>Войти по коду</button></form>'
    '<form method="post" action="/start"><button>Показать QR</button></form>'
)
CODE = (
    '<form method="post" action="/code"><label>Код входа'
    '<br><input name="code" type="password" inputmode="numeric" '
    'required autocomplete="one-time-code" maxlength="12"></label>'
    "<br><button>Подтвердить</button></form>"
)
PASSWORD = (
    '<form method="post" action="/confirm"><label>Пароль двухэтапной проверки Telegram'
    '<br><input name="password" type="password" required autocomplete="off" maxlength="256">'
    "</label><br><button>Подтвердить</button></form>"
)


@dataclass(frozen=True, slots=True, repr=False)
class Config:
    application: TelegramApplication
    phone: str
    access: str
    cipher: Fernet
    origin: str
    vault: Path
    status_token: str = ""
    recovery: SessionRecovery | None = None
    account: Literal["RU", "BY"] = "RU"
    expected_owner_id: int | None = None

    @property
    def session_ref(self) -> str:
        if self.account == "BY":
            return "session_gate_by"
        return self.recovery.session_ref if self.recovery else SESSION_REF

    @property
    def envelope_path(self) -> Path:
        if self.account == "BY":
            return self.vault / "by-session.bin"
        return self.vault / (f"{self.session_ref}.bin" if self.recovery else ENVELOPE)

    @classmethod
    def read(cls) -> Config | None:
        origin = os.getenv("RAILWAY_PUBLIC_DOMAIN", "")
        phone = os.getenv("GATE_S2_OWNER_PHONE", "")
        access = os.getenv("GATE_S2_ACCESS_KEY", "")
        status_token = os.getenv("GATE_S2_WORK_STATUS_TOKEN", "")
        if (
            not re.fullmatch(r"[a-z0-9-]+\.up\.railway\.app", origin)
            or not re.fullmatch(r"\+7[0-9]{10}", phone)
            or not re.fullmatch(r"[A-Za-z0-9_-]{43}", access)
            or status_token
            and not re.fullmatch(r"[A-Za-z0-9_-]{43}", status_token)
        ):
            return None
        try:
            require_s2_mount(os.environ)
            app = TelegramApplication(
                int(os.environ["GATE_PERSONAL_TELEGRAM_API_ID"]),
                os.environ["GATE_PERSONAL_TELEGRAM_API_HASH"],
            )
            app.validate()
            cipher = Fernet(os.environ["GATE_S2_SESSION_KEY"].encode("ascii"))
            recovery = SessionRecovery.read(os.environ) if os.getenv(RECOVERY_GENERATION) else None
        except (KeyError, ValueError, RuntimeError, OSError):
            return None
        if recovery is not None:
            status_token = ""
        return cls(
            app, phone[1:], access, cipher, f"https://{origin}", VAULT, status_token, recovery,
        )


def page(
    message: str, form: str = "", *, status: int = 200, refresh: bool = False,
    account: Literal["RU", "BY"] = "RU",
) -> HTMLResponse:
    refresh_tag = '<meta http-equiv="refresh" content="2;url=/">' if refresh else ""
    return HTMLResponse(
        '<!doctype html><html lang="ru"><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"{refresh_tag}<title>Gate · Telegram {account}</title><style>{STYLE}</style>"
        f"<main><h1>Gate · Telegram {account}</h1><p>{message}</p>{form}</main></html>",
        status_code=status,
        headers=HEADERS,
    )


def verify_owner(
    user: Any, expected_phone: str, *, expected_by_id: int | None = None,
) -> int:
    phone = getattr(user, "phone", None)
    if (
        user is None
        or getattr(user, "bot", True)
        or not getattr(user, "is_self", False)
        or type(getattr(user, "id", None)) is not int
        or user.id <= 0
        or not isinstance(phone, str)
        or (
            expected_by_id is not None
            and (user.id != expected_by_id or not BY_PHONE.fullmatch(f"+{phone}"))
        )
        or (expected_by_id is None and not expected_phone)
        or (expected_phone and not secrets.compare_digest(phone, expected_phone))
    ):
        raise ValueError("owner_mismatch")
    return int(user.id)


def save_envelope(config: Config, *, owner_id: int, session: str) -> None:
    if not session or len(session) > 4096:
        raise ValueError("session_unavailable")
    payload = {
        "schema": SCHEMA,
        "api_id": config.application.api_id,
        "owner_user_id": owner_id,
        "session_ref": config.session_ref,
        "session": session,
    }
    temporary = config.vault / f".enrollment-{secrets.token_hex(8)}"
    directory = os.open(config.vault, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "wb") as handle:
            handle.write(config.cipher.encrypt(json.dumps(payload).encode()))
            handle.flush()
            os.fsync(handle.fileno())
        os.link(temporary, config.envelope_path)
        try:
            os.fsync(directory)
        except OSError:
            config.envelope_path.unlink()
            raise
    finally:
        try:
            temporary.unlink(missing_ok=True)
        finally:
            os.close(directory)


async def verify_saved_session(config: Config, run_id: str) -> None:
    """Read the persisted envelope once per explicitly selected verification run."""
    event = f"s2_{config.account.lower()}_saved_session"
    if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", run_id):
        LOG.warning("%s_probe_invalid_run", event)
        return

    if config.account != "BY":
        await _probe_saved_session(config, run_id, event, None)
        return
    try:
        with by_session_lock(config.vault) as lease:
            if lease is None:
                LOG.warning("%s_probe_unavailable", event)
                return
            await _probe_saved_session(config, run_id, event, lease)
    except OSError:
        LOG.warning("%s_probe_unavailable", event)


async def _probe_saved_session(
    config: Config, run_id: str, event: str, lease: BySessionLease | None,
) -> None:
    try:
        if config.account == "BY":
            snapshot = read_session_envelope(
                config.envelope_path, config.cipher,
                api_id=config.application.api_id, session_ref=config.session_ref,
            )
            if snapshot.owner_user_id != config.expected_owner_id:
                raise PersonalTelegramTransportError("by_vault_identity_mismatch")
        else:
            snapshot = read_s2_session(
                config.vault, config.cipher, api_id=config.application.api_id,
            )
        with (config.vault / f".verify-{run_id}").open("xb") as claim:
            os.fsync(claim.fileno())
        descriptor = os.open(config.vault, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
    except FileExistsError:
        return
    except (OSError, PersonalTelegramTransportError):
        LOG.warning("%s_probe_unavailable", event)
        return

    client = None
    verified = False
    try:
        client = TelegramClient(
            StringSession(snapshot.session),
            config.application.api_id,
            config.application.api_hash,
            receive_updates=False,
            catch_up=False,
            auto_reconnect=False,
            request_retries=0,
            connection_retries=0,
            flood_sleep_threshold=0,
            timeout=5,
            device_model=f"Gate {config.account} S2",
            app_version="S2 saved session check",
        )
        owner_id = snapshot.owner_user_id
        del snapshot
        if lease is not None:
            lease.disconnect_pending = True
        async with asyncio.timeout(20):
            await client.connect()
            verified = verify_owner(
                await client.get_me(), config.phone, expected_by_id=config.expected_owner_id,
            ) == owner_id
    except Exception:
        LOG.warning("%s_probe_failed", event)
        return
    finally:
        if client is not None:
            try:
                await asyncio.wait_for(client.disconnect(), timeout=7)
                if lease is not None:
                    if client.is_connected() is not False:
                        raise CommandRuntimeError("session_disconnect_unconfirmed")
                    lease.disconnect_pending = False
            except Exception:
                LOG.warning("%s_probe_disconnect_failed", event)
                verified = False

    if verified:
        LOG.info("%s_verified_and_disconnected", event)
    else:
        LOG.warning("%s_probe_owner_mismatch", event)


class Enrollment:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.lock = asyncio.Lock()
        self.cookie = ""
        self.deadline = 0.0
        self.unlock_after = 0.0
        self.next_code_after = 0.0
        self.attempts = 0
        self.by_attempt_starts: deque[float] = deque()
        self.state = "ready"
        self.image: bytes | None = None
        self.code_length = 0
        self.code_hint = ""
        self.code: asyncio.Queue[str] = asyncio.Queue(1)
        self.password: asyncio.Queue[str] = asyncio.Queue(1)
        self.task: asyncio.Task[None] | None = None

    def authorized(self, cookie: str) -> bool:
        return bool(
            self.cookie
            and monotonic() < self.deadline
            and secrets.compare_digest(self.cookie, cookie)
        )

    @property
    def enrolled(self) -> bool:
        return self.config.envelope_path.is_file()

    def by_attempt_retry_after(self, now: float) -> int:
        cutoff = now - BY_ATTEMPT_WINDOW_SECONDS
        while self.by_attempt_starts and self.by_attempt_starts[0] <= cutoff:
            self.by_attempt_starts.popleft()
        if len(self.by_attempt_starts) < MAX_ENROLLMENT_ATTEMPTS:
            return 0
        return ceil(self.by_attempt_starts[0] - cutoff)

    async def sign_in_by_code(self, client: Any, phone_number: str) -> None:
        phone = f"+{phone_number}"
        sent = await client.send_code_request(phone)
        if not isinstance(sent, SentCode) or not 4 <= getattr(sent.type, "length", 0) <= 12:
            raise ValueError("unsupported_code_delivery")
        country = "белорусский" if self.config.account == "BY" else "российский"
        if isinstance(sent.type, SentCodeTypeApp):
            self.code_hint = f"Telegram отправил код в приложение. Открой {country} аккаунт."
        elif isinstance(sent.type, SentCodeTypeSms):
            self.code_hint = f"Telegram отправил код по SMS на {country} номер."
        elif isinstance(sent.type, SentCodeTypeEmailCode):
            self.code_hint = "Telegram отправил код на почту, привязанную к аккаунту."
        else:
            raise ValueError("unsupported_code_delivery")
        self.code_length = sent.type.length
        for attempt in range(3):
            self.state = "code_retry" if attempt else "code"
            value = await self.code.get()
            try:
                await client.sign_in(phone=phone, code=value, phone_code_hash=sent.phone_code_hash)
                return
            except PhoneCodeInvalidError:
                await asyncio.sleep(1)
            finally:
                del value
        raise ValueError("code_attempts")

    async def sign_in_by_qr(self, client: Any) -> None:
        token = await client.qr_login()
        waiter = asyncio.create_task(token.wait())
        try:
            await asyncio.sleep(0)
            image = io.BytesIO()
            import_module("qrcode").make(token.url).save(image, format="PNG")
            self.image = image.getvalue()
            self.state = "qr"
            if self.config.account == "BY":
                LOG.info("s2_by_enrollment_qr_ready")
            await waiter
        finally:
            if not waiter.done():
                waiter.cancel()
                with suppress(asyncio.CancelledError):
                    await waiter
            self.image = None

    async def run(self, method: Literal["qr", "code"] = "qr", *, phone: str = "") -> None:
        account = self.config.account
        expected_phone = self.config.phone or phone
        client = TelegramClient(
            StringSession(),
            self.config.application.api_id,
            self.config.application.api_hash,
            receive_updates=True,
            catch_up=False,
            auto_reconnect=False,
            request_retries=0,
            connection_retries=1,
            flood_sleep_threshold=0,
            timeout=5,
            device_model=f"Gate {account} S2",
            app_version="S2 enrollment",
        )
        stored = False
        acted = False
        disconnected = False
        authorized = False
        stage = "connect"
        failure_type = None
        try:
            async with asyncio.timeout(180):
                await client.connect()
                stage = "confirm_code" if method == "code" else "confirm_qr"
                try:
                    if method == "code":
                        await self.sign_in_by_code(client, expected_phone)
                    else:
                        await self.sign_in_by_qr(client)
                    acted = True
                except SessionPasswordNeededError:
                    acted = True
                    stage = "confirm_password"
                    for _ in range(3):
                        self.state = "password"
                        value = await self.password.get()
                        try:
                            await client.sign_in(password=value)
                        except PasswordHashInvalidError:
                            await asyncio.sleep(1)
                            continue
                        finally:
                            del value
                        break
                    else:
                        raise ValueError("password_attempts")
                authorized = True
                stage = "verify_owner"
                owner = verify_owner(
                    await client.get_me(), expected_phone,
                    expected_by_id=self.config.expected_owner_id,
                )
                stage = "export_session"
                session_value = client.session.save()
                if self.config.recovery is not None:
                    stage = "verify_binding_owner"
                    self.config.recovery.require_owner(owner)
                if account == "BY" or self.config.recovery is not None:
                    stage = "disconnect_client"
                    await asyncio.wait_for(client.disconnect(), timeout=7)
                    if client.is_connected():
                        raise CommandRuntimeError("session_disconnect_unconfirmed")
                    disconnected = True
                stage = "save_candidate"
                save_envelope(self.config, owner_id=owner, session=session_value)
                stored = True
                self.state = "bound"
                LOG.info(
                    "s2_ru_recovery_candidate_ready" if self.config.recovery is not None
                    else f"s2_{account.lower()}_mtproto_owner_verified"
                )
        except (TimeoutError, PhoneCodeExpiredError) as exc:
            self.state = "expired"
            if authorized:
                failure_type = type(exc).__name__
        except FloodWaitError as exc:
            self.next_code_after = max(self.next_code_after, monotonic() + exc.seconds)
            if authorized:
                self.state = "failed"
                failure_type = type(exc).__name__
            else:
                self.state = "code_throttled"
        except ValueError as exc:
            self.state = {
                "owner_mismatch": "mismatch",
                "unsupported_code_delivery": "unsupported_code_delivery",
                "code_attempts": "code_failed",
            }.get(str(exc), "failed")
            failure_type = type(exc).__name__
        except CommandRuntimeError as exc:
            self.state = "mismatch" if str(exc) == "ru_recovery_owner_mismatch" else "failed"
            failure_type = type(exc).__name__
        except Exception as exc:
            self.state = "failed"
            failure_type = type(exc).__name__
        finally:
            if failure_type is not None and self.state in {"failed", "expired"}:
                LOG.warning(
                    "s2_%s_enrollment_failed stage=%s error_type=%s",
                    account.lower(), stage, failure_type,
                )
                if authorized:
                    self.state = "authorized_but_unsaved"
            if acted and not stored:
                try:
                    async with asyncio.timeout(7):
                        if account == "BY" and disconnected:
                            disconnected = False
                            await client.connect()
                        revoked = await client.log_out()
                        if account == "BY" and not revoked:
                            LOG.warning("s2_by_unused_session_revocation_unconfirmed")
                except Exception:
                    if account == "BY":
                        LOG.warning("s2_by_unused_session_revocation_unconfirmed")
            if not disconnected:
                with suppress(Exception):
                    await asyncio.wait_for(client.disconnect(), timeout=7)
            self.image = None
            self.code_length = 0
            self.code_hint = ""
            if not self.code.empty():
                self.code.get_nowait()
            if not self.password.empty():
                self.password.get_nowait()


async def bootstrap_command_store() -> None:
    """Run the one-shot CLI separately. The web process only logs redacted status."""
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        "-m",
        "app.personal_telegram.runtime_cli",
        "bootstrap-volume",
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        try:
            stdout, _ = await asyncio.wait_for(process.communicate(), timeout=108)
            result = json.loads(stdout)
            if not isinstance(result, dict):
                raise ValueError
        except (TimeoutError, ValueError):
            LOG.warning("s2_ru_command_store_bootstrap_no_result")
            return
        if (
            process.returncode == 0
            and result.get("configured") is True
            and result.get("runtime_connected") is False
            and result.get("state") in {"prepared", "already_prepared"}
        ):
            LOG.info("s2_ru_command_store_verified_%s", result["state"])
        else:
            code = result.get("error_code")
            safe = (
                code if isinstance(code, str) and re.fullmatch("[a-z_]{1,80}", code) else "unknown"
            )
            LOG.warning("s2_ru_command_store_bootstrap_failed_%s", safe)
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


async def read_s2_work_status(environment: dict[str, str]) -> dict[str, object]:
    """Read only the encrypted binding and current lease; never call Telegram."""
    async with asyncio.timeout(10):
        result = await runtime_run("inspect", 20, environment, s2_owner=True)
    required = {
        "configured": bool,
        "runtime_connected": bool,
        "owner_lease_present": bool,
        "lease_generation": int,
        "send_enabled": bool,
        "create_group_enabled": bool,
    }
    if any(type(result.get(key)) is not kind for key, kind in required.items()) or (
        result.get("account") != "RU"
        or result.get("send_enabled") is not False
        or result.get("create_group_enabled") is not False
        or result.get("authenticated") not in {True, None}
        or not isinstance(result.get("custody_state"), str)
        or not isinstance(result.get("state"), str)
        or result.get("last_successful_check") is not None
        and not isinstance(result.get("last_successful_check"), str)
        or result.get("error_code") is not None
        and not isinstance(result.get("error_code"), str)
    ):
        raise CommandRuntimeError("s2_status_invalid")
    return {
        "account": "RU",
        "configured": result["configured"],
        "authenticated": result.get("authenticated"),
        "custody_state": result["custody_state"],
        "runtime_connected": result["runtime_connected"],
        "owner_lease_present": result["owner_lease_present"],
        "lease_generation": result["lease_generation"],
        "last_successful_check": result.get("last_successful_check"),
        "state": result["state"],
        "send_enabled": False,
        "create_group_enabled": False,
        "error_code": result.get("error_code"),
        "observed_at": datetime.now(UTC).isoformat(),
        "source": "s2_command_store",
        "provider_calls": 0,
    }


async def resume_recovered_product(
    app: FastAPI, current: Enrollment, recovery: SessionRecovery, stop: asyncio.Event,
) -> None:
    """Wait for the operator's committed replacement before handing off to the worker."""
    while not stop.is_set():
        async with current.lock:
            try:
                if (
                    current.enrolled
                    and (current.task is None or current.task.done())
                    and await recovery.activated(current.config.vault, current.config.cipher)
                ):
                    if stop.is_set():
                        return
                    app.state.enrollment = None
                    break
            except (
                CommandRuntimeError, PersonalTelegramTransportError,
                OSError, SQLAlchemyError, TimeoutError, ValueError,
            ):
                if current.state != "activation_blocked":
                    LOG.warning("s2_ru_recovery_activation_unconfirmed")
                    current.state = "activation_blocked"
        with suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), RECOVERY_CHECK_INTERVAL)
    else:
        return

    environment = dict(os.environ)
    environment.pop(RECOVERY_GENERATION, None)
    environment["GATE_PERSONAL_PRODUCT_ENABLED"] = "true"
    try:
        async with product_lifespan(
            app, environment, expected_session_generation=recovery.expected_generation + 1,
        ):
            LOG.info("s2_ru_recovery_product_resumed")
            await stop.wait()
    except (
        CommandRuntimeError, PersonalTelegramTransportError,
        OSError, SQLAlchemyError, TimeoutError, ValueError,
    ):
        LOG.warning("s2_ru_recovery_product_unavailable")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    product_enabled = os.getenv("GATE_PERSONAL_PRODUCT_ENABLED") == "true"
    config = None if product_enabled else Config.read()
    current = Enrollment(config) if config else None
    app.state.enrollment = current
    if os.getenv("GATE_S2_BOOTSTRAP_COMMAND_STORE", "").lower() == "true":
        if config is None:
            LOG.warning("s2_ru_command_store_bootstrap_configuration_missing")
        else:
            await bootstrap_command_store()
    lifecycle_run = os.getenv("GATE_S2_RUNTIME_CANARY", "")
    if lifecycle_run:
        if config is None:
            LOG.warning("s2_ru_lifecycle_configuration_missing")
        else:
            try:
                result = await run_s2_lifecycle_canary(lifecycle_run, os.environ)
                if (
                    result.get("state") == "verified_and_disconnected"
                    and result.get("overlap_rejected") is True
                    and result.get("database_loss_failed_closed") is True
                    and result.get("telegram_owner_checks") == 2
                    and result.get("outbound_messages") == 0
                ):
                    LOG.info("s2_ru_lifecycle_verified_twice_and_disconnected")
                else:
                    LOG.warning("s2_ru_lifecycle_result_invalid")
            except (CommandRuntimeError, PersonalTelegramTransportError) as exc:
                code = str(exc)
                safe = code if re.fullmatch("[a-z0-9_]{1,80}", code) else "unknown"
                LOG.warning("s2_ru_lifecycle_failed_%s", safe)
            except Exception:
                LOG.warning("s2_ru_lifecycle_failed")
    status_worker = None
    status_run = os.getenv("GATE_S2_WORK_STATUS_ACCEPTANCE", "")
    if status_run:
        if config is None or not config.status_token:
            LOG.warning("s2_ru_work_status_configuration_missing")
        else:
            try:
                status_worker = await start_s2_status_worker(status_run, os.environ)
                LOG.info("s2_ru_work_status_acceptance_ready")
            except Exception:
                LOG.warning("s2_ru_work_status_acceptance_failed")
    probe = None
    run_id = os.getenv("GATE_S2_VERIFY_SAVED_SESSION", "")
    if config is not None and run_id:
        probe = asyncio.create_task(verify_saved_session(config, run_id))
    recovery_resume = None
    recovery_stop = asyncio.Event()
    if current is not None and current.config.recovery is not None:
        recovery_resume = asyncio.create_task(
            resume_recovered_product(app, current, current.config.recovery, recovery_stop)
        )
    try:
        async with product_lifespan(app, os.environ):
            yield
    finally:
        recovery_stop.set()
        if recovery_resume is not None:
            await recovery_resume
        if current and current.task and not current.task.done():
            current.task.cancel()
            with suppress(asyncio.CancelledError):
                await current.task
        if probe is not None and not probe.done():
            probe.cancel()
            with suppress(asyncio.CancelledError):
                await probe
        if status_worker is not None:
            try:
                await stop_s2_status_worker(status_worker)
                LOG.info("s2_ru_work_status_acceptance_disconnected")
            except Exception:
                LOG.warning("s2_ru_work_status_acceptance_disconnect_failed")


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
app.include_router(product_router)
enrollment_router = APIRouter()


def enrollment(request: Request) -> Enrollment | None:
    current: Enrollment | None = request.app.state.enrollment
    return current


def active(request: Request) -> Enrollment | None:
    current = enrollment(request)
    if current and current.authorized(request.cookies.get(COOKIE, "")):
        return current
    return None


async def form_value(request: Request, current: Enrollment, name: str) -> str:
    if (
        request.headers.get("origin") != current.config.origin
        or request.headers.get("content-type") != "application/x-www-form-urlencoded"
    ):
        return ""
    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > 4096:
            return ""
    try:
        value = parse_qs(body.decode("utf-8"), max_num_fields=1).get(name, [""])[0]
        return value if len(value) <= 256 else ""
    except (UnicodeError, ValueError):
        return ""


@app.get("/health")
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/s2/work-status")
async def work_status(request: Request) -> Response:
    current = enrollment(request)
    header = request.headers.get("authorization", "")
    scheme, _, token = header.partition(" ")
    if (
        current is None
        or not current.config.status_token
        or scheme.lower() != "bearer"
        or not token
        or not secrets.compare_digest(token, current.config.status_token)
    ):
        return Response(status_code=404, headers=HEADERS)
    try:
        status = await read_s2_work_status(dict(os.environ))
    except Exception:
        return JSONResponse(
            {"error": "s2_status_unavailable"},
            status_code=503,
            headers=HEADERS,
        )
    return JSONResponse(status, headers=HEADERS)


def enrollment_page(
    request: Request, message: str, form: str = "", *, status: int = 200, refresh: bool = False,
) -> HTMLResponse:
    account: Literal["RU", "BY"] = (
        "BY" if getattr(request.app.state, "enrollment_account", None) == "BY" else "RU"
    )
    return page(message, form, status=status, refresh=refresh, account=account)


@enrollment_router.get("/")
async def index(request: Request) -> Response:
    current = enrollment(request)
    if current is None:
        if getattr(request.app.state, "personal_product", None) is not None:
            return enrollment_page(request, "Gate работает в рабочем режиме.")
        return enrollment_page(request, "Стенд запущен. Ожидает защищённые настройки Railway.")
    if active(request) is None:
        return enrollment_page(
            request, "Доступ владельца. Для входа по коду достаточно одного телефона.", ACCESS,
        )
    by = current.config.account == "BY"
    if current.enrolled:
        if current.config.recovery is not None:
            return enrollment_page(
                request,
                "Вход подтверждён. Новая сессия сохранена и ожидает активации Gate.",
                refresh=True,
            )
        country = "Белорусский" if by else "Российский"
        return enrollment_page(
            request, f"{country} аккаунт подтверждён Telegram. Сессия сохранена зашифрованной.",
        )
    if current.state == "qr":
        country = "белорусском" if by else "российском"
        return enrollment_page(
            request,
            f"В {country} Telegram открой «Настройки → Устройства → Подключить устройство».",
            '<img src="/qr" alt="QR подключения"><p><a href="/">Проверить результат</a></p>',
            refresh=True,
        )
    if current.state == "password":
        return enrollment_page(request, "Telegram запросил пароль двухэтапной проверки.", PASSWORD)
    if current.state in {"code", "code_retry"}:
        message = (
            "Код не подошёл. Сверь его с сообщением Telegram."
            if (current.state == "code_retry")
            else current.code_hint
        )
        return enrollment_page(request, message, CODE)
    if current.task and not current.task.done():
        return enrollment_page(request, "Telegram обрабатывает запрос.", refresh=True)
    if current.state == "authorized_but_unsaved":
        return enrollment_page(
            request, "Telegram подтвердил вход, но Gate не сохранил сессию. Сообщи оператору Gate.",
        )
    return enrollment_page(
        request,
        {
            "ready": (
                "Подключение белорусского аккаунта." if by else "Подключение российского аккаунта."
            ),
            "expired": "Время подтверждения истекло. Запусти вход заново.",
            "mismatch": "Telegram подтвердил другой аккаунт. Проверь активный аккаунт на телефоне.",
            "failed": "Gate не завершил вход. Можно повторить.",
            "unsupported_code_delivery": "Telegram предложил другой способ входа. Выбери QR.",
            "code_throttled": "Telegram ограничил запросы кода. Подожди перед повтором.",
            "code_failed": "Три введённых кода не подошли. Запроси новый код.",
        }.get(current.state, "Подключение недоступно."),
        BY_START_WITH_PHONE if by and not current.config.phone else START,
    )


@enrollment_router.post("/unlock")
async def unlock(request: Request) -> Response:
    current = enrollment(request)
    if current is None:
        return enrollment_page(request, "Настройки отсутствуют.", status=503)
    if request.headers.get("origin") != current.config.origin:
        return enrollment_page(
            request, "Обнови страницу Gate в браузере и повтори вход.", ACCESS, status=403,
        )
    value = (await form_value(request, current, "access")).strip()
    if not value:
        return enrollment_page(request, "Ключ не принят.", ACCESS, status=403)
    async with current.lock:
        if enrollment(request) is not current:
            return RedirectResponse("/", status_code=303, headers=HEADERS)
        if monotonic() < current.unlock_after:
            return enrollment_page(request, "Повтори через несколько секунд.", status=429)
        current.unlock_after = monotonic() + 3
        if not secrets.compare_digest(current.config.access.encode(), value.encode()):
            return enrollment_page(request, "Ключ не принят.", ACCESS, status=403)
        response = RedirectResponse("/", status_code=303, headers=HEADERS)
        current.cookie = secrets.token_urlsafe(32)
        current.deadline = monotonic() + 600
        response.set_cookie(
            COOKIE, current.cookie, max_age=600, secure=True, httponly=True, samesite="strict"
        )
        return response


@enrollment_router.post("/start")
@enrollment_router.post("/start-code")
async def start(request: Request) -> Response:
    current = active(request)
    if current is None or request.headers.get("origin") != current.config.origin:
        return enrollment_page(request, "Открой стенд и введи ключ доступа.", status=403)
    method: Literal["qr", "code"] = "code" if request.url.path == "/start-code" else "qr"
    phone = ""
    if method == "code" and not current.config.phone:
        entered_phone = (await form_value(request, current, "phone")).strip()
        if current.config.account != "BY" or not BY_PHONE.fullmatch(entered_phone):
            return enrollment_page(
                request, "Введи номер Telegram BY в формате +375XXXXXXXXX.",
                BY_START_WITH_PHONE, status=400,
            )
        phone = entered_phone[1:]
    async with current.lock:
        if enrollment(request) is not current or current.enrolled:
            return RedirectResponse("/", status_code=303, headers=HEADERS)
        if current.task and not current.task.done():
            return RedirectResponse("/", status_code=303, headers=HEADERS)
        now = monotonic()
        if current.deadline - now < 180:
            return enrollment_page(request, "Окно проверки закрыто.", status=409)
        by = current.config.account == "BY"
        if by:
            retry_after = current.by_attempt_retry_after(now)
            if retry_after:
                response = enrollment_page(
                    request, f"Лимит попыток. Повтори вход через {retry_after} сек.",
                    '<p><a href="/">Вернуться к входу</a></p>', status=429,
                )
                response.headers["Retry-After"] = str(retry_after)
                return response
        elif current.attempts >= MAX_ENROLLMENT_ATTEMPTS:
            return enrollment_page(request, "Окно проверки закрыто.", status=409)
        if current.config.recovery is not None:
            try:
                await current.config.recovery.preflight()
            except (CommandRuntimeError, OSError, SQLAlchemyError, TimeoutError, ValueError):
                return enrollment_page(request, "Gate пока не готов к замене сессии.", status=409)
        if method == "code":
            if now < current.next_code_after:
                return enrollment_page(
                    request, "Подожди перед следующим запросом кода.", status=429,
                )
            current.next_code_after = now + 60
        if by:
            current.by_attempt_starts.append(now)
        else:
            current.attempts += 1
        current.state = "starting"
        current.task = asyncio.create_task(current.run(method, phone=phone))
    return RedirectResponse("/", status_code=303, headers=HEADERS)


@enrollment_router.get("/qr")
async def qr(request: Request) -> Response:
    current = active(request)
    if current is None or current.image is None or current.state != "qr":
        return Response(status_code=404, headers=HEADERS)
    return Response(current.image, media_type="image/png", headers=HEADERS)


@enrollment_router.post("/code")
async def confirm_code(request: Request) -> Response:
    current = active(request)
    if current is None:
        return enrollment_page(request, "Сеанс истёк.", status=403)
    value = await form_value(request, current, "code")
    async with current.lock:
        if current.state not in {"code", "code_retry"} or current.code.full():
            return enrollment_page(request, "Подтверждение пока недоступно.", status=409)
        if not re.fullmatch(rf"[0-9]{{{current.code_length}}}", value):
            return enrollment_page(request, "Проверь число цифр в коде.", CODE, status=400)
        current.state = "verifying"
        current.code.put_nowait(value)
    return RedirectResponse("/", status_code=303, headers=HEADERS)


@enrollment_router.post("/confirm")
async def confirm(request: Request) -> Response:
    current = active(request)
    if current is None:
        return enrollment_page(request, "Сеанс истёк.", status=403)
    value = await form_value(request, current, "password")
    async with current.lock:
        if not value or current.state != "password" or current.password.full():
            return enrollment_page(request, "Подтверждение пока недоступно.", status=409)
        current.state = "verifying"
        current.password.put_nowait(value)
    return RedirectResponse("/", status_code=303, headers=HEADERS)


app.include_router(enrollment_router)
