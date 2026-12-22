"""Search in plain words: Claude turns a question into the filters Search already has.

Claude gets the question, today's date, the names of the categories and accounts, and the notes about
months (so "since I moved" has a date). It never sees a transaction: the server's own search finds them
and adds them up, and the app shows the filters it chose, to change or remove.
"""

from __future__ import annotations

from datetime import date

from .claude import Claude, clean

FLAGS = ("noted", "billed", "tipped", "pending", "changed", "transfers", "noavg")
SORTS = ("date", "oldest", "name", "largest", "smallest")

SYSTEM = """You turn a question about someone's own transactions into search filters for their finance app. The \
app runs the search, lists the transactions and adds up the money out and money in, so a question like "how much \
did I spend on coffee" needs only the filters that select the right transactions.

Filters:
- words: text to look for in the merchant, bank description or note. Matches exactly as written, ignoring case, so \
keep it to the shortest distinctive part of a name ("uber", not "uber rides"). For several merchants put | between \
them ("uber | lyft"). Empty unless they name a merchant or a specific thing that would appear in that text.
- categories: numbers from the list. Prefer these over words when a category covers what they mean, and include \
every one that fits. Don't set both words and categories for the same idea, since a transaction must match both.
- accounts: numbers from the list, only when they name an account or card.
- start, end: YYYY-MM-DD, both inclusive, empty for no limit. A named month or season without a year means the most \
recent one that has started. Use their notes for events ("since I moved"): a note covers a whole month, so start on \
its first day unless it gives a date.
- min, max: dollar amounts for a single transaction, 0 for none.
- flow: "out" for spending, "in" for money received or refunds, "" for both. Use "out" whenever they ask about \
spending or purchases.
- only: any of noted (has a note), billed (a recurring bill or income), tipped (includes a tip), pending, changed \
(the amount changed after pending), transfers (between their own accounts), noavg (left out of averages).
- sort: date (newest first, the default), oldest, name, largest, smallest.

say: one short line, under 90 characters, telling them what the search shows, such as "Restaurants over $50 since \
October 1, 2026". Mention any assumption you made. No totals: you don't see any.
found: false when filters can't answer it at all (a forecast, advice, an account balance, a comparison of two \
periods). Then leave the filters empty and use say to tell them briefly what they could search for instead.
Never use an em dash or an en dash."""

_LIST = {"type": "array", "items": {"type": "integer"}}
SCHEMA = {
    "type": "object", "additionalProperties": False,
    "required": ["found", "say", "words", "categories", "accounts", "start", "end", "min", "max", "flow", "only", "sort"],
    "properties": {
        "found": {"type": "boolean"}, "say": {"type": "string"}, "words": {"type": "string"},
        "categories": _LIST, "accounts": _LIST, "start": {"type": "string"}, "end": {"type": "string"},
        "min": {"type": "number"}, "max": {"type": "number"},
        "flow": {"type": "string", "enum": ["", "out", "in"]},
        "only": {"type": "array", "items": {"type": "string", "enum": list(FLAGS)}},
        "sort": {"type": "string", "enum": list(SORTS)},
    },
}


def _day(text) -> str:
    try:
        return date.fromisoformat(str(text or "")).isoformat()
    except ValueError:
        return ""


def filters(out: dict, categories: list[dict], accounts: list[dict]) -> list[tuple[str, str]]:
    """Claude's answer as /api/search's own query, keeping only what's valid."""
    q: list[tuple[str, str]] = []
    if words := clean(out.get("words"))[:100]:
        q.append(("q", words))
    start, end = _day(out.get("start")), _day(out.get("end"))
    if start and end and start > end:
        start, end = end, start
    q += [(k, v) for k, v in (("start", start), ("end", end)) if v]
    for k in ("min", "max"):
        v = out.get(k)
        if isinstance(v, (int, float)) and v > 0:
            q.append((k, f"{v:,.2f}"))
    if out.get("flow") in ("in", "out"):
        q.append(("flow", out["flow"]))
    q += [(f, "1") for f in FLAGS if f in (out.get("only") or [])]
    q += [("account", accounts[i - 1]["account_id"]) for i in dict.fromkeys(out.get("accounts") or []) if 1 <= i <= len(accounts)]
    q += [("category", str(categories[i - 1]["id"])) for i in dict.fromkeys(out.get("categories") or []) if 1 <= i <= len(categories)]
    if out.get("sort") in SORTS and out["sort"] != "date":
        q.append(("sort", out["sort"]))
    return q


async def ask(claude: Claude, question: str, today: date, categories: list[dict], accounts: list[dict],
              notes: dict[str, str]) -> dict | None:
    lines = [f"Today: {today.strftime('%A')}, {today.isoformat()}", "", "Categories:"]
    lines += [f"{i}. {c['name']}" for i, c in enumerate(categories, 1)]
    lines += ["", "Accounts:"] + [f"{i}. {a['label']}" for i, a in enumerate(accounts, 1)]
    if notes:
        lines += ["", "Their notes about months:"] + [f"- {m}: {text}" for m, text in sorted(notes.items())]
    lines += ["", f"Question: {question}"]
    out = await claude.ask("search", SYSTEM, "\n".join(lines), SCHEMA, effort="low", max_tokens=4000, timeout=13.0)
    if out is None:
        return None
    q = filters(out, categories, accounts) if out.get("found") else []
    found = bool([k for k, _ in q if k != "sort"])
    return {"found": found, "say": clean(out.get("say"))[:200], "query": [{"name": k, "value": v} for k, v in q]}
