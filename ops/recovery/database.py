"""Read-only exported snapshot. Restore only into a new loopback-only cluster."""

import hashlib
import os
import re
import secrets
import socket
import subprocess as sp
from contextlib import contextmanager
from datetime import datetime

import psycopg
from psycopg import sql
from storage import require

BINDING = "personal_command_bindings"
RU_TABLES = frozenset(
    (BINDING, "personal_command_operations", "personal_command_attempts", "personal_command_grants")
)
RU_MIGRATION = "0128_gate_personal_readback"
RU_SOURCE = ("gate-ru-store.railway.internal", "gate_s2_ru", "gate_s2", 17, "5432")
STATE = {
    "main": {
        "phone_call_recordings": "transcription_status",
        "watch_voice_notes": "delivery_state",
        "telegram_voice_archives": "transcription_status",
        "billing_budget_reservations": "state",
        "telegram_outbox_events": "status",
        "send_attempts": "status",
    },
    "ru": {"personal_command_attempts": "state", "personal_command_operations": "state"},
}
AUDIO = {
    "phone_call_recordings": "transcript_text",
    "watch_voice_notes": "transcript",
    "telegram_voice_archives": "transcript_text",
}
BASE = {k: os.environ[k] for k in ("PATH", "LD_LIBRARY_PATH") if k in os.environ}
BASE.update(LC_ALL="C", PGTZ="UTC", PGCONNECT_TIMEOUT="10")
OPT = "-c default_transaction_read_only=on -c lock_timeout=3s"
HIDE = dict(stdout=sp.DEVNULL, stderr=sp.DEVNULL)


def role_config(dsn):
    fields = psycopg.conninfo.conninfo_to_dict(dsn.replace("postgresql+asyncpg:", "postgresql:"))
    allowed = {"host", "port", "dbname", "user", "password", "sslmode", "sslrootcert"}
    require(fields.keys() <= allowed, "unexpected DSN options")
    require(all(fields.get(k) for k in ("user", "host", "dbname")), "missing connection")
    return fields


def journal_tables(conn, tables):
    """Approved S2 migration includes application tables outside the journal."""
    public = {name for ns, name, kind in tables if ns == "public" and kind == "r"}
    require(
        "alembic_version" in public
        and "watch_voice_notes" in public
        and RU_TABLES <= public
        and {
            (ns, name, kind)
            for ns, name, kind in tables
            if name.startswith(("personal_command_", "personal_ru_event_"))
        }
        == {("public", name, "r") for name in RU_TABLES},
        "unexpected RU journal layout",
    )
    require(
        conn.execute("SELECT version_num FROM public.alembic_version").fetchall()
        == [(RU_MIGRATION,)],
        "unexpected RU migration",
    )
    oids = [f"public.{name}" for name in sorted(RU_TABLES)]
    cross = conn.execute(
        """
        SELECT EXISTS (
            SELECT FROM pg_constraint WHERE contype='f'
            AND (conrelid = ANY(%s::regclass[])) <> (confrelid = ANY(%s::regclass[]))
        ) OR EXISTS (
            SELECT FROM pg_inherits WHERE inhrelid = ANY(%s::regclass[])
            OR inhparent = ANY(%s::regclass[])
        ) OR EXISTS (
            SELECT FROM pg_trigger WHERE NOT tgisinternal AND tgrelid = ANY(%s::regclass[])
        )
        """,
        (oids,) * 5,
    ).fetchone()[0]
    require(not cross, "RU journal dependency")
    return [t for t in tables if t[0] == "public" and t[1] in RU_TABLES]


def evidence(conn, scope, *, source=False, journal=False):
    # No server sort of the payload. Reduce each bytea to its actual digest first.
    conn.execute("SET LOCAL search_path = pg_catalog, public")
    conn.execute("SET LOCAL TIME ZONE 'UTC'")
    conn.execute("SET LOCAL datestyle = 'ISO, YMD'")
    tables = conn.execute("""
        SELECT n.nspname,c.relname,c.relkind FROM pg_class c
        JOIN pg_namespace n ON n.oid=c.relnamespace
        WHERE c.relkind IN ('r','p','f','m') AND n.nspname !~ '^pg_'
          AND n.nspname <> 'information_schema' ORDER BY 1,2
    """).fetchall()
    if journal:
        require(source and scope == "ru", "journal source only")
        tables = journal_tables(conn, tables)
    # Only the main source can contain the independent frozen schema. Never
    # read its rows, include it in pg_dump, or accept it in a restored target.
    if source and scope == "main":
        tables = [row for row in tables if row[0] != "aqub"]
        cross = conn.execute("""
            SELECT EXISTS (
                SELECT FROM pg_constraint c
                JOIN pg_class a ON a.oid=c.conrelid
                JOIN pg_class b ON b.oid=c.confrelid
                WHERE a.relnamespace<>b.relnamespace
                  AND 'public'::regnamespace IN (a.relnamespace,b.relnamespace)
            ) OR EXISTS (
                SELECT FROM pg_depend d
                JOIN pg_class a ON a.oid=d.refobjid AND d.refclassid='pg_class'::regclass
                JOIN pg_rewrite r ON d.classid='pg_rewrite'::regclass AND d.objid=r.oid
                JOIN pg_class b ON b.oid=r.ev_class
                WHERE a.relnamespace=to_regnamespace('aqub')
                  AND b.relnamespace='public'::regnamespace
            ) OR EXISTS (
                SELECT FROM pg_proc WHERE pronamespace='public'::regnamespace
                  AND lower(prosrc) LIKE '%aqub.%'
            )
        """).fetchone()[0]
        require(not cross, "cross-schema dependency")
    require(
        all(ns == "public" and kind == "r" for ns, _, kind in tables), "unsupported table layout"
    )
    names = {name for _, name, _ in tables}
    require(STATE[scope].keys() <= names, "source mismatch")
    require(
        scope == "main" or (BINDING in names and "watch_voice_notes" not in names),
        "session boundary",
    )
    result = {"tables": {}, "states": {}, "audio": {}, "coverage": {}}
    result["extensions"] = [
        list(r) for r in conn.execute("SELECT extname, extversion FROM pg_extension ORDER BY 1")
    ]
    # CHECK expressions can change equivalent cast syntax on dump/reparse.
    # Require validated named checks, exact FK/PK/unique definitions, and valid indexes.
    restriction = (journal, [f"public.{n}" for n in sorted(RU_TABLES)] if journal else [])
    result["constraints"] = sorted(
        [
            list(r)
            for r in conn.execute(
                """
        SELECT conrelid::regclass::text,conname,
            CASE WHEN contype='c' THEN 'CHECK' ELSE pg_get_constraintdef(oid) END,convalidated
        FROM pg_constraint WHERE connamespace='public'::regnamespace
          AND (NOT %s OR conrelid = ANY(%s::regclass[])) ORDER BY 1,2,3
    """,
                restriction,
            )
        ]
    )
    result["indexes"] = sorted(
        [
            list(r)
            for r in conn.execute(
                """
        SELECT c.relname,i.indisunique,i.indisvalid,i.indisready
        FROM pg_index i JOIN pg_class c ON i.indexrelid=c.oid
        WHERE c.relnamespace='public'::regnamespace
          AND (NOT %s OR i.indrelid = ANY(%s::regclass[]))
    """,
                restriction,
            )
        ]
    )
    require(all(row[-1] and row[-2] for row in result["indexes"]), "index")
    # Migration 0130 deliberately installs these checks NOT VALID to avoid a
    # production scan. Validate on the isolated restore only, inside a rollback.
    for table, name, kind, validated in result["constraints"]:
        require(
            validated or (table in AUDIO and kind == "CHECK" and name == f"ck_{table}_original"),
            "unvalidated constraint",
        )
    if scope == "main":
        result["migration"] = [
            r[0] for r in conn.execute("SELECT version_num FROM public.alembic_version ORDER BY 1")
        ]
        require(result["migration"], "no migration")
    for name in sorted(names):
        table = sql.Identifier("public", name)
        cols = conn.execute(
            """SELECT attname,format_type(atttypid,atttypmod),attnotnull
            FROM pg_attribute WHERE attrelid=%s::regclass AND attnum>0 AND NOT attisdropped
            ORDER BY attnum""",
            (table.as_string(conn),),
        ).fetchall()
        expressions = []
        for col, typ, _ in cols:
            if name == BINDING and col in (
                "ciphertext",
                "custody_state",
                "lease_owner",
                "lease_generation",
                "lease_expires_at",
                "health_state",
                "last_verified_at",
                "last_verified_generation",
            ):
                continue
            field = sql.Identifier(col)
            expressions.append(sql.SQL("sha256({})").format(field) if typ == "bytea" else field)
        query = sql.SQL("SELECT sha256(convert_to(row_to_json(ROW({}))::text,'UTF8')) FROM {}")
        with conn.cursor(name="gate_digests") as cur:
            cur.execute(query.format(sql.SQL(",").join(expressions), table))
            hashes = sorted(row[0] for row in cur)
        result["tables"][name] = dict(
            rows=len(hashes),
            columns=[list(c) for c in cols],
            sha256=hashlib.sha256(b"".join(hashes)).hexdigest(),
        )
        if name in STATE[scope]:
            query = sql.SQL("SELECT {}::text,count(*) FROM {} GROUP BY 1 ORDER BY 1")
            result["states"][name] = sorted(
                [
                    list(r)
                    for r in conn.execute(query.format(sql.Identifier(STATE[scope][name]), table))
                ],
                key=lambda row: (row[0] is None, row[0]),
            )
        if name in AUDIO:
            query = sql.SQL("""SELECT count(*) FILTER(WHERE length({})>0),
                 count(*) FILTER(WHERE data IS NULL),
                 count(*) FILTER(WHERE data IS NOT NULL AND
                  (octet_length(data) IS DISTINCT FROM size_bytes OR
                   encode(sha256(data),'hex') IS DISTINCT FROM sha256)) FROM {}""")
            counts = conn.execute(query.format(sql.Identifier(AUDIO[name]), table)).fetchone()
            require(not counts[2], "audio hash mismatch")
            result["audio"][name] = list(counts)
            # Private membership evidence for #989. A changed row needs a fresh snapshot.
            result["coverage"][name] = [h.hex() for h in hashes]
    return result


@contextmanager
def snapshot(scope, dsn):
    fields = role_config(dsn)
    require(
        fields["host"] in ("127.0.0.1", "localhost")
        or fields["host"].endswith(".railway.internal")
        or fields.get("sslmode") == "verify-full",
        "unsafe remote database",
    )
    with psycopg.connect(**fields, options=OPT, connect_timeout=10) as conn:
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        snap, cut = conn.execute("SELECT pg_export_snapshot(), transaction_timestamp()").fetchone()
        major = conn.info.server_version // 10000
        version = sp.check_output(["pg_dump", "--version"], env=BASE).decode().split()[2]
        require(int(version.split(".")[0]) == major, "client major")
        require(conn.execute("SELECT pg_try_advisory_lock(988, 1)").fetchone()[0], "busy")
        journal = fields["host"] == RU_SOURCE[0]
        if journal:
            require(
                scope == "ru"
                and (fields["host"], fields["dbname"], fields["user"], major) == RU_SOURCE[:4]
                and str(fields.get("port", 5432)) == RU_SOURCE[4]
                and conn.execute("SELECT current_database(), session_user").fetchone()
                == RU_SOURCE[1:3],
                "unexpected RU source",
            )
        meta = dict(
            scope=scope,
            cut=cut.isoformat(),
            major=major,
            database_bytes=conn.execute("SELECT pg_database_size(current_database())").fetchone()[
                0
            ],
            version=conn.info.server_version,
            proof=evidence(conn, scope, source=True, journal=journal),
        )
        meta["owners"] = [
            r[0]
            for r in conn.execute(
                """SELECT DISTINCT tableowner FROM pg_tables WHERE schemaname='public'
                   AND (NOT %s OR tablename = ANY(%s::text[])) ORDER BY 1""",
                (journal, sorted(RU_TABLES)),
            )
        ]
        args = [
            "pg_dump",
            "-Fc",
            "-Z1",
            "--no-password",
            "--no-acl",
            "--no-publications",
            "--no-subscriptions",
            "--lock-wait-timeout=3s",
            "--snapshot",
            snap,
        ]
        if journal:
            args.append("--strict-names")
            args.extend("--table=public." + name for name in sorted(RU_TABLES))
            meta["ru_journal_migration"] = RU_MIGRATION
        if scope == "main":
            args.append("--exclude-schema=aqub")
            meta["excluded_schemas"] = ["aqub"]
        if BINDING in meta["proof"]["tables"]:
            args.append("--exclude-table-data=public." + BINDING)
            meta["bindings"] = [
                row[0]
                for row in conn.execute("""
                SELECT row_to_json(b)::text FROM (SELECT id,workspace,account_id,owner_subject,
                 session_generation,revision,key_version FROM public.personal_command_bindings) b
            """)
            ]
        env = dict(BASE, PGOPTIONS=OPT)
        env.update(
            {("PGDATABASE" if k == "dbname" else "PG" + k.upper()): v for k, v in fields.items()}
        )
        with sp.Popen(args, stdout=sp.PIPE, stderr=sp.DEVNULL, env=env) as proc:
            try:
                yield meta, proc.stdout
                require(proc.wait(timeout=20) == 0, "pg_dump")
            finally:
                if proc.poll() is None:
                    proc.kill()


@contextmanager
def fresh_cluster(root, access=None):
    # Never accept a destination URL. Local SCRAM, one-use roles, no public listeners.
    root.mkdir(mode=0o700, exist_ok=False)
    data = root / "pg"
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    pw = root / "bootstrap"
    pw.write_text(secrets.token_hex(32))
    env = dict(
        BASE,
        PGHOST="127.0.0.1",
        PGPORT=str(port),
        PGDATABASE="postgres",
        PGUSER="bootstrap",
        PGPASSWORD=pw.read_text(),
        PGSSLMODE="disable",
    )
    try:
        sp.run(
            [
                "initdb",
                "-D",
                data,
                "-U",
                "bootstrap",
                "--auth-local=reject",
                "--auth-host=scram-sha-256",
                "--pwfile",
                pw,
                "--no-locale",
                "-E",
                "UTF8",
            ],
            check=True,
            env=BASE,
            **HIDE,
        )
    finally:
        pw.unlink()
    with (data / "postgresql.conf").open("a") as out:
        out.write(
            f"\nlisten_addresses='127.0.0.1'\nport={port}\nunix_socket_directories=''\n"
            "max_logical_replication_workers=0\nlog_min_error_statement=panic\n"
        )
    ctl = ["pg_ctl", "-D", data, "-w"]
    sp.run([*ctl, "start", "-l", root / "private.log"], env=env, check=True, **HIDE)
    try:
        with psycopg.connect(
            host=env["PGHOST"],
            port=port,
            password=env["PGPASSWORD"],
            user="bootstrap",
            dbname="postgres",
            autocommit=True,
            sslmode="disable",
        ) as db:
            password = secrets.token_hex(32)
            db.execute(
                sql.SQL(
                    "CREATE ROLE recovery LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE PASSWORD {}"
                ).format(sql.Literal(password))
            )
            db.execute("CREATE DATABASE recovered OWNER recovery TEMPLATE template0")
        if access is not None:
            require(access.parent.stat().st_mode & 0o077 == 0, "private access directory")
            with os.fdopen(
                os.open(access, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w"
            ) as file:
                file.write(f"127.0.0.1:{port}:recovered:bootstrap:{env['PGPASSWORD']}\n")
        yield dict(env, PGUSER="recovery", PGDATABASE="recovered", PGPASSWORD=password)
    finally:
        sp.run([*ctl, "stop", "-m", "fast"], env=env, check=True, **HIDE)


def inspect_target(env):
    return psycopg.connect(
        host=env["PGHOST"],
        port=env["PGPORT"],
        password=env["PGPASSWORD"],
        user="recovery",
        dbname="recovered",
        sslmode="disable",
    )


def expired_audio(receipt, row, size, digest, received):
    """Validate the two owner policies separately from external-original receipts."""
    if not isinstance(receipt, dict) or "disposition" not in receipt:
        return False
    deleted = receipt.get("deleted_at")
    kind = receipt["disposition"]
    periodic = kind == "gate_expired_14d_v1"
    cutoff = receipt.get("cutoff") if periodic else "2026-10-19T13:52:00+03:00"
    require(
        isinstance(cutoff, str)
        and isinstance(deleted, str)
        and isinstance(digest, str)
        and re.fullmatch(r"[a-f0-9]{64}", digest)
        and size > 0
        and receipt
        == dict(
            disposition="gate_expired_14d_v1" if periodic else "gate_expired_60d_v1",
            reason="Удалён как неактуальный для очистки базы",
            row=row,
            sha256=digest,
            size_bytes=size,
            cutoff=cutoff,
            deleted_at=deleted,
        ),
        "invalid expiry receipt",
    )
    cut = datetime.fromisoformat(receipt["cutoff"])
    when = datetime.fromisoformat(deleted)
    require(
        received is not None
        and received.tzinfo is not None
        and cut.tzinfo is not None
        and received < cut
        and when.tzinfo is not None
        and (
            (when - cut).total_seconds() == 14 * 86400
            if periodic else (when - cut).total_seconds() >= 60 * 86400
        ),
        "invalid expiry window",
    )
    return True


def external_refs(db, proof):
    refs = []
    for table, (_, missing, _) in proof["audio"].items():
        if not missing:
            continue
        extra = {
            "phone_call_recordings": (
                "source_file_id,source_revision,source_account_id,workspace_key,source_path"
            ),
            "watch_voice_notes": "file_id,revision,account_id,workspace_key,source_path",
            "telegram_voice_archives": "NULL,NULL,NULL,NULL,NULL",
        }[table]
        query = sql.SQL(
            "SELECT id::text, original_receipt, size_bytes, sha256, received_at,"
            " length(trim({}))>0, {} FROM {} WHERE data IS NULL"
        )
        rows = db.execute(
            query.format(
                sql.Identifier(AUDIO[table]), sql.SQL(extra), sql.Identifier("public", table)
            )
        ).fetchall()
        require(len(rows) == missing, "missing references")
        for row, receipt, size, digest, received, text_ok, fid, rev, acct, ws, path in rows:
            if expired_audio(receipt, row, size, digest, received):
                continue
            require(
                text_ok
                and isinstance(receipt, dict)
                and receipt["row"] == row
                and receipt["sha256"] == digest,
                "invalid receipt",
            )
            if table != "telegram_voice_archives":
                require(
                    (fid, rev, acct, ws)
                    == (
                        receipt["file_id"],
                        receipt["revision"],
                        receipt["account"],
                        receipt["workspace"],
                    ),
                    "wrong audio source",
                )
            parent = receipt.get("parent_digest", "")
            require(
                isinstance(parent, str)
                and (not parent or (table != "telegram_voice_archives" and isinstance(path, str))),
                "parent scope",
            )
            refs.append(
                (
                    receipt["account"],
                    receipt["workspace"],
                    receipt["file_id"],
                    receipt["revision"],
                    size,
                    digest,
                    (table, path, parent) if parent else (),
                )
            )
    return refs


def restore(dump, meta, root, access=None):
    with fresh_cluster(root, access) as env:
        with inspect_target(env) as db:
            require(db.info.server_version // 10000 == meta["major"], "server major")
        args = [
            "pg_restore",
            "--no-password",
            "--exit-on-error",
            "--no-owner",
            "--no-acl",
            "--no-subscriptions",
            "--no-publications",
            "--dbname=recovered",
        ]
        if "bindings" in meta:
            sp.run([*args, "--section=pre-data"], env=env, stdin=dump, check=True, **HIDE)
            with inspect_target(env) as db:
                for binding in meta["bindings"]:
                    db.execute(
                        """
                        INSERT INTO public.personal_command_bindings
                        (id,workspace,account_id,owner_subject,session_generation,revision,
                         key_version,ciphertext,custody_state,lease_generation,health_state)
                        SELECT id,workspace,account_id,owner_subject,session_generation,revision,
                         key_version,''::bytea,'revoked',0,'disconnected'
                        FROM json_populate_record(NULL::public.personal_command_bindings,%s)
                    """,
                        (binding,),
                    )
            dump.seek(0)
            args += ["--section=data", "--section=post-data"]
        sp.run(args, env=env, stdin=dump, check=True, **HIDE)
        with inspect_target(env) as db:
            if "bindings" in meta:
                require(
                    not db.execute("""SELECT count(*) FROM personal_command_bindings
                    WHERE ciphertext <> ''::bytea OR custody_state <> 'revoked'
                       OR lease_owner IS NOT NULL
                       OR health_state <> 'disconnected'""").fetchone()[0],
                    "session restored",
                )
            require(evidence(db, meta["scope"]) == meta["proof"], "different restoration")
            refs = external_refs(db, meta["proof"])
            for table, name, _, valid in meta["proof"]["constraints"]:
                if not valid:
                    db.execute(
                        sql.SQL("ALTER TABLE {} VALIDATE CONSTRAINT {}").format(
                            sql.Identifier("public", table), sql.Identifier(name)
                        )
                    )
            db.rollback()
            return refs
