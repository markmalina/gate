"""Pure wire constraints shared by the standalone CLI and the admin importer."""

import hashlib
import json
from collections.abc import Iterable

BLOCK = 1000
MAX_CONTACTS = 2 * BLOCK
MAX_BYTES = 4 * 1024 * 1024
PREFIX = "gate-contact-v2-"


def batch_revision(
    alias: str, source: str, owner: str, rows: Iterable[tuple[str, str, str | None]]
) -> str:
    """Bind the normalized ordered sequence and its exact origin, not chunk hashes."""
    data = json.dumps(
        [alias, source, owner, list(rows)], separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    return PREFIX + hashlib.sha256(data).hexdigest()


def single_revision(source: str, rows: Iterable[tuple[str, str, str | None]]) -> str:
    """Preserve the exact v1 digest format and require a complete 1/1 transfer."""
    serialized = json.dumps(
        [
            {"telegram_user_id": key, "display_name": label, "username": name}
            for key, label, name in rows
        ],
        ensure_ascii=False,
        separators=(",", ":"),
        sort_keys=True,
    )
    digest = hashlib.sha256(serialized.encode("utf-8")).hexdigest()
    tag = "desktop" if source == "telegram_desktop_export" else "contact"
    return f"telegram-{tag}-v1-{digest[:32]}-0001-0001"
