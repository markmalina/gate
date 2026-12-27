"""Shared bounded HTTP body reader for the public endpoint and private bridges."""

import json
from typing import Any

from starlette.requests import Request

JsonObject = dict[str, Any]


async def read_mcp_payload(request: Request, *, limit: int) -> JsonObject:
    from fastapi import HTTPException

    declared = request.headers.get("content-length")
    if declared is not None:
        if not declared.isascii() or not declared.isdecimal() or len(declared) > 20:
            raise HTTPException(status_code=400, detail="Invalid Content-Length")
        if int(declared) > limit:
            raise HTTPException(status_code=413, detail="MCP request is too large")
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > limit:
            raise HTTPException(status_code=413, detail="MCP request is too large")
        body.extend(chunk)
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError) as exc:
        raise HTTPException(status_code=422, detail="Invalid JSON-RPC body") from exc
    if not isinstance(payload, dict):
        raise HTTPException(status_code=422, detail="JSON-RPC body must be an object")
    return payload
