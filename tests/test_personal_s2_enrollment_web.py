import asyncio
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from time import monotonic, sleep
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

pytest.importorskip("telethon")

from app.personal_telegram import s2_enrollment_web as web
from app.personal_telegram.cloud_worker import TelegramApplication
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.command_store import PersonalRuntimeBase, RuntimeBindingRow
from app.personal_telegram.runtime_cli import RuntimeSettings
from app.personal_telegram.s2_enrollment_web import (
    ENVELOPE,
    Config,
    app,
    save_envelope,
    verify_owner,
    verify_saved_session,
)
from app.personal_telegram.s2_session_recovery import SessionRecovery
from app.personal_telegram.s2_session_vault import read_recovery_session
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from telethon.crypto import AuthKey
from telethon.sessions import StringSession
from telethon.tl.types import User
from telethon.tl.types.auth import SentCode, SentCodeTypeApp


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        TelegramApplication(17, "a" * 32),
        "70000000000",
        "Z" * 43,
        Fernet(Fernet.generate_key()),
        "https://fixture.up.railway.app",
        tmp_path,
    )


def test_actual_telethon_owner_fields_and_phone_pinning(config: Config) -> None:
    account = User(id=123, is_self=True, phone=config.phone)
    assert verify_owner(account, config.phone) == 123
    with pytest.raises(ValueError, match="owner_mismatch"):
        verify_owner(User(id=123, is_self=True, phone="375000000000"), config.phone)
    with pytest.raises(ValueError, match="owner_mismatch"):
        verify_owner(User(id=123, phone=config.phone), config.phone)


def test_envelope_is_encrypted_and_a_second_login_cannot_replace_it(config: Config) -> None:
    save_envelope(config, owner_id=123, session="fake-session-one")
    file = config.vault / ENVELOPE
    payload = file.read_bytes()
    assert b"fake-session-one" not in payload
    assert b"fake-session-one" in config.cipher.decrypt(payload)
    assert file.stat().st_mode & 0o777 == 0o600
    with pytest.raises(FileExistsError):
        save_envelope(config, owner_id=123, session="fake-session-two")
    assert file.read_bytes() == payload


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("provider_owner", "save_failure"), [(123, False), (124, False), (123, True)],
)
async def test_recovery_stages_only_the_original_owner_after_disconnect(
    config: Config, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    provider_owner: int, save_failure: bool,
) -> None:
    save_envelope(config, owner_id=123, session="original-synthetic-session")
    original = config.envelope_path.read_bytes()
    runtime = RuntimeSettings(
        database_url="unused",
        workspace="mark-personal",
        owner="fixture-owner",
        binding_id=uuid4(),
        session_key=Fernet.generate_key().decode(),
        command_key=Fernet.generate_key().decode(),
        expected_provider_owner=123,
        GATE_PERSONAL_TELEGRAM_API_ID=config.application.api_id,
        GATE_PERSONAL_TELEGRAM_API_HASH=config.application.api_hash,
    )
    recovery = SessionRecovery(runtime, 1)
    recovery_config = replace(config, recovery=recovery)
    events = []

    class Telegram:
        class session:
            @staticmethod
            def save():
                return "new-synthetic-session"

        async def connect(self):
            events.append("connect")

        async def get_me(self):
            return User(id=provider_owner, is_self=True, phone=config.phone)

        async def log_out(self):
            events.append("logout")

        async def disconnect(self):
            assert not recovery_config.envelope_path.exists()
            events.append("disconnect")

        def is_connected(self):
            return False

    async def authorize(self, client, phone_number):
        events.append("owner_confirmation")

    def deny_save(*args, **kwargs):
        raise PermissionError("fixture-private-value")

    if save_failure:
        monkeypatch.setattr(web, "save_envelope", deny_save)
    monkeypatch.setattr(web, "TelegramClient", lambda *args, **kwargs: Telegram())
    monkeypatch.setattr(web.Enrollment, "sign_in_by_code", authorize)
    enrollment = web.Enrollment(recovery_config)
    await enrollment.run("code")
    assert config.envelope_path.read_bytes() == original
    if save_failure:
        assert events == ["connect", "owner_confirmation", "disconnect", "logout"]
        assert not enrollment.enrolled and enrollment.state == "authorized_but_unsaved"
        assert "stage=save_candidate error_type=PermissionError" in caplog.text
        assert "fixture-private-value" not in caplog.text
    elif provider_owner == 123:
        assert events == ["connect", "owner_confirmation", "disconnect"]
        assert enrollment.enrolled and enrollment.state == "bound"
        snapshot = read_recovery_session(
            config.vault, config.cipher, api_id=config.application.api_id,
            binding_id=runtime.binding_id, expected_generation=1,
        )
        assert snapshot.owner_user_id == 123 and snapshot.session == "new-synthetic-session"
        assert b"new-synthetic-session" not in recovery_config.envelope_path.read_bytes()
    else:
        assert events == ["connect", "owner_confirmation", "logout", "disconnect"]
        assert not enrollment.enrolled and enrollment.state == "mismatch"


def test_recovery_checks_disconnected_binding_before_starting_login(
    config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BusyRecovery:
        session_ref = "session_gate_s2_ru_recovery_fixture"

        async def preflight(self):
            raise CommandRuntimeError("session_owner_unavailable")

    secured = replace(config, recovery=BusyRecovery())
    monkeypatch.setattr(Config, "read", staticmethod(lambda: secured))

    def unexpected_client(*args, **kwargs):
        pytest.fail("No Telegram calls allowed while another worker owns the session")

    monkeypatch.setattr(web, "TelegramClient", unexpected_client)
    headers = {"Origin": config.origin}
    with TestClient(app, base_url=config.origin) as client:
        assert client.post("/unlock", data={"access": config.access}, headers=headers).is_success
        response = client.post("/start-code", headers=headers)
    assert response.status_code == 409
    assert "Gate пока не готов" in response.text


@pytest.mark.anyio
async def test_recovery_resumes_worker_after_committed_activation_and_restart(
    config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    database_url = f"sqlite+aiosqlite:///{config.vault / 'recovery.db'}"
    runtime = RuntimeSettings(
        database_url=database_url,
        workspace="mark-personal",
        owner="fixture-owner",
        binding_id=uuid4(),
        session_key=Fernet.generate_key().decode(),
        command_key=Fernet.generate_key().decode(),
        expected_provider_owner=123,
        GATE_PERSONAL_TELEGRAM_API_ID=config.application.api_id,
        GATE_PERSONAL_TELEGRAM_API_HASH=config.application.api_hash,
    )
    recovery = SessionRecovery(runtime, 1)
    secured = replace(config, recovery=recovery)
    scope = runtime.scope()
    cipher = runtime.cipher()
    engine = create_async_engine(database_url)
    sessions = async_sessionmaker(engine)
    async with engine.begin() as conn:
        await conn.run_sync(PersonalRuntimeBase.metadata.create_all)
    store = recovery._store(sessions)
    async with sessions.begin() as session:
        session.add(RuntimeBindingRow(
            id=scope.binding_id,
            workspace=scope.workspace,
            account_id=str(scope.account_id),
            owner_subject=scope.owner_subject,
            session_generation=1,
            ciphertext=cipher.seal(scope, session="original", generation=1),
            revision=0,
            key_version=cipher.key_version,
            custody_state="prepared",
        ))

    replacement = StringSession()
    replacement.set_dc(2, "192.0.2.1", 443)
    replacement.auth_key = AuthKey(bytes(range(256)))
    candidate = replacement.save()
    calls = []
    product_started = asyncio.Event()
    check_pending = asyncio.Event()
    lost_readback = asyncio.Event()
    original_activated = SessionRecovery.activated

    class Telegram:
        session = replacement

        async def connect(self):
            calls.append("login_connect")

        async def get_me(self):
            return User(id=123, is_self=True, phone=config.phone)

        async def disconnect(self):
            calls.append("login_disconnect")

        def is_connected(self):
            return False

    async def authorize(self, client, phone_number):
        calls.append("login_confirm")

    async def observe_activation(self, vault, key):
        activated = await original_activated(self, vault, key)
        if not activated:
            check_pending.set()
        elif not lost_readback.is_set():
            lost_readback.set()
            raise TimeoutError
        return activated

    @asynccontextmanager
    async def product(application, environment, *, expected_session_generation=None):
        if environment["GATE_PERSONAL_PRODUCT_ENABLED"] == "false":
            yield
            return
        assert web.RECOVERY_GENERATION not in environment
        assert expected_session_generation == 2
        assert application.state.enrollment is None
        store.expected_session_generation = expected_session_generation
        now = datetime.now(UTC)
        token = await store.acquire_owner(now=now, ttl=timedelta(seconds=30))
        record = await store.load(scope)
        assert cipher.unseal(
            scope, ciphertext=record.ciphertext, generation=record.generation,
        ) == candidate
        calls.append("product_open")
        application.state.personal_product = object()
        product_started.set()
        try:
            yield
        finally:
            application.state.personal_product = None
            await store.release_disconnected_owner(token)
            calls.append("product_close")

    monkeypatch.setattr(Config, "read", staticmethod(lambda: secured))
    monkeypatch.setattr(web, "TelegramClient", lambda *args, **kwargs: Telegram())
    monkeypatch.setattr(web.Enrollment, "sign_in_by_code", authorize)
    monkeypatch.setattr(SessionRecovery, "activated", observe_activation)
    monkeypatch.setattr(web, "product_lifespan", product)
    monkeypatch.setattr(web, "RECOVERY_CHECK_INTERVAL", 0.02)
    monkeypatch.setenv(web.RECOVERY_GENERATION, "1")
    monkeypatch.setenv("GATE_PERSONAL_PRODUCT_ENABLED", "false")
    headers = {"Origin": config.origin}
    try:
        async with (
            web.lifespan(app),
            AsyncClient(transport=ASGITransport(app=app), base_url=config.origin) as client,
        ):
            assert (await client.post(
                "/unlock", data={"access": config.access}, headers=headers,
            )).status_code == 303
            assert (await client.post("/start-code", headers=headers)).status_code == 303
            await asyncio.wait_for(check_pending.wait(), 2)
            assert calls == ["login_connect", "login_confirm", "login_disconnect"]
            assert "ожидает активации" in (await client.get("/")).text
            assert await recovery.apply(config.vault, config.cipher) == 2
            await asyncio.wait_for(product_started.wait(), 2)
            assert lost_readback.is_set()
            assert "рабочем режиме" in (await client.get("/")).text
            assert (await client.post("/start-code", headers=headers)).status_code == 403
            assert os.environ[web.RECOVERY_GENERATION] == "1"
            assert os.environ["GATE_PERSONAL_PRODUCT_ENABLED"] == "false"
        product_started.clear()
        async with web.lifespan(app):
            await asyncio.wait_for(product_started.wait(), 2)
        assert calls == [
            "login_connect", "login_confirm", "login_disconnect",
            "product_open", "product_close", "product_open", "product_close",
        ]
    finally:
        await engine.dispose()


def test_browser_controls_are_owner_only(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Config, "read", staticmethod(lambda: config))
    with TestClient(app, base_url=config.origin) as client:
        assert client.get("/health").json() == {"status": "ok"}
        assert client.get("/").headers["referrer-policy"] == "same-origin"
        assert client.get("/qr").status_code == 404
        assert client.post("/start").status_code == 403
        payload = {"access": f" {config.access}\n"}
        assert (
            client.post(
                "/unlock",
                data=payload,
                headers={
                    "Origin": "https://elsewhere.invalid",
                },
            ).status_code
            == 403
        )
        rejected = client.post("/unlock", data=payload, headers={"Origin": "null"})
        assert rejected.status_code == 403
        assert "Обнови страницу Gate" in rejected.text
        assert "set-cookie" not in rejected.headers
        response = client.post(
            "/unlock",
            data=payload,
            headers={"Origin": config.origin},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert "HttpOnly" in response.headers["set-cookie"]
        assert "Secure" in response.headers["set-cookie"]
        assert config.access not in response.text
        assert "Показать QR" in client.get("/").text
        assert "Войти по коду" in client.get("/").text
        assert client.get("/qr").headers["cache-control"] == "no-store, private"


def test_lifecycle_canary_runs_only_from_explicit_startup_grant(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = []

    async def canary(run_id, environment):
        calls.append((run_id, environment["GATE_S2_RUNTIME_CANARY"]))
        return {
            "state": "verified_and_disconnected",
            "overlap_rejected": True,
            "database_loss_failed_closed": True,
            "telegram_owner_checks": 2,
            "outbound_messages": 0,
        }

    monkeypatch.setattr(Config, "read", staticmethod(lambda: config))
    monkeypatch.setattr(web, "run_s2_lifecycle_canary", canary)
    monkeypatch.setenv("GATE_S2_RUNTIME_CANARY", "fixture-lifecycle")
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        with TestClient(app, base_url=config.origin) as client:
            assert client.get("/health").is_success
    assert calls == [("fixture-lifecycle", "fixture-lifecycle")]
    assert "s2_ru_lifecycle_verified_twice_and_disconnected" in caplog.text


def test_work_status_is_bearer_protected_and_provider_free(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secured = replace(config, status_token="S" * 43)
    expected = {
        "account": "RU",
        "configured": True,
        "authenticated": None,
        "custody_state": "prepared",
        "runtime_connected": False,
        "owner_lease_present": False,
        "lease_generation": 4,
        "last_successful_check": "2026-11-27T21:15:57+00:00",
        "state": "disconnected",
        "send_enabled": False,
        "create_group_enabled": False,
        "error_code": "runtime_not_ready",
        "observed_at": "2026-11-27T21:20:00+00:00",
        "source": "s2_command_store",
        "provider_calls": 0,
    }

    async def read_status(environment):
        assert environment
        return expected

    monkeypatch.setattr(Config, "read", staticmethod(lambda: secured))
    monkeypatch.setattr(web, "read_s2_work_status", read_status)
    with TestClient(app, base_url=secured.origin) as client:
        assert client.get("/s2/work-status").status_code == 404
        assert (
            client.get(
                "/s2/work-status", headers={"Authorization": "Bearer " + "X" * 43}
            ).status_code
            == 404
        )
        response = client.get(
            "/s2/work-status", headers={"Authorization": "Bearer " + secured.status_token}
        )
    assert response.status_code == 200 and response.json() == expected
    assert response.headers["cache-control"] == "no-store, private"


def test_status_acceptance_worker_is_bounded_by_app_lifespan(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    secured = replace(config, status_token="S" * 43)
    worker = object()
    calls = []

    async def start(run_id, environment):
        calls.append(("start", run_id, environment["GATE_S2_WORK_STATUS_ACCEPTANCE"]))
        return worker

    async def stop(process):
        calls.append(("stop", process))

    monkeypatch.setattr(Config, "read", staticmethod(lambda: secured))
    monkeypatch.setattr(web, "start_s2_status_worker", start)
    monkeypatch.setattr(web, "stop_s2_status_worker", stop)
    monkeypatch.setenv("GATE_S2_WORK_STATUS_ACCEPTANCE", "fixture-work-status")
    with TestClient(app, base_url=secured.origin) as client:
        assert client.get("/health").is_success
    assert calls == [
        ("start", "fixture-work-status", "fixture-work-status"),
        ("stop", worker),
    ]


def test_phone_only_enrollment_uses_owner_number_and_encrypted_session(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = []

    class Session:
        def save(self):
            return "fake-mobile-session"

    class Telegram:
        session = Session()

        async def connect(self):
            pass

        async def send_code_request(self, phone):
            calls.append(("request", phone))
            return SentCode(SentCodeTypeApp(5), "fake-challenge")

        async def sign_in(self, *, phone, code, phone_code_hash):
            calls.append(("submit", phone, code, phone_code_hash))

        async def get_me(self):
            return User(id=123, is_self=True, phone=config.phone)

        async def disconnect(self):
            pass

    def wait_for_page(client: TestClient, phrase: str) -> None:
        until = monotonic() + 4
        while monotonic() < until:
            if phrase in client.get("/").text:
                return
            sleep(0.01)
        pytest.fail(f"Missing expected page state: {phrase}")

    monkeypatch.setattr(Config, "read", staticmethod(lambda: config))
    monkeypatch.setattr(web, "TelegramClient", lambda *args, **kwargs: Telegram())
    headers = {"Origin": config.origin}
    with TestClient(app, base_url=config.origin) as client:
        assert client.post("/start-code", headers=headers).status_code == 403
        assert calls == []
        assert client.post("/unlock", data={"access": config.access}, headers=headers).is_success
        assert (
            client.post("/start-code", headers={"Origin": "https://wrong.invalid"}).status_code
            == 403
        )
        assert (
            client.post("/start-code", headers=headers, follow_redirects=False).status_code == 303
        )
        wait_for_page(client, "Telegram отправил код в приложение")
        assert (
            client.post("/start-code", headers=headers, follow_redirects=False).status_code == 303
        )
        assert client.post("/code", data={"code": "12"}, headers=headers).status_code == 400
        assert calls == [("request", f"+{config.phone}")]
        assert (
            client.post(
                "/code", data={"code": "01234"}, headers=headers, follow_redirects=False
            ).status_code
            == 303
        )
        wait_for_page(client, "Российский аккаунт подтверждён Telegram")
    assert calls[-1] == ("submit", f"+{config.phone}", "01234", "fake-challenge")
    assert b"fake-mobile-session" in config.cipher.decrypt((config.vault / ENVELOPE).read_bytes())


@pytest.mark.parametrize("reopened_owner", [123, 124])
def test_saved_session_probe_has_one_client_and_requires_saved_owner(
    config: Config,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    reopened_owner: int,
) -> None:
    save_envelope(config, owner_id=123, session="fake-saved-session")
    original = (config.vault / ENVELOPE).read_bytes()
    calls = []

    class Telegram:
        def __init__(self, session, *args, **kwargs):
            assert session == "fake-saved-session"
            assert kwargs["receive_updates"] is False
            calls.append("client")

        async def connect(self):
            calls.append("connect")

        async def get_me(self):
            calls.append("get_me")
            return User(id=reopened_owner, is_self=True, phone=config.phone)

        async def disconnect(self):
            calls.append("disconnect")

    monkeypatch.setattr(web, "StringSession", lambda value: value)
    monkeypatch.setattr(web, "TelegramClient", Telegram)

    async def check() -> None:
        await asyncio.gather(
            verify_saved_session(config, "fixture-probe"),
            verify_saved_session(config, "fixture-probe"),
        )

    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        asyncio.run(check())
    assert calls == ["client", "connect", "get_me", "disconnect"]
    assert (config.vault / ENVELOPE).read_bytes() == original
    assert ("s2_ru_saved_session_verified_and_disconnected" in caplog.text) is (
        reopened_owner == 123
    )
