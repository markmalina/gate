"""Old API aliases and worker imports must share one immutable wire contract."""

import subprocess
import sys
from pathlib import Path

import pytest
from app.api import mcp_results, personal_product_mcp
from app.core.http_payload import read_mcp_payload
from app.personal_telegram import by_sender_worker, group_attachment_transfer, product_bridge
from app.personal_telegram import product_contract as wire
from fastapi import HTTPException


@pytest.fixture
def anyio_backend():
    return "asyncio"


def test_import_contracts_without_starting_http_or_telegram():
    root = Path(__file__).resolve().parents[1]
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            "-c",
            """
import sys
sys.path.insert(0,sys.argv[1])
def offline(event, args):
    if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
        raise AssertionError(event)
sys.addaudithook(offline)
import app.personal_telegram.product_contract
import app.core.http_payload
assert not {"app.api", "fastapi", "telethon"}.intersection(sys.modules)
""",
            str(root),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        env={},
    )
    assert result.returncode == 0, result.stderr


def test_existing_ru_policy_names_and_by_reader():
    for key in (
        "BRIDGE_PATH",
        "SAVED_BRIDGE_PATH",
        "BRIDGE_HEADER",
        "MCP_RESOURCE",
        "PRODUCT_OWNER_SCOPE",
        "SEND_TOOL",
        "PRODUCT_SCOPES",
        "valid_bridge_token",
    ):
        assert getattr(personal_product_mcp, key) is getattr(wire, key)
        assert getattr(product_bridge, key) is getattr(wire, key)
    assert personal_product_mcp.RESULT_TOOL == wire.RESULT_TOOL
    assert group_attachment_transfer.MCP_RESOURCE == wire.MCP_RESOURCE
    assert wire.PRODUCT_OWNER_SCOPE == "gate:personal:owner"
    assert wire.PRODUCT_SCOPES == {
        "gate_personal_send_hello_world": "gate:personal:send_text",
        "gate_personal_hello_world_result": "gate:personal:jobs:read",
        "gate_personal_search_saved_messages": "gate:personal:saved:read",
        "gate_personal_read_saved_message": "gate:personal:saved:read",
        "gate_personal_list_saved_messages": "gate:personal:saved:content:read",
        "gate_personal_get_saved_message": "gate:personal:saved:content:read",
        "gate_personal_open_saved_media": "gate:personal:saved:media:read",
    }
    assert wire.valid_bridge_token("x" * 41 + "-_")
    for value in ("x" * 42, "x" * 44, "x" * 42 + "=", "x" * 42 + "\n"):
        assert not wire.valid_bridge_token(value)
    for module in (mcp_results, product_bridge, by_sender_worker):
        assert module.read_mcp_payload is read_mcp_payload


class Stream:
    def __init__(self, length, chunks):
        self.headers = {"content-length": length} if length is not None else {}
        self.chunks = chunks
        self.consumed = 0

    async def stream(self):
        for chunk in self.chunks:
            self.consumed += 1
            yield chunk


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("length", "chunks", "code", "consumed"),
    [
        ("8", [b"{}"], 413, 0),
        ("-1", [b"{}"], 400, 0),
        ("0" * 21, [b"{}"], 400, 0),
        ("７", [b"{}"], 400, 0),
        (None, [b"1234", b"5678", b"ignored"], 413, 2),
        ("1", [b"12345678"], 413, 1),
        (None, [b"x"], 422, 1),
        ("2", [b"[]"], 422, 1),
        (None, [b"\xff"], 422, 1),
    ],
)
async def test_declared_and_streamed_limits_precede_json(length, chunks, code, consumed):
    request = Stream(length, chunks)
    with pytest.raises(HTTPException) as exc:
        await read_mcp_payload(request, limit=7)
    assert (exc.value.status_code, request.consumed) == (code, consumed)


@pytest.mark.anyio
async def test_exact_limit_and_split_chunks():
    for module in (mcp_results, product_bridge, by_sender_worker):
        request = Stream("7", [b'{"i"', b":1}"])
        assert await module.read_mcp_payload(request, limit=7) == {"i": 1}
        assert request.consumed == 2
