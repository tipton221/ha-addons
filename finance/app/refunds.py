"""Charges marked "expecting a refund".

A charge can be marked with a date the refund should arrive by. Each sync looks for it: money in on
the same account, dated on or after the charge, no larger than the charge, from a merchant sharing
a word with it, and not already counted as another charge's refund. It has to give back about all of
the charge, in one refund or in several. If the date passes without that, the charge goes back to the
inbox once, saying why. A refund can also be marked received by hand.
"""

from __future__ import annotations

from datetime import date

from .bills import normalize
from .db import Database

DEFAULT_DAYS = 14
ENOUGH = 0.9  # of the charge: a shop may keep the shipping, but one small item isn't the refund


def _words(r) -> set[str]:
    return {w for w in normalize(r["merchant"] or r["name"] or "").split() if len(w) > 2}


def check_refunds(db: Database, today: date) -> dict:
    """Match refunds that came and send overdue charges back to the inbox. Returns counts."""
    late = 0
    with db.connect() as conn:
        waiting = conn.execute("SELECT * FROM transactions WHERE source='plaid' AND refund_due IS NOT NULL "
                               "AND refund_id IS NULL AND amount > 0 ORDER BY date").fetchall()
        used = {i for r in conn.execute("SELECT refund_id FROM transactions WHERE refund_id IS NOT NULL")
                for i in r["refund_id"].split()}  # several are kept with a space between them

        def left(t) -> list:
            """The refunds that could be this charge's, the oldest first, pending ones last."""
            words = _words(t)
            return [r for r in conn.execute(
                "SELECT * FROM transactions WHERE source='plaid' AND account_id=? AND amount < 0 AND date >= ? "
                "AND -amount <= ? + 0.005 ORDER BY pending, date", (t["account_id"], t["date"], t["amount"]))
                if r["id"] not in used and words & _words(r)]

        def close(t, refunds: list) -> None:
            conn.execute("UPDATE transactions SET refund_id=? WHERE source='plaid' AND id=?",
                         (" ".join(r["id"] for r in refunds), t["id"]))
            used.update(r["id"] for r in refunds)
            closed.add(t["id"])

        closed: set[str] = set()
        # One refund for about the whole charge first, the closest amounts before the rest, so it isn't
        # counted as part of a larger one's.
        pairs = sorted(((round(t["amount"] + r["amount"], 2), n, i) for n, t in enumerate(waiting)
                        for i, r in enumerate(left(t)) if -r["amount"] >= ENOUGH * t["amount"] - 0.005))
        options = {n: left(waiting[n]) for _, n, _ in pairs}
        for _, n, i in pairs:
            if waiting[n]["id"] not in closed and options[n][i]["id"] not in used:
                close(waiting[n], [options[n][i]])
        for t in waiting:
            if t["id"] in closed:
                continue
            some, total = [], 0.0
            for r in left(t):
                if total - r["amount"] <= t["amount"] + 0.005:
                    some.append(r)
                    total -= r["amount"]
            if some and total >= ENOUGH * t["amount"] - 0.005:
                close(t, some)
            elif t["refund_due"] < today.isoformat() and not t["refund_late"]:
                conn.execute("UPDATE transactions SET reviewed=0, refund_late=1 WHERE source='plaid' AND id=?", (t["id"],))
                late += 1
    return {"found": len(closed), "late": late}


def refund_line(t: dict, money, shortdate) -> str | None:
    """What a charge's row says about its refund, if one is expected."""
    if not t.get("refund_due"):
        return None
    if t.get("refund_id"):
        return "Refund received"
    if t.get("refund_late"):
        return f"Refund not received by {shortdate(t['refund_due'])}"
    return f"Refund expected by {shortdate(t['refund_due'])}"
