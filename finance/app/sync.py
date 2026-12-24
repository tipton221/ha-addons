"""Pull new transactions and balances from Plaid into the database."""

from __future__ import annotations

import asyncio
from collections import defaultdict
import json
import logging
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PACIFIC = ZoneInfo("America/Los_Angeles")

from .db import Database
from .ledger import normalize, pair_transfers
from .plaid import Plaid, PlaidError

log = logging.getLogger("finance.sync")

INBOX_DAYS = 7
NEW_ACCOUNT_DAYS = 3   # how long an account just added may take to bring its history

HISTORY_LOADED = "HISTORICAL_UPDATE_COMPLETE"   # Plaid has sent all of a connection's history

LOGIN_ERRORS = {"ITEM_LOGIN_REQUIRED", "PENDING_EXPIRATION", "PENDING_DISCONNECT"}


def _clean(text: str | None) -> str:
    """Drop Unicode replacement characters some banks send in names, and tidy spaces."""
    return " ".join((text or "").replace("\ufffd", " ").split())


def _txn_row(t: dict, reviewed: bool) -> tuple:
    pfc = t.get("personal_finance_category") or {}
    return (
        "plaid",
        t["transaction_id"],
        t["account_id"],
        t["date"],
        t.get("authorized_date"),
        t.get("name") or "",
        t.get("merchant_name"),
        t["amount"],
        t.get("iso_currency_code"),
        1 if t.get("pending") else 0,
        t.get("pending_transaction_id"),
        pfc.get("primary"),
        pfc.get("detailed"),
        json.dumps(t),
        1 if reviewed else 0,
    )


RECHECK_CHANGE = 0.30   # an amount that grows by more than this goes back to the inbox

# A pending charge can change before it posts (a pump's $1.00 hold): the first amount is remembered.
UPSERT = f"""
INSERT INTO transactions (source, id, account_id, date, authorized_date, name, merchant,
    amount, currency, pending, pending_id, category, category_detail, raw, reviewed)
VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
ON CONFLICT(source, id) DO UPDATE SET
    account_id = excluded.account_id, date = excluded.date,
    authorized_date = excluded.authorized_date, name = excluded.name,
    merchant = excluded.merchant, amount = excluded.amount, currency = excluded.currency,
    pending = excluded.pending, pending_id = COALESCE(excluded.pending_id, transactions.pending_id),
    category = excluded.category, category_detail = excluded.category_detail, raw = excluded.raw,
    pending_amount = CASE WHEN transactions.pending = 1 AND ABS(excluded.amount - transactions.amount) >= 0.005
        THEN COALESCE(transactions.pending_amount, transactions.amount) ELSE transactions.pending_amount END,
    reviewed = CASE WHEN transactions.pending = 1 AND transactions.amount > 0
        AND excluded.amount - transactions.amount > {RECHECK_CHANGE} * transactions.amount
        THEN 0 ELSE transactions.reviewed END
"""


CARRIED = ("reviewed, note, category_id, name_override, bill_id, tip, refund_due, refund_id, refund_late, "
           "credit_id, no_average, pending_amount, pending, pending_id, posted_at")
MATCH_DAYS_BEFORE = 3   # a posted charge can be dated this many days before its pending one
MATCH_DAYS_AFTER = 14   # or this many after
KEEP_GONE_DAYS = 14     # how long a removed charge waits to be matched


def _carry(conn, row, posted_id: str, posted_amount: float, old_id: str) -> None:
    """Give the posted charge what was done to its pending one (review, note, one-off name and
    category, bill, tip, refund, card credit) and remember the first pending amount, so a tip or
    final total can be shown. Or to the posted one it replaces: then when that posted stays, too."""
    reviewed = row["reviewed"]
    if row["amount"] > 0 and posted_amount - row["amount"] > RECHECK_CHANGE * row["amount"]:
        reviewed = 0  # far more than a tip: worth a second look
    first = row["amount"] if row["pending_amount"] is None else row["pending_amount"]
    conn.execute(
        "UPDATE transactions SET reviewed = MAX(reviewed, ?), note = COALESCE(note, ?), "
        "category_id = COALESCE(category_id, ?), name_override = COALESCE(name_override, ?), "
        "bill_id = COALESCE(bill_id, ?), tip = COALESCE(tip, ?), refund_due = COALESCE(refund_due, ?), "
        "refund_id = COALESCE(refund_id, ?), refund_late = COALESCE(refund_late, ?), "
        "credit_id = COALESCE(credit_id, ?), no_average = COALESCE(no_average, ?), pending_amount = ?, "
        "pending_id = COALESCE(pending_id, ?), posted_at = COALESCE(posted_at, ?) WHERE source='plaid' AND id=?",
        (reviewed, row["note"], row["category_id"], row["name_override"], row["bill_id"], row["tip"], row["refund_due"],
         row["refund_id"], row["refund_late"], row["credit_id"], row["no_average"],
         first if abs(first - posted_amount) >= 0.005 else None, old_id if row["pending"] else row["pending_id"],
         datetime.now(timezone.utc).isoformat(timespec="seconds") if row["pending"] else row["posted_at"], posted_id))
    # What names the old charge names the posted one from now on: the charge it's the refund for, what
    # was said about a payment in transit, and the year an IRA transfer counts for.
    conn.execute("UPDATE transactions SET refund_id=? WHERE source='plaid' AND refund_id=?", (posted_id, old_id))
    conn.execute("UPDATE OR IGNORE transit_choices SET txn_id=? WHERE txn_id=?", (posted_id, old_id))
    conn.execute("UPDATE OR IGNORE contribution_years SET id=? WHERE id=?", (f"bill:{posted_id}", f"bill:{old_id}"))
    _carry_rule(conn, row, posted_id)


def _carry_rule(conn, row, posted_id: str) -> None:
    """A merchant-wide name or category set on the pending charge also covers the posted one when the
    bank describes it differently once it posts (a pending "Coffee Cart" that posts as "COFFEE CART
    SPRINGFIELD IL", with no merchant name): the rule is copied to the posted charge's merchant, so
    later charges described that way follow it too. A rule already set for that merchant wins."""
    old = normalize(row["merchant"] or row["name"] or "")
    posted = conn.execute("SELECT merchant, name FROM transactions WHERE source='plaid' AND id=?",
                          (posted_id,)).fetchone()
    new = normalize(posted["merchant"] or posted["name"] or "") if posted else ""
    # Only the same merchant described another way (a shared word), never an unrelated merchant
    # a loose match landed on.
    if not old or not new or old == new or not set(old.split()) & set(new.split()):
        return
    rule = conn.execute("SELECT display_name, category_id FROM merchant_rules WHERE merchant_key=?", (old,)).fetchone()
    if rule and (rule["display_name"] or rule["category_id"] is not None):
        conn.execute("INSERT OR IGNORE INTO merchant_rules (merchant_key, display_name, category_id) VALUES (?, ?, ?)",
                     (new, rule["display_name"], rule["category_id"]))


def carry_from_pending(conn, pending_id: str, posted_id: str, posted_amount: float) -> bool:
    """When a pending charge posts and Plaid links the two, keep what was done to the pending one (also
    when an earlier sync already removed it)."""
    find = f"SELECT amount, name, merchant, {CARRIED} FROM"
    row = (conn.execute(f"{find} transactions WHERE source='plaid' AND id=?", (pending_id,)).fetchone()
           or conn.execute(f"{find} pending_gone WHERE id=?", (pending_id,)).fetchone())
    if not row:
        return False
    _carry(conn, row, posted_id, posted_amount, pending_id)
    conn.execute("DELETE FROM pending_gone WHERE id=?", (pending_id,))
    return True


def merge_pending(conn, pending_id: str, posted_id: str) -> None:
    """The pending charge is the posted one: keep what was done to it on the posted charge, then
    drop it, remembering its id so a later sync that still lists it as pending doesn't bring it back."""
    row = conn.execute(f"SELECT amount, name, merchant, {CARRIED} FROM transactions WHERE source='plaid' AND id=?",
                       (pending_id,)).fetchone()
    posted = conn.execute("SELECT amount FROM transactions WHERE source='plaid' AND id=?", (posted_id,)).fetchone()
    if row and posted:
        _carry(conn, row, posted_id, posted["amount"], pending_id)
    conn.execute("INSERT OR REPLACE INTO pending_merged (id, posted_id) VALUES (?, ?)", (pending_id, posted_id))
    conn.execute("DELETE FROM transactions WHERE source='plaid' AND id=? AND pending=1", (pending_id,))


def drop_linked_pending(conn) -> int:
    """Pending charges a posted charge already names as its pending one, when the bank hasn't had
    Plaid remove them yet. What was done to them was carried over when the posted one arrived."""
    rows = conn.execute("SELECT p.id, t.id AS posted_id FROM transactions p JOIN transactions t "
                        "ON t.source='plaid' AND t.pending=0 AND t.pending_id = p.id "
                        "WHERE p.source='plaid' AND p.pending=1").fetchall()
    for r in rows:
        conn.execute("INSERT OR REPLACE INTO pending_merged (id, posted_id) VALUES (?, ?)", (r["id"], r["posted_id"]))
        conn.execute("DELETE FROM transactions WHERE source='plaid' AND id=?", (r["id"],))
    return len(rows)


def drop_unsynced_pending(conn) -> int:
    """Pending charges on accounts that no connection brings in any more (its bank was removed). Nothing
    would ever post or remove them, and they'd keep counting in what's left until payday."""
    where = "account_id NOT IN (SELECT account_id FROM accounts WHERE item_id IN (SELECT item_id FROM plaid_items))"
    conn.execute(f"DELETE FROM pending_gone WHERE {where}")
    return conn.execute(f"DELETE FROM transactions WHERE source='plaid' AND pending=1 AND {where}").rowcount


def posted_candidates(conn, pending_id: str, limit: int = 8) -> list[dict]:
    """Posted charges a pending one may have become, for matching by hand: the same account and
    direction, an amount within 30 percent, dated from 3 days before to 14 days after, not already
    matched to another pending charge. Closest amount, then nearest date, first."""
    p = conn.execute("SELECT * FROM transactions WHERE source='plaid' AND id=? AND pending=1", (pending_id,)).fetchone()
    if not p:
        return []
    d, a = date.fromisoformat(p["date"]), abs(p["amount"])
    rows = conn.execute(
        "SELECT * FROM transactions WHERE source='plaid' AND pending=0 AND account_id=? AND pending_id IS NULL "
        "AND date BETWEEN ? AND ? AND amount * ? > 0 AND ABS(amount) BETWEEN ? AND ?",
        (p["account_id"], (d - timedelta(days=MATCH_DAYS_BEFORE)).isoformat(),
         (d + timedelta(days=MATCH_DAYS_AFTER)).isoformat(), p["amount"], a * 0.7 - 0.005, a * 1.3 + 0.005)).fetchall()
    rows = sorted((dict(r) for r in rows), key=lambda r: (round(abs(abs(r["amount"]) - a), 2),
                                                          abs((date.fromisoformat(r["date"]) - d).days)))
    return rows[:limit]


def _words(t) -> set[str]:
    words = normalize(t["merchant"] or t["name"] or "").split()
    return {w for w in words if len(w) > 2} or set(words)


def match_gone(conn) -> int:
    """Some banks don't tell Plaid which posted charge replaced a pending one, so it's removed with
    no link and what was done to it would be lost. Match each such pending charge to a posted one
    on the same account, dated from a few days before to two weeks after and not already matched:
    a shop name that shares a word, for the same amount or more (up to a tip), or any name for
    exactly the same amount. The surest pairs go first: a shared word, then the closest amount, then
    the nearest date. With no such charge, what was done to the pending one stays with nobody.
    Returns how many were matched."""
    pairs = []
    for g in conn.execute("SELECT * FROM pending_gone WHERE pending=1 ORDER BY date").fetchall():
        d = date.fromisoformat(g["date"])
        lo, hi = sorted((g["amount"], g["amount"] * (1 + RECHECK_CHANGE)))
        words = _words(g)
        for c in conn.execute(
                "SELECT id, name, merchant, amount, date FROM transactions WHERE source='plaid' AND pending=0 "
                "AND account_id=? AND pending_id IS NULL AND posted_at IS NULL AND date BETWEEN ? AND ? "
                "AND amount BETWEEN ? AND ?",
                (g["account_id"], (d - timedelta(days=MATCH_DAYS_BEFORE)).isoformat(),
                 (d + timedelta(days=MATCH_DAYS_AFTER)).isoformat(), lo - 0.005, hi + 0.005)):
            shared, apart = bool(words & _words(c)), round(abs(c["amount"] - g["amount"]), 2)
            if shared or not apart:
                pairs.append(((not shared, apart, abs((date.fromisoformat(c["date"]) - d).days)), g, c))
    matched: set[str] = set()
    for _, g, c in sorted(pairs, key=lambda p: p[0]):
        if g["id"] in matched or c["id"] in matched:
            continue
        _carry(conn, g, c["id"], c["amount"], g["id"])
        conn.execute("DELETE FROM pending_gone WHERE id=?", (g["id"],))
        matched |= {g["id"], c["id"]}
    return len(matched) // 2


def match_resent(conn, arrived: set[str], removed: set[str]) -> None:
    """A posted charge Plaid takes back and sends again under a new id (the bank corrected its record)
    keeps what was done to it, and isn't told again. The new one just arrived on the same account,
    with a shop name that shares a word, for exactly the same amount: within a few days of the old
    one when both come in one sync, on the same date when it comes later, so that a new purchase at
    that shop isn't taken for it."""
    for g in conn.execute("SELECT * FROM pending_gone WHERE pending=0 ORDER BY date").fetchall() if arrived else []:
        d, near = date.fromisoformat(g["date"]), timedelta(days=MATCH_DAYS_BEFORE if g["id"] in removed else 0)
        same = [c for c in conn.execute(  # posted_at: it's one of our pending charges that posted
            "SELECT id, name, merchant, amount, date FROM transactions WHERE source='plaid' AND pending=0 "
            "AND account_id=? AND posted_at IS NULL AND date BETWEEN ? AND ? AND ABS(amount - ?) < 0.005",
            (g["account_id"], (d - near).isoformat(), (d + near).isoformat(), g["amount"]))
            if c["id"] in arrived and _words(g) & _words(c)]
        if not same:
            continue
        c = min(same, key=lambda c: abs((date.fromisoformat(c["date"]) - d).days))
        _carry(conn, g, c["id"], c["amount"], g["id"])
        conn.execute("INSERT OR IGNORE INTO push_told SELECT ? WHERE EXISTS (SELECT 1 FROM push_told WHERE id IN (?, ?))",
                     (c["id"], g["id"], g["pending_id"]))
        conn.execute("DELETE FROM pending_gone WHERE id=?", (g["id"],))
        arrived.discard(c["id"])


async def sync_item(db: Database, plaid: Plaid, item: dict) -> dict:
    """Run /transactions/sync to completion for one item. Returns counts."""
    start_cursor = item["cursor"]
    for _attempt in range(3):
        cursor = start_cursor
        added: list[dict] = []
        modified: list[dict] = []
        removed: list[str] = []
        status = None
        try:
            while True:
                page = await plaid.transactions_sync(item["access_token"], cursor)
                added += page["added"]
                modified += page["modified"]
                removed += [r["transaction_id"] for r in page["removed"]]
                cursor = page["next_cursor"]
                status = page.get("transactions_update_status")
                if not page["has_more"]:
                    break
        except PlaidError as e:
            if e.error_code == "TRANSACTIONS_SYNC_MUTATION_DURING_PAGINATION":
                continue  # Plaid says to restart from the original cursor.
            raise
        break
    else:
        raise RuntimeError("transactions sync kept changing during pagination")

    today = datetime.now(PACIFIC).date()
    with db.connect() as conn:
        # The history of a new connection or account arrives already reviewed, but for the last week.
        # Later on, a purchase that comes late (a bank that was down) still has to be seen.
        week_ago = (today - timedelta(days=INBOX_DAYS)).isoformat()
        loading = not start_cursor or item["update_status"] != HISTORY_LOADED
        new_accounts = {r["account_id"] for r in conn.execute(
            "SELECT account_id FROM balance_history GROUP BY account_id HAVING MIN(day) >= ?",
            ((today - timedelta(days=NEW_ACCOUNT_DAYS)).isoformat(),))}
        arrived = {t["transaction_id"] for t in added} - {r["id"] for r in conn.execute("SELECT id FROM transactions")}
        linked = set()
        merged = {r["id"] for r in conn.execute("SELECT id FROM pending_merged")}
        for t in added + modified:
            if t.get("pending") and t["transaction_id"] in merged:
                continue  # already merged into its posted charge
            conn.execute(UPSERT, _txn_row(t, t["date"] < week_ago and (loading or t["account_id"] in new_accounts)))
            # When a pending charge posts, Plaid sends the posted one with a
            # link back to the pending one, and removes the pending one (some
            # banks only later: until then it's merged here so it isn't counted twice).
            pid = t.get("pending_transaction_id")
            if pid and carry_from_pending(conn, pid, t["transaction_id"], t["amount"]):
                linked.add(pid)
                conn.execute("INSERT OR REPLACE INTO pending_merged (id, posted_id) VALUES (?, ?)",
                             (pid, t["transaction_id"]))
                conn.execute("DELETE FROM transactions WHERE source='plaid' AND id=? AND pending=1", (pid,))
        for tid in removed:
            if tid not in linked:
                # Removed with no posted charge pointing to it: kept a while, to be matched.
                conn.execute(f"INSERT OR REPLACE INTO pending_gone (id, account_id, date, name, merchant, amount, {CARRIED}) "
                             f"SELECT id, account_id, date, name, merchant, amount, {CARRIED} FROM transactions "
                             "WHERE source='plaid' AND id=?", (tid,))
            conn.execute("DELETE FROM transactions WHERE source='plaid' AND id=?", (tid,))
        conn.execute(f"DELETE FROM pending_gone WHERE gone_at < datetime('now', '-{KEEP_GONE_DAYS} days')")
        drop_linked_pending(conn)
        match_resent(conn, arrived, set(removed))
        match_gone(conn)
        conn.execute("DELETE FROM pending_merged WHERE merged_at < datetime('now', '-60 days')")
        conn.execute(
            "UPDATE plaid_items SET cursor=?, status='ok', error_code=NULL, last_sync_at=?, "
            "update_status=CASE update_status WHEN ? THEN update_status ELSE ? END WHERE item_id=?",
            (cursor, datetime.now(timezone.utc).isoformat(), HISTORY_LOADED, status, item["item_id"]),
        )
    return {"added": len(added), "modified": len(modified), "removed": len(removed)}


async def refresh_accounts(db: Database, plaid: Plaid, item: dict) -> None:
    accounts = await plaid.accounts(item["access_token"])
    with db.connect() as conn:
        for a in accounts:
            b = a.get("balances") or {}
            conn.execute(
                """INSERT INTO accounts (account_id, source, item_id, name, official_name, mask,
                       type, subtype, current_balance, available_balance, currency, updated_at)
                   VALUES (?, 'plaid', ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
                   ON CONFLICT(account_id) DO UPDATE SET name=excluded.name,
                       official_name=excluded.official_name, mask=excluded.mask,
                       type=excluded.type, subtype=excluded.subtype,
                       current_balance=excluded.current_balance,
                       available_balance=excluded.available_balance,
                       currency=excluded.currency, updated_at=excluded.updated_at""",
                (a["account_id"], item["item_id"], _clean(a.get("name")), _clean(a.get("official_name")) or None,
                 a.get("mask"), a.get("type"), a.get("subtype"), b.get("current"),
                 b.get("available"), b.get("iso_currency_code")),
            )
            # Today's balance for the history (the last sync of the day wins).
            conn.execute(
                "INSERT INTO balance_history (account_id, day, current_balance, available_balance) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(account_id, day) DO UPDATE SET current_balance=excluded.current_balance, "
                "available_balance=excluded.available_balance",
                (a["account_id"], datetime.now(PACIFIC).date().isoformat(), b.get("current"), b.get("available")))


# Plaid keeps up to 24 months of investment transactions. Every sync asks for all of it: right after
# Investments is added, Plaid may still be loading the history, and a shorter window would never
# pick it up later.
INVESTMENT_HISTORY_DAYS = 730
INVESTMENT_UNAVAILABLE = {"PRODUCTS_NOT_SUPPORTED", "NO_INVESTMENT_ACCOUNTS", "PRODUCT_NOT_ENABLED",
                          "INVALID_PRODUCT", "PRODUCTS_NOT_SUPPORTED_FOR_INSTITUTION"}


async def sync_investments(db: Database, plaid: Plaid, item: dict) -> dict:
    """Holdings and investment transactions for a connection with Investments added."""
    try:
        holdings = await plaid.investments_holdings(item["access_token"])
        today = datetime.now(PACIFIC).date()
        days = INVESTMENT_HISTORY_DAYS
        activity = await plaid.investments_transactions(
            item["access_token"], (today - timedelta(days=days)).isoformat(), today.isoformat())
    except PlaidError as e:
        state = ("consent" if e.error_code == "ADDITIONAL_CONSENT_REQUIRED"
                 else "unsupported" if e.error_code in INVESTMENT_UNAVAILABLE else None)
        if state:
            with db.connect() as conn:
                conn.execute("UPDATE plaid_items SET investments=? WHERE item_id=?", (state, item["item_id"]))
            return {"investments": state}
        raise
    securities = {sec["security_id"]: sec for sec in holdings.get("securities") or []}
    securities.update({sec["security_id"]: sec for sec in activity.get("securities") or []})
    accounts = {a["account_id"] for a in holdings.get("accounts") or []}
    with db.connect() as conn:
        if accounts:
            conn.execute(f"DELETE FROM holdings WHERE account_id IN ({','.join('?' * len(accounts))})", tuple(accounts))
        for h in holdings.get("holdings") or []:
            sec = securities.get(h["security_id"]) or {}
            conn.execute(
                "INSERT OR REPLACE INTO holdings (account_id, security_id, name, ticker, kind, quantity, value, cost_basis) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (h["account_id"], h["security_id"], _clean(sec.get("name")) or None, sec.get("ticker_symbol"),
                 sec.get("type"), h.get("quantity"), h.get("institution_value"), h.get("cost_basis")))
        for t in activity["investment_transactions"]:
            conn.execute(
                "INSERT INTO investment_txns (id, account_id, date, name, amount, type, subtype, quantity, price, fees, "
                "security_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT(id) DO UPDATE SET "
                "account_id=excluded.account_id, date=excluded.date, name=excluded.name, amount=excluded.amount, "
                "type=excluded.type, subtype=excluded.subtype, quantity=excluded.quantity, price=excluded.price, "
                "fees=excluded.fees, security_id=excluded.security_id",
                (t["investment_transaction_id"], t["account_id"], t["date"], _clean(t.get("name")), t["amount"],
                 t.get("type"), t.get("subtype"), t.get("quantity"), t.get("price"), t.get("fees"),
                 t.get("security_id")))
        # Plaid sometimes gives a transaction a new id later. The copy under the old id is no longer in
        # its answer, so drop it, account by account, and only where Plaid sent that account something.
        start = (today - timedelta(days=days)).isoformat()
        sent = defaultdict(set)
        for t in activity["investment_transactions"]:
            sent[t["account_id"]].add(t["investment_transaction_id"])
        for account_id, ids in sent.items():
            conn.execute(f"DELETE FROM investment_txns WHERE account_id=? AND date>=? AND id NOT IN "
                         f"({','.join('?' * len(ids))})", (account_id, start, *ids))
        conn.execute("UPDATE plaid_items SET investments='on', investments_synced=COALESCE(investments_synced, ?) "
                     "WHERE item_id=?", (today.isoformat(), item["item_id"]))
    return {"holdings": len(holdings.get("holdings") or []), "activity": len(activity["investment_transactions"])}


async def _sync_one(db: Database, plaid: Plaid, item: dict) -> dict:
    """One connection: balances, transactions, and investments. A failure stays with this connection."""
    name = item["institution"] or item["item_id"]
    result: dict = {}
    try:
        await refresh_accounts(db, plaid, item)  # first, so a new account appears even if transactions fail
        if item.get("products") != "investments":
            result = await sync_item(db, plaid, item)
        else:
            with db.connect() as conn:
                conn.execute("UPDATE plaid_items SET status='ok', error_code=NULL, last_sync_at=? WHERE item_id=?",
                             (datetime.now(timezone.utc).isoformat(), item["item_id"]))
        if item.get("investments") == "on" or item.get("products") == "investments":
            try:
                result["investments"] = await sync_investments(db, plaid, item)
            except PlaidError as e:
                # A bank whose transactions synced stays connected; only its investments wait.
                if e.error_code in LOGIN_ERRORS or item.get("products") == "investments":
                    raise
                log.warning("Plaid investments failed for %s: %s", name, e)
                result["investments"] = {"error": e.error_code}
    except PlaidError as e:
        log.warning("Plaid sync failed for %s: %s", name, e)
        status = "login_required" if e.error_code in LOGIN_ERRORS else "error"
        with db.connect() as conn:
            conn.execute("UPDATE plaid_items SET status=?, error_code=? WHERE item_id=?",
                         (status, e.error_code, item["item_id"]))
        return {"error": e.error_code}
    return result


async def sync_all(db: Database, plaid: Plaid) -> dict:
    with db.connect() as conn:
        items = [dict(r) for r in conn.execute("SELECT * FROM plaid_items")]
    # Every bank at the same time: the wait is Plaid's answers, not the database.
    done = await asyncio.gather(*(_sync_one(db, plaid, item) for item in items), return_exceptions=True)
    failed = [r for r in done if isinstance(r, BaseException)]
    if failed and len(failed) == len(done):
        raise failed[0]  # nothing came in: Plaid can't be reached
    results = {}
    for item, r in zip(items, done):
        name = item["institution"] or item["item_id"]
        if isinstance(r, BaseException):  # one bank's request failed; the rest still count
            log.warning("Sync failed for %s: %r", name, r)
            r = {"error": type(r).__name__}
        results[name] = r
    with db.connect() as conn:
        pair_transfers(conn)
    db.set_kv("last_sync_at", datetime.now(timezone.utc).isoformat())
    return results
