"""Stories for the connected owner only. No chat, bot, channel or fallback target."""

from typing import Any
from uuid import NAMESPACE_URL, UUID, uuid5

from app.personal_telegram import mtproto_large
from app.personal_telegram.command_scope import CommandRuntimeError, utc_now
from app.personal_telegram.command_store import _utc
from app.personal_telegram.mtproto_transfer import upload_parts
from app.personal_telegram.ru_read_admission import RuReadAdmission
from app.personal_telegram.ru_text_bridge import WithTelegramText
from app.personal_telegram.ru_text_journal import RuTextJournal
from app.personal_telegram.ru_text_telegram import TelegramRuText
from app.personal_telegram.story_contract import (
    StoryCheck,
    StoryExecute,
    StoryPrepare,
    StoryResult,
    prepare_file,
)
from app.personal_telegram.story_proof import verify


async def check(tg: TelegramRuText, owner: int) -> dict[str, object]:
    from telethon.errors import RPCError  # type: ignore[import-untyped]
    from telethon.tl import functions, types  # type: ignore[import-untyped]

    if tg.owner_id != owner:
        raise CommandRuntimeError("story_account_mismatch")
    try:
        answer = await tg.client(functions.stories.CanSendStoryRequest(types.InputPeerSelf()))
    except RPCError as exc:
        if getattr(exc, "code", None) not in (400, 403):
            raise
        return {"state": "blocked", "reason": type(exc).__name__}
    if not isinstance(answer, types.stories.CanSendStoryCount):
        raise CommandRuntimeError("story_quota_unverified")
    n = answer.count_remains
    if type(n) is not int or n < 0:
        raise CommandRuntimeError("story_quota_unverified")
    return {"state": "ready" if n else "blocked", "remaining": n}


def _receipt(data: dict[str, Any]) -> dict[str, object]:
    if not data.get("operation_id"):
        return data
    result: dict[str, object] = {k: data[k] for k in ("state", "error", "preview") if k in data}
    result["operation_id"] = "story_" + data["operation_id"].removeprefix("ru_text_")
    ids = data.get("telegram_message_ids") or data.get("telegram_acknowledged_ids")
    if ids:
        result["story_id"] = ids[0]
    return result


async def run_story(
    query: StoryCheck, owner: int, journal: RuTextJournal,
    connect: WithTelegramText, admission: RuReadAdmission, hosts: tuple[str, ...],
) -> dict[str, object]:
    if query.route != "mtproto":
        raise CommandRuntimeError("story_route_mismatch")
    if isinstance(query, StoryResult):
        op = UUID(hex=query.operation_id[6:])
        return await verify(_receipt(await journal.result(op)), op, owner, journal,
                            connect, admission)
    if not isinstance(query, StoryExecute):
        status = await admission.run(lambda: connect(lambda tg: check(tg, owner)))
        if not isinstance(query, StoryPrepare) or status["state"] != "ready":
            return status
    assert isinstance(query, StoryPrepare)
    op = uuid5(NAMESPACE_URL, f"story/v1/{journal.namespace}/{owner}/{query.request_key}")
    if isinstance(query, StoryExecute) and query.operation_id != "story_" + op.hex:
        raise CommandRuntimeError("story_approval_mismatch")
    file, preview, digest = await prepare_file(journal.account, query, hosts)
    ticket = {"purpose": "story-v1", "operation": op.hex, "digest": digest}
    if not isinstance(query, StoryExecute):
        row = await journal.prepare_draft(op, digest, "story:self", {
            "receipt": {"action": "story", "preview": preview, "files": [file.public()]},
        })
        if row.fingerprint != digest:
            raise CommandRuntimeError("story_key_reused")
        result = _receipt(await journal.result(op))
        if result["state"] == "prepared":
            result.update(approval=journal.tokens.encode(ticket),
                          expires_at=_utc(row.expires_at).isoformat())
        return result

    if journal.tokens.decode(query.approval) != ticket:
        raise CommandRuntimeError("story_approval_mismatch")
    row, previous = await journal.claim(op, digest, None)
    if previous is not None:
        return _receipt(previous)
    if mtproto_large.large(journal.public(row)):
        mtproto_large.publish(_receipt(journal.public(row)))
    armed = False
    failure = "story_request_unknown"

    async def publish(tg: TelegramRuText) -> dict[str, object]:
        nonlocal armed, failure
        from telethon.tl import functions, types

        allowed = await check(tg, owner)
        if allowed["state"] != "ready":
            return await journal.settle(op, state="rejected", code="story_unavailable")
        privacy = {
            "everyone": types.InputPrivacyValueAllowAll,
            "contacts": types.InputPrivacyValueAllowContacts,
            "close_friends": types.InputPrivacyValueAllowCloseFriends,
        }[query.audience]()
        uploaded = await upload_parts(tg.client, file)
        info = preview["file"]
        if query.kind == "video":
            media = types.InputMediaUploadedDocument(
                file=uploaded, mime_type="video/mp4",
                attributes=[types.DocumentAttributeVideo(
                    duration=info["duration"], w=info["width"], h=info["height"],
                    supports_streaming=True,
                )],
            )
        else:
            media = types.InputMediaUploadedPhoto(file=uploaded)
        random_id = journal.random_ids(op, 1)[0]
        request = functions.stories.SendStoryRequest(
            peer=types.InputPeerSelf(), media=media, privacy_rules=[privacy],
            caption=query.caption or None, random_id=random_id, pinned=False,
            noforwards=query.protect_content, period=query.hours * 3600,
        )
        await journal.arm(op, random_id, media_floor=0)
        armed = True
        from telethon.errors import RPCError

        try:
            response = await tg.client(request)
        except RPCError as exc:
            code = getattr(exc, "code", None)
            failure = "story_rpc_" + (str(code) if code in (400, 401, 403, 420, 500) else "other")
            raise
        failure = "story_ack_mismatch"
        updates = getattr(response, "updates", [getattr(response, "update", None)])
        ids = [u.id for u in updates
               if isinstance(u, types.UpdateStoryID) and u.random_id == random_id]
        if len(ids) != 1 or type(ids[0]) is not int or ids[0] <= 0:
            raise CommandRuntimeError("story_ack_mismatch")
        failure = "story_checkpoint_failed"
        await journal.checkpoint(op, ids[0])
        failure = "story_settle_failed"
        return await journal.settle(op, state="succeeded", telegram_id=ids[0], sent_at=utc_now())

    try:
        return _receipt(await admission.run(lambda: connect(publish)))
    except Exception:
        return _receipt(await journal.settle(
            op, state="unknown" if armed else "rejected",
            code=(failure if journal.account == "RU" else "story_delivery_unknown")
            if armed else "story_not_dispatched",
        ))
