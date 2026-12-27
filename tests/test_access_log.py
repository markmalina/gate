"""Exercise the actual HTTP access logger without a listener or live data."""

import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from app.bootstrap.access_log import _access_fields
from app.main import create_app
from uvicorn.logging import AccessFormatter
from uvicorn.protocols.http.h11_impl import RequestResponseCycle


@pytest.mark.anyio
async def test_access_log_never_formats_identifiers_or_query(monkeypatch):
    create_app()
    create_app()
    logger = logging.getLogger("uvicorn.access")
    assert logger.filters.count(_access_fields) == 1
    lines = []
    formatter = AccessFormatter(
        "%(client_addr)s %(request_line)s %(status_code)s", use_colors=False
    )

    class Capture(logging.Handler):
        def emit(self, record):
            lines.append((record.getMessage(), formatter.format(record)))

    monkeypatch.setattr(logger, "handlers", [Capture()])
    monkeypatch.setattr(logger, "propagate", False)
    monkeypatch.setattr(logger, "disabled", False)
    old = logger.level
    logger.setLevel(logging.INFO)
    try:
        for code in (200, 206, 401, 403, 404, 410, 416, 422, 500):
            scope = {
                "type": "http",
                "headers": [],
                "method": "GET",
                "http_version": "1.1",
                "client": ("192.0.2.19", 31781),
                "query_string": b"key=synthetic",
                "path": "/mcp/personal/saved-media/987654321/test-ref",
            }
            cycle = RequestResponseCycle(
                scope=scope,
                conn=Mock(),
                transport=Mock(),
                flow=SimpleNamespace(write_paused=False),
                logger=logging.getLogger("test"),
                access_logger=logger,
                access_log=True,
                default_headers=[],
                message_event=asyncio.Event(),
                on_response=Mock(),
            )
            await cycle.send({"type": "http.response.start", "status": code, "headers": []})
            plain, rendered = lines[-1]
            assert plain == f'- - "GET /mcp/personal/saved-media HTTP/1.1" {code}'
            assert rendered.startswith(f"- GET /mcp/personal/saved-media HTTP/1.1 {code}")
            assert not any(token in rendered for token in ("192.0.", "987654321", "test-ref", "?"))
        logger.info("unexpected")
        logger.info("unused", "client", "GET", "/ready?query", "1.1", 200)
        logger.info("unused", "client", "OTHER", "/unknown/raw", "private", 404)
        assert len(lines) == 11
        assert lines[-2][0] == '- - "GET /ready HTTP/1.1" 200'
        assert lines[-1][0] == '- - "- /[private] HTTP/-" 404'
    finally:
        logger.setLevel(old)


def test_access_filter_rebuilds_extended_records_before_formatting(monkeypatch):
    create_app()
    logger = logging.getLogger("uvicorn.access")
    captured = []

    class Capture(logging.Handler):
        def emit(self, record):
            captured.append(record)

    monkeypatch.setattr(logger, "handlers", [Capture(), Capture()])
    monkeypatch.setattr(logger, "propagate", False)
    monkeypatch.setattr(logger, "disabled", False)
    marker = "unexpected-extra-field"
    record = logging.LogRecord(
        logger.name,
        logging.INFO,
        marker,
        1,
        marker,
        (marker, "GET", "/live?" + marker, "1.1", 200),
        None,
    )
    for key in (
        "exc_text",
        "payload",
        "color_message",
        "request_line",
        "client_addr",
        "taskName",
        "processName",
        "threadName",
        "message",
    ):
        vars(record)[key] = marker
    logger.handle(record)
    assert len(captured) == 2
    for safe in captured:
        assert safe is not record
        assert marker not in repr(vars(safe))
        assert logging.Formatter().format(safe) == '- - "GET /live HTTP/1.1" 200'
        for colors in (False, True):
            formatted = AccessFormatter("%(request_line)s", use_colors=colors).format(safe)
            assert marker not in formatted
