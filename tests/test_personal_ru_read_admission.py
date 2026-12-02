import asyncio

import pytest
from app.api import personal_product_mcp as product
from app.core.config import Settings
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.dialog_catalog import DIALOGS_TOOL
from app.personal_telegram.group_directory import MEMBERS_TOOL
from app.personal_telegram.ru_channels import CHANNEL_POSTS_TOOL
from app.personal_telegram.ru_history import HISTORY_TOOL, INBOX_TOOL
from app.personal_telegram.ru_read_admission import RuReadAdmission, RuReadLimited
from jsonschema import Draft202012Validator
from pydantic import SecretStr
from telethon.errors import FloodPremiumWaitError, FloodWaitError


def test_mcp_read_schema_accepts_retry_after():
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("f" * 43),
    )
    schemas = {
        tool["name"]: tool["outputSchema"]
        for tool in product.product_tools(settings) if "outputSchema" in tool
    }
    for tool, error in [
        (DIALOGS_TOOL, "dialog_catalog_rate_limited"),
        (MEMBERS_TOOL, "group_directory_rate_limited"),
        (CHANNEL_POSTS_TOOL, "history_rate_limited"),
        (HISTORY_TOOL, "history_rate_limited"),
        (INBOX_TOOL, "history_rate_limited"),
    ]:
        Draft202012Validator(schemas[tool]).validate({
            "error": error, "sent": False, "retry_after": 15,
        })


class Clock:
    now = 100.0

    def __call__(self):
        return self.now

    async def sleep(self, seconds):
        self.now += seconds


@pytest.mark.anyio
async def test_pages_are_paced_and_overlap_is_rejected_before_provider():
    clock = Clock()
    admission = RuReadAdmission(clock=clock, interval_clock=clock, sleep=clock.sleep)
    entered, finish = asyncio.Event(), asyncio.Event()
    calls = []

    async def read():
        calls.append(clock())
        entered.set()
        await finish.wait()
        return "page"

    first = asyncio.create_task(admission.run(read))
    await entered.wait()
    with pytest.raises(RuReadLimited) as busy:
        await admission.run(read)
    assert busy.value.retry_after == 1
    finish.set()
    assert await first == "page"
    assert await admission.run(read) == "page"
    assert calls == [100.0, 101.0]


@pytest.mark.anyio
@pytest.mark.parametrize("error_type", [FloodWaitError, FloodPremiumWaitError])
async def test_flood_deadline_survives_worker_restart(tmp_path, error_type):
    clock = Clock()
    path = tmp_path / "ru-deadline"
    admission = RuReadAdmission(path, clock=clock, interval_clock=clock, sleep=clock.sleep)

    async def flood():
        raise error_type(request=None, capture=29)

    with pytest.raises(RuReadLimited) as limited:
        await admission.run(flood)
    assert limited.value.retry_after == 29
    assert path.stat().st_mode & 0o777 == 0o600

    clock.now += 3.5
    restarted = RuReadAdmission(path, clock=clock, interval_clock=clock, sleep=clock.sleep)
    calls = []

    async def read():
        calls.append(clock())
        return "page"

    with pytest.raises(RuReadLimited) as before:
        await restarted.run(read)
    assert before.value.retry_after == 26
    assert calls == []
    clock.now = 129.0
    assert await restarted.run(read) == "page"
    assert calls == [129.0]


@pytest.mark.anyio
async def test_invalid_flood_state_prevents_provider_read(tmp_path):
    path = tmp_path / "ru-deadline"
    path.write_text("invalid")
    admission = RuReadAdmission(path)

    async def read():
        pytest.fail("the provider must not be called with unreadable cooldown state")

    with pytest.raises(CommandRuntimeError, match="ru_read_cooldown_unavailable"):
        await admission.run(read)
