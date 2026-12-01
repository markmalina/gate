"""MCP Events webhook transport with address pinning and Standard Webhooks HMAC."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
import socket
import time
from typing import Any
from urllib.parse import urlsplit

import httpx


class CallbackError(ValueError):
    """A callback rejection with a safe reason."""


def callback_address(value: str) -> str:
    try:
        parsed = urlsplit(value)
        host = parsed.hostname
        if (
            len(value) > 2048
            or any(ord(char) <= 32 or ord(char) >= 127 for char in value)
            or parsed.scheme != "https"
            or not host
            or "\\" in value
            or "#" in value
            or parsed.username is not None
            or parsed.password is not None
            or parsed.port not in (None, 443)
            or "." not in host
        ):
            raise ValueError
    except ValueError:
        raise CallbackError("invalid_url") from None
    return host


def signing_key(value: str) -> bytes:
    if not value.startswith("whsec_") or len(value) > 100:
        raise ValueError("invalid_signing_secret")
    try:
        key = base64.b64decode(value[6:], validate=True)
    except ValueError:
        raise ValueError("invalid_signing_secret") from None
    if not 24 <= len(key) <= 64:
        raise ValueError("invalid_signing_secret")
    return key


def event_json(data: Any) -> bytes:
    return json.dumps(data, separators=(",", ":"), sort_keys=True, ensure_ascii=False).encode()


def signed_headers(
    subscription: str,
    event_id: str,
    body: bytes,
    keys: tuple[bytes, ...],
) -> dict[str, str]:
    timestamp = str(int(time.time()))
    signed = f"{event_id}.{timestamp}.".encode() + body
    signatures = [
        "v1," + base64.b64encode(hmac.digest(key, signed, hashlib.sha256)).decode() for key in keys
    ]
    return {
        "Content-Type": "application/json",
        "webhook-id": event_id,
        "webhook-timestamp": timestamp,
        "webhook-signature": " ".join(signatures),
        "X-MCP-Subscription-Id": subscription,
    }


async def post_callback(
    url: str,
    subscription: str,
    event_id: str,
    body: bytes,
    keys: tuple[bytes, ...],
) -> tuple[int, bytes, str | None]:
    host = callback_address(url)
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(5):
            resolved = await loop.getaddrinfo(
                host,
                443,
                type=socket.SOCK_STREAM,
                proto=socket.IPPROTO_TCP,
            )
    except (OSError, TimeoutError):
        raise CallbackError("dns_unavailable") from None
    addresses = list(dict.fromkeys(str(record[4][0]) for record in resolved))
    for candidate in addresses:
        ip = ipaddress.ip_address(candidate)
        if not ip.is_global or ip.is_multicast or (ip.version == 6 and ip.is_site_local):
            raise CallbackError("non_public_address")
    if not addresses:
        raise CallbackError("dns_unavailable")
    headers = signed_headers(subscription, event_id, body, keys)
    # Connect to the checked numeric address. Preserve the original HTTP Host
    # and TLS server name, and never reuse this connection for another host.
    destination = httpx.URL(url).copy_with(host=addresses[0])
    headers["Host"] = host
    try:
        async with (
            asyncio.timeout(5),
            httpx.AsyncClient(timeout=4, follow_redirects=False, trust_env=False) as client,
            client.stream(
                "POST",
                destination,
                content=body,
                headers=headers,
                extensions={"sni_hostname": host},
            ) as response,
        ):
            content = bytearray()
            if event_id.startswith("verify_"):
                async for chunk in response.aiter_bytes(chunk_size=2049):
                    content.extend(chunk)
                    if len(content) > 2048:
                        raise CallbackError("challenge_failed")
            return response.status_code, bytes(content), response.headers.get("Retry-After")
    except (httpx.HTTPError, TimeoutError):
        raise CallbackError("connection_failed") from None


async def verify_callback(url: str, subscription: str, key: bytes) -> None:
    challenge = secrets.token_urlsafe(32)
    event_id = "verify_" + secrets.token_hex(16)
    body = event_json({"type": "verification", "challenge": challenge})
    status, response, _ = await post_callback(url, subscription, event_id, body, (key,))
    try:
        parsed = json.loads(response)
        actual = parsed.get("challenge") if isinstance(parsed, dict) else None
    except (ValueError, UnicodeError):
        actual = None
    if (
        not 200 <= status < 300
        or not isinstance(actual, str)
        or not actual.isascii()
        or not hmac.compare_digest(actual, challenge)
    ):
        raise CallbackError("challenge_failed")
