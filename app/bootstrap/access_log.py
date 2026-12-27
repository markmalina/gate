"""Restrict the Gate HTTP access stream before any handler formats a request."""

import logging

_METHODS = frozenset({"GET", "HEAD", "POST", "PUT", "DELETE", "PATCH", "OPTIONS"})
_STATIC = frozenset({"/ready", "/live", "/health", "/mcp"})
_SAVED = "/mcp/personal/saved-media"


def _access_fields(record: logging.LogRecord) -> logging.LogRecord | bool:
    # Uvicorn h11 and httptools use the same five arguments. Drop unfamiliar
    # layouts instead of formatting uncontrolled text or a transport exception.
    args = record.args
    if not isinstance(args, tuple) or len(args) != 5 or record.exc_info or record.stack_info:
        return False
    _, method, target, version, status = args
    if type(target) is not str or type(status) is not int or not 100 <= status <= 599:
        return False
    path = target.partition("?")[0]
    if path.startswith(_SAVED + "/") or path == _SAVED:
        route = _SAVED
    else:
        route = path if path in _STATIC else "/[private]"
    safe_args = (
        "-",
        method if type(method) is str and method in _METHODS else "-",
        route,
        version if type(version) is str and version in ("1.0", "1.1", "2", "3") else "-",
        status,
    )
    # Python 3.12 logger filters can replace the record before handler fan-out.
    # Do not forward cached exception text, formatting overrides or extra fields.
    safe = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        "uvicorn",
        0,
        '%s - "%s %s HTTP/%s" %d',
        safe_args,
        None,
    )
    safe.taskName = None
    safe.threadName = None
    safe.processName = None
    return safe


def install_access_log_policy() -> None:
    # Logger.addFilter deduplicates the same function across app factories.
    logging.getLogger("uvicorn.access").addFilter(_access_fields)
