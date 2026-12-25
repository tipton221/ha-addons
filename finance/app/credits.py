"""Card credits: statement credits a card gives each period (a monthly streaming credit, a
quarterly store credit), how much of each is used this period, and reminders before one lapses.

Each money in counts toward at most one credit. The strongest reason wins: assigned to it in the
transaction editor; tagged to the credit's income bill; on the credit's card with a merchant it
took over from a deleted income bill and a matching amount; or on the credit's card with every
word of the credit's match text and no more than the credit's amount (plus room for tax). A credit
counts for the period of the purchase it pays back, when that purchase can be found on the card.
Otherwise one dated in the first few days of a period counts for the period before, when that one
still had room, as credits often post a few days after the purchase. A credit marked used by hand counts in full
for that period; an amount used so far entered by hand (for a credit that never shows on the
card) counts as that much, in place of what posted.

One that comes on its own pays back a charge on the same card. Until the credit itself posts, a
charge for about its amount with the credit's words (without "credit") says it's on the way.

A credit whose amount or date varies (store offers that come back as statement credits) has
nothing to use up: it shows what came in this period (this month when the date varies) and this
year, never sends reminders, and matches money in without an amount limit when the amount varies.
"""

from __future__ import annotations

import calendar
from collections import defaultdict
from datetime import date, timedelta

from .bills import add_months, amount_matches, has_key, normalize
from .db import Database

PERIODS = ("month", "quarter", "half", "year")
PERIOD_MONTHS = {"month": 1, "quarter": 3, "half": 6, "year": 12}
LATE_POST_DAYS = 3     # a credit dated this early in a period may be for the one before
PAID_BACK_DAYS = 45    # the purchase a credit pays back was at most this long before it
REMIND_DAYS = 5        # remind this many days before a period ends
REMIND_LEAST = 5.0     # and only about this much or more (or a tenth of the credit, or all of a small one)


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


WORDS_SLACK = 0.15     # a credit found by its words may be up to 15% (or $1) over its amount, for tax


def _strength(c: dict, t: dict) -> int:
    """How surely money in t is credit c: 4 assigned by hand, 3 its income bill, 2 a merchant and
    amount taken over from a deleted bill, 1 its words, 0 not this credit."""
    if t["credit_id"] is not None:
        return 4 if t["credit_id"] == c["id"] else 0
    if c["account_id"] and t["account_id"] != c["account_id"]:
        return 0
    if c["bill_id"] and t.get("bill_id_resolved") == c["bill_id"]:
        return 3
    got = -t["amount"]
    keys = tuple(k for k in (c.get("keys") or "").split("\n") if k)
    if keys and has_key({"keys": keys}, normalize(t["merchant"] or t["name"] or "")) and (c.get("amount_varies") or amount_matches(
            {"amount": c.get("key_amount") or c["amount"]}, got)):
        return 2
    words = normalize(c["match"] or "").split()
    have = set(normalize(f"{t['merchant'] or ''} {t['name'] or ''}").split())
    top = max(c["amount"], c.get("december_amount") or 0)
    if words and set(words) <= have and (c.get("amount_varies") or got <= max(top + 1, top * (1 + WORDS_SLACK))):
        return 1
    return 0


def assign(credits: list[dict], money_in: list[dict]) -> dict[str, int]:
    """Transaction id to the one credit it counts toward (credits in their display order break ties)."""
    out = {}
    for t in money_in:
        best = max(((_strength(c, t), -i, c["id"]) for i, c in enumerate(credits)), default=(0, 0, 0))
        if best[0]:
            out[t["id"]] = best[2]
    return out


def _charge(c: dict, charges: list[dict], start: date, end: date) -> dict | None:
    """The latest charge this period that an automatic credit pays back: the credit's own words
    without "credit", on its card, for its amount or a little more (tax)."""
    words = set(normalize(c["match"] or "").split()) - {"credit", "credits"}
    amount = amount_for(c, start)
    if not c.get("auto") or not words or amount <= 0:
        return None
    for t in reversed(charges):
        if (start.isoformat() <= t["date"] <= end.isoformat() and (not c["account_id"] or t["account_id"] == c["account_id"])
                and amount * 0.98 <= t["amount"] <= max(amount + 1, amount * (1 + WORDS_SLACK))
                and words <= set(normalize(f"{t['merchant'] or ''} {t['name'] or ''}").split())):
            return t
    return None


def _paid_back(c: dict, t: dict, charges: list[dict], taken: set[int]) -> dict | None:
    """The purchase that money in t pays back: the latest one on its card with the credit's own words
    (without "credit") and at least its amount, that no earlier credit paid back."""
    words = set(normalize(c["match"] or "").split()) - {"credit", "credits"}
    if not words:
        return None
    since = (date.fromisoformat(t["date"]) - timedelta(days=PAID_BACK_DAYS)).isoformat()
    for i in range(len(charges) - 1, -1, -1):
        x = charges[i]
        if (since <= x["bought"] <= t["date"] and x["account_id"] == t["account_id"] and i not in taken
                and x["amount"] >= -t["amount"] * 0.98
                and words <= set(normalize(f"{x['merchant'] or ''} {x['name'] or ''}").split())):
            taken.add(i)
            return x
    return None


def next_time(c: dict, bills: list[dict], today: date) -> dict | None:
    """When a credit that comes on its own runs next: {"date", "about"}. From the subscription it pays
    back, when that is one of the recurring bills (the credit's words without "credit", on its card, for
    at least its amount). Otherwise from the days the credit itself has posted, which is only about: a
    date already past means this period's is late."""
    if not c.get("auto") or c.get("varies"):
        return None
    words = set(normalize(c["match"] or c["name"] or "").split()) - {"credit", "credits"}
    mine = [b for b in bills if words and b.get("kind") != "income" and b["active"] and not b["stale"] and not b.get("archived_on")
            and (not c["account_id"] or b.get("account_id") in (None, c["account_id"]))
            and (b["amount"] or 0) >= c["amount"] * 0.98
            and any(words <= set(normalize(k).split()) for k in (b["name"], *(b.get("keys") or ())))]
    if mine:
        bill = min(mine, key=lambda b: (b["amount"], b["next_due"]))
        return {"date": bill["next_due"], "about": False}
    posted = c.get("posted") or []
    if not posted:
        return None
    last = posted[-1]
    days = [d.day for d in posted[-3:]]
    day = sorted(days)[len(days) // 2] if max(days) - min(days) <= 5 else last.day
    step = PERIOD_MONTHS.get(c["period"], 1)
    due = add_months(last, step, day)
    while due < c["start"]:
        due = add_months(due, step, day)
    return {"date": due, "about": True}


def _load(db: Database, today: date, resolved_bills: dict[str, int] | None):
    with db.connect() as conn:
        credits = [dict(r) for r in conn.execute("SELECT * FROM credits ORDER BY sort, name COLLATE NOCASE")]
        if not credits:
            return [], []
        since = (today - timedelta(days=400)).isoformat()
        money_in = [dict(r) for r in conn.execute(
            "SELECT id, account_id, date, name, merchant, amount, credit_id, pending FROM transactions "
            "WHERE source='plaid' AND amount < 0 AND date >= ? ORDER BY date", (since,))]
    for t in money_in:
        t["bill_id_resolved"] = (resolved_bills or {}).get(t["id"])
    return credits, money_in


def badges(db: Database, today: date, resolved_bills: dict[str, int] | None = None) -> tuple[dict[str, str], dict[int, str]]:
    """Credit names by transaction id (the last 400 days), and every credit's name by id (for money
    in assigned by hand longer ago)."""
    credits, money_in = _load(db, today, resolved_bills)
    names = {c["id"]: c["name"] for c in credits}
    return {tid: names[cid] for tid, cid in assign(credits, money_in).items()}, names


def status(db: Database, today: date, resolved_bills: dict[str, int] | None = None) -> list[dict]:
    """Every credit with this period's amount, used, left, end date, and days left. resolved_bills
    maps transaction ids to their bill tag (for credits tied to an income bill)."""
    credits, money_in = _load(db, today, resolved_bills)
    if not credits:
        return []
    with db.connect() as conn:
        charges = [dict(r) for r in conn.execute(
            "SELECT account_id, date, COALESCE(authorized_date, date) AS bought, name, merchant, amount, pending FROM transactions "
            "WHERE source='plaid' AND amount > 0 AND date >= ? ORDER BY date",
            ((today - timedelta(days=400 + PAID_BACK_DAYS)).isoformat(),))]
        marks = {(r["credit_id"], r["period_start"]): r["used"] for r in conn.execute("SELECT * FROM credit_marks")}
    owner = assign(credits, money_in)
    out = []
    for c in credits:
        if c.get("amount_varies") or c.get("date_varies"):
            out.append(_varies(c, today, [t for t in money_in if owner.get(t["id"]) == c["id"]]))
            continue
        start, end = bounds(c["period"], today)
        used: dict[date, float] = defaultdict(float)
        hits = []
        taken: set[int] = set()
        for t in money_in:
            if owner.get(t["id"]) != c["id"]:
                continue
            d = date.fromisoformat(t["date"])
            p, _ = bounds(c["period"], d)
            bought = _paid_back(c, t, charges, taken)
            earlier, _ = bounds(c["period"], date.fromisoformat(bought["bought"]) if bought else d - timedelta(days=LATE_POST_DAYS))
            if earlier != p and used.get(earlier, 0) + 0.005 < amount_for(c, earlier):
                p = earlier  # posted in the next period, for a purchase in this one
            used[p] += -t["amount"]
            if p == start:
                hits.append(t)
        amount = amount_for(c, start)
        key = (c["id"], start.isoformat())
        entered = marks.get(key)  # an amount used so far, entered by hand
        marked = key in marks and (entered is None or entered + 0.005 >= amount)
        got = amount if marked else round(min(used[start] if entered is None else entered, amount), 2)
        out.append({**c, "varies": False, "start": start, "end": end, "this_amount": amount, "used": got,
                    "left": round(max(0.0, amount - got), 2), "marked": marked,
                    "days_left": (end - today).days, "hits": hits,
                    "posted": [date.fromisoformat(t["date"]) for t in money_in if owner.get(t["id"]) == c["id"]],
                    "charge": _charge(c, charges, start, end) if got + 0.005 < amount else None})
    return out


def _varies(c: dict, today: date, mine: list[dict]) -> dict:
    """A credit with nothing to use up: what came in this period (this month when the date varies)
    and this year."""
    start, end = bounds("month" if c.get("date_varies") else c["period"], today)
    year = date(today.year, 1, 1).isoformat()
    hits = [t for t in mine if start.isoformat() <= t["date"] <= end.isoformat()]
    return {**c, "varies": True, "start": start, "end": end, "this_amount": 0.0, "marked": False,
            "used": round(sum(-t["amount"] for t in hits), 2), "left": 0.0, "days_left": (end - today).days,
            "year_total": round(sum(-t["amount"] for t in mine if t["date"] >= year), 2), "hits": hits}


def soon(items: list[dict]) -> list[dict]:
    """Shown credits with money left that end within the reminder window. Not ones that come on their
    own, as there's nothing to do about those, and not for a dollar or two."""
    def worth_it(c: dict) -> bool:
        return c["left"] > 0 and c["left"] + 0.005 >= min(c["this_amount"], max(REMIND_LEAST, 0.1 * c["this_amount"]))
    return [c for c in items if not c["hidden"] and not c.get("varies") and not c.get("auto") and worth_it(c)
            and c["days_left"] < REMIND_DAYS + 1]


def takeover_target(credits: list[dict], bill: dict, rows: list[dict]) -> dict | None:
    """The credit an income bill being deleted stands for: the one tied to it, else the one its
    money in already counts toward, else the only credit on the same card sharing a word of its
    name. None when that isn't exactly one credit."""
    tied = [c for c in credits if c["bill_id"] == bill["id"]]
    if len(tied) == 1:
        return tied[0]
    owner = assign(credits, [{**t, "bill_id_resolved": None} for t in rows])
    landed = {owner[t["id"]] for t in rows if t["id"] in owner}
    if len(landed) == 1:
        return next(c for c in credits if c["id"] in landed)
    cards = {t["account_id"] for t in rows} | ({bill["account_id"]} if bill.get("account_id") else set())
    words = set(normalize(bill["name"]).split()) - {"credit", "credits", "card", "monthly"}
    near = [c for c in credits if (not c["account_id"] or c["account_id"] in cards)
            and words & set(normalize(c["name"]).split())]
    return near[0] if len(near) == 1 else None
