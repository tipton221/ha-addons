"""Charges marked "expecting a refund".

A charge can be marked with a date the refund should arrive by. Each sync looks for it: money in on
the same account, dated on or after the charge, no larger than the charge, from a merchant sharing
a word with it, and not already counted as another charge's refund. If the date passes without one,
the charge goes back to the inbox once, saying why. A refund can also be marked received by hand.
"""

from __future__ import annotations

from datetime import date

from .bills import normalize
from .db import Database

DEFAULT_DAYS = 14


def _words(r) -> set[str]:
    return {w for w in normalize(r["merchant"] or r["name"] or "").split() if len(w) > 2}


def check_refunds(db: Database, today: date) -> dict:
    """Match refunds that came and send overdue charges back to the inbox. Returns counts."""
    found = late = 0
    with db.connect() as conn:
        waiting = conn.execute("SELECT * FROM transactions WHERE source='plaid' AND refund_due IS NOT NULL "
                               "AND refund_id IS NULL AND amount > 0 ORDER BY date").fetchall()
        used = {r["refund_id"] for r in conn.execute("SELECT refund_id FROM transactions WHERE refund_id IS NOT NULL")}
        for t in waiting:
            words = _words(t)
            refund = next((r for r in conn.execute(
                "SELECT * FROM transactions WHERE source='plaid' AND account_id=? AND amount < 0 AND date >= ? "
                "AND -amount <= ? + 0.005 ORDER BY pending, date", (t["account_id"], t["date"], t["amount"]))
                if r["id"] not in used and words & _words(r)), None)
            if refund:
                conn.execute("UPDATE transactions SET refund_id=? WHERE source='plaid' AND id=?", (refund["id"], t["id"]))
                used.add(refund["id"])
                found += 1
            elif t["refund_due"] < today.isoformat() and not t["refund_late"]:
                conn.execute("UPDATE transactions SET reviewed=0, refund_late=1 WHERE source='plaid' AND id=?", (t["id"],))
                late += 1
    return {"found": found, "late": late}


def refund_line(t: dict, money, shortdate) -> str | None:
    """What a charge's row says about its refund, if one is expected."""
    if not t.get("refund_due"):
        return None
    if t.get("refund_id"):
        return "Refund received"
    if t.get("refund_late"):
        return f"Refund not received by {shortdate(t['refund_due'])}"
    return f"Refund expected by {shortdate(t['refund_due'])}"
