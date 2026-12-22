"""Turn a YNAB account whose balances are entered by hand into a plain account entered by hand.

YNAB isn't synced any more, so such an account only needs its entries. The entries move to a new
manual account, which is linked (account_links) to the imported YNAB account: that keeps supplying
the history from before the entries, and the money moved in or out it recorded. No imported
transaction or account is changed or removed.

It is tried on a copy of the database first. Only if net worth, gains and returns come out the same,
to the cent, is it done on the real one, with a copy of the database from before kept next to it.
"""

from __future__ import annotations

import logging
import os
import secrets
import sqlite3
from datetime import date, datetime
from pathlib import Path

from .db import Database
from .insights import LIABILITY_TYPES, YNAB_PREFIX, net_worth
from .investments import returns

log = logging.getLogger("finance")
CENT = 0.0101
ERROR_KEY = "ynab_convert_error"
CASH_TYPES = {"checking", "savings", "cash"}


def candidates(conn: sqlite3.Connection) -> list[dict]:
    """Open YNAB accounts with balances entered by hand that no other account is linked to. Debts are
    left alone: one entered by hand follows its payments, which would change its numbers."""
    marks = ",".join("?" * len(LIABILITY_TYPES))
    return [dict(r) for r in conn.execute(
        "SELECT * FROM accounts a WHERE source='ynab' AND COALESCE(subtype, '') != 'closed' "
        f"AND COALESCE(type, '') NOT IN ({marks}) "
        "AND EXISTS (SELECT 1 FROM manual_balances m WHERE m.account_id = a.account_id) "
        "AND NOT EXISTS (SELECT 1 FROM account_links l WHERE l.ynab_account_id = a.account_id) "
        "ORDER BY a.rowid", tuple(sorted(LIABILITY_TYPES)))]


def convert(conn: sqlite3.Connection, accounts: list[dict], ids: dict[str, str]) -> None:
    """`ids` gives each YNAB account's new id."""
    for a in accounts:
        old, new = a["account_id"], ids[a["account_id"]]
        kind = "retirement" if a["track_returns"] else "cash" if a["type"] in CASH_TYPES else "other_asset"
        conn.execute(
            "INSERT INTO accounts (account_id, source, name, type, subtype, currency, short_name, visibility, "
            "in_net_worth, track_returns) VALUES (?, 'manual', ?, 'asset', ?, 'USD', ?, ?, ?, ?)",
            (new, a["display_name"] or a["name"], kind, a["short_name"], a["visibility"], a["in_net_worth"],
             1 if a["track_returns"] else 0))
        conn.execute("UPDATE manual_balances SET account_id=? WHERE account_id=?", (new, old))
        conn.execute("INSERT INTO account_links VALUES (?, ?)", (new, old))


def figures(db: Database, today: date, ids: dict[str, str]) -> dict[str, float | None]:
    """Every number the change must not move, by name. Converted accounts go by their new id."""
    out: dict[str, float | None] = {}
    nw = net_worth(db, today)
    for p in nw["points"]:
        for k in ("assets", "debts", "net"):
            out[f"{p['m']} {k}"] = p[k]
    for a in nw["accounts"] + nw["excluded"]:
        out[f"value {ids.get(a['id'], a['id'])}"] = a["value"]
    inv = returns(db, today)
    for p in inv["chart"]:
        out[f"investments {p['d']}"] = p["v"]
    for key, t in inv["totals"].items():
        if t:
            out[f"total {key} gain"], out[f"total {key} pct"] = t["gain"], t["pct"]
    for a in inv["accounts"]:
        for key, p in a["periods"].items():
            for k in ("gain", "pct", "put_in"):
                out[f"{ids.get(a['id'], a['id'])} {key} {k}"] = p[k]
    return out


def differences(before: dict, after: dict) -> list[str]:
    out = []
    for k in sorted(before.keys() | after.keys()):
        x, y = before.get(k), after.get(k)
        if (k in before) != (k in after) or (x is None) != (y is None) or (x is not None and abs(x - y) > CENT):
            out.append(k)
    return out


def copy_db(source: Path, target: Path) -> None:
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))   # it holds the bank connections
    src, dst = sqlite3.connect(source), sqlite3.connect(target)
    try:
        src.backup(dst)
    finally:
        src.close()
        dst.close()


def _remove(path: Path) -> None:
    for suffix in ("", "-wal", "-shm", "-journal"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def convert_entered_accounts(db: Database, today: date) -> int:
    """Convert the accounts that qualify; returns how many. A problem is logged and saved for the app
    to show, and leaves the database as it was: it never keeps the server from starting."""
    trial = Path(f"{db.path}.ynab-trial")
    try:
        with db.connect() as conn:
            found = candidates(conn)
        if not found:
            db.set_kv(ERROR_KEY, "")
            return 0
        ids = {a["account_id"]: "manual:" + secrets.token_hex(8) for a in found}
        _remove(trial)
        copy_db(db.path, trial)
        test = Database(trial)
        before = figures(test, today, ids)
        with test.connect() as conn:
            convert(conn, found, ids)
        moved = differences(before, figures(test, today, ids))
        if moved:
            log.error("YNAB accounts not converted: %d figures would change", len(moved))
            db.set_kv(ERROR_KEY, f"The YNAB account with balances you enter was left as it is: converting it would "
                                 f"change {len(moved)} figure{'' if len(moved) == 1 else 's'} in Insights.")
            return 0
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        copy_db(db.path, Path(f"{db.path}.before-ynab-conversion-{stamp}"))
        with db.connect() as conn:   # one transaction: all of it or none
            convert(conn, found, ids)
        db.set_kv(ERROR_KEY, "")
        log.info("Converted %d YNAB account(s) to entered by hand", len(found))
        return len(found)
    except Exception:
        log.exception("YNAB accounts not converted")
        try:
            db.set_kv(ERROR_KEY, "The YNAB account with balances you enter couldn't be converted and was left as it is. "
                                 "The server's log has the reason.")
        except sqlite3.Error:
            pass
        return 0
    finally:
        try:
            _remove(trial)
        except OSError:
            log.warning("Couldn't remove the trial copy of the database")
