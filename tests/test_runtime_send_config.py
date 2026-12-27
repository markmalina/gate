"""Use the actual launch shell with only synthetic inputs and a local fake executable."""

import os
import re
import shlex
import subprocess
import tomllib
from pathlib import Path
from unittest.mock import patch

import pytest
from app.api import acceptance_entry
from app.bootstrap.audio import build_watch_signals
from app.bootstrap.telegram import build_worker_health
from app.core.config import Settings
from app.core.config_profiles import BusinessSwitches, TelegramWorkers, WatchWake
from app.core.watch_voice_actions_oidc import GitHubOidcError, authenticate
from app.infrastructure.reply_sends import _runtime_send_enabled
from pydantic import ValidationError

ROOT = Path(__file__).parents[1]
DOC = "GATE_DOCUMENT_SEND_ENABLED"
RICH = "GATE_RICH_SEND_ENABLED"


# The only two executable paths accepted here are /bin/sh and our local stub.
PIN = "GATE_WATCH_VOICE_ACTIONS_WORKFLOW_SHA256"
BATCH = "GATE_WATCH_VOICE_EARLY_BATCH_SIZE"
EARLY = "GATE_WATCH_VOICE_EARLY_CARDS_ONLY"
VOICE = "GATE_WATCH_VOICE_ENABLED"
OIDC = "GATE_WATCH_VOICE_MARK_OIDC_ENABLED"
EXPORTS = {DOC, RICH, PIN, BATCH, EARLY, VOICE, OIDC}


@pytest.fixture(autouse=True)
def sterile_environment(monkeypatch):
    # BaseSettings still consults process variables even with _env_file=None.
    monkeypatch.setattr(os, "environ", {})


def launch(tmp_path, profile, flags):
    data = tomllib.loads((ROOT / "railway.toml").read_text())
    deploy = data if profile == "production" else data["environments"][profile]
    command = shlex.split(deploy["deploy"]["startCommand"])
    assert len(command) == 3 and command[:2] == ["/bin/sh", "-c"]
    *exports, start = command[2].split("; ")
    assert start == "exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000}"
    for statement in exports:
        assert re.fullmatch(r"export [A-Z_0-9]+=([a-z0-9]+|\$\{[A-Z_]+-true\})", statement)
    names = [entry.split("=", 1)[0].removeprefix("export ") for entry in exports]
    assert len(names) == len(set(names))
    assert set(names) == (EXPORTS if profile == "production" else set())

    values = {"GATE_ENV": profile, **flags}
    env = {key: value for key, value in values.items() if value is not None}
    assert all(re.fullmatch(r"(GATE|RAILWAY|MCP)_[A-Z_0-9]+", key) for key in env)
    stub = tmp_path / "uvicorn"
    stub.write_text(
        "#!/bin/sh\n"
        "printf '%s\\0' \"$@\"\n"
        + "".join(
            f"printf '%s\\0' \"${{{key}+{key}=${key}}}\"\n"
            for key in sorted(EXPORTS | env.keys())
        )
    )
    stub.chmod(0o700)
    output = subprocess.run(
        command, cwd=tmp_path, env={"PATH": os.fspath(tmp_path), **env},
        text=True, check=True, capture_output=True, timeout=5,
    ).stdout.split("\0")
    assert output[:5] == ["app.main:app", "--host", "0.0.0.0", "--port", "8000"]
    # Preserve missing, empty and literal "unset" as three distinct inputs.
    inputs = dict(record.split("=", 1) for record in output[5:] if record)
    with patch.object(os, "environ", inputs):
        return Settings(_env_file=None)


@pytest.mark.parametrize("profile", ["staging", "production"])
@pytest.mark.parametrize("flag", [DOC, RICH])
@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        ("true", True),
        ("false", False),
        ("0", False),
        ("", False),
        ("invalid", False),
        ("false; exit 1", False),
    ],
)
def test_launch_keeps_explicit_denials(tmp_path, profile, flag, raw, expected):
    flags = {flag: raw} if raw is not None else {}
    current = launch(tmp_path, profile, flags)
    values = {DOC: current.gate_document_send_enabled, RICH: current.gate_rich_send_enabled}
    default = profile == "production"
    assert values[flag] is (default if expected is None else expected)
    assert values[DOC if flag == RICH else RICH] is default


@pytest.mark.parametrize("value", [None, [], {}, 3, 1.0, b"\xff", "true ", "anything"])
def test_malformed_optional_switch_cannot_enable_other_modes(value):
    config = Settings(
        _env_file=None,
        GATE_SEND_ENABLED=False,
        GATE_DOCUMENT_SEND_ENABLED=value,
        GATE_RICH_SEND_ENABLED=True,
    )
    assert config.gate_send_enabled is False
    assert config.gate_document_send_enabled is False
    assert config.gate_rich_send_enabled is True


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.mark.parametrize("profile", ["staging", "production"])
@pytest.mark.parametrize(
    "inputs,staging,reason",
    [
        ({}, (False, False, False, 1), "watch_voice_actions_disabled"),
        ({VOICE: "true", OIDC: "false", EARLY: "false", BATCH: "2", PIN: "synthetic"},
         (True, False, False, 2), "watch_voice_actions_disabled"),
        ({VOICE: "false", OIDC: "true", EARLY: "true", BATCH: "5", PIN: "bad-pin"},
         (False, True, True, 5), "watch_voice_actions_pin_required"),
    ],
)
@pytest.mark.anyio
async def test_watch_exports_and_token_gate(tmp_path, profile, inputs, staging, reason):
    settings = launch(tmp_path, profile, inputs)
    production = profile == "production"
    assert (
        settings.gate_watch_voice_enabled,
        settings.gate_watch_voice_actions_enabled,
        settings.gate_watch_voice_early_cards_only,
        settings.gate_watch_voice_early_batch_size,
    ) == ((False, True, True, 5) if production else staging)
    if production:
        assert re.fullmatch("[a-f0-9]{64}", settings.gate_watch_voice_actions_workflow_sha256)
    else:
        assert settings.gate_watch_voice_actions_workflow_sha256 == inputs.get(PIN, "")
    # Never present a bearer token, even in the configured profile.
    expected = "watch_voice_oidc_token_required" if production else reason
    with patch("app.core.watch_voice_actions_oidc._decode", side_effect=AssertionError) as decode:
        with pytest.raises(GitHubOidcError, match=expected):
            await authenticate(authorization=None, settings=settings)
        decode.assert_not_called()


@pytest.mark.parametrize("profile", ["staging", "production"])
@pytest.mark.parametrize(
    "webhook,updates,archive,admission",
    [
        ("false", "true", "true", "synthetic"),
        ("true", "false", "false", "synthetic"),
        ("true", "true", "true", ""),
        ("true", "true", "true", "synthetic"),
    ],
)
def test_watch_signals(tmp_path, profile, webhook, updates, archive, admission):
    settings = launch(tmp_path, profile, {
        "GATE_WATCH_WEBHOOK_ENABLED": webhook,
        "GATE_WATCH_MARK_UPDATES_ENABLED": updates,
        "GATE_WATCH_WEBHOOK_ARCHIVE_ENABLED": archive,
        "GATE_WATCH_WEBHOOK_TRANSCRIPTION_ADMISSION": admission,
    })
    signals = build_watch_signals(settings)
    assert signals.enabled is (webhook == "true")
    assert (signals.update is signals.mark) is (updates == "true")
    active = webhook == archive == "true"
    assert (signals.archive is not None) is active
    assert (signals.transcription is not None) is (active and bool(admission))
    assert "synthetic" not in repr(WatchWake.from_settings(settings))


TRIAL = {
    "GATE_MCP_ENABLED": "true",
    "MCP_AUTH_MODE": "oauth",
    "GATE_TELEGRAM_WORKER_ENABLED": "true",
    "GATE_REPLY_SEQUENCE_WORKER_ENABLED": "true",
    "GATE_WATCH_VOICE_WORK_OWNER_SUBJECT": "synthetic",
    "GATE_SEND_ENABLED": "true",
    "GATE_ACCOUNT_RU_SEND_ENABLED": "true",
    "GATE_ACCOUNT_BY_SEND_ENABLED": "true",
}


@pytest.mark.parametrize("profile", ["staging", "production"])
@pytest.mark.parametrize(
    "changes,ru,by,trial",
    [
        ({}, True, True, True),
        ({"GATE_SEND_ENABLED": "false", DOC: "true", RICH: "true"}, False, False, False),
        ({"GATE_ACCOUNT_RU_SEND_ENABLED": "false"}, False, True, False),
        ({"GATE_ACCOUNT_BY_SEND_ENABLED": "false"}, True, False, False),
        ({"GATE_TELEGRAM_WORKER_ENABLED": "false"}, True, True, False),
        ({"GATE_REPLY_SEQUENCE_WORKER_ENABLED": None}, True, True, False),
        ({"GATE_MCP_ENABLED": "false"}, True, True, False),
        ({"MCP_AUTH_MODE": "temporary_bearer"}, True, True, False),
        ({"GATE_WATCH_VOICE_WORK_OWNER_SUBJECT": " "}, True, True, False),
        ({"GATE_ENV": None}, True, True, False),
        ({"GATE_ENV": "unexpected"}, True, True, False),
        ({"RAILWAY_SERVICE_NAME": "other"}, True, True, False),
        ({"GATE_WORKSPACE_ID": "other"}, True, True, False),
    ],
)
def test_business_switches_workers_and_trial(tmp_path, profile, changes, ru, by, trial):
    inputs = TRIAL | changes
    settings = launch(tmp_path, profile, inputs)
    switches = BusinessSwitches.from_settings(settings)
    assert (switches.enabled and switches.ru) is ru
    assert (switches.enabled and switches.by) is by
    for label, expected in (("RU", ru), ("BY", by), ("other", False)):
        assert _runtime_send_enabled(settings=settings, account_label_value=label) is expected
    workers = TelegramWorkers.from_settings(settings)
    health = build_worker_health(workers.telegram, workers.sequences, lambda: None)
    assert {item.name: item.enabled for item in health.snapshot().workers} == {
        "telegram": inputs["GATE_TELEGRAM_WORKER_ENABLED"] == "true",
        "reply_sequence": inputs["GATE_REPLY_SEQUENCE_WORKER_ENABLED"] == "true",
        "reply_sequence_notice": False,
    }
    visible = bool(acceptance_entry.descriptors(settings))
    assert visible is (profile == "production" and trial)


@pytest.mark.parametrize("profile", ["staging", "production"])
@pytest.mark.parametrize("name,bad", [
    ("GATE_SEND_ENABLED", "invalid"),
    ("GATE_ACCOUNT_BY_SEND_ENABLED", ""),
    ("GATE_TELEGRAM_WORKER_ENABLED", "disabled"),
    ("GATE_REPLY_SEQUENCE_MAX_IN_FLIGHT", "3"),
    ("GATE_REPLY_SEQUENCE_POLL_SECONDS", "0"),
    ("GATE_WORKSPACE_ID", ""),
])
def test_invalid_required_config_is_rejected_by_existing_parser(tmp_path, profile, name, bad):
    with pytest.raises(ValidationError) as error:
        launch(tmp_path, profile, {name: bad})
    assert [entry["loc"] for entry in error.value.errors()] == [(name,)]


@pytest.mark.parametrize("profile", ["staging", "production"])
def test_empty_environment_starts_no_trial_or_telegram_worker(tmp_path, profile):
    settings = launch(tmp_path, profile, {"GATE_ENV": None})
    assert settings.gate_env == "development"
    assert TelegramWorkers.from_settings(settings) == TelegramWorkers(False, False)
    assert WatchWake.from_settings(settings) == WatchWake(False, False, False, False)
    assert not acceptance_entry.configured(settings)


@pytest.mark.parametrize(
    "profile,railway,expected",
    [
        ("production", None, True),
        ("production", "production", True),
        ("production", "", False),
        ("production", "Production", False),
        ("production", "production ", False),
        ("staging", "staging", False),
    ],
)
def test_trial_rejects_contradictory_railway_environment(tmp_path, profile, railway, expected):
    settings = launch(tmp_path, profile, {
        **TRIAL, "GATE_ENV": "production", "RAILWAY_ENVIRONMENT_NAME": railway,
    })
    configured = acceptance_entry.configured(settings)
    visible = bool(acceptance_entry.descriptors(settings))
    assert configured is expected and visible is expected
    assert _runtime_send_enabled(settings=settings, account_label_value="RU")
    assert _runtime_send_enabled(settings=settings, account_label_value="BY")
