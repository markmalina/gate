"""Read-only channel and summary regressions using real Telegram TL objects."""

from datetime import UTC, datetime, timedelta
from hashlib import sha256
from types import SimpleNamespace

import pytest
from app.api import personal_product_mcp as product
from app.core.config import Settings
from app.models.domain import TELEGRAM_MARK_RU_ACCOUNT_ID
from app.personal_telegram.command_scope import CommandRuntimeError
from app.personal_telegram.ru_channels import (
    CHANNEL_SUMMARY_TOOL,
    ChannelPostsQuery,
    ChannelSummaryQuery,
    read_ru_channels,
)
from app.personal_telegram.ru_history import ChannelGrant, HistoryQuery, read_ru_history
from jsonschema import Draft202012Validator
from pydantic import SecretStr
from telethon.tl import functions, types

from test_personal_ru_history import BOT, BY, NOW, OWNER, FakeTelegram, message, target, tokens

CONTROL = types.PeerChannel(601)
OTHER = types.PeerChannel(602)
CONTROL_TEXT = "Контрольное окно открыто в 10:00."
CONTROL_CAPTION = "Контрольное окно закрыто в 10:05."
END = NOW + timedelta(hours=1)


class ChannelTelegram(FakeTelegram):
    def __init__(self, *rows):
        super().__init__(*rows)
        self.left: set[int] = set()
        self.protected: set[int] = set()
        self.public: set[int] = set()
        self.has_sponsors = False
        self.participants_count = 2

    async def __call__(self, request):
        if isinstance(request, functions.channels.GetFullChannelRequest):
            self.calls.append(request)
            channel_id = request.channel.channel_id
            full = types.ChannelFull(
                channel_id, "", 0, 0, 0, types.PhotoEmpty(1),
                types.PeerNotifySettings(), [], 0, participants_count=self.participants_count,
            )
            channel = types.Channel(
                channel_id, "synthetic-channel-title", types.ChatPhotoEmpty(), NOW,
                broadcast=True, left=channel_id in self.left,
                noforwards=channel_id in self.protected, access_hash=request.channel.access_hash,
                username="public_fixture" if channel_id in self.public else None,
            )
            return types.messages.ChatFull(full, [channel], [])
        if isinstance(request, functions.messages.GetSponsoredMessagesRequest):
            self.calls.append(request)
            return (
                types.messages.SponsoredMessages([], [], []) if self.has_sponsors
                else types.messages.SponsoredMessagesEmpty()
            )
        return await super().__call__(request)


def control_grant(*, expires_at=None):
    return ChannelGrant(
        channel_id=CONTROL.channel_id,
        expires_at=expires_at or datetime.now(UTC) + timedelta(days=1),
        post_hashes={
            2: sha256(CONTROL_TEXT.encode()).hexdigest(),
            3: sha256(CONTROL_CAPTION.encode()).hexdigest(),
        },
    )


async def read(telegram, query, *, grant=None, audience="owner"):
    return await read_ru_channels(
        telegram, query, tokens(audience), owner_id=OWNER, by_id=BY, bot_id=BOT,
        channel_grant=grant,
    )


def summary(**options):
    return ChannelSummaryQuery(
        peer_ref=target(CONTROL, "channel"), from_at=NOW, until=END, **options,
    )


@pytest.mark.anyio
async def test_summary_period_count_and_verifiable_sources_for_allowed_control_posts():
    telegram = ChannelTelegram(
        message(1, CONTROL, post=True, date=NOW - timedelta(seconds=1)),
        message(2, CONTROL, post=True, text=CONTROL_TEXT, post_author="not-consented"),
        message(
            3, CONTROL, post=True, date=NOW + timedelta(minutes=5), text=CONTROL_CAPTION,
            media=types.MessageMediaPhoto(),
        ),
        message(4, CONTROL, date=NOW + timedelta(minutes=6), text="not-a-broadcast-post"),
        types.MessageService(
            5, CONTROL, date=NOW + timedelta(minutes=7), post=True,
            action=types.MessageActionPinMessage(),
        ),
        message(6, CONTROL, post=True, date=END, text="exclusive-boundary"),
    )
    page = await read(telegram, summary(), grant=control_grant())
    result, = page.items
    assert (page.from_at, page.until, page.post_count) == (NOW, END, 2)
    assert (result.oldest_post_at, result.newest_post_at) == (NOW, NOW + timedelta(minutes=5))
    assert result.coverage == "complete" and page.next_cursor is None
    assert [(s.post.message_id, s.text_status) for s in result.sources] == [
        (3, "available"), (2, "available"),
    ]
    assert result.sources[0].post.caption == CONTROL_CAPTION
    assert result.sources[1].post.text == CONTROL_TEXT
    assert [source.post.link for source in result.sources] == [
        "https://t.me/c/601/3", "https://t.me/c/601/2",
    ]
    assert page.history_rpc_count == len(telegram.calls) == 3
    assert all(value not in page.model_dump_json() for value in (
        "not-consented", "not-a-broadcast-post", "exclusive-boundary", "synthetic-channel-title",
    ))
    # The common history and exact link remain ordinary, metadata-only history.
    exact = await read_ru_history(
        telegram, HistoryQuery(message_ref=result.sources[1].post.message_ref), tokens(),
        owner_id=OWNER, by_id=BY, bot_id=BOT,
    )
    assert exact.items[0].text is None


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("case", "status"),
    [
        ("no-grant", "content_not_granted"),
        ("expired", "content_not_granted"),
        ("edited", "content_not_granted"),
        ("public", "content_not_granted"),
        ("membership-changed", "content_not_granted"),
        ("foreign-author", "content_not_granted"),
        ("sponsor", "official_telegram_required"),
        ("protected-post", "protected"),
        ("protected-channel", "protected"),
        ("forwarded", "forwarded_content"),
    ],
)
async def test_summary_reports_withholding_reason_and_preserves_sources(case, status):
    args = {}
    if case == "protected-post":
        args["noforwards"] = True
    if case == "forwarded":
        args["fwd_from"] = types.MessageFwdHeader(NOW, from_id=OTHER)
    if case == "foreign-author":
        args["sender"] = types.PeerUser(650)
    telegram = ChannelTelegram(message(
        2, CONTROL, post=True, text="edited control" if case == "edited" else CONTROL_TEXT,
        **args,
    ))
    if case == "protected-channel":
        telegram.protected.add(CONTROL.channel_id)
    if case == "public":
        telegram.public.add(CONTROL.channel_id)
    if case == "membership-changed":
        telegram.participants_count = 3
    telegram.has_sponsors = case == "sponsor"
    expired = datetime.now(UTC) - timedelta(seconds=1) if case == "expired" else None
    grant = None if case == "no-grant" else control_grant(expires_at=expired)
    page = await read(telegram, summary(), grant=grant)
    source, = page.items[0].sources
    assert source.text_status == status
    assert source.post.text is None and source.post.caption is None
    assert source.post.message_id == 2 and source.post.sent_at == NOW
    assert (source.post.link is None) == (status == "protected")
    assert CONTROL_TEXT not in page.model_dump_json()


@pytest.mark.anyio
async def test_channel_overview_scopes_snapshot_per_source_and_keeps_good_channels():
    telegram = ChannelTelegram(*(
        message(i, peer, post=True)
        for peer in (CONTROL, OTHER) for i in range(1, 4)
    ))
    refs = [target(CONTROL, "channel"), target(OTHER, "channel")]
    first = await read(telegram, ChannelPostsQuery(peer_refs=refs, page_size=1))
    assert [r.sources[0].post.message_id for r in first.items] == [3, 3]
    assert first.history_rpc_count == len(telegram.calls) == 4
    assert first.next_cursor
    with pytest.raises(CommandRuntimeError, match="channel_cursor_invalid_or_expired"):
        await read(telegram, ChannelSummaryQuery(cursor=first.next_cursor))
    with pytest.raises(CommandRuntimeError, match="channel_cursor_invalid_or_expired"):
        await read(
            telegram, ChannelPostsQuery(cursor=first.next_cursor), audience="different-owner",
        )
    telegram.rows.append(message(4, CONTROL, post=True, date=NOW + timedelta(seconds=1)))
    telegram.left.add(OTHER.channel_id)
    second = await read(telegram, ChannelPostsQuery(cursor=first.next_cursor))
    assert second.items[0].sources[0].post.message_id == 2
    assert (second.items[1].coverage, second.items[1].reason) == (
        "access_denied", "history_dialog_unavailable",
    )
    assert second.history_rpc_count == 3
    assert second.post_count == 3 and second.next_cursor
    third = await read(telegram, ChannelPostsQuery(cursor=second.next_cursor))
    assert third.items[0].sources[0].post.message_id == 1
    assert third.post_count == 4 and third.next_cursor is None


@pytest.mark.anyio
async def test_summary_continuation_retains_period_and_revalidates_right_to_text():
    telegram = ChannelTelegram(
        message(2, CONTROL, post=True, text=CONTROL_TEXT),
        message(3, CONTROL, post=True, text=CONTROL_CAPTION),
    )
    first = await read(telegram, summary(page_size=1), grant=control_grant())
    assert first.items[0].sources[0].post.text == CONTROL_CAPTION
    second = await read(telegram, ChannelSummaryQuery(cursor=first.next_cursor))
    assert second.items[0].sources[0].text_status == "content_not_granted"
    assert (second.from_at, second.until, second.post_count) == (NOW, END, 2)
    assert second.items[0].coverage == "complete" and second.next_cursor is None
    limited = await read(telegram, summary(count=1))
    assert limited.items[0].coverage == "count_limit"
    assert limited.post_count == 1 and limited.next_cursor is None


@pytest.mark.anyio
async def test_invalid_sources_are_rejected_before_any_rpc_and_empty_period_is_complete():
    telegram = ChannelTelegram()
    ref = target(CONTROL, "channel")
    with pytest.raises(CommandRuntimeError, match="history_duplicate_dialog"):
        await read(telegram, ChannelPostsQuery(peer_refs=[ref, ref]))
    with pytest.raises(CommandRuntimeError, match="channel_selection_required"):
        await read(telegram, ChannelPostsQuery(peer_refs=[target(CONTROL, "supergroup")]))
    assert not telegram.calls
    result = await read(telegram, summary(), grant=control_grant())
    assert result.items[0].coverage == "complete"
    assert result.post_count == 0 and result.items[0].oldest_post_at is None


@pytest.mark.anyio
async def test_summary_mcp_uses_read_bridge_and_preserves_continuation_contract(monkeypatch):
    telegram = ChannelTelegram(message(2, CONTROL, post=True, text=CONTROL_TEXT))
    request = summary()
    expected = await read(telegram, request, grant=control_grant())
    settings = Settings(
        GATE_ENV="production", GATE_MCP_ENABLED=True, MCP_AUTH_MODE="oauth",
        MCP_PUBLIC_RESOURCE_URL=product.MCP_RESOURCE,
        GATE_PERSONAL_PRODUCT_BRIDGE_TOKEN=SecretStr("q" * 43),
    )
    tool = next(t for t in product.product_tools(settings) if t["name"] == CHANNEL_SUMMARY_TOOL)
    calls = []

    async def authorize(**kwargs):
        assert kwargs["required_scope"] == product.PRODUCT_OWNER_SCOPE
        return SimpleNamespace(access_scope=SimpleNamespace(
            workspace_id="mark-personal", account_ids={TELEGRAM_MARK_RU_ACCOUNT_ID},
        ))

    class Client:
        def __init__(self, **_):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            pass

        async def post(self, url, *, headers, json):
            calls.append((url, headers, json))
            return product.httpx.Response(
                200, json=expected.model_dump(mode="json"),
                request=product.httpx.Request("POST", url),
            )

    monkeypatch.setattr(product, "authenticate_mcp_oauth", authorize)
    monkeypatch.setattr(product.httpx, "AsyncClient", Client)
    arguments = request.model_dump(mode="json", exclude_unset=True)
    result = await product.dialog_product_call(
        settings, 7, CHANNEL_SUMMARY_TOOL, arguments, "Bearer fixture",
    )
    body = result["result"]["structuredContent"]
    Draft202012Validator(tool["outputSchema"]).validate(body)
    assert body == expected.model_dump(mode="json")
    assert calls[0][0].endswith("/gate-m/personal/ru-messages")
    assert calls[0][1]["Authorization"] == "Bearer fixture"
    assert calls[0][2] == {"tool": CHANNEL_SUMMARY_TOOL, "arguments": arguments}


@pytest.mark.anyio
async def test_ru_bridge_applies_the_configured_grant_after_owner_auth(monkeypatch):
    import asyncio
    import base64

    import httpx
    from app.personal_telegram import product_bridge
    from app.personal_telegram.ru_history import HISTORY_PATH
    from fastapi import FastAPI

    telegram = ChannelTelegram(message(2, CONTROL, post=True, text=CONTROL_TEXT))
    auth = []

    async def authorize(**kwargs):
        auth.append(kwargs["authorization"])
        assert kwargs["required_scope"] == product.PRODUCT_OWNER_SCOPE
        return SimpleNamespace()

    async def check_binding():
        auth.append("binding")

    async def read_once(query, codec, *, by_id, bot_id, channel_grant):
        assert by_id == BY and bot_id == BOT
        return await read_ru_channels(
            telegram, query, codec, owner_id=OWNER, by_id=by_id, bot_id=bot_id,
            channel_grant=channel_grant,
        )

    journal = SimpleNamespace(
        for_client=lambda _principal: auth.append("owner"),
        store=SimpleNamespace(_principal=lambda *_: "owner"),
        check_binding=check_binding,
        _read_worker=lambda *_: SimpleNamespace(read_ru_channels_once=read_once),
    )
    config = SimpleNamespace(
        bridge_token=SecretStr("q" * 43), ru_history_enabled=True,
        oauth_settings=lambda: None, oauth_owner_subject=None,
        key=lambda purpose: base64.urlsafe_b64encode(b"k" * 32)
        if purpose == "dialog-catalog" else b"",
        expected_provider_owner=OWNER, by_peer_id=BY, rx_bot_id=BOT,
        ru_channel_grant=control_grant(),
    )
    monkeypatch.setattr(product_bridge, "authenticate_mcp_oauth", authorize)
    app = FastAPI()
    app.include_router(product_bridge.router)
    app.state.personal_product = product_bridge.ProductRuntime(
        journal, config, asyncio.Event(), {},
    )
    args = summary().model_dump(mode="json", exclude_unset=True)
    payload = {"tool": CHANNEL_SUMMARY_TOOL, "arguments": args}
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="https://ru") as client:
        denied = await client.post(HISTORY_PATH, json=payload)
        assert denied.status_code == 403 and not auth and not telegram.calls
        headers = {product.BRIDGE_HEADER: "q" * 43, "Authorization": "Bearer fixture"}
        injected = await client.post(
            HISTORY_PATH, headers=headers,
            json={"tool": CHANNEL_SUMMARY_TOOL, "arguments": {**args, "channel_grant": {}}},
        )
        assert injected.status_code == 422 and not auth and not telegram.calls
        response = await client.post(HISTORY_PATH, json=payload, headers=headers)
    assert response.status_code == 200
    assert response.json()["items"][0]["sources"][0]["post"]["text"] == CONTROL_TEXT
    assert auth == ["Bearer fixture", "owner", "binding"]
