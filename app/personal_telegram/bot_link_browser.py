"""Constrained in-memory HTML form browser. No JS execution or implicit navigation."""

import asyncio
import re
from dataclasses import dataclass
from hashlib import sha256
from importlib import import_module

import httpx

from app.personal_telegram.command_scope import utc_now


@dataclass(frozen=True)
class LoginPolicy:
    account: str
    bot: str
    command: str
    label: str
    origin: str
    marker: str
    script_digest: str


# Owner-authorized destinations. Never derive origins or actions from bot data.
# Shared protocol: fragment -> hidden form -> same-origin 303 -> protected marker.
POLICIES = (
    LoginPolicy(
        "RU", "esculap_test_bot", "/review", "Открыть лист сверки",
        "https://esculap-production.up.railway.app", "/glucose",
        "3d6841c6e392846f5ef7e0f69fc5a6c1c9bde5fe909ac79a27385cc335d2e3d9",
    ),
)


def accepted_link(policy: LoginPolicy, url: str) -> bool:
    return bool(re.fullmatch(re.escape(policy.origin) + r"/#grant=[A-Za-z0-9_-]{43}", url))


async def _page(client: httpx.AsyncClient, url: str) -> bytes:
    async with client.stream("GET", url) as response:
        if response.status_code != 200:
            raise ValueError("unexpected page")
        data = bytearray()
        async for part in response.aiter_bytes(16384):
            data.extend(part)
            if len(data) > 512 * 1024:
                raise ValueError("page limit")
        return bytes(data)


async def verify_login(
    policy: LoginPolicy, url: str, deadline: int,
    *, transport: httpx.AsyncBaseTransport | None = None,
) -> str:
    """Only a finite result escapes this frame. HTTP bodies never enter receipts."""
    if not accepted_link(policy, url) or utc_now().timestamp() >= deadline:
        return "blocked"
    origin = policy.origin
    home = origin + "/"
    attempted = False
    try:
        # Mechanize receives pages only from our bounded, non-redirecting transport.
        # It never fetches resources, launches scripts or saves a persistent profile.
        mech = import_module("mechanize")
        browser = mech.Browser()
        async with asyncio.timeout(10), httpx.AsyncClient(
            follow_redirects=False, trust_env=False, timeout=4, transport=transport,
            headers={"Accept-Encoding": "identity"},
        ) as client:
            page = await _page(client, home)
            html = [("Content-Type", "text/html; charset=utf-8")]
            browser.set_response(mech.make_response(page, html, home, 200, "OK"))
            if (client.cookies or page.count(b'<script src="/redeem.js" defer></script>') != 1
                    or len(list(browser.forms())) != 1):
                return "unexpected_page"
            browser.select_form(id="redeem")
            field = browser.form.find_control(name="grant", type="hidden")
            if (len(browser.form.controls) != 1 or browser.form.method.upper() != "POST"
                    or browser.form.action != origin + "/login"):
                return "unexpected_form"
            # Verify the exact reviewed fragment-to-form behavior before emulating it.
            js = await _page(client, origin + "/redeem.js")
            if sha256(js).hexdigest() != policy.script_digest or client.cookies:
                return "unexpected_script"
            field.readonly = False
            field.value = url.split("#grant=", 1)[1]
            form = browser.click()
            if (form.get_method() != "POST" or form.get_full_url() != origin + "/login"
                    or form.data != url.split("#", 1)[1]
                    or utc_now().timestamp() >= deadline):
                return "blocked"
            attempted = True
            async with client.stream(
                "POST", origin + "/login", content=form.data,
                headers={"Origin": origin, "Content-Type": "application/x-www-form-urlencoded"},
            ) as response:
                if response.status_code == 401:
                    return "expired_or_used"
                if (response.status_code != 303 or response.headers.get("location") != "/"
                        or not any(c.secure and not c.domain_specified and c.path == "/"
                                   and c.has_nonstandard_attr("HttpOnly")
                                   for c in client.cookies.jar)):
                    return "unconfirmed"
            # No links from the returned page are followed. Do not copy its contents.
            protected = await _page(client, home)
            if (b'id="redeem"' in protected
                    or (b'href="' + policy.marker.encode("ascii") + b'"') not in protected):
                return "unconfirmed"
            return "verified"
    except Exception:
        return "unknown" if attempted else "unavailable"
