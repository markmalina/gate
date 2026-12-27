"""Owner-only, fixed-pack discovery and explicit immutable name registration."""

import json
from typing import Any

from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api.emoji_catalog import is_owner, live_pack
from app.api.mcp_results import JsonObject, tool_error_result, tool_result
from app.api.personal_product_mcp import product_available
from app.application.telegram_emoji import ALIAS, ALTS, SET_NAME, Pack, assignable, valid_id
from app.core.config import Settings
from app.core.mcp_security import Principal
from app.infrastructure.emoji_bindings import bind, bindings
from app.personal_telegram.sender_contract import OWNER_SCOPE as OWNER_SCOPE
from app.services.telegram import TelegramClient

LIST = "gate_emoji_catalog"
BIND = "gate_emoji_bind"
TOOLS = {LIST, BIND}
PAGE = 40


def enabled(settings: Settings) -> bool:
    return bool(product_available(settings) and settings.gate_workspace_id == "mark-personal"
                and settings.gate_watch_voice_work_owner_subject.get_secret_value().strip())


def tools(settings: Settings) -> list[JsonObject]:
    if not enabled(settings):
        return []
    security = [{"type": "oauth2", "scopes": [OWNER_SCOPE]}]
    return [
        {
            "name": name,
            "description": description,
            "inputSchema": {"type": "object", "properties": fields,
                            "additionalProperties": False,
                            "required": list(fields) if name == BIND else []},
            "securitySchemes": security, "_meta": {"securitySchemes": security},
            "annotations": {"readOnlyHint": name == LIST, "destructiveHint": False,
                            "openWorldHint": False, "idempotentHint": True},
        }
        for name, description, fields in (
            (LIST, "List live MurMalinaHeart emoji, string IDs, names and Markdown tokens. "
             "Use next_offset until null. Never guess ambiguous art. No send.",
             {"offset": {"type": "integer", "minimum": 0}}),
            (BIND, "Only on owner request, permanently bind an unused murmalina_ name to "
             "a verified string ID from gate_emoji_catalog. Never overwrites or sends.",
             {"name": {"type": "string", "pattern": "^" + ALIAS + "$"},
              "custom_emoji_id": {"type": "string", "pattern": "^[1-9][0-9]{0,18}$"}}),
        )
    ]


def inventory(pack: Pack, registered: dict[str, str], offset: int) -> JsonObject:
    aliases: dict[str, list[str]] = {}
    unavailable = []
    for name in sorted(set(ALTS) | set(registered)):
        pair = pack.resolve(name, registered)
        if pair:
            aliases.setdefault(pair[1], []).append(name)
        else:
            unavailable.append(name)
    ids = sorted(pack.documents, key=int)
    entries = []
    for key in ids[offset:offset + PAGE]:
        alt = pack.documents[key]
        unique = pack.resolve("murmalina_" + alt, {}) is not None
        entries.append({
            "custom_emoji_id": key, "emoji": alt, "names": aliases.get(key, []),
            "token": f":murmalina_id_{key}:",
            "symbol_token": f":murmalina_{alt}:" if unique else None,
        })
    return {
        "set": SET_NAME, "count": len(ids), "skipped": pack.skipped, "items": entries,
        "unavailable_names": unavailable,
        "next_offset": offset + PAGE if offset + PAGE < len(ids) else None,
    }


async def call(
    tool: str, request_id: Any, args: JsonObject, principal: Principal, settings: Settings,
    session: AsyncSession, telegram: TelegramClient | None,
) -> JsonObject:
    def fail(code: str) -> JsonObject:
        return tool_error_result(request_id=request_id, code=code, message=code)

    if (not enabled(settings) or OWNER_SCOPE not in principal.scopes
            or not is_owner(settings, principal)):
        return fail("owner_required")
    offset = args.get("offset", 0)
    name, key = args.get("name"), args.get("custom_emoji_id")
    if tool == LIST:
        if set(args) - {"offset"} or type(offset) is not int or offset < 0:
            return fail("invalid_arguments")
    elif (tool != BIND or set(args) != {"name", "custom_emoji_id"}
          or not isinstance(name, str) or not assignable(name)
          or not isinstance(key, str) or not valid_id(key)):
        return fail("invalid_binding")
    try:
        # End the access-resolution read transaction before network I/O.
        await session.rollback()
        pack = await live_pack(telegram)
        if pack is None:
            return fail("emoji_catalog_unavailable")
        if tool == LIST:
            result = inventory(pack, await bindings(session), offset)
        else:
            if not isinstance(name, str) or not isinstance(key, str) or key not in pack.documents:
                return fail("emoji_unavailable")
            state = await bind(session, name, key)
            if state == "conflict":
                return fail("emoji_name_taken")
            result = {"state": state, "name": name, "custom_emoji_id": key,
                      "emoji": pack.documents[key], "token": f":{name}:"}
    except SQLAlchemyError:
        return fail("emoji_store_unavailable")
    return tool_result(result, json.dumps(result, ensure_ascii=False), request_id)
