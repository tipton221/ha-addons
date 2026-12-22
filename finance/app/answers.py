"""Finished JSON answers, kept until the data behind them changes.

Opening the app asks for the same few screens again and again while nothing has changed. Each answer
is stored with a stamp of what it was worked out from (the database's version and the day); the same
request with the same stamp gets it back as it is."""

from __future__ import annotations

import json
from collections import OrderedDict
from typing import Callable

MAX_ANSWERS = 40           # screens, plus recent searches and transactions
MAX_BYTES = 400_000        # a very long list isn't worth the memory


class Answers:
    def __init__(self, stamp: Callable[[], tuple]):
        self._stamp = stamp
        self._kept: OrderedDict[str, tuple[tuple, bytes]] = OrderedDict()

    def get(self, key: str, build: Callable[[], dict]) -> bytes:
        stamp = self._stamp()  # before building: a change meanwhile makes this answer old, never wrong
        kept = self._kept.get(key)
        if kept and kept[0] == stamp:
            return kept[1]
        body = json.dumps(build(), ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()
        if len(body) <= MAX_BYTES:
            self._kept[key] = (stamp, body)
            self._kept.move_to_end(key)
            while len(self._kept) > MAX_ANSWERS:
                try:
                    self._kept.popitem(last=False)
                except KeyError:  # another thread emptied it first
                    break
        return body
