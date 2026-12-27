"""Durable approval and send receipts on the BY service volume."""

from __future__ import annotations

import hmac
import json
import os
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from time import time
from typing import Any
from uuid import uuid4

from cryptography.fernet import Fernet

from app.application.delivery_outcome import (
    Dispatch,
    Effect,
    Projection,
    Receipt,
    classify_delivery,
)
from app.personal_telegram.command_scope import CommandRuntimeError

SCHEMA = """
CREATE TABLE IF NOT EXISTS by_text_operation (
    operation_id TEXT PRIMARY KEY,
    client_namespace TEXT NOT NULL,
    request_key TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    encrypted_draft BLOB NOT NULL,
    expires_at INTEGER NOT NULL,
    random_id INTEGER NOT NULL,
    state TEXT NOT NULL,
    message_id INTEGER,
    sent_at TEXT,
    UNIQUE (client_namespace, request_key)
)
"""


def require_row(row: Any) -> sqlite3.Row:
    if not isinstance(row, sqlite3.Row):
        raise CommandRuntimeError("by_sender_operation_not_found")
    return row


class BySenderStore:
    def __init__(self, path: Path, cipher: Fernet, approval_key: str) -> None:
        self.path = path
        self.cipher = cipher
        self.approval_key = approval_key.encode("ascii")

    @contextmanager
    def write(self) -> Iterator[sqlite3.Connection]:
        fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
        os.close(fd)
        db = sqlite3.connect(self.path, timeout=1)
        try:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA synchronous=FULL")
            with db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(SCHEMA)
                yield db
        finally:
            db.close()

    def draft(self, row: sqlite3.Row) -> dict[str, Any]:
        data: dict[str, Any] = json.loads(self.cipher.decrypt(row["encrypted_draft"]))
        return data

    def approval(self, row: sqlite3.Row) -> str:
        operation: str = row["operation_id"]
        binding = json.dumps([
            "gate-by-text-v1", operation, row["client_namespace"], row["fingerprint"],
        ]).encode()
        return operation + "." + hmac.digest(self.approval_key, binding, "sha256").hex()

    def public(self, row: sqlite3.Row) -> dict[str, Any]:
        state = row["state"]
        if state == "prepared" and row["expires_at"] <= time():
            state = "expired"
        receipt = {"accepted": Receipt.ACCEPTED, "verified": Receipt.VERIFIED}.get(
            state, Receipt.NONE
        )
        dispatch = {"prepared": Dispatch.RESERVED, "expired": Dispatch.NOT_STARTED}.get(
            state, Dispatch.POSSIBLE
        )
        delivery = classify_delivery(receipt, dispatch, Projection.UNOBSERVED)
        if delivery.effect is Effect.UNKNOWN:
            state = "unknown"
        return {
            "account": "BY",
            "operation_id": row["operation_id"],
            "state": state,
            "sent": None if state == "unknown" else delivery.accepted,
            "telegram_message_id": row["message_id"],
            "telegram_sent_at": row["sent_at"],
            "readback_verified": delivery.effect is Effect.VERIFIED,
        }

    def prepare(
        self, namespace: str, key: str, fingerprint: str, random_id: int,
        draft: dict[str, Any],
    ) -> sqlite3.Row:
        with self.write() as db:
            row: sqlite3.Row | None = db.execute(
                "SELECT * FROM by_text_operation WHERE client_namespace = ? AND request_key = ?",
                (namespace, key),
            ).fetchone()
            if row is not None:
                if row["fingerprint"] != fingerprint:
                    raise CommandRuntimeError("by_sender_request_key_conflict")
                return row
            row = db.execute(
                "SELECT * FROM by_text_operation WHERE client_namespace = ? AND fingerprint = ? "
                "AND state IN ('sending', 'unknown', 'accepted')",
                (namespace, fingerprint),
            ).fetchone()
            if row is not None:
                return row
            return require_row(db.execute(
                "INSERT INTO by_text_operation "
                "(operation_id, client_namespace, request_key, fingerprint, encrypted_draft, "
                "expires_at, random_id, state) VALUES (?, ?, ?, ?, ?, ?, ?, 'prepared') "
                "RETURNING *",
                (
                    "by_text_" + uuid4().hex, namespace, key, fingerprint,
                    self.cipher.encrypt(json.dumps(draft).encode()),
                    int(time()) + 900, random_id,
                ),
            ).fetchone())

    def find(self, db: sqlite3.Connection, namespace: str, operation: str) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM by_text_operation WHERE client_namespace = ? AND operation_id = ?",
            (namespace, operation),
        ).fetchone()
        return require_row(row)

    def result(self, namespace: str, operation: str) -> sqlite3.Row:
        with self.write() as db:
            return self.find(db, namespace, operation)

    def authorized(self, namespace: str, approval: str) -> sqlite3.Row:
        row = self.result(namespace, approval.split(".", 1)[0])
        if not hmac.compare_digest(self.approval(row).encode(), approval.encode()):
            raise CommandRuntimeError("by_sender_approval_invalid")
        return row

    def arm(self, namespace: str, operation: str) -> sqlite3.Row | None:
        with self.write() as db:
            row = self.find(db, namespace, operation)
            if row["state"] != "prepared" or row["expires_at"] <= time():
                return None
            if db.execute(
                "SELECT 1 FROM by_text_operation WHERE state = 'sending' "
                "AND operation_id != ? AND expires_at > ?",
                (operation, time()),
            ).fetchone():
                raise CommandRuntimeError("by_sender_busy")
            return require_row(db.execute(
                "UPDATE by_text_operation SET state = 'sending' WHERE operation_id = ? RETURNING *",
                (operation,),
            ).fetchone())

    def acknowledge(self, operation: str, message_id: int) -> sqlite3.Row:
        with self.write() as db:
            return require_row(db.execute(
                "UPDATE by_text_operation SET state = 'accepted', message_id = ? "
                "WHERE operation_id = ? AND state = 'sending' RETURNING *",
                (message_id, operation),
            ).fetchone())

    def verify(self, operation: str, sent_at: str) -> sqlite3.Row:
        with self.write() as db:
            return require_row(db.execute(
                "UPDATE by_text_operation SET state = 'verified', sent_at = ? "
                "WHERE operation_id = ? AND state IN ('accepted', 'verified') RETURNING *",
                (sent_at, operation),
            ).fetchone())

    def uncertain(self, operation: str) -> None:
        with self.write() as db:
            db.execute(
                "UPDATE by_text_operation SET state = 'unknown' "
                "WHERE operation_id = ? AND state = 'sending'",
                (operation,),
            )
