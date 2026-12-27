"""Guard process-owned FastAPI state across startup, shutdown and failure."""

from collections.abc import Iterator
from contextlib import contextmanager

from fastapi import FastAPI


@contextmanager
def reserve_lifespan(_app: FastAPI) -> Iterator[None]:
    state = _app.state
    if getattr(state, "gate_lifespan_active", False):
        raise RuntimeError("Gate lifespan already active")
    state.gate_lifespan_active = True
    try:
        yield
    finally:
        for name in (
            "watch_wake_event", "dropbox_call_wake_event", "watch_update_wake",
            "worker_health_registry", "gate_lifespan_active",
        ):
            if hasattr(state, name):
                delattr(state, name)
