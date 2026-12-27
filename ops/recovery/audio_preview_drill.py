"""T16, offline. Run from the checkout with PostgreSQL 18 tools on PATH.

    PYTHONPATH=. python ops/recovery/audio_preview_drill.py

No target, input archive or provider credentials. Use only a newly initialized
loopback-only cluster, generated PCM and an in-process HTTP transport. Never apply.
"""

import asyncio
import io
import json
import subprocess
import tempfile
import wave
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import UUID

import httpx
from app.core.config import Settings
from app.infrastructure.audio_original import Originals, digest, source
from app.models.billing import BillingBudgetReservationModel
from app.models.canonical import Workspace
from app.models.domain import UNCLASSIFIED_PROJECT_ID, PhoneCallRecording, Project
from app.worker.audio_retention import Item, Selection, snapshot
from app.worker.audio_retention_preview import preview_candidate
from database import fresh_cluster
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

CUTOFF = datetime(2024, 2, 1, 12, tzinfo=UTC)
LATER = CUTOFF - timedelta(days=7)
EARLIER = LATER - timedelta(minutes=5)
META = {"id": "id:synthetic", "rev": "abc", "path_lower": "/alpha/calls/synthetic.wav"}


def require(condition, label):
    # Preview catches provider/validation errors. Drill invariant failures must escape.
    if not condition:
        raise AssertionError(label)


def run(env, *args):
    subprocess.run(args, env=env, check=True, stdout=subprocess.DEVNULL)


def audio():
    buf = io.BytesIO()
    with wave.open(buf, "wb") as stream:
        stream.setparams((1, 2, 8000, 0, "NONE", "NONE"))
        stream.writeframes(b"\x00\x01\x00\xff" * 400)
    return buf.getvalue()


def recording(key, data):
    saved, transcribed = (LATER, EARLIER) if key.id.int == 1 else (EARLIER, LATER)
    return PhoneCallRecording(
        id=key.id,
        workspace_key="synthetic",
        project_id=UNCLASSIFIED_PROJECT_ID,
        source_account_id="synthetic",
        source_kind="phone_call_dropbox",
        source_file_id=META["id"],
        source_revision=META["rev"] + str(key.id.int),
        source_path=META["path_lower"],
        filename="synthetic.wav",
        media_type="audio/wav",
        data=data,
        size_bytes=len(data),
        sha256=digest(data),
        received_at=EARLIER - timedelta(hours=1),
        transcription_status="transcribed",
        transcript_text="synthetic transcript",
        transcription_reason_code="telegram_voice_transcribed",
        transcribed_at=transcribed,
        text_saved_at=saved,
        summary_status="summarized",
        summarized_at=LATER,
        summary_text="synthetic summary",
    )


def engine(env, name, *, readonly=False):
    return create_async_engine(
        "postgresql+asyncpg://",
        pool_size=1,
        max_overflow=0,
        connect_args=dict(
            host=env["PGHOST"],
            port=int(env["PGPORT"]),
            database=name,
            user=env["PGUSER"],
            password=env["PGPASSWORD"],
            ssl=False,
            server_settings={"default_transaction_read_only": "on" if readonly else "off"},
        ),
    )


async def prepare(env, access, keys, data, dump):
    # The bootstrap file comes only from this run of fresh_cluster. Never read a user DSN.
    role = dict(env, PGUSER="bootstrap", PGPASSWORD=access.read_text().strip().rsplit(":", 1)[1])
    access.unlink()
    live = engine(role, "postgres")
    try:
        async with live.begin() as conn:
            oid = await conn.scalar(
                text("SELECT oid FROM pg_database WHERE datname=current_database()")
            )
            require(await conn.scalar(text("SHOW listen_addresses")) == "127.0.0.1", "not loopback")
            for model in (Project, PhoneCallRecording, Workspace, BillingBudgetReservationModel):
                await conn.run_sync(model.__table__.create)
        async with async_sessionmaker(live).begin() as session:
            session.add(
                Project(id=UNCLASSIFIED_PROJECT_ID, alias="test", name="Test", adapter_type="test")
            )
            await session.flush()
            session.add_all(recording(key, data) for key in keys)
    finally:
        await live.dispose()
    run(role, "pg_dump", "--no-owner", "--no-acl", "-Fc", "-f", dump, "postgres")
    empty = engine(env, "recovered")
    try:
        async with empty.connect() as conn:
            other = await conn.scalar(
                text("SELECT oid FROM pg_database WHERE datname=current_database()")
            )
            require(
                other != oid
                and await conn.scalar(
                    text("SELECT count(*) FROM pg_tables WHERE schemaname='public'")
                )
                == 0,
                "destination must be distinct and empty",
            )
    finally:
        await empty.dispose()
    run(env, "pg_restore", "--no-owner", "--no-acl", "--exit-on-error", "-d", "recovered", dump)
    return role


async def exercise(live, restored, settings, key, path):
    async with restored() as reader:
        row, covered = await snapshot(reader, settings, key)
        ref = source(row)
        require(ref and row.data == audio() and row.original_receipt is None, "bad restore")
        item = Item(**covered.model_dump(), file_id=ref.file_id, revision=ref.revision)
        row.transcript_text = "different restored text"
        await reader.flush()
        _, changed = await snapshot(reader, settings, key)
        require(changed.fingerprint != covered.fingerprint, "text must affect proof")
        await reader.rollback()

    calls = []
    results = {}
    meta = dict(META, rev=META["rev"] + str(key.id.int), size=len(audio()))

    def local(request):
        require(not live.kw["bind"].sync_engine.pool.checkedout(), "DB open during I/O")
        action = request.url.path.rsplit("/", 1)[-1]
        calls.append(action)
        if action == "download":
            require(json.loads(request.headers["Dropbox-API-Arg"])["path"] == meta["id"], "id")
            if not path.exists():
                return httpx.Response(409, json={"error": {".tag": "path"}})
            return httpx.Response(
                200, content=path.read_bytes(), headers={"Dropbox-API-Result": json.dumps(meta)}
            )
        require(action == "get_metadata", "unexpected operation")
        target = json.loads(request.content)["path"]
        if target == "/alpha/calls":
            return httpx.Response(200, json={".tag": "folder", "path_lower": target})
        require(target == meta["id"], "metadata id")
        return httpx.Response(200, json=meta)

    async def verify(label, expected, operations, *, proof=item, us=1, hold=False):
        calls.clear()
        accepted = await preview_candidate(
            live, settings, store, proof, now=CUTOFF + timedelta(microseconds=us), on_hold=hold
        )
        require(accepted is expected and calls == operations, label)
        results[label] = accepted

    async with httpx.AsyncClient(transport=httpx.MockTransport(local), trust_env=False) as http:
        store = Originals(http, "synthetic")
        await verify("younger", False, [], us=-1)
        await verify("exact", False, [], us=0)
        await verify("held", False, [], hold=True)
        await verify("unknown hold", False, [], hold=None)
        await verify(
            "changed text",
            False,
            [],
            proof=item.model_copy(update={"fingerprint": changed.fingerprint}),
        )
        good = ["download", "get_metadata", "get_metadata"]
        await verify("older", True, good)
        meta["rev"] += "x"
        await verify("other revision", False, ["download"])
        meta["rev"] = item.revision
        path.write_bytes(b"X" + audio()[1:])
        await verify("changed audio", False, ["download"])
        path.unlink()
        await verify("missing original", False, ["download"])
        path.write_bytes(audio())
        await verify("repeat", True, good)
    for sessions in (live, restored):
        async with sessions() as reader:
            row, after = await snapshot(reader, settings, key)
            require(
                row.data == audio() and row.original_receipt is None and after == covered,
                "changed archive",
            )
    return results


async def drill(root, env):
    settings = Settings.model_construct(
        gate_workspace_id="synthetic", dropbox_call_account_id="synthetic"
    )
    keys = [Selection(kind="call", id=UUID(int=i)) for i in (1, 2)]
    paths = [root / f"original{i}.wav" for i in (1, 2)]
    for path in paths:
        path.write_bytes(audio())
    dump = root / "synthetic.dump"
    role = await prepare(env, root / "bootstrap", keys, audio(), dump)
    live = engine(role, "postgres", readonly=True)
    restored = engine(env, "recovered")
    try:
        results = []
        for key, path in zip(keys, paths, strict=True):
            results.append(
                await exercise(
                    async_sessionmaker(live), async_sessionmaker(restored), settings, key, path
                )
            )
        require(results[0] == results[1], "timestamp order changed the decision")
        async with live.connect() as conn:
            require(await conn.scalar(text("SHOW transaction_read_only")) == "on", "live writable")
            version = await conn.scalar(text("SHOW server_version"))
        return dict(
            version=version,
            dump_bytes=dump.stat().st_size,
            rows=len(keys),
            boundary_us=[-1, 0, 1],
            eligible=[results[0][name] for name in ("younger", "exact", "older")],
            decision_by_case=results[0],
            unchanged=True,
            cases_per_row=len(results[0]),
        )
    finally:
        await live.dispose()
        await restored.dispose()


if __name__ == "__main__":
    with tempfile.TemporaryDirectory(prefix="t16-") as directory:
        root = Path(directory).resolve()
        with fresh_cluster(root / "cluster", root / "bootstrap") as env:
            require(env["PGHOST"] == "127.0.0.1", "non-local destination")
            result = asyncio.run(drill(root, env))
    print(json.dumps(result, sort_keys=True))
