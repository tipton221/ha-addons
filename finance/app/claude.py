"""The Claude API: the key, the switches, this month's spending on it, and one structured call.

Two features use it: the month reviews on Insights (reviews.py) and Search in plain words (ask.py).
Without a key, with a switch off, over the monthly limit, or when a call fails, both simply aren't
there and everything else works as before. The key is in its own file next to the database (never in
the database, so not in a backup download), and is never logged or returned.
"""

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from typing import Callable

import anthropic

from .db import Database

log = logging.getLogger("finance.claude")

MODEL = "claude-sonnet-5-6"
MODEL_NAME = "Claude Sonnet 5.6"
PRICE_IN, PRICE_OUT = 2.0, 10.0   # dollars per million tokens (the fallback Sonnets cost the same)
MONTHLY_LIMIT = 10.0              # dollars: nothing is asked for the rest of the month past this
FEATURES = ("insights", "search")
FALLBACK_BETA = "server-side-fallback-2026-07-01"


def clean(text) -> str:
    """Claude's text as the app shows it: one line, never an em or en dash."""
    s = str(text or "")
    s = re.sub(r"(?<=\d)[–—](?=\d)", "-", s)
    s = re.sub(r"\s*[–—]\s*", ", ", s)
    return " ".join(s.split())


class Claude:
    def __init__(self, db: Database, key_path: Path, month: Callable[[], str], client=None):
        self.db, self.key_path, self._month, self._client = db, key_path, month, client
        self._injected = client is not None
        self.last_error: str | None = None
        self.paid = False   # whether the call that just returned was answered, so it cost money, used or not

    # ---------- the key ----------
    @property
    def configured(self) -> bool:
        return self._injected or self.key_path.exists()

    async def set_key(self, key: str) -> str | None:
        """Save a key once Anthropic accepts it (an empty one removes it). Returns what went wrong."""
        if not key:
            self.key_path.unlink(missing_ok=True)
            self._forget()
            return None
        try:
            async with anthropic.AsyncAnthropic(api_key=key, timeout=15.0, max_retries=1) as trial:
                await trial.models.retrieve(MODEL)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
            return "Anthropic didn't accept that key."
        except anthropic.APIStatusError as e:
            return f"Anthropic answered with an error ({e.status_code}). Try again in a minute."
        except anthropic.APIConnectionError:
            return "Couldn't reach Anthropic. Try again in a minute."
        tmp = self.key_path.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as f:
            f.write(key)
        os.replace(tmp, self.key_path)
        self._forget()
        return None

    def _forget(self) -> None:
        self.last_error = None
        if not self._injected:
            self._client = None

    def _api(self):
        if self._client is None:
            self._client = anthropic.AsyncAnthropic(api_key=self.key_path.read_text().strip(), max_retries=1)
        return self._client

    # ---------- switches and spending ----------
    def settings(self) -> dict[str, bool]:
        saved = json.loads(self.db.get_kv("claude_settings") or "{}")
        return {f: bool(saved.get(f, True)) for f in FEATURES}

    def set_settings(self, changes: dict) -> None:
        self.db.set_kv("claude_settings", json.dumps(self.settings() | {f: bool(changes[f]) for f in FEATURES if f in changes}))

    def usage(self) -> dict:
        """This month's dollars, by feature."""
        month = json.loads(self.db.get_kv("claude_usage") or "{}").get(self._month()) or {}
        return {f: float(month.get(f, 0.0)) for f in FEATURES}

    def ready(self, feature: str) -> bool:
        return self.configured and self.settings()[feature] and sum(self.usage().values()) < MONTHLY_LIMIT

    def _spent(self, feature: str, usage) -> None:
        # A declined request answered by the fallback model is several attempts, each with its own count.
        parts = getattr(usage, "iterations", None) or [usage]
        cost = sum((p.input_tokens or 0) * PRICE_IN + (p.output_tokens or 0) * PRICE_OUT for p in parts) / 1e6
        months = json.loads(self.db.get_kv("claude_usage") or "{}")
        m = months.setdefault(self._month(), {})
        m[feature] = round(m.get(feature, 0.0) + cost, 6)
        self.db.set_kv("claude_usage", json.dumps({k: months[k] for k in sorted(months)[-12:]}))

    # ---------- the call ----------
    async def ask(self, feature: str, system: str, user: str, schema: dict, effort: str, max_tokens: int,
                  timeout: float) -> dict | None:
        """One answer in the schema's shape, or None (last_error says why)."""
        self.paid = False
        if not self.ready(feature):
            return None
        try:
            r = await self._api().with_options(timeout=timeout).beta.messages.create(
                model=MODEL, max_tokens=max_tokens, system=system,
                output_config={"effort": effort, "format": {"type": "json_schema", "schema": schema}},
                betas=[FALLBACK_BETA], fallbacks="default",
                messages=[{"role": "user", "content": user}])
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError):
            return self._failed("Anthropic didn't accept the API key")
        except anthropic.RateLimitError:
            return self._failed("Claude is busy (rate limit)")
        except anthropic.APIStatusError as e:
            return self._failed(f"Claude answered with an error ({e.status_code})")
        except anthropic.APIConnectionError:
            return self._failed("Couldn't reach Claude")
        self._spent(feature, r.usage)
        if r.stop_reason != "end_turn":
            return self._failed(f"Claude stopped early ({r.stop_reason})", paid=True)
        text = next((b.text for b in reversed(r.content) if b.type == "text"), "")
        try:
            out = json.loads(text)
        except ValueError:
            return self._failed("Claude's answer couldn't be read", paid=True)
        self.last_error, self.paid = None, True
        return out if isinstance(out, dict) else None

    def _failed(self, why: str, paid: bool = False) -> None:
        self.last_error, self.paid = why, paid
        log.warning("%s", why)
        return None
