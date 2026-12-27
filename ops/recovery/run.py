"""One independent backup/drill or recovery to a fresh, stopped PostgreSQL cluster."""

import argparse
import hashlib
import io
import json
import os
import shutil
import signal
import sys
import tempfile
import time
import uuid
from datetime import UTC, datetime
from pathlib import Path

import pyrage
from database import restore, snapshot
from storage import Dropbox, Upload, freshness, require, require_main_schema, rotation_plan

LIMIT = 5_000_000_000
SMALL = 16 * 1024**2


def seal(store, name, obj, recipients):
    raw = json.dumps(obj, sort_keys=True).encode()
    writer = Upload(store, name, SMALL)
    writer.write(pyrage.encrypt(raw, recipients))
    return writer.finish()


def read_small(store, name, pin, identity):
    buf = io.BytesIO()
    require(0 < pin["size"] <= SMALL, "manifest limit")
    store.read(name, pin, buf)
    return json.loads(pyrage.decrypt(buf.getvalue(), [identity]))


class OriginalCoverageIncomplete(ValueError):
    """The database was restored and stopped, but an original could not be verified."""


def recover(store, pin, identity, target, scratch, access=None):
    started = time.monotonic()
    key = pin["key"]
    meta = read_small(store, key + ".manifest.age", pin["manifest"], identity)
    require(
        meta["scope"] == pin["scope"] and meta["key"] == key and meta["format"] == 1,
        "wrong snapshot",
    )
    require(0 < meta["dump"]["size"] <= LIMIT, "dump cap")
    require(
        shutil.disk_usage(scratch).free >= 2 * meta["dump"]["size"] + 2 * meta["database_bytes"],
        "insufficient verifier space",
    )
    # Only the verifier has scratch space. Authenticate the entire archive before SQL.
    with (
        tempfile.TemporaryFile(dir=scratch) as encrypted,
        tempfile.TemporaryFile(dir=scratch) as dump,
    ):
        store.read(key + ".dump.age", meta["dump"], encrypted)
        pyrage.decrypt_io(encrypted, dump, [identity])
        dump.seek(0)
        refs = restore(dump, meta, target, access)
    # No Dropbox access from the restored database. It is already stopped.
    try:
        for account, workspace, file_id, revision, size, digest, binding in sorted(set(refs)):
            require(
                store.workspace and workspace == store.workspace and account == store.account,
                "original scope",
            )
            store.verify_original(file_id, revision, size, digest, binding)
    except Exception:
        # Keep the private pending pin. Do not publish a receipt or expose the
        # storage error, path, account or response body in the failure signal.
        raise OriginalCoverageIncomplete("external_originals_incomplete") from None
    proof = meta["proof"]
    return dict(
        **pin,
        cut=meta["cut"],
        bytes=meta["dump"]["size"],
        restore_seconds=round(time.monotonic() - started, 3),
        tables=len(proof["tables"]),
        rows=sum(t["rows"] for t in proof["tables"].values()),
        transcripts=sum(v[0] for v in proof["audio"].values()),
        actual_age_seconds=round(
            (datetime.now(UTC) - datetime.fromisoformat(meta["cut"])).total_seconds(), 3
        ),
        external_only=len(refs),
        expired_audio=sum(v[1] for v in proof["audio"].values()) - len(refs),
        checked_originals=len(set(refs)),
        mode="database_only_offline",
        verified_at=datetime.now(UTC).isoformat(),
    )


def backup(store, scope, dsn, owner, scratch):
    start = time.monotonic()
    key = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ-") + uuid.uuid4().hex
    # Owner can restore independently. A one-use second identity dies with this process.
    verifier = pyrage.x25519.Identity.generate()
    recipients = [owner, verifier.to_public()]
    out = Upload(store, key + ".dump.age", LIMIT)
    with snapshot(scope, dsn) as (meta, reader):
        pyrage.encrypt_io(reader, out, recipients)
    meta.update(
        key=key,
        format=1,
        dump=out.finish(),
        recipient_sha256=hashlib.sha256(str(owner).encode()).hexdigest(),
    )
    manifest = seal(store, key + ".manifest.age", meta, recipients)
    pin = dict(key=key, scope=scope, manifest=manifest)
    # Pin is a private recovery input. Preserve outside Dropbox even if the drill fails.
    print(json.dumps({"pending": pin}), flush=True)
    # Keep a recoverable encrypted pair even on an unrecognized new schema.
    # Only new main receipts are gated. Historical recover never writes verified.
    if scope == "main":
        require_main_schema(meta["proof"])
    with tempfile.TemporaryDirectory(dir=scratch) as root:
        report = recover(store, pin, verifier, Path(root) / "isolated", scratch)
    report["total_seconds"] = round(time.monotonic() - start, 3)
    receipt = seal(store, key + ".verified.age", report, recipients)
    require(report == read_small(store, key + ".verified.age", receipt, verifier), "receipt")
    return report


def main():
    os.umask(0o077)

    def stop(*_):
        raise TimeoutError("interrupted")

    for event in (signal.SIGALRM, signal.SIGTERM):
        signal.signal(event, stop)
    signal.alarm(3600)
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=("backup", "recover", "retention", "check"))
    parser.add_argument("scope", choices=("main", "ru"))
    parser.add_argument("--pin", type=Path)
    parser.add_argument("--identity", type=Path)
    parser.add_argument("--target", type=Path)
    parser.add_argument("--access", type=Path)
    parser.add_argument("--legacy", action="store_true", help="read historical archive only")
    args = parser.parse_args()
    require(os.environ.get("GATE_RECOVERY_JOB") == args.action + "-" + args.scope, "disabled")
    scratch = Path(os.environ["RECOVERY_SCRATCH"]).resolve(strict=True)
    require(scratch.is_dir() and scratch.stat().st_mode & 0o077 == 0, "private scratch")
    require(
        not any(
            k in os.environ
            for k in ("PGDATA", "DATABASE_URL", "OPENAI_API_KEY", "TELEGRAM_BOT_TOKEN")
        ),
        "not a clean worker",
    )
    require(not os.environ.get("RAILWAY_VOLUME_MOUNT_PATH"), "persistent volume on job")
    require(not args.legacy or args.action in ("recover", "check"), "legacy is read only")
    store = Dropbox(
        args.scope,
        legacy=args.legacy,
        originals=args.scope == "main" and args.action in ("backup", "recover"),
    )
    if args.action == "check":
        age = freshness(store.inventory(sizes=True), datetime.now(UTC), scope=args.scope)
        print(json.dumps({"age_seconds": age}))
    elif args.action == "retention":
        print(json.dumps({"review_only": rotation_plan(store.inventory(), datetime.now(UTC))}))
    elif args.action == "backup":
        owner = pyrage.x25519.Recipient.from_str(os.environ["OWNER_AGE_RECIPIENT"])
        report = backup(store, args.scope, os.environ["SOURCE_DSN"], owner, scratch)
        print(json.dumps({"verified": report}), flush=True)
    else:
        require(
            "SOURCE_DSN" not in os.environ
            and args.access
            and args.target
            and args.identity
            and args.pin,
            "offline recovery inputs",
        )
        require(args.identity.stat().st_mode & 0o077 == 0, "private identity")
        identity = pyrage.x25519.Identity.from_str(
            next(
                s for s in args.identity.read_text().splitlines() if s.startswith("AGE-SECRET-KEY-")
            )
        )
        pin = json.loads(args.pin.read_text())
        pin = {k: pin[k] for k in ("key", "manifest", "scope")}
        require(pin["scope"] == args.scope, "wrong scope")
        print(
            json.dumps(
                {"recovered": recover(store, pin, identity, args.target, scratch, args.access)}
            )
        )


if __name__ == "__main__":
    try:
        main()
    except Exception as exc:
        # Never log DSNs, Dropbox responses, SQL or a failed COPY row.
        print("GATE_RECOVERY_FAILED", type(exc).__name__, file=sys.stderr)
        sys.exit(1)
