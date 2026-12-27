"""Static packaging contracts and clean source checks. Docker runs in CI separately."""

import json
import os
import shlex
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest
from scripts.gate_image_probe import ENROLLMENT, FACTORIES, WEB_WORKERS, check_postgres
from scripts.repository_sensitive_data_guard import scan_text

ROOT = Path(__file__).resolve().parents[2]
S2 = "Dockerfile.personal-s2"
CONTACT = "Dockerfile.contact-sync"
RECOVERY = "ops/recovery/Dockerfile"
WEB = "Dockerfile"
I4 = "Dockerfile.i4"

# None means Railway inherits the exact CMD and ENTRYPOINT from the image.
DEPLOYS = {
    "railway.toml": (WEB, "uvicorn app.main:app"),
    "railway.personal-s1.toml": (WEB, f"uvicorn {FACTORIES[0]} --factory"),
    "railway.personal-s3.toml": (WEB, f"uvicorn {FACTORIES[1]} --factory"),
    "railway.watch-app.toml": (WEB, "python -m app.worker.watch_app_runner"),
    "railway.watch-scheduler.toml": (WEB, "python -m app.worker.watch_voice_scheduler"),
    "railway.personal-s2.toml": (S2, None),
    "railway.personal-by.toml": (S2, f"uvicorn {ENROLLMENT[1]}:app"),
    "railway.i4.toml": (I4, "python -m app.become_i4_service"),
    "ops/recovery/railway.toml": (RECOVERY, None),
    "ops/recovery/railway-ru.toml": (
        RECOVERY,
        "env -u PGDATA /opt/recovery/bin/python /job/run.py backup ru",
    ),
}
CMD = {
    WEB: ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"],
    CONTACT: ["gate-contact-sync", "sync"],
    S2: [
        "uvicorn",
        f"{ENROLLMENT[0]}:app",
        "--host",
        "0.0.0.0",
        "--port",
        "8000",
        "--no-access-log",
    ],
    I4: ["python", "-m", "app.become_i4_service"],
    RECOVERY: ["backup", "main"],
}


def recipe(path):
    return (ROOT / path).read_text(encoding="utf-8").replace("\\\n", " ")


def test_all_railway_manifests_and_image_defaults():
    configs = {
        str(path.relative_to(ROOT))
        for base in (ROOT, ROOT / "ops/recovery")
        for path in base.glob("railway*.toml")
    }
    assert configs == set(DEPLOYS)
    for name, (dockerfile, target) in DEPLOYS.items():
        config = tomllib.loads((ROOT / name).read_text(encoding="utf-8"))
        assert config["build"] == {"builder": "DOCKERFILE", "dockerfilePath": dockerfile}
        command = config["deploy"].get("startCommand")
        if target is None:
            assert command is None
        else:
            assert target in command
        if name == "railway.toml":
            assert target in config["environments"]["staging"]["deploy"]["startCommand"]
    for file, expected in CMD.items():
        lines = recipe(file).splitlines()
        assert [json.loads(line[4:]) for line in lines if line.startswith("CMD ")] == [expected]
        entry = [json.loads(line[11:]) for line in lines if line.startswith("ENTRYPOINT ")]
        assert entry == (
            [["env", "-u", "PGDATA", "/opt/recovery/bin/python", "/job/run.py"]]
            if file == RECOVERY
            else []
        )


def dependencies(file, text):
    if file == S2:
        packages = {"Telethon==1.44.0", "qrcode==8.2", "mechanize==0.4.11", "aiosqlite"}
        (install,) = (
            line
            for line in text.splitlines()
            if line.startswith("RUN ") and "pip install -c /tmp/runtime.txt " in line
        )
        missing = packages - set(shlex.split(install))
        if missing:
            raise ValueError(f"{file}: missing {sorted(missing)}")
        assert "COPY constraints/runtime.txt /tmp/runtime.txt" in text
    elif file in {WEB, CONTACT}:
        extra = "personal-telegram" if file == WEB else "contact-sync"
        assert f'pip install -c constraints/runtime.txt ".[{extra}]"' in text
        extras = tomllib.loads(recipe("pyproject.toml"))["project"]["optional-dependencies"]
        assert "Telethon==1.44.0" in extras[extra]
    elif file == RECOVERY:
        assert "ARG PG_MAJOR=18" in text
        assert "-r /tmp/recovery.txt" in text
        assert {"psycopg[binary]", "pyrage"} == {
            line.split("==")[0] for line in recipe("ops/recovery/requirements.txt").splitlines()
        }
    elif file == I4:
        assert "pip install" not in text


@pytest.mark.parametrize("file", CMD)
def test_image_inputs(file):
    text = recipe(file)
    dependencies(file, text)
    assert not scan_text(Path(file), text)
    lines = [line.lstrip() for line in text.splitlines()]
    assert not any(line.upper().startswith("ADD ") for line in lines)
    inputs = {
        source.replace("${RECOVERY_ROOT}", "ops/recovery")
        for line in lines
        if line.upper().startswith("COPY ")
        for source in shlex.split(line)[1:-1]
    }
    base = {"pyproject.toml", "constraints", "app"}
    allowed = {
        WEB: base | {"alembic.ini", "src", "alembic", "agent_bundles"},
        CONTACT: base,
        S2: {"constraints/runtime.txt", "app", "alembic.ini", "alembic"},
        I4: {"app/become_i4_service.py"},
        RECOVERY: {
            f"ops/recovery/{name}"
            for name in ("requirements.txt", "run.py", "database.py", "storage.py")
        },
    }
    assert inputs == allowed[file]
    for name in inputs:
        path = ROOT / name
        assert path.exists() and not path.is_symlink()
        for item in path.rglob("*") if path.is_dir() else [path]:
            assert not item.is_symlink()
            assert not item.name.startswith(".env")
            assert item.suffix.lower() not in {".session", ".key", ".sqlite", ".sqlite3", ".pem"}
            if name.startswith("ops/recovery/"):
                assert not scan_text(item, item.read_text(encoding="utf-8"))


def test_removing_telethon_only_breaks_personal_s2():
    with pytest.raises(ValueError, match="Dockerfile.personal-s2: missing .*Telethon"):
        dependencies(S2, recipe(S2).replace("'Telethon==1.44.0'", ""))
    for name in CMD.keys() - {S2}:
        dependencies(name, recipe(name))


@pytest.mark.parametrize("profile", ["contact", "personal-s2", "web"])
def test_clean_source_startup(profile, tmp_path):
    process = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(ROOT / "scripts/gate_image_probe.py"),
            profile,
            "--source",
            str(ROOT),
        ],
        cwd=tmp_path,
        env={"PATH": os.defpath},
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    result = json.loads(process.stdout)
    assert result["source_only"] and result["network"] == 0
    if profile == "web":
        scripts = tomllib.loads(recipe("pyproject.toml"))["project"]["scripts"]
        assert set(result["checked"]) == {*scripts, *WEB_WORKERS, *FACTORIES, "app.main:app"}
    elif profile == "personal-s2":
        assert result["checked"] == list(ENROLLMENT)
    else:
        assert result["checked"] == ["gate-contact-sync"]


def test_i4_reuses_isolated_workflow():
    workflow = recipe(".github/workflows/become-i4-check.yml")
    assert "docker build --file Dockerfile.i4" in workflow
    assert "BECOME_LIVE_ENABLED=false" in workflow
    assert "127.0.0.1:18080/healthz" in workflow


@pytest.mark.parametrize("version", ["17.12", "18.7", "170.1"])
def test_verify_postgres_behind_wrapper(tmp_path, monkeypatch, version):
    wrapper = tmp_path / "pg_wrapper"
    wrapper.write_text(
        '#!/bin/sh\n[ "$1" = "--version" ] || exit 1\n'
        'version=17.12\ncase "$0" in */pg_dump) version=' + version + ";; esac\n"
        'echo "${0##*/} (PostgreSQL) $version (Debian)"\n'
    )
    wrapper.chmod(0o700)
    for name in ("postgres", "pg_dump", "pg_restore", "initdb", "pg_ctl"):
        (tmp_path / name).symlink_to(wrapper)
    monkeypatch.setenv("PATH", str(tmp_path))
    if version == "17.12":
        check_postgres("17")
        (tmp_path / "pg_restore").unlink()
        with pytest.raises(RuntimeError, match="Missing PostgreSQL 17 pg_restore"):
            check_postgres("17")
    else:
        with pytest.raises(RuntimeError, match="Unexpected PostgreSQL version for pg_dump"):
            check_postgres("17")
