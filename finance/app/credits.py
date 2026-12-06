"""Card credits: statement credits a card gives each period (a monthly streaming credit, a
quarterly store credit), how much of each is used this period, and reminders before one lapses.

Money in counts toward a credit when it's assigned to it in the transaction editor, or (unless
assigned elsewhere) when it's on the credit's card and either tagged to the credit's income bill
or its description contains every word of the credit's match text. Credits often post a few days
after the purchase, so one dated in the first few days of a period counts for the period before
when that one still had room. A credit marked used by hand counts in full for that period.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, timedelta

from .bills import normalize
from .db import Database

PERIODS = ("month", "quarter", "half", "year")
PERIOD_MONTHS = {"month": 1, "quarter": 3, "half": 6, "year": 12}
LATE_POST_DAYS = 3     # a credit dated this early in a period may be for the one before
REMIND_DAYS = 5        # remind this many days before a period ends


def bounds(period: str, d: date) -> tuple[date, date]:
    """The first and last day of the period containing d."""
    n = PERIOD_MONTHS.get(period, 1)
    first_month = (d.month - 1) // n * n + 1
    start = date(d.year, first_month, 1)
    last_month = first_month + n - 1
    end = date(d.year, last_month, calendar.monthrange(d.year, last_month)[1])
    return start, end


def amount_for(c: dict, start: date) -> float:
    if c.get("december_amount") is not None and c["period"] == "month" and start.month == 12:
        return c["december_amount"]
    return c["amount"]


def _counts(c: dict, t: dict) -> bool:
    if t["credit_id"] is not None:
        return t["credit_id"] == c["id"]
    if c["account_id"] and t["account_id"] != c["account_id"]:
        return False
    if c["bill_id"] and t.get("bill_id_resolved") == c["bill_id"]:
        return True
    words = normalize(c["match"] or "").split()
    have = set(normalize(f"{t['merchant'] or ''} {t['name'] or ''}").split())
    return bool(words) and set(words) <= have


def status(db: Database, today: date, resolved_bills: dict[str, int] | None = None) -> list[dict]:
    """Every credit with this period's amount, used, left, end date, and days left. resolved_bills
    maps transaction ids to their bill tag (for credits tied to an income bill)."""
    with db.connect() as conn:
        credits = [dict(r) for r in conn.execute("SELECT * FROM credits ORDER BY sort, name COLLATE NOCASE")]
        if not credits:
            return []
        since = (today - timedelta(days=400)).isoformat()
        money_in = [dict(r) for r in conn.execute(
            "SELECT id, account_id, date, name, merchant, amount, credit_id, pending FROM transactions "
            "WHERE source='plaid' AND amount < 0 AND date >= ? ORDER BY date", (since,))]
        marks = {(r["credit_id"], r["period_start"]) for r in conn.execute("SELECT * FROM credit_marks")}
    for t in money_in:
        t["bill_id_resolved"] = (resolved_bills or {}).get(t["id"])
    out = []
    for c in credits:
        start, end = bounds(c["period"], today)
        used: dict[date, float] = defaultdict(float)
        hits = []
        for t in money_in:
            if not _counts(c, t):
                continue
            d = date.fromisoformat(t["date"])
            p, _ = bounds(c["period"], d)
            earlier, _ = bounds(c["period"], d - timedelta(days=LATE_POST_DAYS))
            if earlier != p and used.get(earlier, 0) + 0.005 < amount_for(c, earlier):
                p = earlier  # posted a few days into the next period, for a purchase in this one
            used[p] += -t["amount"]
            if p == start:
                hits.append(t)
        amount = amount_for(c, start)
        marked = (c["id"], start.isoformat()) in marks
        got = amount if marked else round(min(used[start], amount), 2)
        out.append({**c, "start": start, "end": end, "this_amount": amount, "used": got,
                    "left": round(max(0.0, amount - got), 2), "marked": marked,
                    "days_left": (end - today).days, "hits": hits})
    return out


def soon(items: list[dict]) -> list[dict]:
    """Shown credits with money left that end within the reminder window."""
    return [c for c in items if not c["hidden"] and c["left"] > 0 and c["days_left"] < REMIND_DAYS + 1]
