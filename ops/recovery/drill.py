"""Non-network drill with real PostgreSQL, age and an in-memory object store."""

import hashlib
import io
import json
import os
import subprocess
import tempfile
import tomllib
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import TestCase, main, skipUnless
from unittest.mock import patch

import pyrage
from database import AUDIO, BASE, STATE, expired_audio, fresh_cluster, inspect_target, snapshot
from run import backup, read_small, recover
from storage import (
    BLOCK,
    CHUNK,
    MAIN_REVISIONS,
    Dropbox,
    MainSchemaIncomplete,
    Upload,
    freshness,
    rotation_plan,
    verify_stream,
)


class Memory:
    workspace = "test-workspace"
    account = "test-account"
    body = b"synthetic-original"

    def verify_original(self, file_id, revision, size, digest, binding):
        assert binding == (
            "watch_voice_notes",
            "/Alpha/Voice/One",
            hashlib.sha256(b"demo\n/alpha/voice/one").hexdigest(),
        )
        assert file_id == "id:original" and revision == "test-revision"
        assert len(self.body) == size and hashlib.sha256(self.body).hexdigest() == digest

    def __init__(self):
        self.items = {}
        self.parts = 0

    def start(self):
        return bytearray()

    def send(self, session, offset, data, name):
        assert len(session) == offset
        session.extend(data)
        self.parts += 1
        if name:
            assert name not in self.items
            self.items[name] = bytes(session)
            digest = hashlib.sha256()
            for i in range(0, len(session), BLOCK):
                digest.update(hashlib.sha256(session[i : i + BLOCK]).digest())
            return dict(size=len(session), name=name, content_hash=digest.hexdigest(), rev="1")

    def read(self, name, pin, output):
        verify_stream(io.BytesIO(self.items[name]), pin, output)


def seed(db, scope, *, multipart=True):
    if scope == "main":
        db.execute("CREATE TABLE alembic_version(version_num text primary key)")
        db.execute("INSERT INTO alembic_version VALUES ('0131_gate_voice_cap')")
        db.execute("""
            CREATE TABLE messages(id int primary key);
            CREATE TABLE telegram_receipts(id int primary key);
            CREATE TABLE reply_tasks(id int primary key);
            CREATE TABLE reply_drafts(id int primary key);
            CREATE TABLE gate_openai_actions(id int primary key)
        """)
        for table, field in STATE[scope].items():
            db.execute(f"CREATE TABLE {table}(id int PRIMARY KEY, {field} text, k text unique)")
            db.execute(f"INSERT INTO {table} VALUES (1,'unknown','idempotent')")
            if table in AUDIO:
                db.execute(f"""ALTER TABLE {table} ADD COLUMN {AUDIO[table]} text,
                     ADD COLUMN size_bytes int, ADD COLUMN data bytea, ADD COLUMN sha256 text""")
                large = multipart and table == "watch_voice_notes"
                payload = os.urandom(CHUNK + 512 if large else 99)
                db.execute(
                    f"""UPDATE {table} SET data=%s, size_bytes=%s,
                           sha256=%s,{AUDIO[table]}='Проверка'""",
                    (payload, len(payload), hashlib.sha256(payload).hexdigest()),
                )
    else:
        db.execute("""
        CREATE TABLE personal_command_bindings(id int PRIMARY KEY, workspace text,
          account_id text, owner_subject text, session_generation int, revision int,
          key_version text, ciphertext bytea not null, custody_state text,
          lease_owner text, lease_generation int, health_state text);
        INSERT INTO personal_command_bindings VALUES
          (1,'ws','test','owner',1,1,'v1','synthetic-session','prepared','worker',2,'ready');
        CREATE TABLE personal_command_operations(id int primary key,
          binding_id int REFERENCES personal_command_bindings, state text, k text unique);
        INSERT INTO personal_command_operations VALUES (3,1,'unknown','once');
        CREATE TABLE personal_command_attempts(operation_id int unique
          REFERENCES personal_command_operations, state text);
        INSERT INTO personal_command_attempts VALUES (3,'unknown');
        """)


def migrate_source(env, store):
    dsn = (
        f"postgresql+asyncpg://recovery:{env['PGPASSWORD']}@"
        f"127.0.0.1:{env['PGPORT']}/recovered"
    )
    subprocess.run(
        [os.environ["GATE_TEST_ALEMBIC"], "upgrade", "head"],
        env={
            "DATABASE_URL": dsn,
            "GATE_ENV": "ci",
            "TELEGRAM_BOT_USERNAME": "gate_m_bot",
            "PYTHONPATH": ".",
            "PATH": os.environ["PATH"],
        },
        check=True,
        capture_output=True,
    )
    with inspect_target(env) as db:
        external = db.execute("""SELECT EXISTS (SELECT FROM information_schema.columns
            WHERE table_name='watch_voice_notes'
            AND column_name='original_receipt')""").fetchone()[0]
        if external:
            sha = hashlib.sha256(store.body).hexdigest()
            receipt = dict(
                row="1",
                account=store.account,
                workspace=store.workspace,
                sha256=sha,
                file_id="id:original",
                revision="test-revision",
                parent_digest=hashlib.sha256(b"demo\n/alpha/voice/one").hexdigest(),
            )
            db.execute(
                """INSERT INTO watch_voice_notes
            (id,workspace_key,account_id,file_id,revision,source_path,filename,
             media_type,size_bytes,sha256,data,dropbox_modified_at,received_at,
             transcription_state,transcript,delivery_state,next_part,original_receipt)
            VALUES ('1',%s,%s,'id:original','test-revision','/Alpha/Voice/One',
            'test','audio/mpeg',
            %s,%s,NULL,now(),now(),'transcribed','Тест','delivered',1,%s::jsonb)""",
                (
                    store.workspace,
                    store.account,
                    len(store.body),
                    sha,
                    json.dumps(receipt),
                ),
            )
    return dsn, external


def read_restored(target, access, query):
    port = access.read_text().split(":")[1]
    env = dict(
        BASE,
        PGHOST="127.0.0.1",
        PGPORT=port,
        PGPASSFILE=str(access),
        PGUSER="bootstrap",
        PGDATABASE="recovered",
        PGSSLMODE="disable",
    )
    ctl = ["pg_ctl", "-D", target / "pg", "-w"]
    subprocess.run(
        [*ctl, "start", "-l", target / "private.log"],
        check=True,
        env=BASE,
        capture_output=True,
    )
    try:
        rows = subprocess.check_output(["psql", "-XAtw", "-c", query], env=env)
        return rows.strip()
    finally:
        subprocess.run(
            [*ctl, "stop", "-m", "fast"], env=BASE, check=True, capture_output=True
        )


class Drill(TestCase):
    @skipUnless(os.getenv("GATE_TEST_ALEMBIC"), "optional full Gate migrations")
    def test_migrations(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = pyrage.x25519.Identity.generate()
            store = Memory()
            with fresh_cluster(root / "source") as env:
                dsn, external = migrate_source(env, store)
                report = backup(store, "main", dsn, owner.to_public(), root)
                self.assertEqual(report["checked_originals"], int(external))
            pin = {k: report[k] for k in ("key", "manifest", "scope")}
            access = root / "restore.pgpass"
            again = recover(store, pin, owner, root / "owner", root, access)
            target = root / "owner"
            query = "SELECT count(*) FROM alembic_version"
            self.assertEqual(read_restored(target, access, query), b"1")
            self.assertGreater(again["tables"], 100)
            print(
                "GATE",
                again["tables"],
                again["rows"],
                report["bytes"],
                report["restore_seconds"],
                again["restore_seconds"],
            )

    @skipUnless(os.getenv("GATE_TEST_ALEMBIC"), "optional full Gate migrations")
    def test_external_coverage_incomplete(self):
        class Damaged(Memory):
            verify_original = Dropbox.verify_original
            mode = "missing"
            probes = 0

            def request(self, operation, args):
                assert operation == "download" and args == {"path": "id:original"}
                self.probes += 1
                if self.mode == "missing":
                    raise FileNotFoundError("synthetic-private-marker")
                reply = io.BytesIO(self.body[:-1])
                reply.headers = {"Dropbox-API-Result": json.dumps({
                    "id": "id:original", "rev": "test-revision", "size": len(self.body),
                    "path_lower": "/alpha/voice/one",
                    "sharing_info": {"parent_shared_folder_id": "demo"},
                })}
                return reply

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = pyrage.x25519.Identity.generate()
            store = Damaged()
            out, errors = io.StringIO(), io.StringIO()
            with fresh_cluster(root / "source") as env:
                dsn, external = migrate_source(env, store)
                self.assertTrue(external)
                with redirect_stdout(out), redirect_stderr(errors), self.assertRaises(
                    Exception
                ) as missing:
                    backup(store, "main", dsn, owner.to_public(), root)
                with inspect_target(env) as db:
                    self.assertTrue(db.execute(
                        "SELECT transcript='Тест' AND data IS NULL FROM watch_voice_notes"
                    ).fetchone()[0])
            # The private pending pin must survive a failed drill. Never echo it.
            packet = json.loads(out.getvalue())
            self.assertTrue(set(packet) == {"pending"})
            pin = packet["pending"]
            self.assertTrue(set(pin) == {"key", "scope", "manifest"})
            self.assertTrue(set(store.items) == {
                pin["key"] + ".dump.age", pin["key"] + ".manifest.age",
            })
            before = dict(store.items)
            store.mode = "short"
            target, access = root / "offline", root / "restore.pgpass"
            replay = io.StringIO()
            with redirect_stdout(replay), redirect_stderr(errors), self.assertRaises(
                Exception
            ) as short:
                recover(store, pin, owner, target, root, access)
            self.assertFalse(errors.getvalue() or replay.getvalue())
            self.assertTrue(store.items == before)
            self.assertEqual(store.probes, 2)
            self.assertFalse((target / "pg/postmaster.pid").exists())
            self.assertEqual(access.stat().st_mode & 0o777, 0o600)
            self.assertEqual(target.stat().st_mode & 0o777, 0o700)
            query = """
                SELECT (SELECT count(*) FROM watch_voice_notes
                        WHERE transcript='Тест' AND data IS NULL
                        AND original_receipt->>'revision'='test-revision') = 1
                    AND NOT EXISTS (SELECT FROM send_attempts)
                    AND NOT EXISTS (SELECT FROM telegram_outbox_events)
                    AND NOT EXISTS (SELECT FROM billing_budget_reservations);
            """
            self.assertEqual(read_restored(target, access, query), b"t")
            self.assertFalse((target / "pg/postmaster.pid").exists())
            for error in (missing.exception, short.exception):
                self.assertEqual(type(error).__name__, "OriginalCoverageIncomplete")
                self.assertTrue(str(error) == "external_originals_incomplete")

    def test_frozen_boundary(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with fresh_cluster(root / "source") as env:
                dsn = (
                    f"host=127.0.0.1 port={env['PGPORT']} user=recovery "
                    f"password={env['PGPASSWORD']} dbname=recovered sslmode=disable"
                )
                with inspect_target(env) as db:
                    seed(db, "main")
                    db.execute("CREATE SCHEMA aqub")
                    db.execute("CREATE TABLE aqub.outside(id int primary key)")
                    db.execute("CREATE TABLE public.cross_ref(k int REFERENCES aqub.outside)")
                with self.assertRaisesRegex(ValueError, "cross-schema"), snapshot("main", dsn):
                    pass
                with inspect_target(env) as db:
                    db.execute("DROP TABLE public.cross_ref")
                    db.execute("CREATE VIEW public.outside_view AS SELECT id FROM aqub.outside")
                with self.assertRaisesRegex(ValueError, "cross-schema"), snapshot("main", dsn):
                    pass
                with inspect_target(env) as db:
                    db.execute("DROP VIEW public.outside_view")
                    db.execute("CREATE SCHEMA unknown")
                    db.execute("CREATE TABLE unknown.unexpected(id int)")
                with self.assertRaisesRegex(ValueError, "unsupported table"), snapshot("main", dsn):
                    pass
                with inspect_target(env) as db:
                    db.execute("DROP TABLE unknown.unexpected")
                    db.execute("DROP SCHEMA unknown")
                with self.assertRaisesRegex(ValueError, "unsupported table"), snapshot("ru", dsn):
                    pass
                with snapshot("main", dsn) as (meta, reader):
                    self.assertEqual(meta["excluded_schemas"], ["aqub"])
                    listing = subprocess.run(
                        ["pg_restore", "--list"],
                        input=reader.read(),
                        capture_output=True,
                        check=True,
                        env=BASE,
                    ).stdout
                    self.assertIn(b"watch_voice_notes", listing)
                    self.assertNotIn(b"aqub", listing)
                report = backup(
                    Memory(), "main", dsn, pyrage.x25519.Identity.generate().to_public(), root
                )
                self.assertEqual(report["transcripts"], 3)

    def test_ru_journal_mixed_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Memory()
            owner = pyrage.x25519.Identity.generate()
            with fresh_cluster(root / "source") as env:
                dsn = (
                    f"host=127.0.0.1 port={env['PGPORT']} user=recovery "
                    f"password={env['PGPASSWORD']} dbname=recovered sslmode=disable"
                )
                with inspect_target(env) as db:
                    seed(db, "ru")
                    major = db.info.server_version // 10000
                    db.execute("""
                        CREATE TABLE personal_command_grants(
                            id int primary key, binding int references personal_command_bindings);
                        INSERT INTO personal_command_grants VALUES(1,1);
                        CREATE TABLE alembic_version(version_num text primary key);
                        INSERT INTO alembic_version VALUES ('0128_gate_personal_readback');
                        CREATE TABLE watch_voice_notes(id int PRIMARY KEY, extra text);
                        INSERT INTO watch_voice_notes VALUES(1,'excluded');
                        CREATE TABLE other_items(id int PRIMARY KEY);
                    """)
                with self.assertRaisesRegex(ValueError, "session boundary"), snapshot("ru", dsn):
                    pass
                target = ("127.0.0.1", "recovered", "recovery", major, env["PGPORT"])
                with patch("database.RU_SOURCE", target):
                    with self.assertRaisesRegex(ValueError, "RU source"), snapshot("main", dsn):
                        pass
                    report = backup(store, "ru", dsn, owner.to_public(), root)
                    self.assertEqual((report["tables"], report["rows"]), (4, 4))
                    pin = {k: report[k] for k in ("key", "manifest", "scope")}
                    meta = read_small(store, pin["key"] + ".manifest.age", pin["manifest"], owner)
                    self.assertEqual(meta["ru_journal_migration"], "0128_gate_personal_readback")
                    self.assertEqual(
                        set(meta["proof"]["tables"]),
                        {
                            "personal_command_bindings",
                            "personal_command_operations",
                            "personal_command_attempts",
                            "personal_command_grants",
                        },
                    )
                    for statement, reason in [
                        ("UPDATE alembic_version SET version_num='unknown'", "RU migration"),
                        ("CREATE TABLE personal_ru_event_deliveries(id int)", "journal layout"),
                        ("CREATE TABLE personal_command_extra(id int)", "journal layout"),
                        (
                            "ALTER TABLE other_items ADD FOREIGN KEY (id)"
                            " REFERENCES personal_command_operations(id)",
                            "journal dependency",
                        ),
                        (
                            "ALTER TABLE personal_command_grants ADD FOREIGN KEY (id)"
                            " REFERENCES watch_voice_notes(id)",
                            "journal dependency",
                        ),
                    ]:
                        with self.subTest(statement=statement), inspect_target(env) as db:
                            db.execute(statement)
                            db.commit()
                            try:
                                with (
                                    self.assertRaisesRegex(ValueError, reason),
                                    snapshot("ru", dsn),
                                ):
                                    pass
                            finally:
                                if statement.startswith("UPDATE"):
                                    db.execute(
                                        "UPDATE alembic_version "
                                        "SET version_num='0128_gate_personal_readback'"
                                    )
                                elif statement.startswith("CREATE"):
                                    db.execute("DROP TABLE " + statement.split()[2].split("(")[0])
                                else:
                                    name = statement.split()[2]
                                    db.execute(f"ALTER TABLE {name} DROP CONSTRAINT {name}_id_fkey")
            self.assertEqual(recover(store, pin, owner, root / "owner", root)["rows"], 4)

    def test_owner_expired_audio(self):
        stamp = "2026-10-19T13:52:00+03:00"
        received = datetime.fromisoformat(stamp) - timedelta(seconds=1)
        marker = dict(
            disposition="gate_expired_60d_v1",
            reason="Удалён как неактуальный для очистки базы",
            row="1",
            size_bytes=99,
            sha256="d" * 64,
            cutoff=stamp,
            deleted_at="2026-12-18T10:52:01+00:00",
        )
        auto = marker | dict(
            disposition="gate_expired_14d_v1",
            cutoff="2026-12-04T10:52:01+00:00",
        )
        self.assertTrue(expired_audio(auto, "1", 99, "d" * 64, received))
        for bad in (dict(cutoff=stamp), dict(cutoff=""), dict(size_bytes=8), dict(row="9")):
            with self.assertRaises(ValueError):
                expired_audio(auto | bad, "1", 99, "d" * 64, received)
        with self.assertRaises(ValueError):
            expired_audio(auto, "1", 99, "d" * 64, datetime.fromisoformat(auto["cutoff"]))
        self.assertFalse(expired_audio({"file_id": "id:test"}, "1", 99, "d" * 64, received))
        for changes in (
            dict(row="2"),
            dict(sha256="e" * 64),
            dict(size_bytes=8),
            dict(file_id="id:test"),
            dict(reason=""),
            dict(disposition="wrong"),
            dict(cutoff="2026-10-21"),
            dict(deleted_at="2026-12-18T10:51:59+00:00"),
        ):
            with self.assertRaises(ValueError):
                expired_audio(marker | changes, "1", 99, "d" * 64, received)
        with self.assertRaises(ValueError):
            expired_audio(marker, "1", 99, "d" * 64, datetime.fromisoformat(stamp))
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            owner = pyrage.x25519.Identity.generate()
            store = Memory()
            with fresh_cluster(root / "source") as env:
                dsn = (
                    f"host=127.0.0.1 port={env['PGPORT']} user=recovery "
                    f"password={env['PGPASSWORD']} dbname=recovered sslmode=disable"
                )
                with inspect_target(env) as db:
                    seed(db, "main")
                    for table in AUDIO:
                        db.execute(
                            f"ALTER TABLE {table} ADD COLUMN received_at timestamptz,"
                            " ADD COLUMN original_receipt jsonb"
                        )
                        if table != "telegram_voice_archives":
                            names = (
                                "source_file_id,source_revision,source_account_id,workspace_key,source_path"
                                if table == "phone_call_recordings"
                                else "file_id,revision,account_id,workspace_key,source_path"
                            )
                            for name in names.split(","):
                                db.execute(f"ALTER TABLE {table} ADD COLUMN {name} text")
                        db.execute(
                            f"UPDATE {table} SET data=NULL, received_at=%s,"
                            " original_receipt=(%s::jsonb || "
                            "jsonb_build_object('sha256',sha256,'size_bytes',size_bytes))",
                            (
                                received,
                                json.dumps(auto if table == "phone_call_recordings" else marker),
                            ),
                        )
                    db.execute("UPDATE phone_call_recordings SET transcript_text=NULL")
                report = backup(store, "main", dsn, owner.to_public(), root)
                self.assertEqual(
                    (report["expired_audio"], report["external_only"], report["transcripts"]),
                    (3, 0, 2),
                )
            pin = {k: report[k] for k in ("key", "manifest", "scope")}
            self.assertEqual(recover(store, pin, owner, root / "offline", root)["expired_audio"], 3)

    def test_roundtrip(self):
        for scope in ("main", "ru"):
            with self.subTest(scope=scope), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                owner = pyrage.x25519.Identity.generate()
                store = Memory()
                with fresh_cluster(root / "source") as env:
                    with inspect_target(env) as db:
                        seed(db, scope)
                        dsn = (
                            f"host=127.0.0.1 port={env['PGPORT']} user=recovery "
                            f"password={env['PGPASSWORD']} dbname=recovered sslmode=disable"
                        )
                    with snapshot(scope, dsn) as (_, reader):
                        with self.assertRaisesRegex(ValueError, "busy"), snapshot(scope, dsn):
                            pass
                        while reader.read(BLOCK):
                            pass
                    if scope == "ru":

                        class Truncate(Memory):
                            def read(self, name, pin, output):
                                if name.endswith(".dump.age"):
                                    self.items[name] = self.items[name][:-1]
                                super().read(name, pin, output)

                        bad = Truncate()
                        with self.assertRaisesRegex(ValueError, "bad download"):
                            backup(bad, scope, dsn, owner.to_public(), root)
                        self.assertFalse(any(k.endswith(".verified.age") for k in bad.items))
                    report = backup(store, scope, dsn, owner.to_public(), root)
                    self.assertEqual(len(store.items), 3)
                    if scope == "main":
                        self.assertGreater(store.parts, 3)
                        self.assertEqual(report["transcripts"], 3)
                # Source is now stopped. No verifier identity available.
                pin = {k: report[k] for k in ("key", "manifest", "scope")}
                again = recover(store, pin, owner, root / "owner", root)
                self.assertEqual(again["rows"], report["rows"])
                print(
                    "OFFLINE",
                    scope,
                    again["rows"],
                    report["bytes"],
                    report["restore_seconds"],
                    again["restore_seconds"],
                )
                with self.assertRaises(FileExistsError):
                    recover(store, pin, owner, root / "owner", root)
                with self.assertRaises(pyrage.DecryptError):
                    read_small(
                        store,
                        pin["key"] + ".manifest.age",
                        pin["manifest"],
                        pyrage.x25519.Identity.generate(),
                    )
                name = pin["key"] + ".dump.age"
                store.items[name] = store.items[name][:-1]
                with self.assertRaisesRegex(ValueError, "bad download"):
                    recover(store, pin, owner, root / "broken", root)
                self.assertFalse((root / "broken").exists())

    def test_main_schema_pending_and_rollback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = Memory()
            owner = pyrage.x25519.Identity.generate()
            future = "fixture_next"
            approved = {future: frozenset({"gate_openai_actions", "fixture_parts"})}
            with fresh_cluster(root / "source") as env:
                dsn = (
                    f"host=127.0.0.1 port={env['PGPORT']} user=recovery "
                    f"password={env['PGPASSWORD']} dbname=recovered sslmode=disable"
                )
                with inspect_target(env) as db:
                    seed(db, "main", multipart=False)
                    db.execute("UPDATE alembic_version SET version_num=%s", (future,))
                    db.execute("CREATE TABLE fixture_parts(id int primary key)")
                # An older contract cannot certify a new version, even if its
                # tables happen to be present. Keep the two pinned objects.
                output = io.StringIO()
                with redirect_stdout(output), self.assertRaises(MainSchemaIncomplete):
                    backup(store, "main", dsn, owner.to_public(), root)
                pin = json.loads(output.getvalue())["pending"]
                self.assertEqual(set(store.items), {
                    pin["key"] + ".dump.age", pin["key"] + ".manifest.age",
                })
                with patch.dict(MAIN_REVISIONS, approved):
                    with redirect_stdout(io.StringIO()):
                        verified = backup(store, "main", dsn, owner.to_public(), root)
                    with inspect_target(env) as db:
                        db.execute("ALTER TABLE fixture_parts RENAME TO missing_parts")
                    with redirect_stdout(io.StringIO()), self.assertRaises(MainSchemaIncomplete):
                        backup(store, "main", dsn, owner.to_public(), root)
                self.assertEqual(sum(name.endswith(".verified.age") for name in store.items), 1)
            # Rolling the program back must leave pinned archives readable.
            for index, archive in enumerate((pin, verified)):
                keys = {key: archive[key] for key in ("key", "scope", "manifest")}
                recovered = recover(store, keys, owner, root / f"offline-{index}", root)
                self.assertEqual(recovered["transcripts"], 3)
            self.assertEqual(sum(name.endswith(".verified.age") for name in store.items), 1)

    def test_failed_commit(self):
        class Corrupt(Memory):
            def send(self, *args):
                result = super().send(*args)
                result["content_hash"] = "wrong"
                return result

        store = Corrupt()
        upload = Upload(store, "sample", 20)
        upload.write(b"small")
        with self.assertRaisesRegex(ValueError, "remote mismatch"):
            upload.finish()
        with self.assertRaisesRegex(ValueError, "size cap"):
            Upload(store, "too-big", 4).write(b"oversized")

    def test_original(self):
        class Response(io.BytesIO):
            def __init__(self, body, rev):
                super().__init__(body)
                self.headers = {
                    "Dropbox-API-Result": json.dumps({"id": "id:abc", "rev": rev, "size": 4})
                }

        class Fake:
            def __init__(self, data, revision):
                self.reply = Response(data, revision)

            def request(self, method, args):
                assert method == "download" and args == {"path": "id:abc"}
                return self.reply

        digest = hashlib.sha256(b"test").hexdigest()
        data, revision = b"test", "a"
        Dropbox.verify_original(Fake(data, revision), "id:abc", "a", 4, digest)
        for data, revision in ((b"test", "b"), (b"fail", "a"), (b"x", "a"), (b"12345", "a")):
            with self.assertRaises(ValueError):
                Dropbox.verify_original(Fake(data, revision), "id:abc", "a", 4, digest)

    def test_parent(self):
        class Fake:
            def __init__(self, path, parent):
                self.meta = {"id": "id:abc", "rev": "a", "size": 4, "path_lower": path}
                if parent is not None:
                    self.meta["sharing_info"] = {"parent_shared_folder_id": parent}

            def request(self, method, args):
                reply = io.BytesIO(b"test")
                reply.headers = {"Dropbox-API-Result": json.dumps(self.meta)}
                return reply

        args = ("id:abc", "a", 4, hashlib.sha256(b"test").hexdigest())
        for table, folder in (("watch_voice_notes", "Voice"), ("phone_call_recordings", "Calls")):
            path = f"/Alpha/{folder}/2026/тест.mp3"
            lower = path.casefold()
            sha = hashlib.sha256(("demo\n" + lower).encode()).hexdigest()
            binding = (table, path, sha)
            Dropbox.verify_original(Fake(lower, "demo"), *args, binding)
            for meta, receipt in (
                (Fake(lower, "demo"), ()),
                (Fake(lower, None), binding),
                (Fake(lower, "other"), binding),
                (Fake(lower + "x", "demo"), binding),
                (Fake(lower, "demo"), (table, path + "x", sha)),
                (Fake(lower, "demo"), ("telegram_voice_archives", path, sha)),
                (Fake(lower, "demo"), (table, path, "0" * 64)),
                (
                    Fake("/other/one", "demo"),
                    (table, "/other/one", hashlib.sha256(b"demo\n/other/one").hexdigest()),
                ),
            ):
                with self.assertRaises(ValueError):
                    Dropbox.verify_original(meta, *args, receipt)

    def test_sunday(self):
        for name, scheduled in (("railway.toml", "15 0 * * 0"), ("railway-ru.toml", "45 1 * * 0")):
            job = tomllib.loads(Path(__file__).with_name(name).read_text())["deploy"]
            self.assertEqual(job["cronSchedule"], scheduled)
            self.assertEqual(job["restartPolicyType"], "NEVER")

    def test_rotation(self):
        now = datetime.now(UTC)
        ids = [(now - timedelta(days=i)).strftime("%Y%m%dT%H%M%SZ-") + "0" * 32 for i in range(100)]
        inventory = {key: dict(dump="1", manifest="1", verified="1") for key in ids}
        del inventory[ids[-1]]["verified"]
        self.assertLess(freshness(inventory, now), 2)
        for missing in ({}, {ids[-1]: inventory[ids[-1]]}, {ids[-2]: inventory[ids[-2]]}):
            with self.assertRaisesRegex(ValueError, "stale"):
                freshness(missing, now)
        self.assertGreater(freshness({ids[7]: inventory[ids[7]]}, now), 600000)
        with self.assertRaisesRegex(ValueError, "stale"):
            freshness({ids[8]: inventory[ids[8]]}, now)
        weekly = {key: inventory[key] for key in ids[::7]}
        self.assertFalse(set(ids[:28:7]) & set(rotation_plan(weekly, now)))
        plan = rotation_plan(inventory, now)
        self.assertTrue(plan)
        self.assertFalse(set(ids[:7] + ids[-1:]) & set(plan))
        self.assertEqual(rotation_plan({ids[-2]: inventory[ids[-2]]}, now), [])


if __name__ == "__main__":
    main()
