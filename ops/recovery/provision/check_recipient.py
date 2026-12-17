"""Synthetic custody and PostgreSQL drills. Run with PYTHONPATH=ops/recovery."""

import hashlib
import io
import os
import subprocess
import sys
import tempfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest import TestCase, main

import pyrage
from database import fresh_cluster, inspect_target
from drill import Memory, seed
from recipient import create, publish_recipient, read_verified
from run import backup, recover


class Provision(TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.identity = self.root / "identity"
        self.public = self.root / "recipient"
        self.digest = create(self.identity)

    def test_refuse_overwrite_and_permissions(self):
        with self.assertRaises(FileExistsError):
            create(self.identity)
        self.assertEqual(self.identity.stat().st_mode & 0o777, 0o600)
        self.identity.chmod(0o644)
        with self.assertRaises(ValueError):
            publish_recipient(self.identity, self.digest, self.public)
        self.identity.chmod(0o600)
        self.root.chmod(0o755)
        with self.assertRaises(ValueError):
            publish_recipient(self.identity, self.digest, self.public)
        self.assertFalse(self.public.exists())

    def test_reject_links_and_substitution(self):
        other = self.root / "other"
        create(other)
        with self.assertRaises(ValueError):
            read_verified(other, self.digest)
        link = self.root / "link"
        link.symlink_to(self.identity)
        with self.assertRaises(OSError):
            read_verified(link, self.digest)
        os.link(self.identity, self.root / "alias")
        with self.assertRaises(ValueError):
            read_verified(self.identity, self.digest)

    def test_cli_no_secret_output(self):
        cli = [sys.executable, Path(__file__).with_name("recipient.py")]
        path = self.root / "second"
        result = subprocess.run([*cli, "create", path], capture_output=True, check=True)
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        self.assertEqual(result.stdout, (digest + "\n").encode())
        self.assertFalse(result.stderr)
        verify = [*cli, "verify", path, digest, self.public]
        result = subprocess.run(verify, capture_output=True, check=True)
        self.assertEqual(result.stdout, b"verified\n")
        self.assertFalse(result.stderr)
        path.write_bytes(path.read_bytes()[:-2] + b"X\n")
        self.public.unlink()
        result = subprocess.run(verify, capture_output=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.public.exists())
        self.assertNotIn(path.read_bytes()[:16], result.stdout + result.stderr)

    def test_cold_restore(self):
        # Private custody simulated separately from the archive and the backup worker.
        vault = self.identity.read_bytes()
        self.identity.unlink()
        for scope in ("main", "ru"):
            with self.subTest(scope=scope):
                saved = self.root / f"{scope}.identity"
                saved.touch(mode=0o600)
                saved.write_bytes(vault)
                dest = self.root / f"{scope}.recipient"
                publish_recipient(saved, self.digest, dest)
                with self.assertRaises(FileExistsError):
                    publish_recipient(saved, self.digest, dest)
                recipient = pyrage.x25519.Recipient.from_str(dest.read_text().strip())
                saved.unlink()
                store = Memory()
                with fresh_cluster(self.root / f"{scope}.source") as env:
                    with inspect_target(env) as db:
                        seed(db, scope)
                    dsn = (
                        f"host=127.0.0.1 port={env['PGPORT']} user=recovery "
                        f"password={env['PGPASSWORD']} dbname=recovered sslmode=disable"
                    )
                    with redirect_stdout(io.StringIO()):
                        report = backup(store, scope, dsn, recipient, self.root)
                pin = {key: report[key] for key in ("key", "scope", "manifest")}
                saved.touch(mode=0o600)
                saved.write_bytes(vault)
                restored = recover(
                    store,
                    pin,
                    read_verified(saved, self.digest),
                    self.root / f"{scope}.offline",
                    self.root,
                )
                self.assertEqual(restored["rows"], 7 if scope == "main" else 3)
                self.assertEqual(restored["transcripts"], 3 if scope == "main" else 0)
                self.assertEqual(restored["rows"], report["rows"])
                self.assertEqual(restored["mode"], "database_only_offline")


if __name__ == "__main__":
    main()
