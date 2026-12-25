"""What the app's notifications say, and which kinds are on. apns.py sends them."""

from __future__ import annotations

import json

from .alerts import alert_id
from .db import Database


def money(v: float) -> str:
    return f"${abs(v):,.2f}"


KINDS = ("transactions", "connections", "credits", "prices", "recap")


def kinds(db: Database) -> dict[str, bool]:
    """Which kinds of notification are on (all of them unless turned off). Kept on the server, so a
    switch applies to every device."""
    try:
        saved = json.loads(db.get_kv("push_kinds") or "{}")
    except ValueError:
        saved = {}
    return {k: saved.get(k) is not False for k in KINDS} if isinstance(saved, dict) else dict.fromkeys(KINDS, True)


def set_kinds(db: Database, changes: dict) -> dict[str, bool]:
    now = kinds(db)
    now.update({k: bool(v) for k, v in changes.items() if k in KINDS})
    db.set_kv("push_kinds", json.dumps(now))
    return now


def listed(db: Database, key: str) -> set[str]:
    """A list kept in the database: what was told about already."""
    return set(json.loads(db.get_kv(key) or "[]"))


def keep_list(db: Database, key: str, items) -> None:
    db.set_kv(key, json.dumps(sorted(items)))


def new_purchases(db: Database, rows: list[dict]):
    """Transactions to review that weren't told about yet, as (message, told), or None. A posted charge
    whose pending version was told isn't told again. With the switch off they're recorded as told all the
    same, so turning it on later doesn't replay old news."""
    with db.connect() as conn:
        before = {r["id"] for r in conn.execute("SELECT id FROM push_told")}
    new = [t for t in rows if t["id"] not in before and not (t.get("pending_id") and t["pending_id"] in before)]
    if not new:
        return None

    def told() -> None:
        with db.connect() as conn:
            conn.executemany("INSERT OR IGNORE INTO push_told VALUES (?)", [(t["id"],) for t in new])
    if not kinds(db)["transactions"]:
        told()
        return None
    if len(new) == 1:
        t = new[0]
        title = t["display_name"]
        body = f"{'+' if t['amount'] < 0 else ''}{money(t['amount'])} · {t['account_label']}" + (" · pending" if t["pending"] else "")
    else:
        title = f"{len(new)} new transactions"
        shown = new[:4]
        body = ", ".join(f"{t['display_name']} {'+' if t['amount'] < 0 else ''}{money(t['amount'])}" for t in shown)
        if len(new) > len(shown):
            body += f", and {len(new) - len(shown)} more"
    return {"title": title, "body": body, "url": "/"}, told


def broken_keys(issues: list[dict]) -> set[str]:
    """What's told about each bank that needs a sign-in: that it will stop is told, and once it has, again."""
    return {i["item_id"] + (":ends" if i.get("ends") else "") for i in issues}


def new_issues(db: Database, issues: list[dict]):
    """Banks that newly need a sign-in, as (message, told), or None. issues are all that do now, with
    ends (a day, as text) for one that still syncs until then."""
    now, before = broken_keys(issues), listed(db, "push_broken")
    fresh = [i for i in issues if not broken_keys([i]) <= before]
    if not kinds(db)["connections"]:
        fresh, before = [], before | now
    if not fresh or before - now:  # one that works again is told about the next time it breaks
        keep_list(db, "push_broken", before & now)
    if not fresh:
        return None
    names = [i["institution"] or "A bank" for i in fresh]
    title = f"{names[0]} needs you to sign in" if len(fresh) == 1 else f"{len(fresh)} banks need you to sign in"
    said = [f"{n} stops syncing on {i['ends']}." if i.get("ends") else f"{n} stopped syncing." for n, i in zip(names, fresh)]
    return ({"title": title, "body": " ".join(said) + " Open Settings to sign in again.", "url": "/accounts",
             "id": alert_id("connections", broken_keys(fresh))}, lambda: keep_list(db, "push_broken", now))
