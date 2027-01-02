"""One bounded, read-only sample for owner status on each running installation.

Older Work clients have a cached tool catalog. This diagnostic uses exactly the
same owner-checked RPC as gate_story_check, never a prepare or execute request.
No token or request is retained. The timestamp is the sample time, not a lease.
"""

import asyncio
import re
from datetime import UTC, datetime

from app.api import mtproto_mcp
from app.api.emoji_catalog import is_owner
from app.api.mcp_registry import ToolCall
from app.models.domain import TELEGRAM_MARK_BY_ACCOUNT_ID, TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.sender_contract import OWNER_SCOPE

_lock = asyncio.Lock()
_sample: str | None = None


async def owner_sample(call: ToolCall) -> str:
    global _sample
    if (call.request is None or call.settings.gate_env != "production"
            or not re.fullmatch("[a-f0-9]{40}", call.settings.deployment_sha)
            or not mtproto_mcp.enabled(call.settings, "story_check")
            or OWNER_SCOPE not in call.principal.scopes
            or not is_owner(call.settings, call.principal)
            or not {TELEGRAM_MARK_RU_ACCOUNT_ID, TELEGRAM_MARK_BY_ACCOUNT_ID}
            <= call.principal.access_scope.account_ids):
        return ""
    auth = call.request.headers.get("Authorization")
    if not auth or _lock.locked():
        return ""
    if _sample is not None:
        return _sample

    async def probe(account: str, route: str) -> str:
        label = f"{account}/{route}="
        try:
            response = await mtproto_mcp.call(
                call.settings, call.request_id, "gate_story_check",
                {"account": account, "route": route}, auth, call.telegram, call.session,
            )
            data = response["result"]["structuredContent"]
            state = data.get("state", data.get("error"))
            if not isinstance(state, str) or not re.fullmatch("[a-z_0-9]{1,96}", state):
                return label + "unverified"
            detail = str(data.get("remaining", data.get("reason", "")))
            return label + state + ("/" + detail if re.fullmatch("[a-zA-Z0-9_]{1,96}", detail)
                                    else "")
        except Exception:
            return label + "unverified"

    async with _lock:
        try:
            async with asyncio.timeout(12):
                # Only Business uses the SQL session. Never share it between SQL tasks.
                business = [await probe(account, "business") for account in ("RU", "BY")]
                personal = await asyncio.gather(probe("RU", "mtproto"), probe("BY", "mtproto"))
        except TimeoutError:
            return "\n- story_sample: timeout"
        stamp = datetime.now(UTC).isoformat(timespec="seconds")
        _sample = f"\n- story_sample {stamp}: " + " ".join([*business, *personal])
        return _sample
