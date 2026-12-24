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
# Any other schedule is stored as "months:N" or "years:N" (for example "years:2" for a license renewal).
NAMED = {1: "monthly", 3: "quarterly", 6: "semiannual", 12: "yearly"}
WINDOW_GRACE_DAYS = 30   # a bill paid in a window still counts as paid this long after its due date


def step_months(cadence: str | None) -> int:
    """Months between occurrences (biweekly is handled separately)."""
    c = cadence or "monthly"
    if c in CADENCE_MONTHS:
        return CADENCE_MONTHS[c]
    unit, _, n = c.partition(":")
    try:
        n = max(1, int(n))
    except ValueError:
        return 1
    return n * 12 if unit == "years" else n


def make_cadence(kind: str, every) -> str:
    """The stored schedule for a choice in the form: a named one, or every N months or years."""
    if kind in CADENCES:
        return kind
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
    return add_months(d, step_months(cadence), day)

# Plaid categories that recur but are not bills: card payments, transfers, income.
SKIP_PRIMARY = {"TRANSFER_IN", "TRANSFER_OUT", "INCOME", "BANK_FEES"}
SKIP_DETAIL = {"LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"}
# Merchants that recur but are everyday spending, not bills.
SKIP_PRIMARY_SPENDING = {"FOOD_AND_DRINK", "TRANSPORTATION", "GENERAL_MERCHANDISE", "TRAVEL"}


_WORDS = re.compile(r"[a-z]+")


@functools.lru_cache(maxsize=50000)
def normalize(name: str) -> str:
    """Merchant key: lowercase words without digits or punctuation."""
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
            "SELECT merchant, name, date, amount, account_id, bill_id, no_average FROM transactions "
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
    for b in bills:
        # What a charge's bank merchant must contain: the bill's match text, plus the merchant of every
        # transaction you set to this bill yourself (so its other charges get the tag too).
        b["keys"] = tuple(sorted({b["match"]} - {""} | learned.get(b["id"], set())))
        income = b.get("kind") == "income"
        # The bill's own rows, newest first: its merchants', plus the ones set to it by hand.
        mine = sorted({i for k, at in by_key.items() if b["keys"] and has_key(b, k) for i in at}
                      | (set(by_bill.get(b["id"], ())) if b["keys"] else set()))
        # (merchant key, date, amount as a positive number, account, left out of averages, set by hand). Income bills
        # look at money in. A transaction marked "not a bill" or set to another bill is skipped; one set
        # to this bill always counts.
        charges = [(b["keys"][0] if r["bill_id"] == b["id"] else r["key"],
                    r["date"], abs(r["amount"]), r["account_id"], bool(r["no_average"]),
                    r["bill_id"] == b["id"]) for r in (rows[i] for i in mine)
                   if (r["amount"] < 0) == income and (r["bill_id"] is None or r["bill_id"] == b["id"])]
        if b.get("varies"):
            # Varying bills (utilities): any charge from the merchant counts, and the expected
            # amount is the average of the most recent ones.
            # (leaving out ones marked "leave out of averages", such as a one-time bonus).
            hits = [c for c in charges if not c[4]][:VARIES_SAMPLES]
            hit = _latest(charges, b["cadence"])
            if hits:
                b["amount"] = round(statistics.mean(h[2] for h in hits), 2)
            b["samples"] = len(hits)
        else:
            # Same merchant and a similar amount, so one Amazon Prime bill does not match every Amazon order.
            # A close amount (or a charge assigned to this bill) wins over a merely similar one.
            near = [c for c in charges
                    if abs(c[2] - b["amount"]) <= AMOUNT_TOLERANCE * max(b["amount"], c[2])]
            hit = next((c for c in near if amount_matches(b, c[2])), near[0] if near else None)
        # Every payment that counts for the bill (for a bill paid any time in a window).
        paid_days = sorted({date.fromisoformat(c[1]) for c in charges if (
            b.get("varies") or amount_matches(b, c[2]) or c[0] == (b["keys"][0] if b["keys"] else None))})
        row = {"date": hit[1], "amount": hit[2]} if hit else None
        b["last_date"] = row["date"] if row else None
        b["last_amount"] = row["amount"] if row else None
        # The card it is paid with: the one chosen in the editor, else the card of the last charge.
        b["auto_account_id"] = hit[3] if hit else None
        b["price_change"] = _price_change(b, charges, today)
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
            if b["next_due_override"]:
                due = date.fromisoformat(b["next_due_override"])
            elif row:
                due = date.fromisoformat(row["date"])
            else:
                day = b["due_day"] or 1
                due = date(today.year, today.month, min(day, calendar.monthrange(today.year, today.month)[1]))
            while due + timedelta(days=WINDOW_GRACE_DAYS) < today:
                due = advance(due, cadence)
            for _ in range(50):
                opens = add_months(due, -window)
                if any(opens - timedelta(days=TAG_DATE_WINDOW_DEFAULT) <= d <= due + timedelta(days=WINDOW_GRACE_DAYS)
                       for d in paid_days):
                    due = advance(due, cadence)
                else:
                    break
            b["next_due"] = due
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
        day_kept = missed = None  # missed: the last date that went by
        if b["next_due_override"]:
            due = date.fromisoformat(b["next_due_override"])
        elif row and cadence == "biweekly":
            due = advance(date.fromisoformat(row["date"]), cadence)
        elif row:
            last = date.fromisoformat(row["date"])
            if b["due_day"]:
                last = date(last.year, last.month, min(b["due_day"], calendar.monthrange(last.year, last.month)[1]))
            due, day_kept = advance(last, cadence), last.day
        else:
            day_kept = b["due_day"] or 1
            due = date(today.year, today.month, min(day_kept, calendar.monthrange(today.year, today.month)[1]))
        while due < today:
            missed, due = due, advance(due, cadence, day_kept)
        # Already charged (or paid) a few days ahead of this date, or today, pending included: that was
        # this one, so the next is a cycle later. Otherwise it would count twice until the date passes:
        # once as the charge and once as a bill still due.
        near = timedelta(days=TAG_DATE_WINDOW.get(cadence, TAG_DATE_WINDOW_DEFAULT))
        if any(due - near <= date.fromisoformat(c[1]) <= today and _pays(b, c) for c in charges):
            due = advance(due, cadence, day_kept)
        elif counted and missed and _still_expected(b, charges, missed, row, today):
            due, b["late"] = missed, True
        b["next_due"] = due
        b["waiting"] = False
        if income and b.get("is_payday") and not b.get("archived_on"):
            b["next_due"], b["waiting"] = _payday(b, charges, due, row, today)
        # A bill that skipped its last expected charge has probably ended (for example, an old lease).
        b["stale"] = bool(row) and not b["late"] and not b["next_due_override"] and (
            advance(date.fromisoformat(row["date"]), cadence) + timedelta(days=STALE_GRACE_DAYS) < today)
        b["monthly_equivalent"] = b["amount"] * PER_MONTH.get(cadence, 1 / step_months(cadence))
    return bills


PAYCHECK_PART = 0.5      # a deposit at least this much of the usual one is the paycheck, not a small refund


def _pays(b: dict, c: tuple) -> bool:
    """Whether one of a bill's charges pays it: set to it by hand, or for about its amount (any amount
    when it varies, except a one-time charge left out of averages)."""
    return c[5] or (amount_matches(b, c[2]) and not (c[4] and b.get("varies")))


def _still_expected(b: dict, charges: list, missed: date, row: dict | None, today: date) -> bool:
    """Whether a bill due on missed just hasn't been charged yet (a weekend, a bank holiday, a slow bank).
    For LATE_DAYS it stays that payment, as a payday waits for its paycheck. It came if there is a charge
    from a few days ahead of the date on, at a new price too. A bill that had stopped before then isn't
    expected, and neither is one never charged, unless you set that date yourself."""
    if (today - missed).days > LATE_DAYS:
        return False
    near = timedelta(days=TAG_DATE_WINDOW.get(b["cadence"], TAG_DATE_WINDOW_DEFAULT))
    if any(missed - near <= date.fromisoformat(c[1]) <= today
           and (_pays(b, c) or (not c[4] and c[2] >= PAYCHECK_PART * (b["amount"] or 0))) for c in charges):
        return False
    if b["next_due_override"] == missed.isoformat():
        return True
    return bool(row) and (
        advance(date.fromisoformat(row["date"]), b["cadence"]) + timedelta(days=STALE_GRACE_DAYS) >= missed)


def _payday(b: dict, charges: list, due: date, row: dict | None, today: date) -> tuple[date, bool]:
    """A paycheck's next payday, and whether that day has come without the money. Paydays wait for the
    deposit: the next one starts once it is on the account (pending counts, and so does one a few days
    early), whatever its amount came to. One that never comes is given up after STALE_GRACE_DAYS."""
    cadence = b["cadence"]
    near = timedelta(days=TAG_DATE_WINDOW.get(cadence, TAG_DATE_WINDOW_DEFAULT))

    def came(day: date) -> bool:
        return any(day - near <= date.fromisoformat(c[1]) <= today
                   and (c[5] or c[2] >= PAYCHECK_PART * (b["amount"] or 0)) for c in charges)
    if came(due):
        return advance(due, cadence, b["due_day"] or None), False
    override = date.fromisoformat(b["next_due_override"]) if b["next_due_override"] else None
    if not row and not override:
        return due, False  # no paycheck seen yet, so nothing says when one was expected
    expected = due if due <= today else (
        due - timedelta(days=14) if cadence == "biweekly" else add_months(due, -step_months(cadence), b["due_day"] or None))
    if (today - expected).days > STALE_GRACE_DAYS or (override and expected < override) or came(expected):
        return due, False
    return (expected, True) if expected <= today else (due, False)


def _latest(charges: list, cadence: str):
    """A varying bill's newest charge (or deposit), which its next date follows. One left out of
    averages only counts when it came about when the next was due: a one-time bonus from an employer
    doesn't move the paydays, but a paycheck with extra in it is still that payday."""
    usual = next((c for c in charges if not c[4]), None)
    if not usual:
        return charges[0] if charges else None
    expected = advance(date.fromisoformat(usual[1]), cadence)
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


def _price_change(b: dict, charges: list, today: date) -> dict | None:
    """A fixed bill whose latest charge came at a different price: {"from", "to", "date"}. Only the
    bill's own charge counts: from its merchant, within 50% of the amount, and dated near when it
    was next due after the last charge at the old price (so an order from a bill's merchant, like a
    store next to its membership, isn't taken for a new price). charges are the bill's own, newest first."""
    if b.get("varies") or b.get("kind") == "income" or b.get("archived_on") or b.get("cadence") == "biweekly":
        return None
    amount = b["amount"] or 0
    own = [c for c in charges if not c[4] and abs(c[2] - amount) <= PRICE_SPREAD * max(amount, c[2])]
    if not own:
        return None
    latest = own[0]
    new = round(latest[2], 2)
    if abs(new - amount) < PRICE_MIN_DIFF or (b.get("price_ignored") is not None and abs(new - b["price_ignored"]) < 0.005):
        return None
    when = date.fromisoformat(latest[1])
    if (today - when).days > step_months(b["cadence"]) * 31:
        return None  # an old charge: the bill has charged its amount since, or not at all
    before = next((c for c in own[1:] if amount_matches(b, c[2]) and c[1] < latest[1]), None)
    if not before or abs((advance(date.fromisoformat(before[1]), b["cadence"]) - when).days) > PRICE_TIMING_DAYS:
        return None
    return {"from": round(amount, 2), "to": new, "date": latest[1]}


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
    """Whether d is within a few days of one of the bill's scheduled dates (past or future)."""
    anchor = bill.get("next_due")
    if not anchor:
        return True
    cadence = bill.get("cadence") or "monthly"
    if cadence == "biweekly":
        off = (d - anchor).days % 14
        return min(off, 14 - off) <= TAG_DATE_WINDOW["biweekly"]
    step = step_months(cadence)
    day = bill.get("due_day") or anchor.day
    k = round(((d.year - anchor.year) * 12 + d.month - anchor.month) / step)
    window = bill.get("window_months") or 0
    if window:
        # Anywhere from the window's opening (less a few days) to a month past a due date.
        for j in (-1, 0, 1, 2):
            due = add_months(anchor, (k + j) * step, anchor.day)
            if add_months(due, -window) - timedelta(days=TAG_DATE_WINDOW_DEFAULT) <= d <= due + timedelta(days=WINDOW_GRACE_DAYS):
                return True
        return False
    gap = min(abs((add_months(anchor, (k + j) * step, day) - d).days) for j in (-1, 0, 1))
    return gap <= TAG_DATE_WINDOW.get(cadence, TAG_DATE_WINDOW_DEFAULT)


# Days between charges for each cadence, and how far off a repeat may be.
PERIOD_DAYS = {"biweekly": (14, 2), "monthly": (30.4, 5), "quarterly": (91.3, 9), "semiannual": (182.6, 14),
               "yearly": (365.2, 16)}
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
    period, slack = PERIOD_DAYS.get(cadence) or (30.44 * step_months(cadence), max(5, round(1.3 * step_months(cadence) + 1)))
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
                  and b["cadence"] not in ("monthly", "biweekly"))
    left = cash - cards - pending - due_total
    return {
        "today": today, "payday": payday, "waiting": waiting, "cash": cash, "cash_accounts": cash_accts,
        "cards": cards, "pending": pending, "due": sorted(due, key=lambda b: b["next_due"]),
        "due_total": due_total, "left": left, "ok": left >= 0, "annual_reserve": reserve,
        "paycheck": paycheck, "transit": transit["items"],
        "transit_cash": transit["cash"], "transit_cards": transit["cards"],
    }
