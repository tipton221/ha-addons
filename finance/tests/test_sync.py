"""What a sync does with purchases, accounts and banks that come late, change, or go away."""
import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from test_app import H, client_with, make_settings, page, seed  # first: it puts the app on the path

from app import sync
from app.db import Database
from app.ledger import list_transactions, resolve
from app.main import create_app
from app.push import after_sync_message
from app.refunds import check_refunds
from app.sync import PACIFIC, sync_all

LOADED = "HISTORICAL_UPDATE_COMPLETE"


def day(ago):
    return (datetime.now(PACIFIC).date() - timedelta(days=ago)).isoformat()


def acct(aid="card", name="Card A", kind="credit", balance=100.0, mask="1001", **more):
    return {"account_id": aid, "name": name, "mask": mask, "type": kind,
            "balances": {"current": balance, "available": balance if kind == "depository" else None}, **more}


def buy(tid, amount, shop="Corner Cafe", ago=0, pending=False, pending_id=None, account="card"):
    return {"transaction_id": tid, "account_id": account, "date": day(ago), "name": shop.upper(), "merchant_name": shop,
            "amount": amount, "iso_currency_code": "USD", "pending": pending, "pending_transaction_id": pending_id,
            "personal_finance_category": {"primary": "GENERAL_MERCHANDISE", "detailed": "X"}}


class Bank:
    """A made-up Plaid. Each sync gets the next page, then nothing new."""

    def __init__(self, *accounts):
        self.pages, self.listed = [], list(accounts) or [acct()]

    async def transactions_sync(self, token, cursor):
        return self.pages.pop(0) if self.pages else {**page(cursor=cursor or "c"), "transactions_update_status": LOADED}

    async def accounts(self, token):
        return self.listed

    async def remove_item(self, token):
        pass

    def sync(self, db, *added, status=LOADED, **more):
        self.pages.append({**page(added=added, **more), "transactions_update_status": status})
        return asyncio.run(sync_all(db, self))


def rows(db, what="reviewed", table="transactions", key="id"):
    """{id: value}, or {id: (values)} for several columns."""
    with db.connect() as conn:
        found = [tuple(r) for r in conn.execute(f"SELECT {key}, {what} FROM {table}")]
    return {r[0]: r[1] if len(r) == 2 else r[1:] for r in found}


def edit(db, tid, **values):
    with db.connect() as conn:
        conn.execute(f"UPDATE transactions SET {', '.join(f'{k}=?' for k in values)} WHERE id=?", (*values.values(), tid))


@pytest.fixture
def db(tmp_path):
    """A bank connected months ago, with one card."""
    db = Database(tmp_path / "f.db")
    with db.connect() as conn:
        conn.execute("INSERT INTO plaid_items (item_id, access_token, institution, cursor, update_status) "
                     "VALUES ('i1', 'tok', 'Acme', 'c0', ?)", (LOADED,))
        conn.execute("INSERT INTO balance_history (account_id, day, current_balance) VALUES ('card', '2026-01-05', 1)")
    return db


def test_purchases_that_come_late_still_wait_in_the_inbox(db):
    """A bank that was down for 10 days: everything bought meanwhile has to be seen."""
    bank = Bank()
    bank.sync(db, buy("t0", 12, ago=11), buy("p1", 180, "Harbor Hotel", ago=6, pending=True))
    bank.sync(db, *(buy(f"late{n}", 100 + n, ago=n) for n in range(11)))
    assert set(rows(db).values()) == {0}
    # A charge already waiting isn't ticked off for posting with an older date.
    bank.sync(db, buy("t1", 420, "Harbor Hotel", ago=9, pending_id="p1"), removed=["p1"])
    assert rows(db)["t1"] == 0


def test_history_of_a_new_bank_or_account_arrives_reviewed(tmp_path):
    db, bank = Database(tmp_path / "f.db"), Bank()
    with db.connect() as conn:
        conn.execute("INSERT INTO plaid_items (item_id, access_token, institution) VALUES ('i1', 'tok', 'Acme')")
    # Plaid sends the last month first, and the rest a little later.
    bank.sync(db, buy("new", 5, ago=2), buy("month", 5, ago=20), status="INITIAL_UPDATE_COMPLETE")
    bank.sync(db, buy("year", 5, ago=300))
    assert rows(db) == {"new": 0, "month": 1, "year": 1}
    # Loaded: from here on nothing arrives reviewed, whatever Plaid says about the history now.
    bank.sync(db, status="TRANSACTIONS_UPDATE_STATUS_UNKNOWN")
    assert rows(db, "update_status", "plaid_items", "item_id") == {"i1": LOADED}
    with db.connect() as conn:
        conn.execute("UPDATE balance_history SET day='2026-01-05'")
    bank.sync(db, buy("late", 5, ago=9))
    assert rows(db)["late"] == 0
    # A second card chosen later at the same bank brings its own history.
    bank.listed.append(acct("card2", "Card B"))
    bank.sync(db, buy("b1", 5, ago=2, account="card2"), buy("b2", 5, ago=90, account="card2"), buy("later", 5, ago=8))
    assert (rows(db)["b1"], rows(db)["b2"], rows(db)["later"]) == (0, 1, 0)


def test_the_last_week_is_counted_in_pacific_days(tmp_path, monkeypatch):
    class Evening(datetime):
        @classmethod
        def now(cls, tz=None):  # 6 PM on December 1 in Seattle, already December 2 in UTC
            return datetime(2026, 12, 2, 2, tzinfo=timezone.utc).astimezone(tz)
    monkeypatch.setattr(sync, "datetime", Evening)
    db, bank = Database(tmp_path / "f.db"), Bank()
    with db.connect() as conn:
        conn.execute("INSERT INTO plaid_items (item_id, access_token) VALUES ('i1', 'tok')")
    bank.sync(db, {**buy("a", 5), "date": "2026-11-24"}, {**buy("b", 5), "date": "2026-11-23"})
    assert rows(db) == {"a": 0, "b": 1}


@pytest.mark.parametrize("linked", [True, False], ids=["linked by Plaid", "matched by the app"])
def test_every_choice_on_a_pending_charge_moves_to_the_posted_one(db, linked):
    bank, today = Bank(), datetime.now(PACIFIC).date()

    def post(old, new, amount, shop, ago=0):
        bank.sync(db, buy(new, amount, shop, ago=ago, pending_id=old if linked else None), removed=[old])
    bank.sync(db, buy("c1", -10, "Statement Credit", pending=True), buy("r1", 50, "Toy Town", pending=True),
              buy("l1", 70, "Lake Shoes", pending=True), buy("m1", 200, "Card Payment", pending=True))
    edit(db, "c1", credit_id=7)
    edit(db, "r1", refund_due=day(-5), refund_id="manual")  # marked received by hand
    edit(db, "l1", refund_due=day(1))
    check_refunds(db, today)                                # overdue: back to To review, once
    edit(db, "l1", reviewed=1)
    with db.connect() as conn:
        conn.execute("INSERT INTO transit_choices VALUES ('m1', '')")  # not a payment between my accounts
    post("c1", "c2", -10, "Statement Credit")
    post("r1", "r2", 50, "Toy Town")
    post("l1", "l2", 70, "Lake Shoes")
    post("m1", "m2", 200, "Card Payment")
    assert rows(db, "credit_id")["c2"] == 7 and rows(db, "refund_id")["r2"] == "manual"
    assert rows(db, "account_id", "transit_choices", "txn_id") == {"m2": ""}
    assert check_refunds(db, today)["late"] == 0 and rows(db)["l2"] == 1


@pytest.mark.parametrize("linked", [True, False], ids=["linked by Plaid", "matched by the app"])
def test_one_refund_counts_for_one_return(db, linked):
    """Two returns and one refund, first seen pending: it still counts once after it posts."""
    bank, today = Bank(), datetime.now(PACIFIC).date()
    bank.sync(db, buy("a", 50, "Shoe Barn", ago=6), buy("b", 40, "Shoe Barn", ago=5))
    edit(db, "a", refund_due=day(-9))
    edit(db, "b", refund_due=day(-9))
    bank.sync(db, buy("x1", -40, "Shoe Barn", ago=1, pending=True))
    assert check_refunds(db, today)["found"] == 1
    bank.sync(db, buy("x2", -40, "Shoe Barn", ago=1, pending_id="x1" if linked else None), removed=["x1"])
    assert check_refunds(db, today)["found"] == 0
    assert sorted(v for k, v in rows(db, "refund_id").items() if k in "ab" and v) == ["x2"]


def test_a_pending_charge_that_grows_is_shown_again(db):
    """A pump's $1.00 hold, checked off, that the bank raises to $64.80 before it posts."""
    bank, seen = Bank(), lambda: rows(db, "amount, reviewed, pending_amount")
    bank.sync(db, buy("g1", 1.00, "Zip Fuel", pending=True), buy("n1", 50, "Noodle House", pending=True),
              buy("x1", -20, "Shoe Barn", pending=True))
    for tid in ("g1", "n1", "x1"):
        edit(db, tid, reviewed=1)
    bank.sync(db, modified=[buy("g1", 64.80, "Zip Fuel", pending=True), buy("n1", 60, "Noodle House", pending=True),
                            buy("x1", -40, "Shoe Barn", pending=True)])
    assert seen() == {"g1": (64.80, 0, 1.00), "n1": (60, 1, 50), "x1": (-40, 1, -20)}  # up to a tip, or money in: as it was
    edit(db, "g1", reviewed=1)
    bank.sync(db, modified=[buy("g1", 64.95, "Zip Fuel", pending=True)])
    assert seen()["g1"] == (64.95, 1, 1.00)  # compared with what he saw last
    # It posts, with or without a link: still checked off, and the first amount is kept.
    bank.sync(db, buy("g2", 64.95, "Zip Fuel", pending_id="g1"), buy("n2", 60, "Noodle House"), removed=["g1", "n1"])
    assert seen() == {"g2": (64.95, 1, 1.00), "n2": (60, 1, 50), "x1": (-40, 1, -20)}
    # A posted charge that changes later isn't a pending one that grew.
    bank.sync(db, modified=[buy("n2", 80, "Noodle House")])
    assert seen()["n2"] == (80, 1, 50)


def test_a_change_before_posting_says_so(tmp_path, monkeypatch):
    db, app = client_with(tmp_path, monkeypatch, [
        ("g1", "card", day(0), "ZIP FUEL", "Zip Fuel", 64.80, 1, "TRANSPORTATION", "X", 0),
        ("g2", "card", day(1), "ZIP FUEL", "Zip Fuel", 40.00, 0, "TRANSPORTATION", "X", 0),
        ("n1", "card", day(0), "NOODLE HOUSE", "Noodle House", 60.0, 1, "FOOD_AND_DRINK", "X", 0),
        ("n2", "card", day(1), "CAFE", "Cafe", 45.0, 0, "FOOD_AND_DRINK", "X", 0)], [("card", "Card A", "credit", 0, None)])
    for tid, first in (("g1", 1), ("g2", 1), ("n1", 50), ("n2", 1)):
        edit(db, tid, pending_amount=first)
    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")
        said = {t["id"]: t["tip"] or t["change"] for t in c.get("/api/inbox").json()["to_review"]}
    assert said == {"g1": "+$63.80 since first seen", "g2": "+$39.00 since pending", "n1": "Tip +$10.00 · 20%",
                    "n2": "+$44.00 since pending"}  # a small hold at a restaurant isn't a tip


def test_a_linked_charge_that_posts_a_sync_after_its_pending_one_left(db):
    bank = Bank()
    bank.sync(db, buy("p1", 20, pending=True))
    edit(db, "p1", note="split with Sam", reviewed=1)
    bank.sync(db, removed=["p1"])
    bank.sync(db, buy("t1", 23, "Something Else", pending_id="p1"))
    assert rows(db, "note, reviewed, pending_amount") == {"t1": ("split with Sam", 1, 20)}
    assert rows(db, "date", "pending_gone") == {}


def news(db):
    """The ids a notification would tell about now (each once)."""
    told = set(rows(db, "id", "push_told"))
    after_sync_message(db, resolve(db, list_transactions(db, reviewed=False)), [], 0)
    return set(rows(db, "id", "push_told")) - told


@pytest.mark.parametrize("moved, together, kept", [(0, True, True), (1, True, True), (0, False, True), (1, False, False)],
                         ids=["same sync", "same sync, a day later", "later sync", "later sync, a day later"])
def test_a_posted_charge_sent_again_under_a_new_id_keeps_its_edits(db, moved, together, kept):
    """A bank corrects its record: Plaid removes the charge and adds it again. A charge a day later
    that comes in a later sync is another purchase."""
    bank = Bank()
    bank.sync(db, buy("p1", 100, "Dentist Example", ago=6, pending=True))
    bank.sync(db, buy("t1", 120, "Dentist Example", ago=5, pending_id="p1"), removed=["p1"])
    bank.sync(db, buy("t0", 120, "Dentist Example", ago=5), buy("t2", 120, "Dentist Example", ago=4))
    posted_at = f"{day(5)}T12:00:00+00:00"
    edit(db, "t1", name_override="Night guard", note="FSA receipt", category_id=4, reviewed=1, posted_at=posted_at)
    with db.connect() as conn:
        conn.execute("INSERT INTO contribution_years VALUES ('bill:t1', 2025)")
    again = buy("t9", 120, "Dentist Example", ago=5 - moved)
    if together:
        bank.sync(db, again, removed=["t1"])
    else:
        bank.sync(db, removed=["t1"])
        bank.sync(db, again)
    got = rows(db, "name_override, note, category_id, reviewed, pending_amount, posted_at")
    assert got["t9"] == (("Night guard", "FSA receipt", 4, 1, 100, posted_at) if kept else (None, None, None, 0, None, None))
    assert got["t0"] == got["t2"] == (None, None, None, 0, None, None)  # there before: other purchases
    assert rows(db, "year", "contribution_years") == {"bill:t9" if kept else "bill:t1": 2025}


def test_a_charge_sent_again_is_told_once(db):
    bank = Bank()
    bank.sync(db, buy("t1", 120, "Dentist Example", ago=5), buy("p2", 9, pending=True))
    assert news(db) == {"t1", "p2"}
    bank.sync(db, buy("t2", 9, pending_id="p2"), removed=["p2"])
    bank.sync(db, buy("t1b", 120, "Dentist Example", ago=5), buy("t2b", 9), removed=["t1", "t2"])
    assert rows(db) == {"t1b": 0, "t2b": 0} and news(db) == set()


def test_a_charge_taken_back_for_good_gives_its_edits_to_nobody(db):
    bank = Bank()
    bank.sync(db, buy("t1", 15, "Book Nook", ago=2), buy("t2", 15, "Tool Shed", ago=2), buy("p3", 15, "Book Nook", pending=True))
    edit(db, "t1", note="for Alex", reviewed=1)
    edit(db, "t2", note="hinges", reviewed=1)
    # Another shop for the same amount, and a purchase that already has a pending charge of its own.
    bank.sync(db, buy("n1", 15, "Zip Fuel", ago=2), buy("t3", 15, "Book Nook", pending_id="p3"), removed=["t1", "t2", "p3"])
    assert rows(db, "note, reviewed") == {"n1": (None, 0), "t3": (None, 0)}


def test_a_posted_charge_changed_later_stays_matched(db):
    """Matched by the app, not by Plaid: Plaid's own record of it has no link to the pending one."""
    bank = Bank()
    bank.sync(db, buy("p1", 20, pending=True))
    news(db)
    bank.sync(db, buy("t1", 20), removed=["p1"])
    bank.sync(db, modified=[buy("t1", 20)])
    assert rows(db, "pending_id") == {"t1": "p1"} and news(db) == set()


def app_with(tmp_path, monkeypatch, bank):
    return TestClient(create_app(make_settings(tmp_path, monkeypatch), plaid=bank, background_sync=False),
                      headers=H, cookies={"finance_session": "tok"})


def test_removing_a_bank_takes_its_pending_charges_along(tmp_path, monkeypatch):
    def charges(prefix, account):
        return [(f"{prefix}1", account, day(0), "HARBOR HOTEL", "Harbor Hotel", 250.0, 1, "TRAVEL", "X", 0),
                (f"{prefix}2", account, day(3), "CORNER CAFE", "Corner Cafe", 20.0, 0, "FOOD_AND_DRINK", "X", 1)]
    db = Database(tmp_path / "finance.db")
    seed(db, charges("a", "card") + charges("b", "old") + charges("c", "other"),
         [("card", "Card A", "credit", 400.0, None), ("chk", "Checking", "depository", 3000.0, 3000.0)])
    with db.connect() as conn:
        conn.execute("INSERT INTO plaid_items (item_id, access_token, institution) VALUES ('i2', 'tok2', 'Beta')")
        conn.execute("INSERT INTO accounts (account_id, source, item_id, name, type, current_balance) VALUES "
                     "('other', 'plaid', 'i2', 'Card B', 'credit', 0), ('old', 'plaid', 'removed', 'Card C', 'credit', 0)")
        conn.execute("UPDATE accounts SET item_id='i2' WHERE account_id='chk'")
        conn.execute("INSERT INTO pending_gone (id, account_id, date, name, amount, reviewed) VALUES ('g', 'card', ?, 'X', 5, 0)", (day(1),))
    with app_with(tmp_path, monkeypatch, Bank()) as c:
        def left():
            return c.get("/api/bills").json()["coverage"]["left"]
        assert set(rows(db)) == {"a1", "a2", "b2", "c1", "c2"}  # b1: its bank was removed before
        assert left() == "$2,100.00"
        assert c.post("/api/plaid/items/i1/remove").status_code == 200
        assert set(rows(db)) == {"a2", "b2", "c1", "c2"} and left() == "$2,750.00"  # only the other bank's is left
        assert rows(db, "date", "pending_gone") == {}
