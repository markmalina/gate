"""Look up only the public set. No message content is sent to the lookup."""

from typing import Any

import httpx

from app.application.telegram_emoji import NAME, SET_NAME, Catalog, catalog
from app.services.telegram import TelegramClient


async def for_markdown(params: dict[str, Any], telegram: TelegramClient | None) -> Catalog:
    text = params.get("text")
    if (params.get("text_format") != "markdown" or not isinstance(text, str)
            or len(text) > 65536 or not NAME.search(text) or telegram is None):
        return {}
    try:
        response = await telegram.get_sticker_set(SET_NAME)
    except (httpx.HTTPError, RuntimeError, ValueError):
        return {}
    return catalog(response.get("result"))
