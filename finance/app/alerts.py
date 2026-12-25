"""Sending what there is to tell, once each: new purchases, a bank that needs a sign-in or stopped
syncing, card credits that end soon, changed prices, and the month's recap.

Every kind has a function that works out what hasn't been told yet: a message, and a function that
records it as told. It's recorded only once a device has accepted the message, so one that couldn't be
sent goes out later. Only one of these runs at a time, or two syncs could tell the same thing twice."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from typing import Awaitable, Callable, Iterable

from fastapi.concurrency import run_in_threadpool

log = logging.getLogger("finance.alerts")

WAITS = (60, 5 * 60, 15 * 60, 60 * 60)   # seconds until the next try after one, two, ... failures

Found = tuple[dict, Callable[[], None]] | None


class Backoff:
    """When to try again after a failure: soon at first, then less often."""

    def __init__(self) -> None:
        self.failures, self.at = 0, 0.0

    def failed(self) -> None:
        self.at = time.monotonic() + WAITS[min(self.failures, len(WAITS) - 1)]
        self.failures += 1

    def worked(self) -> None:
        self.failures, self.at = 0, 0.0

    @property
    def waiting(self) -> bool:
        return self.failures > 0 and time.monotonic() < self.at

    @property
    def due(self) -> bool:
        return self.failures > 0 and time.monotonic() >= self.at


def alert_id(kind: str, events: Iterable[str]) -> str:
    """What makes a reminder replace an earlier copy of itself (a second try) and nothing else. Apple
    allows 64 bytes."""
    return f"{kind}-{hashlib.sha256('|'.join(sorted(events)).encode()).hexdigest()[:24]}"


class Alerts:
    def __init__(self, send: Callable[[dict], Awaitable[int]], reaches: Callable[[], bool]):
        """send returns how many devices accepted a message; reaches says whether there are any."""
        self._send, self._reaches = send, reaches
        self._sources: dict[str, Callable[[], Found]] = {}
        self._lock = asyncio.Lock()
        self.retry = Backoff()

    def source(self, kind: str):
        def add(find: Callable[[], Found]):
            self._sources[kind] = find
            return find
        return add

    async def send(self, *kinds: str) -> dict[str, int]:
        """Tell what's new of these kinds (all of them when none is named): {kind: devices reached}."""
        reached: dict[str, int] = {}
        async with self._lock:
            if not self._reaches():
                self.retry.worked()
                return reached
            missed = False
            for kind in kinds or tuple(self._sources):
                try:
                    found = await run_in_threadpool(self._sources[kind])
                    if not found:
                        continue
                    message, told = found
                    reached[kind] = await self._send({**message, "kind": kind})
                    if reached[kind]:
                        await run_in_threadpool(told)
                    else:
                        missed = True
                except Exception:  # one kind's trouble doesn't hold up the others
                    log.exception("Couldn't tell about %s", kind)
            if missed:
                self.retry.failed()
            elif not kinds:
                self.retry.worked()
        return reached
