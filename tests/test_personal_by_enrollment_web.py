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
