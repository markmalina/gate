"""Independent, owner-only evidence. Never re-arm a send or change its receipt."""

import asyncio
import hashlib
from datetime import datetime
from typing import TypedDict, cast
from uuid import UUID

from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.ru_read_admission import RuReadAdmission
from app.personal_telegram.ru_text_bridge import WithTelegramText
from app.personal_telegram.ru_text_journal import RuTextJournal
from app.personal_telegram.ru_text_telegram import TelegramRuText


class Video(TypedDict):
    width: int
    height: int
    duration: float
    size: int
    sha256: str


class Story(TypedDict):
    file: Video
    caption: str
    protect_content: bool
    hours: int


def candidate(item: object, p: Story, armed: datetime, known: object) -> bool:
    from telethon.tl import types  # type: ignore[import-untyped]

    if not isinstance(item, types.StoryItem) or item.min or item.edited or item.fwd_from:
        return False
    if (type(item.id) is not int or item.id <= 0 or (known is not None and item.id != known)
            or not item.date or not item.expire_date or (item.caption or "") != p["caption"]
            or bool(item.noforwards) != p["protect_content"] or item.pinned
            or not -5 <= (item.date - armed).total_seconds() <= 90
            or abs((item.expire_date - item.date).total_seconds() - p["hours"] * 3600) > 2):
        return False
    # Public with exclusions is not everyone. Never expose the exception list.
    if (not item.public or item.contacts or item.selected_contacts or item.close_friends
            or (item.privacy is not None and (
                len(item.privacy) != 1
                or not isinstance(item.privacy[0], types.PrivacyValueAllowAll)
            ))):
        return False
    doc = getattr(item.media, "document", None)
    if not isinstance(doc, types.Document) or doc.mime_type != "video/mp4":
        return False
    tracks = [a for a in doc.attributes if isinstance(a, types.DocumentAttributeVideo)]
    f = p["file"]
    return (len(tracks) == 1 and (tracks[0].w, tracks[0].h) == (f["width"], f["height"])
            and abs(tracks[0].duration - f["duration"]) <= 0.1)


async def observe(
    tg: TelegramRuText, owner: int, p: Story, armed: datetime, known: object,
) -> dict[str, object]:
    from telethon.tl import functions, types

    if tg.owner_id != owner:
        raise CommandRuntimeError("story_account_mismatch")
    peer = types.InputPeerSelf()
    expired = (utc_now() - armed).total_seconds() >= p["hours"] * 3600
    source = "archive" if expired else "active"
    if expired:
        page = await tg.client(functions.stories.GetStoriesArchiveRequest(peer, 0, 100))
        items = page.stories
        if page.count > len(items) and known is None:
            return {"status": "incomplete", "source": source}
    else:
        bundle = (await tg.client(functions.stories.GetPeerStoriesRequest(peer))).stories
        if not isinstance(bundle.peer, types.PeerUser) or bundle.peer.user_id != owner:
            raise CommandRuntimeError("story_account_mismatch")
        items = bundle.stories
        if isinstance(items, list) and not items:
            # Empty now does not prove a story was never published or later deleted.
            return {"source": source, "status": "unconfirmed", "active_empty": True}
    matches = [i for i in items if candidate(i, p, armed, known)]
    if len(matches) != 1:
        return {"source": source, "status": "ambiguous" if matches else "unconfirmed"}
    item = matches[0]
    doc = item.media.document
    f = p["file"]
    proof: dict[str, object] = dict(source=source, status="metadata_only")
    if doc.size != f["size"] or not 0 < doc.size <= 30_000_000:
        return proof
    digest = hashlib.sha256()
    size = 0
    async for part in tg.client.iter_download(doc, request_size=524288):
        size += len(part)
        if size > doc.size:
            return proof
        digest.update(part)
    if size != doc.size or digest.hexdigest() != f["sha256"]:
        return proof
    if not item.privacy:
        return {"status": "audience_unconfirmed", "source": source}
    return {"source": source, "status": "verified", "story_id": item.id,
            "sent_at": item.date.isoformat(), "audience": "everyone", "sha256_match": True}


async def verify(
    receipt: dict[str, object], op: UUID, owner: int, journal: RuTextJournal,
    connect: WithTelegramText, admission: RuReadAdmission,
) -> dict[str, object]:
    p = receipt.get("preview")
    if (journal.account != "RU" or receipt.get("state") not in {"unknown", "succeeded"}
            or not isinstance(p, dict) or p.get("account") != "RU" or p.get("kind") != "video"
            or p.get("route") != "mtproto" or p.get("audience") != "everyone"):
        return receipt
    row = await journal.lookup(op)
    if row is None or row.attempt_id != op or row.state != receipt["state"]:
        return receipt
    data = journal.meta(row)
    if data["receipt"]["action"] != "story" or not data.get("armed_at"):
        return receipt
    armed = datetime.fromisoformat(data["armed_at"])
    try:
        async with asyncio.timeout(25):
            evidence = await admission.run(lambda: connect(
                lambda tg: observe(tg, owner, cast(Story, p), armed, receipt.get("story_id"))
            ))
    except CommandRuntimeError:
        raise
    except Exception:
        evidence = {"status": "read_unavailable"}
    return {**receipt, "verification": evidence}
