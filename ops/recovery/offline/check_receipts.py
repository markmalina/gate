"""Model 272 calls and 66 Watch receipts on a new local database with a fake Dropbox."""

import hashlib
import io
import json
import os
import subprocess
import tempfile
import uuid
from pathlib import Path

import pyrage
from database import fresh_cluster, inspect_target
from drill import Memory
from run import backup, recover
from storage import Dropbox


class Store(Memory):
    count = 0
    verify_original = Dropbox.verify_original

    def request(self, method, args):
        assert method == "download"
        self.count += 1
        fid = args["path"]
        data, path = refs[fid]
        b = io.BytesIO(data)
        b.headers = {
            "Dropbox-API-Result": json.dumps(
                dict(
                    id=fid,
                    rev="a",
                    size=len(data),
                    path_lower=path,
                    sharing_info={"parent_shared_folder_id": "synthetic"},
                )
            )
        }
        return b


with tempfile.TemporaryDirectory() as tmp:
    root = Path(tmp)
    owner = pyrage.x25519.Identity.generate()
    store = Store()
    refs = {}
    with fresh_cluster(root / "source") as env:
        dsn = (
            f"postgresql+asyncpg://recovery:{env['PGPASSWORD']}@127.0.0.1:{env['PGPORT']}/recovered"
        )
        subprocess.run(
            [os.environ["GATE_TEST_ALEMBIC"], "upgrade", "head"],
            env=dict(
                os.environ,
                DATABASE_URL=dsn,
                GATE_ENV="ci",
                TELEGRAM_BOT_USERNAME="gate_m_bot",
                PYTHONPATH=".",
            ),
            capture_output=True,
            check=True,
        )
        with inspect_target(env) as db:
            proj = uuid.uuid4()
            db.execute(
                """
                INSERT INTO projects(id, alias, name, adapter_type, is_active) VALUES
                (%s, 'test', 'test', 'test', false)
                """,
                (proj,),
            )
            for i in range(338):
                call = i < 272
                row = str(uuid.uuid4())
                path = ("/alpha/calls/" if call else "/alpha/voice/") + str(i)
                fid = "id:synthetic" + str(i)
                data = os.urandom(4096)
                refs[fid] = (data, path)
                digest = hashlib.sha256(data).hexdigest()
                receipt = dict(
                    row=row,
                    sha256=digest,
                    workspace=store.workspace,
                    account=store.account,
                    file_id=fid,
                    revision="a",
                    parent_digest=hashlib.sha256(("synthetic\n" + path).encode()).hexdigest(),
                    initial_without_backup="989",
                )
                fields = (
                    row,
                    store.workspace,
                    store.account,
                    fid,
                    path,
                    len(data),
                    digest,
                    "Синтетический текст " + str(i),
                    json.dumps(receipt),
                )
                if call:
                    db.execute(
                        """
                INSERT INTO phone_call_recordings (id, workspace_key, source_account_id,
                source_file_id, source_revision, source_path, filename, media_type,
                size_bytes, sha256, data, received_at, transcription_status,
                transcript_text, original_receipt, project_id) VALUES (%s, %s, %s, %s,
                'a', %s, 'test', 'audio/mpeg', %s, %s, NULL, now(), 'transcribed', %s,
                %s::jsonb, %s)
                """,
                        (*fields, proj),
                    )
                else:
                    db.execute(
                        """
                INSERT INTO watch_voice_notes (id, workspace_key, account_id, file_id,
                revision, source_path, filename, media_type, size_bytes, sha256, data,
                dropbox_modified_at, received_at, transcription_state, transcript,
                delivery_state, next_part, original_receipt) VALUES (%s, %s, %s, %s, 'a',
                %s, 'test', 'audio/mpeg', %s, %s, NULL, now(), now(), 'transcribed', %s,
                'delivered', 1, %s::jsonb)
                """,
                        fields,
                    )
        report = backup(store, "main", dsn, owner.to_public(), root)
        assert (
            store.count == 338
            and report["external_only"] == 338
            and report["checked_originals"] == 338
        )
    pin = {k: report[k] for k in ("key", "manifest", "scope")}
    final = recover(store, pin, owner, root / "own", root)
    assert final["transcripts"] == 338 and store.count == 676
    print(
        "OK",
        final["tables"],
        final["rows"],
        final["transcripts"],
        final["checked_originals"],
        final["restore_seconds"],
        report["total_seconds"],
    )
    data, path = refs[fid]
    refs[fid] = (b"x" * len(data), path)
    try:
        recover(store, pin, owner, root / "bad", root)
    except ValueError as exc:
        assert "bad download" in str(exc)
    else:
        raise AssertionError
    print("corrupt original rejected")
