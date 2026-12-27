"""Offline child process for Gate CI. Read from stdin in the exact built image."""

import argparse
import asyncio
import json
import os
import re
import shutil
import subprocess
import sys
import tomllib
from importlib import import_module, metadata, util
from pathlib import Path

PROFILES = ("web", "contact", "personal-s2", "recovery-17", "recovery-18")
WEB_WORKERS = ("app.worker.watch_app_runner:main", "app.worker.watch_voice_scheduler:_main")
FACTORIES = ("app.api.personal_stage:create_app", "app.api.personal_stage:create_s3_app")
ENROLLMENT = ("app.personal_telegram.s2_enrollment_web", "app.personal_telegram.by_enrollment_web")


def load(target):
    module, attr = target.split(":")
    handler = getattr(import_module(module), attr)
    if not callable(handler):
        raise RuntimeError(f"Broken entry point {target}")
    return handler


async def serve(target, path, expected):
    import httpx

    app = load(target)
    async with app.router.lifespan_context(app):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="https://ci.example.invalid",
            trust_env=False,
        ) as client:
            response = await client.get(path)
            if response.status_code != 200 or response.json() != expected:
                raise RuntimeError(f"Invalid offline health response from {target}")
        if getattr(app.state, "enrollment", None) or getattr(app.state, "by_sender", None):
            raise RuntimeError("Unexpected active enrollment or sender")


def entrypoints(profile, root, source):
    scripts = tomllib.loads((root / "pyproject.toml").read_text())["project"]["scripts"]
    if not source:
        installed = {
            entry.name: entry.value
            for entry in metadata.distribution("gate").entry_points
            if entry.group == "console_scripts"
        }
        if installed != scripts or not all(shutil.which(name) for name in scripts):
            raise RuntimeError("Missing or stale packaged console scripts")
    names = sorted(scripts) if profile == "web" else ["gate-contact-sync"]
    for name in names:
        load(scripts[name])
    return names


def check_dependencies(profile, source):
    required = {
        "web": ("telethon", "mechanize", "asyncpg", "uvicorn", "alembic", "PIL"),
        "contact": ("telethon",),
        "personal-s2": ("telethon", "mechanize", "asyncpg", "aiosqlite", "PIL", "uvicorn"),
        "recovery": ("psycopg", "pyrage"),
    }
    for module in required[profile]:
        import_module(module)
    if source:
        return
    if profile == "personal-s2":
        import_module("qrcode")
    excluded = {
        "web": ("pyrage", "qrcode"),
        "contact": ("pyrage", "qrcode", "mechanize"),
        "personal-s2": ("pyrage", "docx", "openpyxl", "pypdf"),
        "recovery": ("telethon", "fastapi", "app", "mechanize"),
    }
    for module in ("pytest", "mypy", *excluded[profile]):
        if util.find_spec(module) is not None:
            raise RuntimeError(f"Unexpected {module} in {profile} image")
    if profile in ("web", "personal-s2") and not all(
        shutil.which(binary) for binary in ("ffmpeg", "ffprobe")
    ):
        raise RuntimeError("Missing media tools")


def check_postgres(major):
    for tool in ("postgres", "pg_dump", "pg_restore", "initdb", "pg_ctl"):
        location = shutil.which(tool)
        if not location:
            raise RuntimeError(f"Missing PostgreSQL {major} {tool}")
        # Debian client commands may resolve to pg_wrapper. Probe the actual PATH.
        result = subprocess.run(
            [location, "--version"], capture_output=True, text=True, timeout=5, check=True
        )
        if not re.match(rf"^{tool} \(PostgreSQL\) {major}(?:\.|\s|$)", result.stdout):
            raise RuntimeError(f"Unexpected PostgreSQL version for {tool}, expected {major}")


async def probe(profile, root, source):
    recovery = profile.startswith("recovery-")
    if source or profile != "contact":
        sys.path.insert(0, str(root))
    check_dependencies("recovery" if recovery else profile, source)
    if recovery:
        load("run:main")
        if not source:
            check_postgres(profile.split("-")[1])
        return ["run:main"]
    if profile == "personal-s2":
        for module in ENROLLMENT:
            await serve(module + ":app", "/health", {"status": "ok"})
        return list(ENROLLMENT)
    scripts = entrypoints(profile, root, source)
    if profile == "contact":
        parser = load("app.contact_sync.cli:build_parser")()
        assert parser.parse_args(["sync"]).command == "sync"
        return scripts
    for target in (*WEB_WORKERS, *FACTORIES):
        load(target)
    await serve("app.main:app", "/live", {"service": "gate", "status": "alive"})
    return [*scripts, *WEB_WORKERS, *FACTORIES, "app.main:app"]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", choices=PROFILES)
    parser.add_argument("--source", type=Path, help="Local source-only smoke without image claims")
    options = parser.parse_args()
    recovery = options.profile.startswith("recovery-")
    root = Path("/job" if recovery else "/app")
    if options.source:
        root = options.source.resolve(strict=True)
        if recovery:
            root /= "ops/recovery"
    if not sys.flags.isolated or not sys.dont_write_bytecode:
        raise RuntimeError("Run with python -I -B in a clean working directory")
    if Path.cwd() == root:
        raise RuntimeError("The application source must not be the working directory")
    path = os.environ.get("PATH", os.defpath)
    os.environ.clear()
    os.environ["PATH"] = path
    if options.profile == "web":
        os.environ.update(
            GATE_ENV="ci",
            GATE_DOCUMENT_CLEANUP_ENABLED="false",
            DATABASE_URL="postgresql+asyncpg://fixture@invalid.test/unused",
        )
    attempts = []

    def audit(event, _args):
        if event in {"socket.connect", "socket.getaddrinfo", "socket.sendto"}:
            attempts.append(event)
            raise RuntimeError("Network disabled in startup probe")

    sys.addaudithook(audit)
    checked = asyncio.run(probe(options.profile, root, bool(options.source)))
    if attempts:
        raise RuntimeError("Unexpected network attempt")
    print(
        json.dumps(
            {
                "profile": options.profile,
                "source_only": bool(options.source),
                "checked": checked,
                "network": 0,
            }
        )
    )


if __name__ == "__main__":
    main()
