"""Recurring bills: detection from Plaid history, next due dates, and coverage.

Coverage answers one question: after paying every card balance and every bill
due before the next paycheck, is there still cash left?
"""

from __future__ import annotations

import bisect
import calendar
import functools
import re
import statistics
from dataclasses import dataclass
from datetime import date, timedelta

from .db import Database

AMOUNT_TOLERANCE = 0.35  # finding a bill's last charge: within 35% of the expected amount
# Tagging a transaction with a bill is stricter: the amount must be close (unless the bill varies)
# and the date must fall near one of the bill's scheduled dates, so a $9 Amazon order on the
# 23rd is not "Prime Video".
TAG_TOLERANCE = 0.10     # within 10% ...
TAG_MIN_DIFF = 1.00      # ... or $1, whichever is more
TAG_DATE_WINDOW = {"biweekly": 3}  # days either side of a scheduled date
TAG_DATE_WINDOW_DEFAULT = 6
MIN_BILL = 5.00         # ignore tiny recurring charges
STALE_GRACE_DAYS = 10  # a bill this late with no charge has probably ended
LATE_DAYS = 7          # until then, one that hasn't been charged is still expected this long after its date

CADENCE_MONTHS = {"monthly": 1, "quarterly": 3, "semiannual": 6, "yearly": 12}
CADENCES = ("monthly", "biweekly", "quarterly", "semiannual", "yearly")  # biweekly is for paychecks
PER_MONTH = {"monthly": 1, "biweekly": 26 / 12, "quarterly": 1 / 3, "semiannual": 1 / 6, "yearly": 1 / 12}
# Any other schedule is stored as "months:N" or "years:N" (for example "years:2" for a license renewal),
# or "semimonthly:10,25" for a paycheck twice a month, with its two days.
NAMED = {1: "monthly", 3: "quarterly", 6: "semiannual", 12: "yearly"}
WINDOW_GRACE_DAYS = 30   # a bill paid in a window still counts as paid this long after its due date
EARLY_DAYS = 10          # a charge this far ahead of a date in the next month can still be for it


def pay_days(cadence: str | None) -> list[int] | None:
    """The two days of a twice-a-month schedule, or None for any other."""
    kind, _, days = (cadence or "").partition(":")
    if kind != "semimonthly":
        return None
    return sorted(int(d) for d in days.split(",") if d.isdigit()) or [10, 25]


def step_months(cadence: str | None) -> int:
    """Months between occurrences (every 2 weeks and twice a month are handled separately)."""
    c = cadence or "monthly"
    if c in CADENCE_MONTHS:
        return CADENCE_MONTHS[c]
    unit, _, n = c.partition(":")
    try:
        n = max(1, int(n))
    except ValueError:
        return 1
    return n * 12 if unit == "years" else n


def make_cadence(kind: str, every, days: list[int] | None = None) -> str:
    """The stored schedule for a choice in the form: a named one, every N months or years, or twice a
    month on two days."""
    if kind in CADENCES:
        return kind
    if kind == "semimonthly":
        return "semimonthly:" + ",".join(str(d) for d in days or [10, 25])
    try:
        n = max(1, min(int(every), 600))
    except (TypeError, ValueError):
        return "monthly"
    months = n * 12 if kind == "years" else n if kind == "months" else 1
    if months in NAMED:
        return NAMED[months]
    return f"years:{months // 12}" if months % 12 == 0 else f"months:{months}"


def cadence_text(cadence: str | None) -> str:
    labels = {"monthly": "Monthly", "biweekly": "Every 2 weeks", "quarterly": "Every 3 months",
              "semiannual": "Every 6 months", "yearly": "Yearly"}
    if cadence in labels:
        return labels[cadence]
    if pay_days(cadence):
        return "Twice a month"
    m = step_months(cadence)
    return f"Every {m // 12} years" if m % 12 == 0 else f"Every {m} months"


class CadenceLabels(dict):
    """For templates: cadence_label[b.cadence] reads any schedule."""

    def __missing__(self, key):
        return cadence_text(key)


def advance(d: date, cadence: str, day: int | None = None) -> date:
    """The next occurrence after d."""
    if cadence == "biweekly":
        return d + timedelta(days=14)
    if days := pay_days(cadence):
        return next_payday({"days": days}, d)
    return add_months(d, step_months(cadence), day)


def cycle(cadence: str) -> tuple[float, int]:
    """Days between charges, and how far off a repeat may be."""
    months = step_months(cadence)
    return PERIOD_DAYS.get("semimonthly" if pay_days(cadence) else cadence) or (30.44 * months, max(5, round(1.3 * months + 1)))


def nearest_date(anchor: date, cadence: str, d: date, day: int | None = None, ahead: float = 1000) -> date:
    """Of the dates a schedule through anchor falls on, the one nearest d (the earlier of two as near).
    ahead leaves out dates more than that many days after d."""
    if pay_days(cadence):
        dates = [advance(d - timedelta(days=35), cadence)]
        while dates[-1] < d:
            dates.append(advance(dates[-1], cadence))
    elif cadence == "biweekly":
        before = d - timedelta(days=(d - anchor).days % 14)
        dates = [before, before + timedelta(days=14)]
    else:
        step = step_months(cadence)
        k = round(((d.year - anchor.year) * 12 + d.month - anchor.month) / step)
        dates = [add_months(anchor, (k + j) * step, day or anchor.day) for j in (-1, 0, 1)]
    return min((x for x in dates if (x - d).days <= ahead), key=lambda x: abs((x - d).days))


def paid_date(cadence: str, day: int | None, d: date) -> date:
    """Which due date a charge on d was for: the nearest, so a bill due on the 31st that posts on January 1
    is December's. One in the next month counts only from EARLY_DAYS ahead, so an extra payment doesn't use
    it up. Without a day of the month (or every 2 weeks) the schedule follows the charges: the day itself."""
    if pay_days(cadence):
        return nearest_date(d, cadence, d)
    if not day or cadence == "biweekly":
        return d
    before, same, after = (add_months(d, m, day) for m in (-1, 0, 1))
    off, ahead = abs((same - d).days), (after - d).days
    if ahead <= EARLY_DAYS and ahead < off:
        return after
    return before if (d - before).days <= off else same

# Plaid categories that recur but are not bills: card payments, transfers, income.
SKIP_PRIMARY = {"TRANSFER_IN", "TRANSFER_OUT", "INCOME", "BANK_FEES"}
SKIP_DETAIL = {"LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"}
# Merchants that recur but are everyday spending, not bills.
SKIP_PRIMARY_SPENDING = {"FOOD_AND_DRINK", "TRANSPORTATION", "GENERAL_MERCHANDISE", "TRAVEL"}


_WORDS = re.compile(r"[a-z]+")


@functools.lru_cache(maxsize=50000)
def normalize(name: str) -> str:
    """Merchant key: lowercase words without digits or punctuation. When that leaves nothing (a shop called
    "24", or only "Autopay"), the name as it is, so two of those aren't taken for the same one."""
    return letters_only(name) or " ".join((name or "").lower().split())[:60]


def letters_only(name: str) -> str:
    words = _WORDS.findall((name or "").lower())
    return " ".join(w for w in words if w not in {"inc", "llc", "com", "www", "the", "payment", "autopay"})[:60]


def add_months(d: date, months: int, day: int | None = None) -> date:
    m = d.month - 1 + months
    y, m = d.year + m // 12, m % 12 + 1
    last = calendar.monthrange(y, m)[1]
    return date(y, m, min(day or d.day, last))


@dataclass
class Candidate:
    name: str
    match: str
    amount: float
    cadence: str
    last_seen: date
    count: int
    varies: bool = False

VARIES_SPREAD = 0.08    # recent charges more than 8% apart: treat the amount as varying
VARIES_SAMPLES = 6      # average the last six charges for a varying bill


def _cadence(dates: list[date]) -> str | None:
    if len(dates) < 2:
        return None
    gaps = [(b - a).days for a, b in zip(dates, dates[1:])]
    g = statistics.median(gaps)
    for cadence, lo, hi in (("monthly", 26, 35), ("quarterly", 85, 97), ("semiannual", 170, 195),
                            ("yearly", 350, 380)):
        if lo <= g <= hi:
            need = 3 if cadence == "monthly" else 2
            return cadence if len(dates) >= need else None
    return None


def detect(db: Database, today: date | None = None) -> list[Candidate]:
    """Find recurring outflows in Plaid history that are still active."""
    today = today or date.today()
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT date, name, merchant, amount, category, category_detail FROM transactions "
            "WHERE source='plaid' AND pending=0 AND amount > 0 AND no_average IS NOT 1 ORDER BY date")]
    groups: dict[str, list[dict]] = {}
    for t in rows:
        if t["category"] in SKIP_PRIMARY or t["category"] in SKIP_PRIMARY_SPENDING or t["category_detail"] in SKIP_DETAIL:
            continue
        key = normalize(t["merchant"] or t["name"])
        if key:
            groups.setdefault(key, []).append(t)
    out = []
    for key, txns in groups.items():
        # One charge per month at most, so refunds and extra purchases do not hide the pattern.
        by_period: dict[str, dict] = {}
        for t in txns:
            by_period[t["date"][:7]] = t
        series = sorted(by_period.values(), key=lambda t: t["date"])
        dates = [date.fromisoformat(t["date"]) for t in series]
        cadence = _cadence(dates)
        if not cadence:
            continue
        last = dates[-1]
        # Still active: seen within 1.5 cycles.
        if (today - last).days > CADENCE_MONTHS[cadence] * 31 * 1.5:
            continue
        recent = [t["amount"] for t in series[-3:]]
        if statistics.median(recent) < MIN_BILL:
            continue
        name = series[-1]["merchant"] or series[-1]["name"]
        varies = (max(recent) - min(recent)) > VARIES_SPREAD * max(recent)
        amount = statistics.mean([t["amount"] for t in series[-VARIES_SAMPLES:]]) if varies else statistics.median(recent)
        out.append(Candidate(name=name, match=key, amount=round(amount, 2),
                             cadence=cadence, last_seen=last, count=len(series), varies=varies))
    return sorted(out, key=lambda c: (-c.amount))


def new_candidates(db: Database, candidates: list[Candidate]) -> list[Candidate]:
    """Candidates that are neither on the bill list nor dismissed before."""
    with db.connect() as conn:
        known = {r["match"] for r in conn.execute("SELECT match FROM bills")}
        known |= {r["match"] for r in conn.execute("SELECT match FROM bills_dismissed")}
    return [c for c in candidates if c.match not in known]


def save_detected(db: Database, candidates: list[Candidate]) -> int:
    """Add detected bills that are not already on the list (by match key). Returns how many were added."""
    added = 0
    with db.connect() as conn:
        existing = {r["match"] for r in conn.execute("SELECT match FROM bills")}
        dismissed = {r["match"] for r in conn.execute("SELECT match FROM bills_dismissed")}
        for c in candidates:
            if c.match in existing or c.match in dismissed:
                continue
            conn.execute(
                "INSERT INTO bills (name, match, amount, cadence, due_day, source, varies) "
                "VALUES (?, ?, ?, ?, ?, 'detected', ?)",
                (c.name, c.match, c.amount, c.cadence, c.last_seen.day, 1 if c.varies else 0))
            added += 1
    return added


_status_cache: dict = {}


def bill_status(db: Database, today: date | None = None) -> list[dict]:
    """Each bill with its last matching charge and next due date. Reused until transactions,
    bills, or merchant rules change (the database revision) or the day changes."""
    today = today or date.today()
    key = (str(db.path), db.revision(), today)
    found = _status_cache.get(key)
    if found is None:
        found = _bill_status(db, today)
        _status_cache.clear()  # held in found too: another thread may clear it meanwhile
        _status_cache[key] = found
    return [dict(b) for b in found]


def _bill_status(db: Database, today: date) -> list[dict]:
    with db.connect() as conn:
        bills = [dict(r) for r in conn.execute("SELECT * FROM bills ORDER BY name COLLATE NOCASE")]
        rows = [dict(r) for r in conn.execute(
            "SELECT id, merchant, name, date, amount, account_id, bill_id, no_average FROM transactions "
            "WHERE source='plaid' AND amount != 0 ORDER BY date DESC")]
    learned: dict[int, set[str]] = {}
    by_key: dict[str, list[int]] = {}   # merchant key -> its rows' positions
    by_bill: dict[int, list[int]] = {}  # rows set to a bill by hand
    for i, r in enumerate(rows):
        r["key"] = normalize(r["merchant"] or r["name"])  # once per row, not once per bill
        by_key.setdefault(r["key"], []).append(i)
        if r["bill_id"]:
            by_bill.setdefault(r["bill_id"], []).append(i)
            if r["key"]:
                learned.setdefault(r["bill_id"], set()).add(r["key"])
    merchants: dict[int, list[str]] = {}  # each bill's merchant keys
    for b in bills:
        # What a charge's bank merchant must contain: the bill's match text, plus the merchant of every
        # transaction you set to this bill yourself (so its other charges get the tag too).
        b["keys"] = tuple(sorted({b["match"]} - {""} | learned.get(b["id"], set())))
        merchants[b["id"]] = [k for k in by_key if b["keys"] and has_key(b, k)]
    owners = _owners(bills, rows, merchants, by_bill)
    for b in bills:
        b["owners"] = owners  # shared, for the tags (resolve)
        income = b.get("kind") == "income"
        # The bill's own rows, newest first: its merchants', plus the ones set to it by hand.
        mine = sorted({i for k in merchants[b["id"]] for i in by_key[k]}
                      | (set(by_bill.get(b["id"], ())) if b["keys"] else set()))
        # (merchant key, date, amount as a positive number, account, left out of averages, set by hand). Income bills
        # look at money in. A transaction marked "not a bill" or set to another bill is skipped, and so is one
        # that fits another bill better; one set to this bill always counts.
        charges = [(b["keys"][0] if r["bill_id"] == b["id"] else r["key"],
                    r["date"], abs(r["amount"]), r["account_id"], bool(r["no_average"]),
                    r["bill_id"] == b["id"]) for r in (rows[i] for i in mine)
                   if (r["amount"] < 0) == income and (r["bill_id"] is None or r["bill_id"] == b["id"])
                   and (not b["active"] or owners.get(r["id"], b["id"]) == b["id"])]
        if b.get("varies"):
            # Varying bills (utilities): any charge from the merchant counts, and the expected
            # amount is the average of the most recent ones.
            # (leaving out ones marked "leave out of averages", such as a one-time bonus).
            hits = [c for c in charges if not c[4]][:VARIES_SAMPLES]
            if hits:
                b["amount"] = round(statistics.mean(h[2] for h in hits), 2)
            b["samples"] = len(hits)
            if b.get("is_payday"):  # a small refund from the employer isn't the paycheck, so it moves no payday
                charges = [c for c in charges if c[5] or c[2] >= PAYCHECK_PART * b["amount"]]
            hit = _latest(charges, b["cadence"])
        else:
            # Same merchant and a similar amount, so one Amazon Prime bill does not match every Amazon order.
            # A close amount (or a charge assigned to this bill) wins over a merely similar one.
            near = [c for c in charges
                    if abs(c[2] - b["amount"]) <= AMOUNT_TOLERANCE * max(b["amount"], c[2])]
            hit = next((c for c in charges if c[5] or amount_matches(b, c[2])), near[0] if near else None)
        # A newer one at a new price is its last charge too, or the bill would look ended once the price goes up.
        new = _new_price(b, charges)
        if new and new[1] > hit[1]:
            hit = new
        # Every payment that counts for the bill (for a bill paid any time in a window).
        paid_days = sorted({date.fromisoformat(c[1]) for c in charges if (
            b.get("varies") or amount_matches(b, c[2]) or c[0] == (b["keys"][0] if b["keys"] else None))})
        row = {"date": hit[1], "amount": hit[2]} if hit else None
        b["last_date"] = row["date"] if row else None
        b["last_amount"] = row["amount"] if row else None
        # The card it is paid with: the one chosen in the editor, else the card of the last charge.
        b["auto_account_id"] = hit[3] if hit else None
        b["price_change"] = _price_change(b, new, today)
        b["account_choice"] = b.get("account_id")
        b["account_id"] = b["account_choice"] or b["auto_account_id"]
        cadence = b["cadence"]
        window = b.get("window_months") or 0
        # Late: its date went by without the charge, and it's still expected and counted.
        b["late"] = False
        counted = not income and b["active"] and not b.get("archived_on")
        if window and cadence != "biweekly":
            # Paid any time in a window before its due date: the due dates follow the schedule (paying
            # early doesn't move next year's), and a cycle is done once a payment lands in its window.
            if b["next_due_override"] or row:
                due = date.fromisoformat(b["next_due_override"] or row["date"])
                day = due.day
            else:
                day = b["due_day"] or 1
                due = date(today.year, today.month, min(day, calendar.monthrange(today.year, today.month)[1]))
            while due + timedelta(days=WINDOW_GRACE_DAYS) < today:
                due = advance(due, cadence, day)
            for _ in range(50):
                opens = add_months(due, -window)
                if any(opens - timedelta(days=TAG_DATE_WINDOW_DEFAULT) <= d <= due + timedelta(days=WINDOW_GRACE_DAYS)
                       for d in paid_days):
                    due = advance(due, cadence, day)
                else:
                    break
            b["next_due"], b["picked"] = due, due.isoformat() if b["next_due_override"] else None
            b["window_opens"] = add_months(due, -window)
            b["in_window"] = b["window_opens"] <= today
            # It has ended only if a whole cycle, its window, and the grace period pass without a payment.
            b["stale"] = bool(row) and not b["next_due_override"] and (
                add_months(date.fromisoformat(row["date"]), step_months(cadence) + window)
                + timedelta(days=WINDOW_GRACE_DAYS) < today)
            b["late"] = bool(counted and due < today and not b["stale"] and (row or b["next_due_override"]))
            b["monthly_equivalent"] = b["amount"] / step_months(cadence)
            continue
        b["window_opens"] = None
        # The next payment is the one after the date the last charge was for.
        came = date.fromisoformat(row["date"]) if row else None
        last = paid_date(cadence, b["due_day"], came) if row else None
        day = b["due_day"] or (last.day if last else None)
        i = charges.index(hit) if hit else len(charges)
        newer, older = charges[:i], charges[i:]  # after the last charge that counts, and that one and before
        pin = own = None
        if b["next_due_override"]:
            # A date you picked moves one payment: own is the schedule's date for it, which later ones follow.
            pin = date.fromisoformat(b["next_due_override"])
            own, paid, paid_for = _moved(b, pin, older)
            if paid:
                pin = None
                if paid == came:
                    last, day = paid_for, b["due_day"] or own.day
        if last:
            due = advance(last, cadence, day)
        elif own:
            due, day = own, b["due_day"] or own.day
        elif pay_days(cadence):
            due = advance(today - timedelta(days=1), cadence)
        else:
            day = b["due_day"] or 1
            due = date(today.year, today.month, min(day, calendar.monthrange(today.year, today.month)[1]))
        missed = None  # the last date that went by without its charge
        while due < today:
            missed, due = due, advance(due, cadence, day)
        if pin and pin >= today:
            due, missed = pin, None
        elif pin:
            missed = max(missed or pin, pin)
        seen = max(last, came) if row else None
        if counted and missed and _still_expected(b, newer, missed, seen, today):
            due, b["late"] = missed, True
        b["next_due"] = due
        b["waiting"] = False
        if income and b.get("is_payday") and not b.get("archived_on"):
            b["next_due"], b["waiting"] = _payday(b, newer, due, missed, today)
        # The editor shows a picked date only while it's the next one. own_due: the schedule's date for it.
        b["picked"] = b["next_due_override"] if pin and b["next_due"] == pin else None
        b["own_due"] = own if pin else None
        # A bill that skipped its last expected charge has probably ended (for example, an old lease).
        b["stale"] = bool(row) and not b["late"] and not b["picked"] and (
            advance(seen, cadence) + timedelta(days=STALE_GRACE_DAYS) < today)
        b["monthly_equivalent"] = b["amount"] * (
            2 if pay_days(cadence) else PER_MONTH.get(cadence, 1 / step_months(cadence)))
    return bills


def _owners(bills: list[dict], rows: list[dict], merchants: dict[int, list[str]], by_bill: dict[int, list[int]]) -> dict[str, int]:
    """For merchants that more than one bill shares, transaction id to the bill it belongs to: the one whose
    usual amount and day are closest, so a charge never pays two bills. rows are newest first."""
    sharing: dict[str, list[dict]] = {}
    for b in bills:
        for k in merchants[b["id"]] if b["active"] else ():
            sharing.setdefault(k, []).append(b)
    sharing = {k: found for k, found in sharing.items() if len(found) > 1}
    owners: dict[str, int] = {}
    paid: dict[int, date] = {}  # each bill's charge before the one being looked at
    for r in reversed(rows) if sharing else ():
        if r["bill_id"]:
            paid[r["bill_id"]] = date.fromisoformat(r["date"])
        elif r["bill_id"] is None and r["key"] in sharing:
            fit = [b for b in sharing[r["key"]] if (b.get("kind") == "income") == (r["amount"] < 0)
                   and not (b.get("archived_on") and r["date"] > b["archived_on"])]
            if fit:
                by_hand = {b["id"]: rows[by_bill[b["id"]][0]]["date"] for b in fit if b["id"] in by_bill}
                best = min(fit, key=lambda b: _misfit(b, r, by_hand.get(b["id"]), paid.get(b["id"])))
                owners[r["id"]] = best["id"]
                if amount_matches(best, abs(r["amount"])):
                    paid[best["id"]] = date.fromisoformat(r["date"])
    return owners


def _misfit(b: dict, r: dict, by_hand: str | None, paid: date | None) -> tuple:
    """How badly a charge fits a bill: how far off its amount is (1 at the edge of a match), plus how far off its
    day is (1 at the edge of the days around a due date). A bill that just had its charge gives way to another
    that fits as well. If two fit the same: the one paid with this card, a fixed price, then by name, so the
    order the bills were added in doesn't matter. by_hand is the date of its last charge set by hand."""
    cadence, day, usual = b["cadence"], b["due_day"], b["amount"] or 0
    d, amount = date.fromisoformat(r["date"]), abs(r["amount"])
    score = (abs(amount - usual) / max(amount, usual) if usual else AMOUNT_TOLERANCE) / (
        AMOUNT_TOLERANCE if b.get("varies") else TAG_TOLERANCE)
    picked = date.fromisoformat(b["next_due_override"]) if b["next_due_override"] else None
    known = date.fromisoformat(by_hand) if by_hand else picked
    if b.get("window_months") or not (known or day or pay_days(cadence)):
        score += 0.5  # nothing says which day
    else:
        near = nearest_date(known, cadence, d, day) if known or pay_days(cadence) else nearest_date(d, "monthly", d, day)
        score += min(abs((x - d).days) for x in (near, picked) if x) / TAG_DATE_WINDOW.get(cadence, TAG_DATE_WINDOW_DEFAULT)
    if paid and (d - paid).days < 0.6 * cycle(cadence)[0]:
        score += 0.6
    other_card = bool(b.get("account_id")) and b["account_id"] != r["account_id"]
    return round(score, 3), other_card, bool(b.get("varies")), b["name"].lower(), b["id"]


PAYCHECK_PART = 0.5      # a deposit at least this much of the usual one is the paycheck, not a small refund


def _pays(b: dict, c: tuple) -> bool:
    """Whether one of a bill's charges pays it: set to it by hand, or for about its amount (any amount
    when it varies, except a one-time charge left out of averages)."""
    return c[5] or (amount_matches(b, c[2]) and not (c[4] and b.get("varies")))


def _ahead(cadence: str) -> float:
    """How many days ahead of a date a charge can be and still be for it."""
    return min(EARLY_DAYS, cycle(cadence)[0] / 2)


def _moved(b: dict, pin: date, charges: list) -> tuple[date, date | None, date | None]:
    """For a next date you picked: the schedule's own date for the payment it moves, then the day that payment
    was charged, near either date, and the due date it was for (None: not yet). charges are newest first."""
    cadence, day, ahead = b["cadence"], b["due_day"], _ahead(b["cadence"])
    days = [date.fromisoformat(c[1]) for c in charges if c is charges[0] or _pays(b, c)]
    if b["moved_after"]:
        before = date.fromisoformat(b["moved_after"])
    else:  # not kept (an older version saved it): the last charge that is too early to be this payment
        before = next((d for d in days if (pin - d).days > ahead), None)
    own = paid_date(cadence, day, pin)
    if before:
        last = paid_date(cadence, day, before)
        first = advance(last, cadence, day)
        if pin >= advance(first, cadence, day):  # several dates have gone by
            first = nearest_date(first, cadence, pin, day, ahead)
        if (first - pin).days <= cycle(cadence)[0] / 2:
            own = first
        elif own <= last:
            own = pin  # soon after the last charge: one more payment, not the next one early
    for d in reversed(days):
        if before and d <= before:
            continue
        paid_for = nearest_date(own, cadence, d, day, ahead)
        if (pin - d).days <= ahead and abs((pin - d).days) <= abs((paid_for - d).days):
            paid_for = own  # charged on the picked date
        if paid_for >= own:
            return own, d, paid_for
    return own, None, None


def _still_expected(b: dict, newer: list, missed: date, seen: date | None, today: date) -> bool:
    """Whether a bill due on missed just hasn't been charged yet (a weekend, a bank holiday, a slow bank).
    For LATE_DAYS it stays that payment, as a payday waits for its paycheck. A charge since the last one,
    from a few days ahead of the date on and for at least half the amount, is it at a price far off. A bill
    that had stopped before then isn't expected, and neither is one never charged, unless you set that date
    yourself."""
    near = timedelta(days=TAG_DATE_WINDOW.get(b["cadence"], TAG_DATE_WINDOW_DEFAULT))
    if (today - missed).days > LATE_DAYS or any(
            missed - near <= date.fromisoformat(c[1]) <= today and not c[4]
            and c[2] >= PAYCHECK_PART * (b["amount"] or 0) for c in newer):
        return False
    return b["next_due_override"] == missed.isoformat() or (
        bool(seen) and advance(seen, b["cadence"]) + timedelta(days=STALE_GRACE_DAYS) >= missed)


def _payday(b: dict, newer: list, due: date, missed: date | None, today: date) -> tuple[date, bool]:
    """A paycheck's next payday, and whether that day has come without the money. Paydays wait for the
    deposit: the next one starts once it is on the account (pending counts, and so does one a few days
    early), whatever its amount came to. One that never comes is given up after STALE_GRACE_DAYS."""
    cadence = b["cadence"]
    near = timedelta(days=TAG_DATE_WINDOW.get(cadence, TAG_DATE_WINDOW_DEFAULT))

    def came(day: date) -> bool:
        return any(day - near <= date.fromisoformat(c[1]) <= today
                   and (c[5] or c[2] >= PAYCHECK_PART * (b["amount"] or 0)) for c in newer)
    if came(due):
        return advance(due, cadence, b["due_day"] or None), False
    expected = due if due <= today else missed
    if not expected or not (b["last_date"] or b["next_due_override"]):
        return due, False  # not payday yet, or no paycheck seen yet to say when one was expected
    if (today - expected).days > STALE_GRACE_DAYS or came(expected):
        return due, False
    return expected, True


def _latest(charges: list, cadence: str):
    """A varying bill's newest charge (or deposit), which its next date follows. One left out of
    averages only counts when it came about when the next was due: a one-time bonus from an employer
    doesn't move the paydays, but a paycheck with extra in it is still that payday."""
    usual = next((c for c in charges if not c[4]), None)
    if not usual:
        return charges[0] if charges else None
    expected = advance(paid_date(cadence, None, date.fromisoformat(usual[1])), cadence)
    slack = TAG_DATE_WINDOW.get(cadence, TAG_DATE_WINDOW_DEFAULT)
    for c in charges:
        if c is usual:
            break
        if abs((date.fromisoformat(c[1]) - expected).days) <= slack:
            return c
    return usual


PRICE_MIN_DIFF = 0.25    # a charge at least this far from a bill's amount is a new price
PRICE_SPREAD = 0.50      # ... when within 50% of it (further is probably another purchase)
PRICE_TIMING_DAYS = 7    # ... and dated within a week of when the bill was next due


def _new_price(b: dict, charges: list) -> tuple | None:
    """A fixed bill's latest charge, when it came at a different price. Only the bill's own charge counts:
    from its merchant, within 50% of the amount, and dated near when it was next due after the last charge at
    the old price, or after others at the new price since (so an order from a bill's merchant, like a store
    next to its membership, isn't taken for a new price). charges are the bill's own, newest first."""
    if b.get("varies"):
        return None
    cadence, amount = b["cadence"], b["amount"] or 0
    slack = TAG_DATE_WINDOW.get(cadence, PRICE_TIMING_DAYS)
    own = [c for c in charges if not c[4] and abs(c[2] - amount) <= PRICE_SPREAD * max(amount, c[2])]
    for i, latest in enumerate(own):
        if abs(round(latest[2], 2) - amount) < PRICE_MIN_DIFF:
            return None
        at = date.fromisoformat(latest[1])
        for c in own[i + 1:]:
            came = date.fromisoformat(c[1])
            follows = abs((advance(paid_date(cadence, None, came), cadence) - at).days) <= slack
            if amount_matches(b, c[2]):
                if follows:
                    return latest
                break
            if follows and any(abs(c[2] - p) <= max(0.50, REPEAT_SAME * p) for p in (latest[2], b.get("price_ignored") or 0)):
                at = came  # charged at the new price the time before too
    return None


def _price_change(b: dict, latest: tuple | None, today: date) -> dict | None:
    """What a bill's new price is offered with: {"from", "to", "date"}. latest is its charge at that price."""
    if not latest or b.get("kind") == "income" or b.get("archived_on") or b.get("cadence") == "biweekly":
        return None
    new = round(latest[2], 2)
    if b.get("price_ignored") is not None and abs(new - b["price_ignored"]) < 0.005:
        return None
    if (today - date.fromisoformat(latest[1])).days > step_months(b["cadence"]) * 31 + STALE_GRACE_DAYS:
        return None  # an old charge: the bill has probably ended since
    return {"from": round(b["amount"] or 0, 2), "to": new, "date": latest[1]}


def has_key(bill: dict, key: str) -> bool:
    """Whether a merchant key belongs to the bill: it contains the match text or a merchant
    learned from transactions set to the bill by hand."""
    keys = bill.get("keys") or ((bill["match"],) if bill.get("match") else ())
    return any(k and k in key for k in keys)


def amount_matches(bill: dict, amount: float) -> bool:
    if bill.get("varies"):
        return True
    expected = bill["amount"] or 0
    return abs(amount - expected) <= max(TAG_MIN_DIFF, TAG_TOLERANCE * max(expected, amount))


def on_schedule(bill: dict, d: date) -> bool:
    """Whether d is within a few days of one of the bill's scheduled dates (past or future), or of a date
    picked for one payment."""
    anchor = bill.get("own_due") or bill.get("next_due")
    if not anchor:
        return True
    cadence = bill.get("cadence") or "monthly"
    window = bill.get("window_months") or 0
    if window and cadence != "biweekly":
        step = step_months(cadence)
        k = round(((d.year - anchor.year) * 12 + d.month - anchor.month) / step)
        # Anywhere from the window's opening (less a few days) to a month past a due date.
        for j in (-1, 0, 1, 2):
            due = add_months(anchor, (k + j) * step, anchor.day)
            if add_months(due, -window) - timedelta(days=TAG_DATE_WINDOW_DEFAULT) <= d <= due + timedelta(days=WINDOW_GRACE_DAYS):
                return True
        return False
    dates = [nearest_date(anchor, cadence, d, bill.get("due_day"))]
    if bill.get("next_due_override"):
        dates.append(date.fromisoformat(bill["next_due_override"]))
    return min(abs((x - d).days) for x in dates) <= TAG_DATE_WINDOW.get(cadence, TAG_DATE_WINDOW_DEFAULT)


# Days between charges for each cadence, and how far off a repeat may be.
PERIOD_DAYS = {"biweekly": (14, 2), "semimonthly": (15.2, 3), "monthly": (30.4, 5), "quarterly": (91.3, 9),
               "semiannual": (182.6, 14), "yearly": (365.2, 16)}
REPEAT_SAME = 0.02       # a repeat is the same amount within 2% (or 50 cents)
REPEAT_OLD_PRICE = 0.35  # a repeating amount within 35% counts too (the bill's price before a change)


class Series:
    """A bill's charges, indexed by amount and by date so repeat checks only look at nearby ones
    (a busy merchant like Amazon has hundreds of charges)."""

    def __init__(self, items: list[tuple[date, float]]):
        self.by_amount = sorted((a, d.toordinal()) for d, a in items)
        self.amounts = [a for a, _ in self.by_amount]
        self.days = sorted(d.toordinal() for d, _ in items)

    def near_amount(self, lo: float, hi: float):
        start = bisect.bisect_left(self.amounts, lo)
        end = bisect.bisect_right(self.amounts, hi)
        return self.by_amount[start:end]

    def days_between(self, lo: int, hi: int):
        return self.days[bisect.bisect_left(self.days, lo):bisect.bisect_right(self.days, hi)]


def repeats(series: "Series | list", d: date, amount: float, cadence: str, same_amount: bool = True,
            exact: bool = False, cycles: tuple[int, ...] = (1, 2, 3)) -> bool:
    """Whether another charge in the series is one to three cycles before or after this one
    (with the same amount, unless same_amount is False, as for varying bills)."""
    if not isinstance(series, Series):
        series = Series(series)
    period, slack = cycle(cadence)
    day = d.toordinal()

    def cycle_away(other: int) -> bool:
        gap = abs(day - other)
        # One to three cycles away (a skipped month, or a yearly repeat of a twice-a-year bill).
        return gap != 0 and any(abs(gap - n * period) <= slack + 3 * (n - 1) for n in cycles)

    if not same_amount:
        reach = int(max(cycles) * period + slack + 3 * (max(cycles) - 1)) + 1
        return any(cycle_away(o) for o in series.days_between(day - reach, day + reach))
    if exact:
        lo, hi = amount - 0.005, amount + 0.005
    else:
        lo = min(amount - 0.50, amount * (1 - REPEAT_SAME)) if amount > 0 else amount - 0.50
        hi = max(amount + 0.50, amount / (1 - REPEAT_SAME))
    for a2, other in series.near_amount(lo, hi):
        if not exact and abs(a2 - amount) > max(0.50, REPEAT_SAME * max(amount, a2)):
            continue
        if cycle_away(other):
            return True
    return False


def bill_matches(bill: dict, key: str, amount: float, d: date, series: "Series | list | None" = None) -> bool:
    """Automatic tagging. The merchant must match, then:
    - fixed bills: the amount is close and the charge either repeats a cycle away or falls on the
      bill's schedule; or the exact amount repeats one cycle away and is within 35% (an older price).
    - varying bills: the charge falls on the schedule or another charge comes about a cycle away.
    One-off purchases from the same merchant (an Amazon order next to Prime Video) do neither."""
    if not has_key(bill, key):
        return False
    series = series or []
    cadence = bill.get("cadence") or "monthly"
    if bill.get("varies"):
        return on_schedule(bill, d) or repeats(series, d, amount, cadence, same_amount=False)
    expected = bill["amount"] or 0
    again = repeats(series, d, amount, cadence)
    if amount_matches(bill, amount):
        return again or on_schedule(bill, d)
    # An older price: the exact same amount one cycle away (subscriptions repeat to the cent;
    # orders from a busy merchant only come close).
    return (abs(amount - expected) <= REPEAT_OLD_PRICE * max(expected, amount)
            and repeats(series, d, amount, cadence, exact=True, cycles=(1,)))


_series_cache: dict = {}


def bill_series(db: Database, bills: list[dict]) -> dict[int, list[tuple[date, float]]]:
    """Posted charges (deposits for income) from each bill's merchant, for repeat checks."""
    key = (str(db.path), db.revision(), tuple((b["id"], b.get("keys") or b["match"], b.get("kind")) for b in bills))
    found = _series_cache.get(key)
    if found is None:
        found = {bid: Series(items) for bid, items in _bill_series(db, bills).items()}
        _series_cache.clear()
        _series_cache[key] = found
    return found


def _bill_series(db: Database, bills: list[dict]) -> dict[int, list[tuple[date, float]]]:
    with db.connect() as conn:
        rows = [dict(r) for r in conn.execute(
            "SELECT merchant, name, date, amount, bill_id FROM transactions "
            "WHERE source='plaid' AND pending=0 AND amount != 0 AND transfer_peer IS NULL")]
    by_key: dict[str, list[tuple]] = {}
    for r in rows:
        by_key.setdefault(normalize(r["merchant"] or r["name"]), []).append(
            (date.fromisoformat(r["date"]), r["amount"], r["bill_id"]))
    out = {}
    for b in bills:
        income = b.get("kind") == "income"
        out[b["id"]] = [(d, abs(a)) for k, items in by_key.items() if has_key(b, k)
                        for d, a, bid in items if (a < 0) == income and bid in (None, b["id"])]
    return out


# ---------------------------------------------------------------- paydays

def next_payday(schedule: dict, today: date) -> date:
    """schedule: {"kind": "semimonthly", "days": [10, 25], "start": "2026-12-10"} (start optional: no
    payday before it, for a new job) or {"kind": "biweekly", "anchor": "2026-11-20"}."""
    if schedule.get("kind") == "biweekly" and schedule.get("anchor"):
        d = date.fromisoformat(schedule["anchor"])
        while d <= today:
            d += timedelta(days=14)
        while d - timedelta(days=14) > today:
            d -= timedelta(days=14)
        return d
    days = sorted(schedule.get("days") or [10, 25])
    if schedule.get("start"):
        try:
            today = max(today, date.fromisoformat(schedule["start"]) - timedelta(days=1))
        except ValueError:
            pass
    for month_offset in range(0, 3):
        base = add_months(date(today.year, today.month, 1), month_offset)
        for day in days:
            d = date(base.year, base.month, min(day, calendar.monthrange(base.year, base.month)[1]))
            # Payday moves to the previous Friday on Saturday, the following Monday on Sunday.
            if d.weekday() == 5:
                d -= timedelta(days=1)
            elif d.weekday() == 6:
                d += timedelta(days=1)
            if d > today:
                return d
    return today + timedelta(days=15)


def coverage(db: Database, schedule: dict, today: date | None = None) -> dict:
    today = today or date.today()
    all_bills = bill_status(db, today)
    # Paydays come from the recurring income marked as the paycheck, if there is one.
    all_bills = [b for b in all_bills if not b.get("archived_on")]  # archived bills are history only
    paycheck = next((b for b in all_bills if b.get("kind") == "income" and b.get("is_payday")), None)
    waiting = bool(paycheck and paycheck.get("waiting"))  # payday came, the paycheck hasn't
    if paycheck:
        payday = paycheck["next_due"]
        while payday <= today and not waiting:
            payday = advance(payday, paycheck["cadence"])
    else:
        payday = next_payday(schedule, today)
    with db.connect() as conn:
        cash_accts = [dict(r) for r in conn.execute(
            "SELECT name, mask, available_balance, current_balance FROM accounts "
            "WHERE source='plaid' AND type='depository'")]
        card_accts = [dict(r) for r in conn.execute(
            "SELECT account_id, name, mask, current_balance FROM accounts WHERE source='plaid' AND type='credit'")]
        pending = conn.execute(
            "SELECT COALESCE(SUM(t.amount), 0) AS s FROM transactions t JOIN accounts a ON a.account_id = t.account_id "
            "WHERE t.source='plaid' AND t.pending=1 AND a.type='credit'").fetchone()["s"]
    cash = sum((a["available_balance"] if a["available_balance"] is not None else a["current_balance"] or 0)
               for a in cash_accts)
    cards = sum(a["current_balance"] or 0 for a in card_accts)
    # A payment or transfer only one side shows yet counts as if both had posted.
    from .transit import in_transit
    transit = in_transit(db, today)
    cash += transit["cash"]
    cards += transit["cards"]
    bills = [b for b in all_bills if b.get("kind") != "income"]  # coverage counts money going out
    until = max(payday, today + timedelta(days=1))  # while waiting, today's bills still come out of this money
    # One that is late has a date before today, and still has to come out of it too.
    due = [b for b in bills if b["active"] and not b["stale"] and (b.get("window_opens") or b["next_due"]) < until]
    due_total = sum(b["amount"] for b in due)
    reserve = sum(b["monthly_equivalent"] for b in bills if b["active"] and not b["stale"]
                  and step_months(b["cadence"]) > 1)
    left = cash - cards - pending - due_total
    return {
        "today": today, "payday": payday, "waiting": waiting, "cash": cash, "cash_accounts": cash_accts,
        "cards": cards, "pending": pending, "due": sorted(due, key=lambda b: b["next_due"]),
        "due_total": due_total, "left": left, "ok": left >= 0, "annual_reserve": reserve,
        "paycheck": paycheck, "transit": transit["items"],
        "transit_cash": transit["cash"], "transit_cards": transit["cards"],
    }
