"""Display layer for transactions: categories, merchant rules, account names, notes, and bill tags.

What a transaction shows is resolved in this order:
- Name: the merchant rule's display name, else the bank's merchant name, else the description.
- Category: the transaction's own override, else the merchant rule, else Plaid's guess mapped
  into the user's categories.
"""

from __future__ import annotations

from datetime import date, timedelta

from .bills import bill_matches, bill_series, bill_status, has_key, letters_only, normalize
from .db import Database

import re

COLORS = ["blue", "green", "orange", "red", "purple", "pink", "teal", "yellow", "indigo", "gray"]
HEX = re.compile(r"^#[0-9a-fA-F]{6}$")


def valid_color(value, default: str = "gray") -> str:
    """A named palette color or a custom #rrggbb hex code."""
    value = str(value or "").strip()
    if value in COLORS:
        return value
    if HEX.match(value):
        return value.lower()
    if re.match(r"^[0-9a-fA-F]{6}$", value):
        return "#" + value.lower()
    return default


def css_color(value: str) -> str:
    return f"var(--{value})" if value in COLORS else value


def colors_css(db: Database) -> str:
    """Per-category and per-bill color classes, so templates need no inline styles (blocked by the CSP)."""
    with db.connect() as conn:
        cats = conn.execute("SELECT id, color FROM categories").fetchall()
        bills = conn.execute("SELECT id, color FROM bills").fetchall()
    lines = [f".cat-{r['id']} {{ --c: {css_color(valid_color(r['color']))}; }}" for r in cats]
    lines += [f".bill-{r['id']} {{ --c: {css_color(valid_color(r['color'], 'purple'))}; }}" for r in bills]
    return "\n".join(lines) + "\n"

STARTER_CATEGORIES = [
    ("Rent", "blue"), ("Utilities", "teal"), ("Insurance", "indigo"), ("Loans", "indigo"),
    ("Groceries", "green"), ("Restaurants", "orange"), ("Shopping", "pink"),
    ("Subscriptions", "purple"), ("Transportation", "yellow"), ("Travel", "teal"),
    ("Health", "red"), ("Personal care", "pink"), ("Entertainment", "purple"),
    ("Home", "orange"), ("Gifts", "red"), ("Fees", "gray"), ("Income", "green"),
    ("Transfers and payments", "gray"), ("Other", "gray"),
]

# Plaid detailed category -> starter category. Checked first.
DETAIL_MAP = {
    "FOOD_AND_DRINK_GROCERIES": "Groceries",
    "RENT_AND_UTILITIES_RENT": "Rent",
    "GENERAL_SERVICES_INSURANCE": "Insurance",
    "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT": "Transfers and payments",
    "ENTERTAINMENT_TV_AND_MOVIES": "Subscriptions",
    "ENTERTAINMENT_MUSIC_AND_AUDIO": "Subscriptions",
    "GENERAL_MERCHANDISE_ONLINE_MARKETPLACES": "Shopping",
    "PERSONAL_CARE_GYMS_AND_FITNESS_CENTERS": "Health",
}
# Plaid primary category -> starter category.
PRIMARY_MAP = {
    "FOOD_AND_DRINK": "Restaurants",
    "RENT_AND_UTILITIES": "Utilities",
    "LOAN_PAYMENTS": "Loans",
    "GENERAL_MERCHANDISE": "Shopping",
    "TRANSPORTATION": "Transportation",
    "TRAVEL": "Travel",
    "MEDICAL": "Health",
    "PERSONAL_CARE": "Personal care",
    "ENTERTAINMENT": "Entertainment",
    "HOME_IMPROVEMENT": "Home",
    "BANK_FEES": "Fees",
    "INCOME": "Income",
    "TRANSFER_IN": "Transfers and payments",
    "TRANSFER_OUT": "Transfers and payments",
    "GOVERNMENT_AND_NON_PROFIT": "Other",
    "GENERAL_SERVICES": "Other",
}


def seed_categories(db: Database) -> None:
    with db.connect() as conn:
        if conn.execute("SELECT COUNT(*) FROM categories").fetchone()[0]:
            return
        kinds = {"Income": "income", "Transfers and payments": "transfer", "Loans": "debt"}
        conn.executemany("INSERT INTO categories (name, color, sort, kind) VALUES (?, ?, ?, ?)",
                         [(n, c, i, kinds.get(n, "spending")) for i, (n, c) in enumerate(STARTER_CATEGORIES)])


def mark_starters(conn) -> None:
    """Note which starter category each one is, by its name, before it can be renamed. The bank's own
    categories go by that from then on."""
    held = {r["starter"] for r in conn.execute("SELECT starter FROM categories WHERE starter IS NOT NULL")}
    conn.executemany("UPDATE categories SET starter=name WHERE starter IS NULL AND name=?",
                     [(n,) for n, _ in STARTER_CATEGORIES if n not in held])


def starter_ids(cats) -> dict[str, int]:
    """Starter category name to the id of the category it is now."""
    return {c["name"]: c["id"] for c in cats} | {c["starter"]: c["id"] for c in cats if c["starter"]}


def is_starter(cat: dict | None, name: str) -> bool:
    return bool(cat) and (cat.get("starter") or cat.get("name")) == name


def move_nameless_rule(conn) -> None:
    """Shops without a letter in their name used to share one rule, saved under nothing. Each now has its
    own, starting with what that one said."""
    rule = conn.execute("SELECT display_name, category_id FROM merchant_rules WHERE merchant_key=''").fetchone()
    if not rule:
        return
    names = {r["merchant"] or r["name"] or "" for r in conn.execute(
        "SELECT DISTINCT merchant, name FROM transactions WHERE source='plaid'")}
    conn.executemany("INSERT OR IGNORE INTO merchant_rules (merchant_key, display_name, category_id) VALUES (?, ?, ?)",
                     [(key, rule["display_name"], rule["category_id"])
                      for key in {normalize(n) for n in names if not letters_only(n)} - {""}])
    conn.execute("DELETE FROM merchant_rules WHERE merchant_key=''")


def categories(db: Database) -> list[dict]:
    with db.connect() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM categories ORDER BY name COLLATE NOCASE")]


def merchant_key(t: dict) -> str:
    return normalize(t.get("merchant") or t.get("name") or "")


def _default_category(t: dict, by_name: dict[str, int]) -> int | None:
    name = DETAIL_MAP.get(t.get("category_detail") or "") or PRIMARY_MAP.get(t.get("category") or "") or "Other"
    return by_name.get(name) or by_name.get("Other")


def _category_id(t: dict, rule: dict, by_name: dict[str, int]) -> int | None:
    """A transaction's own category, else its merchant's, else the default for the bank's category."""
    return t.get("category_id") or rule.get("category_id") or _default_category(t, by_name)


def category_counts(db: Database) -> dict[int, int]:
    """How many transactions use each category, counted the way Search finds them."""
    by_name = starter_ids(categories(db))
    with db.connect() as conn:
        rules = {r["merchant_key"]: dict(r) for r in conn.execute("SELECT * FROM merchant_rules")}
    counts: dict[int, int] = {}
    for t in list_transactions(db, limit=0):
        cid = _category_id(t, rules.get(merchant_key(t)) or {}, by_name)
        if cid is not None:
            counts[cid] = counts.get(cid, 0) + 1
    return counts


def resolve(db: Database, txns: list[dict], today: date | None = None) -> list[dict]:
    """Add display_name, category (dict), account_label, merchant_key, and bill (dict) to each row."""
    if not txns:
        return txns
    with db.connect() as conn:
        cats = {r["id"]: dict(r) for r in conn.execute("SELECT * FROM categories")}
        rules = {r["merchant_key"]: dict(r) for r in conn.execute("SELECT * FROM merchant_rules")}
    # Bills with their schedules (next date, average amount for varying ones) for automatic tags.
    # Ended (stale) bills still tag their old charges.
    from .transit import in_transit, pacific_today
    today = today or pacific_today()
    all_bills = {b["id"]: b for b in bill_status(db, today)}
    bills = [b for b in all_bills.values() if b["active"]]
    series = bill_series(db, bills) if bills else {}
    with db.connect() as conn:
        peer_ids = [t["transfer_peer"] for t in txns if t.get("transfer_peer")]
        peers = {r["id"]: r["label"] for r in conn.execute(
            "SELECT t.id, COALESCE(a.display_name, a.name) AS label FROM transactions t "
            "JOIN accounts a ON a.account_id = t.account_id WHERE t.source='plaid' AND t.id IN "
            f"({','.join('?' * len(peer_ids))})", peer_ids)} if peer_ids else {}
    by_name = starter_ids(cats.values())
    # Payments one account shows and the other doesn't yet (counted as posted for up to 7 days).
    transit = {i["id"]: i for i in in_transit(db, today)["items"] if not i["late"]}
    # Which bills a merchant could belong to, worked out once per merchant rather than per transaction.
    could_be: dict[str, list[dict]] = {}
    for t in txns:
        t["in_transit"] = transit.get(t["id"]) if t.get("source", "plaid") == "plaid" else None
        key = merchant_key(t)
        rule = rules.get(key) or {}
        t["merchant_key"] = key
        t["display_name"] = (t.get("name_override") or rule.get("display_name") or t.get("merchant")
                             or t.get("name") or "(no name)")
        cid = _category_id(t, rule, by_name)
        t["category_info"] = cats.get(cid)
        t["account_label"] = t.get("account_display_name") or t.get("account_name") or ""
        t["bill"] = None
        t["tip_info"], t["change"] = tip_info(t)  # t["tip"] stays the hand-entered amount
        t["transfer"] = None
        if t.get("transfer_peer"):
            peer = peers.get(t["transfer_peer"])
            t["transfer"] = {"account": peer or "another account", "out": t["amount"] > 0}
        if t.get("bill_id"):
            t["bill"] = all_bills.get(t["bill_id"])  # chosen in the editor
        elif t.get("bill_id") is None and not t["transfer"] and t["amount"] != 0:
            amount, income = abs(t["amount"]), t["amount"] < 0
            d = date.fromisoformat(t["date"])
            if key not in could_be:
                could_be[key] = [b for b in bills if has_key(b, key)]
            for b in could_be[key]:
                if b.get("archived_on") and t["date"] > b["archived_on"]:
                    continue  # archived: keeps tagging old charges, not new ones
                if b["owners"].get(t["id"], b["id"]) != b["id"]:
                    continue  # fits another bill of this merchant better
                if (b["kind"] == "income") == income and bill_matches(b, key, amount, d, series.get(b["id"])):
                    t["bill"] = b
                    break
    return txns


TIP_CATEGORY = "Restaurants"


def tip_info(t: dict) -> tuple[dict | None, float | None]:
    """(tip, change since pending). A tip entered by hand wins; otherwise a restaurant charge that
    posted higher than its pending amount counts as a tip, unless it more than doubled (a small hold
    while the card was checked). Any other change is just a difference."""
    amount = t["amount"]
    no_tip = t.get("tip") == 0  # the user cleared an automatic tip
    if t.get("tip"):
        base = abs(amount) - t["tip"]
        return {"amount": t["tip"], "pct": round(100 * t["tip"] / base) if base > 0 else None,
                "manual": True}, None
    pending = t.get("pending_amount")
    if pending is None or abs(pending - amount) < 0.005:
        return None, None
    diff = round(amount - pending, 2)
    if not no_tip and 0 < diff <= pending and is_starter(t.get("category_info"), TIP_CATEGORY):
        return {"amount": diff, "pct": round(100 * diff / pending), "manual": False, "pending": pending}, None
    return None, diff


def list_transactions(db: Database, *, reviewed: bool | None = None, account: str | list[str] | None = None,
                      before: tuple[str, str] | None = None, limit: int = 60,
                      where: str = "", params: tuple = (), raw: bool = False) -> list[dict]:
    """Plaid transactions, newest first, with account and institution columns. raw adds Plaid's whole
    record, which only a transaction's own page needs."""
    clauses, args = ["t.source = 'plaid'"], []
    if reviewed is not None:
        clauses.append(f"t.reviewed = {1 if reviewed else 0}")  # written out, so its small index can be used
    if account:  # one account, or any of several
        ids = [account] if isinstance(account, str) else list(account)
        clauses.append(f"t.account_id IN ({','.join('?' * len(ids))})")
        args += ids
    if before:
        clauses.append("(t.date < ? OR (t.date = ? AND t.rowid < ?))")
        args += [before[0], before[0], int(before[1])]
    if where:
        clauses.append(where)
        args += list(params)
    columns = ", ".join(f"t.{c}" for c in db.txn_columns + (["raw"] if raw else []))
    sql = (f"SELECT t.rowid AS rid, {columns}, a.name AS account_name, a.display_name AS account_display_name, "
           "a.mask, a.type AS account_type, COALESCE(p.institution, a.bank_name) AS institution FROM transactions t "
           "LEFT JOIN accounts a ON a.account_id = t.account_id "
           "LEFT JOIN plaid_items p ON a.item_id = p.item_id "
           f"WHERE {' AND '.join(clauses)} ORDER BY t.date DESC, t.rowid DESC")
    if limit:
        sql += f" LIMIT {int(limit)}"
    with db.connect() as conn:
        return [dict(r) for r in conn.execute(sql, args)]


def group_by_date(txns: list[dict], today: date) -> list[tuple[str, list[dict]]]:
    groups: list[tuple[str, list[dict]]] = []
    for t in txns:
        d = date.fromisoformat(t["date"])
        if d == today:
            label = "Today"
        elif d == today - timedelta(days=1):
            label = "Yesterday"
        elif d.year == today.year or abs((today - d).days) < 7:  # a few days ago is a weekday, also in January
            label = d.strftime("%A, %B %-d")
        else:
            label = d.strftime("%B %-d, %Y")
        if groups and groups[-1][0] == label:
            groups[-1][1].append(t)
        else:
            groups.append((label, [t]))
    return groups


def set_merchant_rule(db: Database, key: str, *, display_name: str | None = ..., category_id: int | None = ...) -> None:
    """Create or update the rule for a merchant. Pass a value to change it; leave as ... to keep it."""
    with db.connect() as conn:
        row = conn.execute("SELECT * FROM merchant_rules WHERE merchant_key=?", (key,)).fetchone()
        current = dict(row) if row else {"display_name": None, "category_id": None}
        name = current["display_name"] if display_name is ... else (display_name or None)
        cat = current["category_id"] if category_id is ... else category_id
        conn.execute(
            "INSERT INTO merchant_rules (merchant_key, display_name, category_id) VALUES (?, ?, ?) "
            "ON CONFLICT(merchant_key) DO UPDATE SET display_name=excluded.display_name, "
            "category_id=excluded.category_id", (key, name, cat))
        if category_id is not ...:
            # A merchant-wide choice replaces one-off overrides on that merchant's transactions.
            keys = [r for r in conn.execute(
                "SELECT rowid, merchant, name FROM transactions WHERE source='plaid' AND category_id IS NOT NULL")]
            ids = [r["rowid"] for r in keys if normalize(r["merchant"] or r["name"]) == key]
            conn.executemany("UPDATE transactions SET category_id=NULL WHERE rowid=?", [(i,) for i in ids])


# ---------------------------------------------------------------- transfers

TRANSFER_PRIMARY = {"TRANSFER_IN", "TRANSFER_OUT"}
TRANSFER_CATEGORY = "Transfers and payments"
TRANSFER_WINDOW_DAYS = 7  # same as the in-transit wait (transit.WAIT_DAYS)


def _transfer_like(t) -> bool:
    return t["category"] in TRANSFER_PRIMARY or (t["category_detail"] or "").startswith("LOAN_PAYMENTS_CREDIT_CARD")


def undo_card_purchases(conn) -> None:
    """Pairs from before a card purchase was left out: both sides are on their own again."""
    ids = [(r["id"], r["transfer_peer"]) for r in conn.execute(
        "SELECT t.id, t.transfer_peer FROM transactions t JOIN accounts a ON a.account_id = t.account_id "
        "WHERE t.source='plaid' AND t.transfer_peer IS NOT NULL AND a.type='credit' AND t.amount > 0")]
    conn.executemany("UPDATE transactions SET transfer_peer=NULL WHERE source='plaid' AND id=?",
                     [(i,) for pair in ids for i in pair])


def set_no_transfer(conn, tid: str, on: bool) -> None:
    """Say that a transaction isn't a transfer between two of the accounts: it's never paired again, and
    the one it was paired with is free for its real other side. Off: it's worked out again."""
    if on:
        conn.execute("UPDATE transactions SET transfer_peer=NULL WHERE source='plaid' AND (id=? OR transfer_peer=?)", (tid, tid))
    conn.execute("UPDATE transactions SET no_transfer=? WHERE source='plaid' AND id=?", (1 if on else None, tid))
    pair_transfers(conn)


def pair_transfers(conn) -> int:
    """Link the two sides of a card payment or account to account transfer.

    A pair is one posted charge and one posted credit of the same amount, on two different
    checking, card, or investment accounts (at least one of them checking), within a few days, where Plaid
    calls at least one side a transfer or payment. On a card that's money coming in to it: money out is a
    purchase, whatever deposit has the same amount. Returns the number of new pairs.
    """
    undo_card_purchases(conn)
    # The other side was removed (for example, a pending row replaced when it posted).
    conn.execute("UPDATE transactions SET transfer_peer=NULL WHERE source='plaid' AND transfer_peer IS NOT NULL "
                 "AND transfer_peer NOT IN (SELECT id FROM transactions WHERE source='plaid')")
    rows = [dict(r) for r in conn.execute(
        "SELECT t.id, t.account_id, t.date, t.amount, t.category, t.category_detail, a.type FROM transactions t "
        "JOIN accounts a ON a.account_id = t.account_id WHERE t.source='plaid' AND t.pending=0 "
        "AND t.transfer_peer IS NULL AND t.no_transfer IS NULL AND a.type IN ('depository', 'credit', 'investment') "
        "AND t.amount != 0 AND NOT (a.type = 'credit' AND t.amount > 0) "
        "AND NOT (t.amount < 0 AND COALESCE(t.bill_id, 0) IN (SELECT id FROM bills WHERE kind='income')) "
        "ORDER BY t.date, t.rowid")]
    credits: dict[int, list[dict]] = {}
    for r in rows:
        if r["amount"] < 0:
            credits.setdefault(round(-r["amount"] * 100), []).append(r)
    taken: set[str] = set()
    pairs = []
    for out in (r for r in rows if r["amount"] > 0):
        best, gap = None, None
        for inn in credits.get(round(out["amount"] * 100), []):
            if inn["id"] in taken or inn["account_id"] == out["account_id"]:
                continue
            if "depository" not in (out["type"], inn["type"]):
                continue
            if not (_transfer_like(out) or _transfer_like(inn)):
                continue
            g = abs((date.fromisoformat(out["date"]) - date.fromisoformat(inn["date"])).days)
            if g <= TRANSFER_WINDOW_DAYS and (gap is None or g < gap):
                best, gap = inn, g
        if best:
            taken.add(best["id"])
            pairs.append((out["id"], best["id"]))
    for a, b in pairs:
        conn.execute("UPDATE transactions SET transfer_peer=? WHERE source='plaid' AND id=?", (b, a))
        conn.execute("UPDATE transactions SET transfer_peer=? WHERE source='plaid' AND id=?", (a, b))
    return len(pairs)
