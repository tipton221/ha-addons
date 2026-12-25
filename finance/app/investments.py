"""Investments: gain and return for retirement and investment accounts, and contribution limits.

Balances come from the same per-day values as net worth (insights.account_series). Money put in
or taken out ("flows") is not gain, so it is taken out of the change in balance:
- Plaid Investments activity: contributions, deposits, withdrawals, distributions, transfers.
- YNAB: transfers into or out of the account (YNAB's own transfer transactions).
- Accounts entered by hand: the "money put in since the last entry" saved with a balance, spread
  evenly over the weeks since the previous entry (payroll contributions arrive all along).

Return % is the Modified Dietz return: gain divided by the starting balance plus each flow
weighted by the share of the period it was invested. A deposit late in the period barely counts,
so it can't look like growth.

An account whose history starts inside a period counts from its first balance, as if that
balance had been put in that day, and is marked "since" that date.
"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, timedelta

from .db import Database
from .insights import REMOVED, Series, account_series
from .ledger import list_transactions, resolve

PERIODS = (("3m", "3M"), ("6m", "6M"), ("ytd", "YTD"), ("1y", "1Y"), ("all", "All"))
FLOW_SUBTYPES = {"contribution", "deposit", "withdrawal", "distribution", "transfer"}
FLOW_TYPES = {"cash", "transfer"}
# Money coming into an IRA. Some providers report contributions as transfers in.
CONTRIBUTION_SUBTYPES = {"contribution", "deposit", "transfer"}


def money_moved(rows: list[dict]) -> list[dict]:
    """The rows that are money put in or taken out, from one account's or several accounts' activity.

    A row Plaid sent twice under two ids (the same account, day, amount, kind and name) is kept once.
    A cash "deposit" that is a dividend or interest is marked `income`: the row names a security, or
    the account's contributions arrive as transfers, so its deposits are not contributions. Income
    is not money put in unless the row was set to count for a year by hand.
    """
    by_transfer = {r["account_id"] for r in rows if r["type"] == "transfer" and r["subtype"] == "transfer"
                   and r["amount"] < 0}
    seen, out = set(), []
    for r in rows:
        if r["type"] not in FLOW_TYPES or r["subtype"] not in FLOW_SUBTYPES or not r["amount"]:
            continue
        r["income"] = bool(r["type"] == "cash" and r["subtype"] == "deposit"
                           and (r["security_id"] or r["account_id"] in by_transfer))
        key = (r["account_id"], r["date"], r["amount"], r["type"], r["subtype"], r["name"])
        if key in seen:
            continue
        seen.add(key)
        out.append(r)
    return out


def counted_moves(rows: list[dict], choices: dict[str, int]) -> list[dict]:
    """The rows gains leave out as money put in or taken out. Not counted: a row set to "not a
    contribution" by hand, and income nobody set to count (both are growth). `choices` is the year
    chosen by hand, by row id."""
    out = []
    for r in money_moved(sorted(rows, key=lambda r: (r["date"], r["id"]))):
        chosen = choices.get(r["id"], r["tax_year"])
        if chosen == 0 or (r["income"] and chosen is None):
            continue
        out.append(r)
    return out


GAP_DAYS = 35   # a hand-entered balance further than this before a period's start can't anchor it
IRA_SUBTYPES = {"ira", "roth"}          # Plaid subtypes under the personal IRA limit
LIVE_IRA = f"source='plaid' AND subtype IN ({','.join('?' * len(IRA_SUBTYPES))}) AND NOT {REMOVED}"
# Employee deferral limits (IRS). 403(b), 401(k), and 457(b) each have the plan limit; a 457(b)
# has its own, separate from a 403(b) or 401(k). Catch-up amounts (age 50+) are not included.
LIMITS = {
    2025: {"ira": 7000, "plan": 23500},
    2026: {"ira": 7500, "plan": 24500},
    2027: {"ira": 7500, "plan": 25500},
}
PLANS = {"403b": "403(b) or 401(k)", "457b": "457(b)"}
IRA_PRIOR_YEAR_UNTIL = (4, 15)          # contributions through April 15 can count for the year before


def add_months(d: date, months: int) -> date:
    y, m = divmod(d.month - 1 + months, 12)
    y += d.year
    m += 1
    for day in (d.day, 30, 29, 28):
        try:
            return date(y, m, day)
        except ValueError:
            continue
    raise ValueError(d)


def period_start(key: str, today: date) -> date | None:
    return {"3m": add_months(today, -3), "6m": add_months(today, -6),
            "ytd": date(today.year - 1, 12, 31), "1y": add_months(today, -12)}.get(key)


def tracked(db: Database, today: date) -> list[dict]:
    """Accounts whose gains are tracked: Plaid investment accounts and accounts added by hand as
    retirement or investment, unless switched off; plus any other account switched on. Not one whose
    connection was removed."""
    with db.connect() as conn:
        choice = {r["account_id"]: r["track_returns"] for r in conn.execute(
            "SELECT account_id, track_returns FROM accounts WHERE track_returns IS NOT NULL")}
    out = []
    for s in account_series(db, today):
        default = (s["source"] == "plaid" and s["type"] == "investment") or \
                  (s["source"] == "manual" and s["subtype"] in ("retirement", "investment"))
        on = choice.get(s["id"], 1 if default else 0)
        if on and not s["debt"] and not s["removed"]:
            out.append(s)
    return out


def flows(db: Database, ids: list[str]) -> dict[str, list[tuple[str, float]]]:
    """Money put in (+) or taken out (-) of each account, by day."""
    out: dict[str, list[tuple[str, float]]] = defaultdict(list)
    if not ids:
        return out
    marks = ",".join("?" * len(ids))
    with db.connect() as conn:
        plaid_from: dict[str, str] = {}
        activity = [dict(r) for r in conn.execute(
            f"SELECT id, account_id, date, name, amount, type, subtype, security_id, tax_year FROM investment_txns "
            f"WHERE account_id IN ({marks}) ORDER BY date, id", tuple(ids))]
        choices = {r["id"]: r["year"] for r in conn.execute("SELECT id, year FROM contribution_years")}
        for r in activity:
            plaid_from.setdefault(r["account_id"], r["date"])
        for r in counted_moves(activity, choices):
            out[r["account_id"]].append((r["date"], -r["amount"]))
        # Money put in by hand is spread evenly, week by week, over the time since the previous
        # entry: payroll contributions arrive all through it, not on the day the balance was checked.
        prev: dict[str, str] = {}
        for r in conn.execute(f"SELECT account_id, day, flow FROM manual_balances "
                              f"WHERE account_id IN ({marks}) ORDER BY account_id, day", tuple(ids)):
            before = prev.get(r["account_id"])
            prev[r["account_id"]] = r["day"]
            if not r["flow"]:
                continue
            if not before:
                out[r["account_id"]].append((r["day"], r["flow"]))
                continue
            d0, d1 = date.fromisoformat(before), date.fromisoformat(r["day"])
            n = max(1, (d1 - d0).days // 7)
            for k in range(1, n + 1):
                out[r["account_id"]].append(((d0 + timedelta(days=round(k * (d1 - d0).days / n))).isoformat(),
                                             r["flow"] / n))
        # YNAB transfers into the account (its own, or the YNAB accounts linked to a Plaid account),
        # before Plaid's investment activity starts.
        links = defaultdict(list)
        for r in conn.execute("SELECT plaid_account_id, ynab_account_id FROM account_links"):
            links[r["plaid_account_id"]].append(r["ynab_account_id"])
        for aid in ids:
            ynab_ids = [aid] if aid.startswith("ynab:") else links.get(aid, [])
            if not ynab_ids:
                continue
            for r in conn.execute(f"SELECT date, amount, raw FROM transactions WHERE source='ynab' AND account_id IN "
                                  f"({','.join('?' * len(ynab_ids))})", tuple(ynab_ids)):
                if aid in plaid_from and r["date"] >= plaid_from[aid]:
                    continue
                try:
                    raw = json.loads(r["raw"] or "{}")
                except ValueError:
                    raw = {}
                if raw.get("transfer_account_id") and r["amount"]:
                    out[aid].append((r["date"], -r["amount"]))
    for v in out.values():
        v.sort()
    return out


def dietz(v0: float, v1: float, cash: list[tuple[str, float]], start: date, end: date) -> tuple[float, float | None]:
    """Gain and Modified Dietz return over (start, end]."""
    days = max((end - start).days, 1)
    net = sum(f for _, f in cash)
    weighted = sum(f * (end - date.fromisoformat(d)).days / days for d, f in cash)
    gain = v1 - v0 - net
    base = v0 + weighted
    return round(gain, 2), (round(100 * gain / base, 2) if base > 0.005 else None)


def _first_day(value, start: date, end: date) -> date | None:
    """First day in (start, end] with a balance (monthly steps, the end day last, then daily within the
    month)."""
    d = start + timedelta(days=1)
    while True:
        d = min(d, end)
        if value(d.isoformat())[0] is not None:
            # back up day by day to the first one
            back = d - timedelta(days=1)
            while back > start and value(back.isoformat())[0] is not None:
                back -= timedelta(days=1)
            return back + timedelta(days=1)
        if d >= end:
            return None
        d += timedelta(days=28)


def returns(db: Database, today: date) -> dict:
    """Per account and in total, for every period: start and end balance, flows, gain, return %."""
    accts = tracked(db, today)
    cash = flows(db, [a["id"] for a in accts])
    with db.connect() as conn:
        entered = defaultdict(list)
        for r in conn.execute("SELECT account_id, day, balance FROM manual_balances ORDER BY day"):
            entered[r["account_id"]].append((r["day"], r["balance"]))
    # Balances entered by hand are the record for gains: other history for that account (YNAB
    # balances, where contributions can't be told apart from growth) is left out here.
    for a in accts:
        a["balance_at"] = a["value"]   # the balance history (as in net worth), for the chart
        if entered.get(a["id"]):
            ser = Series(entered[a["id"]])
            a["value"] = lambda day, ser=ser: (ser.at(day)[1], "manual") if ser.at(day) else (None, None)
            a["entries"] = [d for d, _ in entered[a["id"]]]
    with db.connect() as conn:
        holdings = defaultdict(list)
        for r in conn.execute("SELECT * FROM holdings ORDER BY value DESC"):
            holdings[r["account_id"]].append(dict(r))
        activity = defaultdict(list)
        moves = [dict(r) for r in conn.execute("SELECT * FROM investment_txns ORDER BY date DESC")]
        choices = {r["id"]: r["year"] for r in conn.execute("SELECT id, year FROM contribution_years")}
        counted = {r["id"] for r in counted_moves(moves, choices)}
        for r in moves:
            if len(activity[r["account_id"]]) < 25:
                activity[r["account_id"]].append({**r, "counted": r["id"] in counted})
    end_s = today.isoformat()
    rows = []
    totals = {}
    first_any = None
    for a in accts:
        now = a["value"](end_s)[0]
        if now is None:
            continue
        first = _first_day(a["value"], date(1990, 1, 1), today)
        first_any = min(first_any or first, first)
        a_out = {"id": a["id"], "name": a["name"], "value": round(now, 2), "source": a["source"],
                 "periods": {}, "holdings": holdings.get(a["id"], []), "first": first.isoformat(),
                 "activity": activity.get(a["id"], [])}
        rows.append((a, a_out))
    measured = defaultdict(list)   # the accounts whose gain is known in a period, each with its flows
    for key, _label in PERIODS:
        start = period_start(key, today) if key != "all" else (first_any - timedelta(days=1) if first_any else None)
        if start is None:
            continue
        t_v0 = t_v1 = 0.0
        t_cash: list[tuple[str, float]] = []
        partial = False
        for a, a_out in rows:
            s = start.isoformat()
            entries = a.get("entries") or []
            if entries:
                before = [d for d in entries if d <= s]
                after = [d for d in entries if s < d <= end_s]
                far = bool(before) and (start - date.fromisoformat(before[-1])).days > GAP_DAYS
                if far or len(before[-1:] + after) < 2:
                    # The nearest balance is long before the period starts, or there is only one to go
                    # by (none entered yet this year, in January): its gain can't be known.
                    a_out["periods"][key] = {"gain": None, "pct": None, "since": None, "put_in": None,
                                             "needs": s if far else end_s}
                    partial = True
                    continue
            v0 = a["value"](s)[0]
            since = None
            in_period = [(d, f) for d, f in cash.get(a["id"], []) if s < d <= end_s]
            if v0 is None:
                first = date.fromisoformat(a_out["first"])
                since = first.isoformat()
                # Its first balance counts as money put in that day (already including any flow then).
                start_val = a["value"](since)[0] or 0.0
                in_period = [(d, f) for d, f in in_period if d > since] + [(since, start_val)]
                v0 = 0.0
            v1 = a_out["value"]
            # History starting inside the period: measure from its first balance, not the period start.
            gain, pct = dietz(v0, v1, in_period, date.fromisoformat(since) - timedelta(days=1) if since else start, today)
            a_out["periods"][key] = {"gain": gain, "pct": pct, "since": since,
                                     "put_in": round(sum(f for d, f in in_period if d != since), 2)}
            # Money put into one entered by hand shows with the next balance entered.
            measured[key].append((a, [(next((e for e in entries if e >= d), d), f) for d, f in in_period]))
            t_v0 += v0
            t_v1 += v1
            t_cash += in_period
        if measured[key]:   # no total when no account's gain is known
            gain, pct = dietz(t_v0, t_v1, t_cash, start, today)
            totals[key] = {"gain": gain, "pct": pct, "value": round(t_v1, 2), "partial": partial}
    # Total balance week by week, on the day each period starts, and today, for the chart.
    chart = []
    if first_any:
        days = {first_any + timedelta(days=n) for n in range(0, (today - first_any).days, 7)} | {today}
        days |= {d for d in (period_start(key, today) for key, _ in PERIODS) if d and d >= first_any}
        for day in sorted(days):
            vals = [a["balance_at"](day.isoformat())[0] for a, _ in rows]
            if any(v is not None for v in vals):
                chart.append({"d": day.isoformat(), "v": round(sum(v for v in vals if v is not None), 2)})
    starts = {key: (period_start(key, today).isoformat() if key != "all" else "") for key, _ in PERIODS}
    # Money put in from a period's first day on the chart up to each later day, by day and period, so that it isn't
    # taken for growth: the rest of the change is the gain. Not for a day when the chart moved for another reason,
    # such as an account whose gain isn't known.
    put_in = defaultdict(dict)
    for key in totals:
        first = None
        for p in (p for p in chart if p["d"] >= starts[key]):
            held = sum(a["value"](p["d"])[0] or 0.0 for a, _ in measured[key])
            first = first or (p, held)
            if abs(p["v"] - first[0]["v"] - (held - first[1])) < 0.05:
                put_in[p["d"]][key] = round(sum(f for _, moves in measured[key] for d, f in moves
                                                if first[0]["d"] < d <= p["d"]), 2)
    return {"accounts": [r for _, r in rows], "totals": totals, "periods": PERIODS, "chart": chart, "starts": starts,
            "put_in": put_in, "value": round(sum(r["value"] for _, r in rows), 2)}


# ---------------------------------------------------------------- contribution limits

MATCH_DAYS = 5   # a bill-tagged transfer and the IRA's own record of it, this many days apart at most


def _bill_transfers(db: Database, bill_id: int) -> list[dict]:
    """Posted transactions (money out, from any account) tagged with a recurring bill, from the start
    of last year (the only years a limit is shown for)."""
    since = f"{date.today().year - 1}-01-01"
    rows = resolve(db, list_transactions(db, where="t.amount > 0 AND t.date >= ?", params=(since,), limit=0))
    return [t for t in rows if t["bill"] and t["bill"]["id"] == bill_id and not t["pending"]]


def ira_contributions(db: Database) -> list[dict]:
    """Money into IRA accounts, with the year each counts for. From Plaid Investments activity, and
    before that activity starts (or when the provider doesn't report it), from YNAB transfers into
    the IRA's linked YNAB account. An IRA can also name a recurring bill (the monthly transfer from a
    cash account): transactions tagged with it count too, unless the IRA's own record already has
    the same amount within a few days."""
    with db.connect() as conn:
        accts, bills = {}, {}
        for r in conn.execute(
                f"SELECT account_id, COALESCE(display_name, name) AS name, contribution_bill FROM accounts "
                f"WHERE {LIVE_IRA}", tuple(IRA_SUBTYPES)):
            accts[r["account_id"]] = r["name"]
            if r["contribution_bill"]:
                bills[r["account_id"]] = r["contribution_bill"]
        choices = {r["id"]: r["year"] for r in conn.execute("SELECT id, year FROM contribution_years")}
        rows = money_moved([dict(r) for r in conn.execute(
            "SELECT t.id, t.account_id, t.date, t.name, t.amount, t.type, t.subtype, t.tax_year, t.security_id "
            "FROM investment_txns t "
            f"WHERE t.account_id IN (SELECT account_id FROM accounts WHERE {LIVE_IRA}) "
            "ORDER BY t.date, t.id", tuple(IRA_SUBTYPES))])
        rows = [r for r in rows if r["amount"] < 0 and r["subtype"] in CONTRIBUTION_SUBTYPES]
        plaid_from = {r["account_id"]: r["d"] for r in conn.execute(
            "SELECT account_id, MIN(date) AS d FROM investment_txns GROUP BY account_id")}
        links = defaultdict(list)
        for r in conn.execute("SELECT plaid_account_id, ynab_account_id FROM account_links"):
            links[r["plaid_account_id"]].append(r["ynab_account_id"])
        for aid in accts:
            ynab_ids = links.get(aid, [])
            if not ynab_ids:
                continue
            for r in conn.execute(f"SELECT id, date, name, amount, raw FROM transactions WHERE source='ynab' AND "
                                  f"account_id IN ({','.join('?' * len(ynab_ids))}) AND amount < 0", tuple(ynab_ids)):
                if aid in plaid_from and r["date"] >= plaid_from[aid]:
                    continue
                try:
                    raw = json.loads(r["raw"] or "{}")
                except ValueError:
                    raw = {}
                if raw.get("transfer_account_id"):
                    rows.append({"id": "ynab:" + r["id"], "account_id": aid, "date": r["date"], "name": r["name"],
                                 "amount": r["amount"], "type": "ynab", "subtype": "transfer", "tax_year": None})
    for aid, bill_id in bills.items():
        known = [(date.fromisoformat(r["date"]), round(-r["amount"], 2)) for r in rows if r["account_id"] == aid]
        for t in _bill_transfers(db, bill_id):
            d, amount = date.fromisoformat(t["date"]), round(t["amount"], 2)
            if any(a == amount and abs((k - d).days) <= MATCH_DAYS for k, a in known):
                continue
            known.append((d, amount))
            rows.append({"id": f"bill:{t['id']}", "account_id": aid, "date": t["date"], "name": t["display_name"],
                         "amount": -t["amount"], "type": "bill", "subtype": "transfer", "tax_year": None})
    for r in rows:
        d = date.fromisoformat(r["date"])
        r["amount"] = -r["amount"]
        r["account"] = accts.get(r["account_id"], "")
        r["own_year"] = d.year
        chosen = choices.get(r["id"], r["tax_year"])
        if chosen is None and r.get("income"):
            chosen = 0   # a dividend or interest: listed under "not counted", where it can be switched back
        r["year"] = d.year if chosen is None else chosen   # 0: not a contribution
        r["can_switch"] = (d.month, d.day) <= IRA_PRIOR_YEAR_UNTIL
        r["source"] = {"ynab": "YNAB", "bill": "the recurring bill"}.get(r["type"], "Plaid")
    rows.sort(key=lambda r: r["date"], reverse=True)
    return rows


def limits(db: Database, today: date) -> dict:
    """This year's progress (and last year's while IRA contributions can still count for it)."""
    years = [today.year]
    if (today.month, today.day) <= IRA_PRIOR_YEAR_UNTIL:
        years.append(today.year - 1)
    contribs = ira_contributions(db)
    with db.connect() as conn:
        plan = {(r["year"], r["plan"]): r["amount"] for r in conn.execute("SELECT * FROM plan_contributions")}
        has_ira = conn.execute(f"SELECT COUNT(*) FROM accounts WHERE {LIVE_IRA}", tuple(IRA_SUBTYPES)).fetchone()[0]
        ira_without_activity = conn.execute(
            f"SELECT COUNT(*) FROM accounts a WHERE {LIVE_IRA} "
            "AND NOT EXISTS (SELECT 1 FROM investment_txns t WHERE t.account_id = a.account_id)",
            tuple(IRA_SUBTYPES)).fetchone()[0]
    out = []
    for y in years:
        lim = LIMITS.get(y) or LIMITS[max(LIMITS)]
        ira = [c for c in contribs if c["year"] == y]
        ignored = [c for c in contribs if c["year"] == 0 and c["own_year"] == y]
        plans = [{"plan": p, "label": label, "amount": plan.get((y, p)), "limit": lim["plan"]}
                 for p, label in PLANS.items() if p == "403b" or plan.get((y, p)) is not None]
        out.append({"year": y, "ira": round(sum(c["amount"] for c in ira), 2), "ira_limit": lim["ira"],
                    "ira_items": ira, "ira_ignored": ignored, "plans": plans, "known": y in LIMITS})
    with db.connect() as conn:
        ira_accounts = [dict(r) for r in conn.execute(
            f"SELECT account_id AS id, COALESCE(display_name, name) AS name, contribution_bill AS bill FROM accounts "
            f"WHERE {LIVE_IRA} ORDER BY name", tuple(IRA_SUBTYPES))]
    linked = any(a["bill"] for a in ira_accounts)
    return {"years": out, "has_ira": bool(has_ira), "ira_accounts": ira_accounts,
            "ira_needs_investments": bool(ira_without_activity) and not linked}
