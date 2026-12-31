import asyncio
import logging
from pathlib import Path
from uuid import uuid4

import pytest
from cryptography.fernet import Fernet
from httpx import ASGITransport, AsyncClient

pytest.importorskip("telethon")

from app.personal_telegram import by_enrollment_web as by_web
from app.personal_telegram import s2_enrollment_web as web
from app.personal_telegram.cloud_session import open_cloud_session
from telethon.errors import SessionPasswordNeededError
from telethon.tl.types import User
from telethon.tl.types.auth import SentCode, SentCodeTypeApp


@pytest.fixture
def environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    project_id, service_id = str(uuid4()), str(uuid4())
    monkeypatch.setattr(by_web, "VAULT", tmp_path)
    monkeypatch.setattr(by_web, "vault_is_mounted", lambda: True)
    return {
        "GATE_BY_ENROLLMENT_ENABLED": "true",
        "GATE_BY_ENROLLMENT_PROJECT_ID": project_id,
        "GATE_BY_ENROLLMENT_SERVICE_ID": service_id,
        "GATE_BY_ENROLLMENT_ACCESS_KEY": "Z" * 43,
        "GATE_BY_OWNER_PHONE": "+375000000000",
        "GATE_BY_EXPECTED_TELEGRAM_USER_ID": "123",
        "GATE_BY_TELEGRAM_API_ID": "17",
        "GATE_BY_TELEGRAM_API_HASH": "a" * 32,
        "GATE_BY_SESSION_KEY": Fernet.generate_key().decode(),
        "RAILWAY_PROJECT_ID": project_id,
        "RAILWAY_SERVICE_ID": service_id,
        "RAILWAY_ENVIRONMENT_NAME": "staging",
        "RAILWAY_PUBLIC_DOMAIN": "fixture-by.up.railway.app",
        "RAILWAY_VOLUME_MOUNT_PATH": str(tmp_path),
    }


def test_by_configuration_fails_closed_outside_its_mount_and_service(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert by_web.read_config(environment) is not None
    for key in (
        "GATE_BY_ENROLLMENT_ENABLED", "GATE_BY_EXPECTED_TELEGRAM_USER_ID",
        "GATE_BY_TELEGRAM_API_HASH", "RAILWAY_VOLUME_MOUNT_PATH", "RAILWAY_PROJECT_ID",
    ):
        assert by_web.read_config({**environment, key: ""}) is None
    assert by_web.read_config({**environment, "GATE_BY_OWNER_PHONE": ""}) is not None
    assert by_web.read_config({**environment, "GATE_BY_OWNER_PHONE": "+70000000000"}) is None
    assert by_web.read_config(
        {
            **environment,
            "RAILWAY_SERVICE_ID": by_web.RU_SERVICE_ID,
            "GATE_BY_ENROLLMENT_SERVICE_ID": by_web.RU_SERVICE_ID,
        },
    ) is None
    monkeypatch.setattr(by_web, "vault_is_mounted", lambda: False)
    assert by_web.read_config(environment) is None


@pytest.mark.anyio
async def test_by_qr_attempt_limit_recovers_in_same_process(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    config = by_web.read_config(environment)
    assert config is not None
    app = by_web.app
    origin = {"Origin": config.origin}
    now = 100.0
    starts = []

    async def expire_qr(self, method, *, phone):
        starts.append((method, phone))
        self.state = "expired"

    monkeypatch.setattr(by_web, "read_config", lambda _environment: config)
    monkeypatch.setenv(by_web.ENABLED, "true")
    monkeypatch.setattr(web, "monotonic", lambda: now)
    monkeypatch.setattr(web.Enrollment, "run", expire_qr)

    async with by_web.lifespan(app), AsyncClient(
        transport=ASGITransport(app=app), base_url=config.origin,
    ) as client:
        access = {"access": config.access}
        assert (await client.post("/unlock", data=access, headers=origin)).status_code == 303
        current = app.state.enrollment
        for _ in range(4):
            assert (await client.post("/start", headers=origin)).status_code == 303
            await current.task
            now += 30

        assert (await client.post("/unlock", data=access, headers=origin)).status_code == 303
        denied = await client.post("/start", headers=origin)
        assert denied.status_code == 429
        assert denied.headers["retry-after"] == "480"
        assert len(starts) == 4
        now = 699
        assert (await client.post("/unlock", data=access, headers=origin)).status_code == 303
        assert (await client.post("/start", headers=origin)).headers["retry-after"] == "1"
        now += 1
        assert (await client.post("/start", headers=origin)).status_code == 303
        await current.task
        assert app.state.enrollment is current
        assert starts == [("qr", "")] * 5


@pytest.mark.anyio
async def test_by_qr_is_private_and_saves_verified_owner_after_2fa(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Exercise the actual PNG encoder from the BY image in the dev/CI suite.
    import qrcode

    assert callable(qrcode.make)
    environment["GATE_BY_OWNER_PHONE"] = ""
    config = by_web.read_config(environment)
    assert config is not None
    app = by_web.app
    origin = {"Origin": config.origin}
    qr_requested = asyncio.Event()
    scanned = asyncio.Event()

    class QR:
        url = "tg://login?token=Zml4dHVyZQ"

        async def wait(self):
            qr_requested.set()
            await scanned.wait()
            raise SessionPasswordNeededError(request=None)

    class Telegram:
        class session:
            @staticmethod
            def save():
                return "fixture-qr-session"

        async def connect(self):
            pass

        async def qr_login(self):
            return QR()

        async def sign_in(self, *, password):
            assert password == "fixture-only"

        async def get_me(self):
            return User(id=123, is_self=True, phone="375000000000")

        async def disconnect(self):
            assert not config.envelope_path.exists()

        def is_connected(self):
            return False

    monkeypatch.setattr(by_web, "read_config", lambda _environment: config)
    monkeypatch.setenv(by_web.ENABLED, "true")
    monkeypatch.setattr(web, "TelegramClient", lambda *args, **kwargs: Telegram())
    transport = ASGITransport(app=app)
    async with (
        by_web.lifespan(app),
        AsyncClient(transport=transport, base_url=config.origin) as owner,
        AsyncClient(transport=transport, base_url=config.origin) as guest,
    ):
        assert (await owner.post(
            "/unlock", data={"access": config.access}, headers=origin,
        )).status_code == 303
        assert (await owner.post("/start", headers=origin)).status_code == 303
        await asyncio.wait_for(qr_requested.wait(), 2)
        assert (await guest.get("/qr")).status_code == 404
        qr = await owner.get("/qr")
        assert qr.status_code == 200 and qr.content.startswith(b"\x89PNG")
        assert qr.headers["content-type"] == "image/png"
        assert qr.headers["cache-control"] == "no-store, private"
        scanned.set()
        async with asyncio.timeout(2):
            while app.state.enrollment.state != "password":
                await asyncio.sleep(0)
        assert (await owner.get("/qr")).status_code == 404
        assert (await owner.post(
            "/confirm", data={"password": "fixture-only"}, headers=origin,
        )).status_code == 303
        await asyncio.wait_for(app.state.enrollment.task, 2)
        assert "Белорусский аккаунт подтверждён" in (await owner.get("/")).text
        assert app.state.enrollment.image is None
        for viewer in (owner, guest):
            closed = await viewer.get("/qr")
            assert closed.status_code == 404 and not closed.content
            assert closed.headers["cache-control"] == "no-store, private"
    result = open_cloud_session(config.cipher, config.envelope_path.read_bytes())
    assert result.owner_user_id == 123 and result.session_ref == "session_gate_by"


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("owner_id", "owner_phone", "bound", "prefilled"),
    [
        (123, "375000000000", True, False),
        (123, "375000000000", True, True),
        (124, "375000000000", False, False),
        (123, "70000000000", False, False),
        (123, "375000000001", False, False),
    ],
)
async def test_by_code_entrypoint_binds_only_the_expected_telegram_account(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    owner_id: int, owner_phone: str, bound: bool, prefilled: bool,
) -> None:
    expected_phone = environment["GATE_BY_OWNER_PHONE"]
    if not prefilled:
        environment["GATE_BY_OWNER_PHONE"] = ""
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    # RU runtime modes must be irrelevant to the BY app.
    monkeypatch.setenv("GATE_PERSONAL_PRODUCT_ENABLED", "true")
    config = by_web.read_config(environment)
    assert config is not None
    ru_envelope = config.vault / web.ENVELOPE
    ru_envelope.write_bytes(b"fixture-ru-envelope")
    code_sent = asyncio.Event()
    events = []

    class Telegram:
        class session:
            @staticmethod
            def save():
                return "fixture-by-session"

        async def connect(self):
            events.append("connect")

        async def send_code_request(self, phone):
            assert phone == expected_phone
            code_sent.set()
            return SentCode(SentCodeTypeApp(5), "fixture-code-hash")

        async def sign_in(self, *, phone, code, phone_code_hash):
            assert (phone, code, phone_code_hash) == (
                expected_phone, "12345", "fixture-code-hash",
            )

        async def get_me(self):
            return User(id=owner_id, is_self=True, phone=owner_phone)

        async def log_out(self):
            events.append("logout")
            return True

        async def disconnect(self):
            assert not config.envelope_path.exists()
            events.append("disconnect")

        def is_connected(self):
            return False

    def telegram_client(*args, **kwargs):
        assert args[1] == config.application.api_id
        assert kwargs["device_model"] == "Gate BY S2"
        return Telegram()

    monkeypatch.setattr(web, "TelegramClient", telegram_client)
    app = by_web.app
    origin = {"Origin": config.origin}
    async with by_web.lifespan(app), AsyncClient(
        transport=ASGITransport(app=app), base_url=config.origin,
    ) as client:
        assert (await client.get("/health")).json() == {"status": "ok"}
        assert (await client.get("/s2/work-status")).status_code == 404
        assert (await client.post("/gate-m/personal/by")).status_code == 404
        assert (await client.post("/start-code", headers=origin)).status_code == 403
        assert (await client.post(
            "/unlock", data={"access": config.access}, headers=origin,
        )).status_code == 303
        assert "Подключение белорусского аккаунта" in (await client.get("/")).text
        data = None
        if not prefilled:
            assert 'name="phone"' in (await client.get("/")).text
            assert (await client.post(
                "/start-code", data={"phone": "+70000000000"}, headers=origin,
            )).status_code == 400
            assert not events
            data = {"phone": expected_phone}
        assert (await client.post("/start-code", data=data, headers=origin)).status_code == 303
        await asyncio.wait_for(code_sent.wait(), 2)
        prompt = (await client.get("/")).text
        assert "Открой белорусский аккаунт" in prompt
        assert expected_phone not in prompt
        assert (await client.post(
            "/code", data={"code": "12345"}, headers=origin,
        )).status_code == 303
        await asyncio.wait_for(app.state.enrollment.task, 2)
        if bound:
            assert "Белорусский аккаунт подтверждён" in (await client.get("/")).text
            assert (
                await client.post("/start-code", data=data, headers=origin)
            ).status_code == 303
        else:
            assert "Telegram подтвердил другой аккаунт" in (await client.get("/")).text

    assert ru_envelope.read_bytes() == b"fixture-ru-envelope"
    if not bound:
        assert events == ["connect", "logout", "disconnect"]
        assert not config.envelope_path.exists()
        return
    assert events == ["connect", "disconnect"]
    assert config.envelope_path.name == "by-session.bin"
    data = config.envelope_path.read_bytes()
    assert b"fixture-by-session" not in data
    assert config.envelope_path.stat().st_mode & 0o777 == 0o600
    snapshot = open_cloud_session(config.cipher, data)
    assert snapshot.session_ref == "session_gate_by"
    assert snapshot.owner_user_id == owner_id
    assert snapshot.session == "fixture-by-session"


@pytest.mark.anyio
@pytest.mark.parametrize("saved_owner", [123, 124])
async def test_by_restart_probe_runs_once_and_never_uses_ru_envelope(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, saved_owner: int,
) -> None:
    environment[by_web.ENABLED] = "false"
    environment[by_web.VERIFY_SAVED_SESSION] = "fixture-restart"
    environment["GATE_BY_OWNER_PHONE"] = ""
    for key, value in environment.items():
        monkeypatch.setenv(key, value)
    config = by_web.read_config(environment)
    assert config is not None
    (config.vault / web.ENVELOPE).write_bytes(b"fixture-ru-envelope")
    web.save_envelope(config, owner_id=saved_owner, session="fixture-by-session")
    original = config.envelope_path.read_bytes()
    events = []

    class Telegram:
        def __init__(self, session, *args, **kwargs):
            assert session == "fixture-by-session"
            assert kwargs["device_model"] == "Gate BY S2"
            assert kwargs["receive_updates"] is False

        async def connect(self):
            events.append("connect")

        async def get_me(self):
            events.append("get_me")
            return User(id=123, is_self=True, phone="375000000000")

        async def disconnect(self):
            events.append("disconnect")

        def is_connected(self):
            return False

    monkeypatch.setattr(web, "StringSession", lambda value: value)
    monkeypatch.setattr(web, "TelegramClient", Telegram)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        await web.verify_saved_session(config, "fixture-restart")
        await web.verify_saved_session(config, "fixture-restart")
    assert config.envelope_path.read_bytes() == original
    if saved_owner == 123:
        assert events == ["connect", "get_me", "disconnect"]
        assert "s2_by_saved_session_verified_and_disconnected" in caplog.text
    else:
        assert not events
        assert "s2_by_saved_session_probe_unavailable" in caplog.text


@pytest.mark.anyio
async def test_by_probe_excludes_sender_and_other_runs_through_disconnect(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.core.config import Settings
    from app.personal_telegram.by_sender_worker import BySender
    from app.personal_telegram.command_scope import CommandRuntimeError

    config = by_web.read_config(environment)
    assert config is not None
    web.save_envelope(config, owner_id=123, session="fixture-by-session")
    original = config.envelope_path.read_bytes()
    devices = []
    disconnecting, release = asyncio.Event(), asyncio.Event()

    class Telegram:
        def __init__(self, session, *args, **kwargs):
            devices.append(kwargs["device_model"])

        async def connect(self):
            pass

        async def get_me(self):
            return User(id=123, is_self=True, phone="375000000000")

        async def disconnect(self):
            if len(devices) == 1:
                disconnecting.set()
                await release.wait()

        def is_connected(self):
            return False

    for module in (web, pytest.importorskip("telethon")):
        monkeypatch.setattr(module, "TelegramClient", Telegram)
    monkeypatch.setattr(web, "StringSession", lambda value: value)
    monkeypatch.setattr("telethon.sessions.StringSession", lambda value: value)
    sender = BySender(config, Settings(), "T" * 43, "fixture-owner", "fixture-client")
    probe = asyncio.create_task(web.verify_saved_session(config, "first"))
    try:
        await asyncio.wait_for(disconnecting.wait(), timeout=2)
        await web.verify_saved_session(config, "second")
        assert devices == ["Gate BY S2"]
        with pytest.raises(CommandRuntimeError, match="by_sender_busy"):
            async with sender.connected():
                pytest.fail("sender connected during probe")
    finally:
        release.set()
        await probe
    async with sender.connected():
        await web.verify_saved_session(config, "second")
        assert devices == ["Gate BY S2", "Gate BY M"]
    assert not (config.vault / ".verify-second").exists()
    await web.verify_saved_session(config, "second")
    await web.verify_saved_session(config, "second")
    assert devices == ["Gate BY S2", "Gate BY M", "Gate BY S2"]
    assert config.envelope_path.read_bytes() == original


@pytest.mark.anyio
@pytest.mark.parametrize("case", ["missing", "damaged", "revoked"])
async def test_by_storage_and_revocation_fail_closed(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, case: str,
) -> None:
    config = by_web.read_config(environment)
    assert config is not None
    if case == "damaged":
        config.envelope_path.write_bytes(b"fixture-invalid-envelope")
    if case == "revoked":
        web.save_envelope(config, owner_id=123, session="fixture-by-session")
    events = []

    class Telegram:
        def __init__(self, *args, **kwargs):
            events.append("init")

        async def connect(self):
            events.append("connect")

        async def get_me(self):
            events.append("revoked")
            return None

        async def disconnect(self):
            events.append("disconnect")

        def is_connected(self):
            return False

    monkeypatch.setattr(web, "StringSession", lambda value: value)
    monkeypatch.setattr(web, "TelegramClient", Telegram)
    with caplog.at_level(logging.INFO, logger="uvicorn.error"):
        await web.verify_saved_session(config, "test")
        await web.verify_saved_session(config, "test")
    expected = ["init", "connect", "revoked", "disconnect"] if case == "revoked" else []
    assert events == expected
    for secret in ("375000000000", "fixture-by-session", "fixture-invalid-envelope"):
        assert secret not in caplog.text
    assert "verified_and_disconnected" not in caplog.text
    marker = "probe_failed" if case == "revoked" else "probe_unavailable"
    assert marker in caplog.text


@pytest.mark.parametrize("failure", [1, 2])
def test_by_interrupted_save_allows_safe_restart(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch, failure: int,
) -> None:
    config = by_web.read_config(environment)
    assert config is not None
    sync = web.os.fsync
    calls = 0

    def interrupt(fd: int) -> None:
        nonlocal calls
        calls += 1
        if calls == failure:
            raise OSError("fixture-fsync")
        sync(fd)

    with monkeypatch.context() as patch:
        patch.setattr(web.os, "fsync", interrupt)
        with pytest.raises(OSError, match="fixture-fsync"):
            web.save_envelope(config, owner_id=123, session="fixture-by-session")
    assert not config.envelope_path.exists()
    assert not list(config.vault.glob(".enrollment-*"))
    web.save_envelope(config, owner_id=123, session="fixture-by-session")
    original = config.envelope_path.read_bytes()
    with pytest.raises(FileExistsError):
        web.save_envelope(config, owner_id=124, session="fixture-other")
    assert config.envelope_path.read_bytes() == original
    assert open_cloud_session(config.cipher, original).owner_user_id == 123


@pytest.mark.anyio
@pytest.mark.parametrize("role", ["sender", "probe"])
@pytest.mark.parametrize("failure", ["cancel", "exception", "connected"])
async def test_by_uncertain_disconnect_excludes_all_roles_until_exit(
    environment: dict[str, str], monkeypatch: pytest.MonkeyPatch,
    role: str, failure: str,
) -> None:
    from app.core.config import Settings
    from app.personal_telegram import s2_session_vault as vault
    from app.personal_telegram.by_sender_worker import BySender
    from app.personal_telegram.command_scope import CommandRuntimeError

    config = by_web.read_config(environment)
    assert config is not None
    web.save_envelope(config, owner_id=123, session="fixture-by-session")
    disconnecting = asyncio.Event()
    quarantine: set[int] = set()
    monkeypatch.setattr(vault, "_UNCONFIRMED_BY_LOCKS", quarantine, raising=False)
    devices = []

    class Telegram:
        def __init__(self, session, *args, **kwargs):
            devices.append(kwargs["device_model"])

        async def connect(self):
            pass

        async def get_me(self):
            return User(id=123, is_self=True, phone="375000000000")

        async def disconnect(self):
            if len(devices) != 1:
                return
            disconnecting.set()
            if failure == "cancel":
                await asyncio.Event().wait()
            if failure == "exception":
                raise OSError("fixture")

        def is_connected(self):
            return failure == "connected" and len(devices) == 1

    for module in (web, pytest.importorskip("telethon")):
        monkeypatch.setattr(module, "TelegramClient", Telegram)
    monkeypatch.setattr(web, "StringSession", lambda value: value)
    monkeypatch.setattr("telethon.sessions.StringSession", lambda value: value)

    async def run_sender():
        sender = BySender(config, Settings(), "T" * 43, "fixture-owner", "fixture-client")
        async with sender.connected():
            pass

    try:
        job = asyncio.create_task(
            run_sender() if role == "sender" else web.verify_saved_session(config, "first")
        )
        if failure == "cancel":
            await asyncio.wait_for(disconnecting.wait(), timeout=2)
            job.cancel()
            with pytest.raises(asyncio.CancelledError):
                await job
        else:
            await job
        await web.verify_saved_session(config, "second")
        assert not (config.vault / ".verify-second").exists()
        with pytest.raises(CommandRuntimeError, match="by_sender_busy"):
            await run_sender()
        assert len(devices) == 1 and len(quarantine) == 1
    finally:
        # Simulate the OS closing the previous process's descriptors on exit.
        for descriptor in quarantine:
            web.os.close(descriptor)
    await web.verify_saved_session(config, "second")
    assert len(devices) == 2 and devices[-1] == "Gate BY S2"
