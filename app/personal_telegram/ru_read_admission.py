"""Pace interactive reads on the single volume-bound RU worker."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from contextlib import suppress
from math import ceil, isfinite
from pathlib import Path
from stat import S_ISREG
from tempfile import NamedTemporaryFile
from time import monotonic, time

from app.personal_telegram.command_scope import CommandRuntimeError


class RuReadLimited(Exception):
    def __init__(self, retry_after: int) -> None:
        super().__init__("ru_read_rate_limited")
        self.retry_after = retry_after


class RuReadAdmission:
    def __init__(
        self,
        deadline_path: Path | None = None,
        *,
        clock: Callable[[], float] = time,
        interval_clock: Callable[[], float] = monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self._path = deadline_path
        self._clock = clock
        self._interval_clock = interval_clock
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._allowed_at = 0.0
        self._flood_until = 0.0

    def _saved_deadline(self) -> float:
        if self._path is None:
            return 0.0
        try:
            descriptor = os.open(self._path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
            with os.fdopen(descriptor, "rb") as handle:
                if not S_ISREG(os.fstat(handle.fileno()).st_mode):
                    raise OSError
                raw = handle.read(64)
            deadline = float(raw)
            if not 0 <= deadline or not isfinite(deadline) or len(raw) >= 64:
                raise ValueError
            return deadline
        except FileNotFoundError:
            return 0.0
        except (OSError, ValueError):
            raise CommandRuntimeError("ru_read_cooldown_unavailable") from None

    def _persist_deadline(self) -> None:
        if self._path is None:
            return
        temporary: Path | None = None
        try:
            with NamedTemporaryFile(dir=self._path.parent, delete=False) as handle:
                temporary = Path(handle.name)
                handle.write(str(self._flood_until).encode("ascii"))
                handle.flush()
                os.fsync(handle.fileno())
            temporary.replace(self._path)
        except OSError:
            if temporary is not None:
                with suppress(OSError):
                    temporary.unlink(missing_ok=True)
            raise CommandRuntimeError("ru_read_cooldown_unavailable") from None

    async def run[T](self, read: Callable[[], Awaitable[T]]) -> T:
        from telethon.errors import (  # type: ignore[import-untyped]
            FloodPremiumWaitError,
            FloodWaitError,
        )

        if self._lock.locked():
            raise RuReadLimited(1)
        async with self._lock:
            self._flood_until = max(self._flood_until, self._saved_deadline())
            remaining = ceil(self._flood_until - self._clock())
            if remaining > 0:
                raise RuReadLimited(remaining)
            delay = self._allowed_at - self._interval_clock()
            if delay > 0:
                await self._sleep(delay)
            try:
                return await read()
            except (FloodWaitError, FloodPremiumWaitError) as error:
                retry_after = max(1, error.seconds)
                self._flood_until = self._clock() + retry_after
                self._persist_deadline()
                raise RuReadLimited(retry_after) from None
            finally:
                self._allowed_at = self._interval_clock() + 1
