"""G3/G4. No socket, worker process or deployment. Test only disabled Gate boundaries."""

import asyncio
import json
import os
import sys
from contextlib import asynccontextmanager
from hashlib import sha256
from importlib.util import module_from_spec, spec_from_file_location
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import httpx
import pytest
from app.become_i4_service import Handler, validate_receipt
from app.core.config import Settings

from test_become_i4_service import ENV, REQUEST, SOURCE_SHA

ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_i4_http_handler_with_in_memory_request():
    def handle(method, path, body=b""):
        incoming = BytesIO(
            f"{method} {path} HTTP/1.0\r\nContent-Type: application/json\r\n"
            f"Content-Length: {len(body)}\r\n\r\n".encode()
            + body
        )
        output = bytearray()
        stream = SimpleNamespace(makefile=lambda *_: incoming, sendall=output.extend)
        Handler(stream, ("fixture", 0), object())
        headers, payload = bytes(output).split(b"\r\n\r\n", 1)
        return int(headers.split()[1]), json.loads(payload)

    with patch.dict(os.environ, ENV, clear=True):
        status, health = handle("GET", "/healthz")
        assert status == 200 and health["external_effects"] == 0
        status, receipt = handle("POST", "/internal/become/i4", json.dumps(REQUEST).encode())
        assert status == 200 and validate_receipt(
            receipt, request=REQUEST, expected_source_sha=SOURCE_SHA
        )
        assert handle("POST", "/internal/become/i4", b"{}")[0] == 400
        assert handle("POST", "/mcp", b"{}")[0] == 404


def test_s1_quarantine_is_unchanged_including_the_historical_lock():
    # Keep these independent. The pre-quarantine lock is intentionally not an approval.
    workflow = ROOT / ".github/workflows/gate-snapshot-cutover.yml"
    lock = ROOT / "agent-ops.gate-snapshot.lock.json"
    assert sha256(workflow.read_bytes()).hexdigest() == (
        "5fda69e622f25cc7552eebb7caa18e7d89d3b4a6b1d248fc7c9b0c55c7daa42a"
    )
    assert sha256(lock.read_bytes()).hexdigest() == (
        "6b01c4f3c0edc707c9035109e04ea6d41f87366991064d482c61ee68cd8ef6f7"
    )
    assert workflow.read_text().count("${{ false &&") == 4


@pytest.mark.anyio
async def test_personal_startup_ignores_stale_credentials_without_optional_clients(monkeypatch):
    with patch.dict(os.environ, {}, clear=True):
        settings = Settings(
            _env_file=None,
            GATE_DOCUMENT_CLEANUP_ENABLED=False,
            GATE_AQUB_MEDIA_FORWARD_ENABLED=True,
            GATE_AQUB_FOOD_MEDIA_PROCESSING_ENABLED=True,
            GATE_AQUB_FOOD_MEDIA_DATA_GATE_APPROVED=True,
            TELEGRAM_AQUB_BOT_TOKEN="fixture-legacy",
            GATE_WATCH_VOICE_W1_ADMISSION="expired-fixture",
            TELEGRAM_BETA_BOT_TOKEN="fixture-inactive",
            TELEGRAM_BECOME_BOT_TOKEN="unused",
            TELEGRAM_BOT_TOKEN="fixture-core",
        )
    assert settings.gate_aqub_media_forward_enabled
    assert settings.gate_watch_voice_w1_admission.get_secret_value()
    assert not settings.gate_watch_voice_w1_enabled
    assert not settings.gate_beta_connector_enabled and not settings.gate_become_connector_enabled
    assert not settings.gate_alpha_connector_enabled
    # Reload only the factory. A missing optional worker or binding must not
    # prevent importing or starting the personal routes with connectors OFF.
    for module in (
        "app.infrastructure.become_connector_binding",
        "app.infrastructure.beta_connector_binding",
        "app.worker.beta_space",
    ):
        monkeypatch.setitem(sys.modules, module, None)
    spec = spec_from_file_location("fixture_gate_factory", ROOT / "app/main.py")
    assert spec and spec.loader
    main = module_from_spec(spec)
    spec.loader.exec_module(main)
    requests = []

    def reject(request):
        requests.append(request.method)
        pytest.fail("disabled product attempted HTTP")

    @asynccontextmanager
    async def database(_):
        yield SimpleNamespace(engine=object(), session_factory=Mock(side_effect=AssertionError))

    client = Mock(return_value=object())
    forbidden = AsyncMock(side_effect=AssertionError("disabled product started"))
    for name in (
        "reconcile_beta_katya_space_binding",
        "run_alpha_transcription_worker_loop",
    ):
        monkeypatch.setattr(main, name, forbidden)
    monkeypatch.setattr(main, "database_runtime_lifespan", database)
    monkeypatch.setattr(main, "build_readiness_service", lambda _: object())
    monkeypatch.setattr(main, "get_settings", lambda: settings)
    monkeypatch.setattr(main, "TelegramClient", client)
    monkeypatch.setattr(
        main,
        "build_telegram_http_client",
        lambda: httpx.AsyncClient(transport=httpx.MockTransport(reject)),
    )
    # The optional reconciliation loops may sleep until shutdown after skipping.
    # Wait for the core route, not for the end of those long-lived tasks.
    started = asyncio.Event()
    primary = AsyncMock(side_effect=lambda *_: started.set())
    monkeypatch.setattr(main, "reconcile_telegram_webhook_with_retries", primary)
    app = main.create_app()
    async with main.lifespan(app):
        await asyncio.wait_for(started.wait(), timeout=3)
        await asyncio.sleep(0)
        assert not hasattr(app.state, "beta_telegram_client")
        assert app.state.telegram_client is client.return_value
        paths = app.openapi()["paths"]
        assert "/mcp" in paths and "/telegram/webhook" in paths
        assert not any("aqub" in path.lower() for path in paths)
    primary.assert_awaited_once()
    forbidden.assert_not_called()
    client.assert_called_once()
    assert client.call_args.kwargs["credential"] == "fixture-core"
    assert not requests
