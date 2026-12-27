"""Use the actual launch shell with only synthetic inputs and a local fake executable."""

import os
import shlex
import subprocess
import tomllib
from pathlib import Path

import pytest
from app.core.config import Settings

ROOT = Path(__file__).parents[1]
DOC = "GATE_DOCUMENT_SEND_ENABLED"
RICH = "GATE_RICH_SEND_ENABLED"


def launch(tmp_path, profile, flags):
    data = tomllib.loads((ROOT / "railway.toml").read_text())
    stub = tmp_path / "uvicorn"
    stub.write_text(
        "#!/bin/sh\n"
        'printf "%s\\n" "${GATE_DOCUMENT_SEND_ENABLED-unset}" "${GATE_RICH_SEND_ENABLED-unset}"\n'
    )
    stub.chmod(0o700)
    deploy = data if profile == "production" else data["environments"][profile]
    command = shlex.split(deploy["deploy"]["startCommand"])
    assert command[:2] == ["/bin/sh", "-c"]
    values = subprocess.run(
        command,
        env={"PATH": os.fspath(tmp_path), **flags},
        text=True,
        check=True,
        capture_output=True,
        timeout=5,
    ).stdout.splitlines()
    assert len(values) == 2
    inputs = {k: v for k, v in zip((DOC, RICH), values, strict=True) if v != "unset"}
    return Settings(_env_file=None, GATE_ENV=profile, **inputs)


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
def test_launch_keeps_explicit_denials(tmp_path, profile, flag, raw, expected, monkeypatch):
    for name in (DOC, RICH):
        monkeypatch.delenv(name, raising=False)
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
