"""Version 2.2.67: leaving a transaction out of averages, a bill already charged this cycle, credits
that come on their own, what drove a spending spike, and answers reused until something changes."""
import asyncio
import threading
from datetime import date, timedelta

import httpx
from fastapi.testclient import TestClient

from test_app import H, FakePlaid, client_with, page, seed, seed_item, txn  # first: it puts the app on the path

from app import credits as cc
from app.answers import Answers
from app.bills import bill_status, coverage
from app.db import Database
from app.insights import monthly, observations
from app.ledger import categories, list_transactions, resolve
from app.plaid import PlaidError
from app.sync import sync_all

CARD = [("card", "Card A", "credit", 100.0, None)]
BANK = [("chk", "Checking", "depository", 5000.0, 5000.0)]
SEMI = {"kind": "semimonthly", "days": [10, 25]}


def pay(tid, day, amount, no_average=None):
    return (tid, "chk", day, "ACME PAYROLL", "Acme Payroll", -amount, 0, "INCOME", "INCOME_WAGES", 1)


def test_bonus_left_out_of_the_paycheck_average(tmp_path):
    db = Database(tmp_path / "f.db")
    seed(db, [pay("p1", "2026-11-13", 2000), pay("p2", "2026-11-27", 2100), pay("bonus", "2026-12-03", 5000),
              pay("p3", "2026-12-11", 1900)], accounts=BANK)
    with db.connect() as conn:
        conn.execute("INSERT INTO bills (name, match, amount, cadence, kind, varies, is_payday) "
                     "VALUES ('Paycheck', 'acme payroll', 2000, 'biweekly', 'income', 1, 1)")
    today = date(2026, 12, 14)
    assert bill_status(db, today)[0]["amount"] == 2750  # the bonus is in the average
    with db.connect() as conn:
        conn.execute("UPDATE transactions SET no_average=1 WHERE id='bonus'")
    b = bill_status(db, today)[0]
    assert b["amount"] == 2000 and b["samples"] == 3 and b["next_due"] == date(2026, 12, 25)


def test_bonus_does_not_move_the_paydays_but_a_padded_paycheck_is_still_one(tmp_path):
    db = Database(tmp_path / "f.db")
    seed(db, [pay("p1", "2026-11-13", 2000), pay("p2", "2026-11-27", 2000), pay("bonus", "2026-12-03", 5000)], accounts=BANK)
    with db.connect() as conn:
        conn.execute("INSERT INTO bills (name, match, amount, cadence, kind, varies) "
                     "VALUES ('Paycheck', 'acme payroll', 2000, 'biweekly', 'income', 1)")
        conn.execute("UPDATE transactions SET no_average=1 WHERE id='bonus'")
    assert bill_status(db, date(2026, 12, 5))[0]["next_due"] == date(2026, 12, 11)  # not Dec 17
    with db.connect() as conn:  # the same extra money inside the paycheck that came on its day
        conn.execute("UPDATE transactions SET date='2026-12-11' WHERE id='bonus'")
    b = bill_status(db, date(2026, 12, 12))[0]
    assert b["amount"] == 2000 and b["last_date"] == "2026-12-11" and b["next_due"] == date(2026, 12, 25)


def test_bill_already_charged_is_not_counted_twice(tmp_path):
    """A pending charge a day ahead of the bill's set date was counted as the charge and as a bill due."""
    db = Database(tmp_path / "f.db")
    seed(db, [("c1", "card", "2026-11-22", "MEMBER CLUB", "Member Club", 14.0, 0, "OTHER", "X", 1),
              ("c2", "card", "2026-12-21", "MEMBER CLUB", "Member Club", 14.0, 1, "OTHER", "X", 0)], accounts=CARD + BANK)
    with db.connect() as conn:
        conn.execute("INSERT INTO bills (name, match, amount, cadence, due_day, next_due_override) "
                     "VALUES ('Club', 'member club', 14, 'monthly', 22, '2026-12-22')")
    c = coverage(db, SEMI, date(2026, 12, 21))
    assert c["pending"] == 14 and c["due"] == [] and c["left"] == 5000 - 100 - 14
    assert bill_status(db, date(2026, 12, 21))[0]["next_due"] == date(2027, 1, 22)
    # Last month's charge, or another purchase there, doesn't settle this month's.
    with db.connect() as conn:
        conn.execute("UPDATE transactions SET amount=60 WHERE id='c2'")
    assert bill_status(db, date(2026, 12, 21))[0]["next_due"] == date(2026, 12, 22)


def test_paycheck_a_day_early_moves_to_the_next_payday(tmp_path):
    db = Database(tmp_path / "f.db")
    seed(db, [pay("p1", "2026-12-10", 2000)], accounts=BANK)
    with db.connect() as conn:
        conn.execute("INSERT INTO bills (name, match, amount, cadence, kind, is_payday, next_due_override) "
                     "VALUES ('Paycheck', 'acme payroll', 2000, 'biweekly', 'income', 1, '2026-12-11')")
    assert coverage(db, SEMI, date(2026, 12, 10))["payday"] == date(2026, 12, 25)
    assert coverage(db, SEMI, date(2026, 12, 9))["payday"] in (date(2026, 12, 11), date(2026, 12, 25))


def spend(tid, day, shop, amount):
    return (tid, "card", day, shop.upper(), shop, amount, 0, "GENERAL_MERCHANDISE", "X", 1)


def test_outlier_says_what_drove_it_and_skips_one_time_spending(tmp_path):
    db = Database(tmp_path / "f.db")
    rows = [spend(f"u{m}", f"2026-{m:02d}-05", "Book Barn", 100) for m in range(5, 11)]
    rows += [spend("n1", "2026-11-04", "Sofa Store", 900), spend("n2", "2026-11-09", "Book Barn", 100),
             spend("d1", "2026-12-02", "Book Barn", 40)]
    seed(db, rows, accounts=CARD)
    cats = {c["id"]: c for c in categories(db)} or None
    if cats is None:
        from app.ledger import seed_categories
        seed_categories(db)
        cats = {c["id"]: c for c in categories(db)}
    today = date(2026, 12, 20)

    def tiles():
        return observations(monthly(db, resolve(db, list_transactions(db, limit=0), today), today)["months"], cats, today)

    spike = next(t for t in tiles() if t["badge"].endswith("vs usual"))
    assert spike["why"] == "Mostly Sofa Store, $900." and (spike["spent"], spike["usual"]) == (1000, 100)
    assert "Tap" not in spike["detail"] and spike["detail"].startswith("Usually about $100 a month.")
    before = next(t for t in tiles() if "so far" in t["label"])["detail"]
    with db.connect() as conn:
        conn.execute("UPDATE transactions SET no_average=1 WHERE id='n1'")
    after = tiles()
    assert not [t for t in after if t["badge"].startswith("+")]  # no longer an outlier
    assert next(t for t in after if "so far" in t["label"])["detail"] != before  # and out of the average
    flow = monthly(db, resolve(db, list_transactions(db, limit=0), today), today)["months"]
    assert next(m for m in flow if m["m"] == "2026-11")["spending"] == 1000  # still in the month's total


def test_leave_out_of_averages_in_the_editor_and_search(tmp_path, monkeypatch):
    db, app = client_with(tmp_path, monkeypatch, [spend("a", "2026-12-01", "Book Barn", 20), spend("b", "2026-12-02", "Toy Town", 30)], CARD)
    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")
        assert c.get("/api/transactions/plaid/a").json()["no_average"] is False
        assert c.post("/api/transactions/plaid/a", json={"no_average": True, "scope": "merchant"}, headers=H).status_code == 200
        assert c.get("/api/transactions/plaid/a").json()["no_average"] is True
        found = c.get("/api/search?noavg=1").json()
        assert [t["id"] for g in found["groups"] for t in g["items"]] == ["a"]
        c.post("/api/transactions/plaid/a", json={"no_average": False}, headers=H)
        assert c.get("/api/search?noavg=1").json()["groups"] == []


def test_left_out_mark_moves_from_pending_to_posted(tmp_path):
    db = Database(tmp_path / "f.db")
    seed_item(db)
    plaid = FakePlaid([page(added=[txn("p1", 12.5, pending=True), txn("p2", 30.0, pending=True)], cursor="c1")])
    asyncio.run(sync_all(db, plaid))
    with db.connect() as conn:
        conn.execute("UPDATE transactions SET no_average=1")
    plaid.pages = [page(added=[txn("t1", 12.5, pending_id="p1"), txn("t2", 30.0)], removed=["p1", "p2"], cursor="c2")]
    asyncio.run(sync_all(db, plaid))  # one linked by Plaid, one matched by its amount
    with db.connect() as conn:
        assert dict(conn.execute("SELECT id, no_average FROM transactions").fetchall()) == {"t1": 1, "t2": 1}


def test_credits_that_come_on_their_own(tmp_path, monkeypatch):
    db, app = client_with(tmp_path, monkeypatch, [], CARD)
    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")
        for name, amount in (("Club fee", 12), ("Dinner", 50), ("Taxi", 10)):
            c.post("/api/credits", json={"name": name, "amount": amount, "account_id": "card", "match": name}, headers=H)

        def items():
            return {x["name"]: x for g in c.get("/api/credits").json()["groups"] for x in g["items"]}
        got = items()
        assert got["Dinner"]["auto"] is None and got["Dinner"]["days_left"] >= 0
        assert c.post("/api/credits/auto", json={"auto": [got["Club fee"]["id"]], "by_hand": [got["Dinner"]["id"]]},
                      headers=H).status_code == 200
        # A choice already made isn't changed by the starting guess.
        c.post("/api/credits/auto", json={"auto": [got["Dinner"]["id"]]}, headers=H)
        got = items()
        assert got["Club fee"]["auto"] is True and got["Dinner"]["auto"] is False and got["Taxi"]["auto"] is None
        s = c.get("/api/credits").json()["summary"]
        assert s["left"] == "$72.00" and s["to_use"]["left"] == "$60.00" and s["to_use"]["count"] == 2
        assert c.post(f"/api/credits/{got['Taxi']['id']}", json={"auto": True}, headers=H).status_code == 200
        assert c.get("/api/credits").json()["summary"]["to_use"]["left"] == "$50.00"
    late = cc.bounds("month", date.today())[1]
    assert {x["name"] for x in cc.soon(cc.status(db, late))} == {"Dinner"}  # no reminder for the automatic ones


def test_answers_are_reused_until_the_data_changes(tmp_path):
    db = Database(tmp_path / "f.db")
    built = []
    answers = Answers(lambda: (db.version(),))

    def build():
        built.append(1)
        return {"n": len(built)}
    assert answers.get("/x", build) == answers.get("/x", build) == b'{"n":1}'
    db.set_kv("anything", "1")  # any change, in any table
    assert answers.get("/x", build) == b'{"n":2}'

    def changes_meanwhile():  # a change while it is being worked out: not reused afterwards
        db.set_kv("anything", "2")
        return {"old": True}
    answers.get("/y", changes_meanwhile)
    assert answers.get("/y", lambda: {"old": False}) == b'{"old":false}'


def test_edits_show_at_once_on_every_screen(tmp_path, monkeypatch):
    today = date.today().isoformat()
    db, app = client_with(tmp_path, monkeypatch, [spend("a", today, "Book Barn", 20)[:-1] + (0,)], CARD)
    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")
        assert c.get("/api/inbox").json()["to_review"][0]["name"] == "Book Barn"
        assert c.get("/api/inbox").headers["cache-control"] == "no-store"
        c.post("/api/transactions/plaid/a", json={"display_name": "Books", "scope": "this"}, headers=H)
        assert c.get("/api/inbox").json()["to_review"][0]["name"] == "Books"
        assert c.get("/api/merchant-names").json()["names"] == ["Books"]
        assert c.get("/api/search?q=books").json()["title"] == "1 result"
        c.post("/api/transactions/plaid/a/review", json={"reviewed": True}, headers=H)
        assert c.get("/api/inbox").json()["to_review"] == []
        # Finished answers are only for a signed-in session.
        c.cookies.clear()
        assert c.get("/api/inbox").status_code == 401


def test_requests_at_the_same_time_agree(tmp_path, monkeypatch):
    db, app = client_with(tmp_path, monkeypatch, [spend(f"t{i}", (date.today() - timedelta(days=i)).isoformat(), "Book Barn", 20 + i)
                                                  for i in range(60)], CARD)
    with db.connect() as conn:
        conn.execute("INSERT INTO bills (name, match, amount, cadence) VALUES ('Books', 'book barn', 20, 'monthly')")
    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")
        paths = ["/api/inbox", "/api/bills", "/api/insights", "/api/search?q=book", "/api/accounts"]
        want, got, errors = {}, [], []

        def ask(p):
            try:
                r = c.get(p)
                got.append((p, r.status_code, r.content))
            except Exception as e:  # reported below: an exception in a thread is otherwise lost
                errors.append(repr(e))
        for n in range(4):
            c.post("/api/transactions/plaid/t1", json={"note": f"n{n}", "scope": "this"}, headers=H)
            threads = [threading.Thread(target=ask, args=(p,)) for p in paths * 2]
            [t.start() for t in threads]
            [t.join() for t in threads]
        for p in paths:
            want[p] = c.get(p).content
        assert not errors and all(s == 200 for _, s, _ in got)
        assert all(body == want[p] for p, _, body in got[-len(paths) * 2:])


class TwoBanks:
    """Each bank answers only once both have been asked, so syncing them one by one would hang."""

    def __init__(self, fail=None):
        self.asked, self.fail, self.both = set(), fail, asyncio.Event()

    async def accounts(self, token):
        self.asked.add(token)
        if len(self.asked) == 2:
            self.both.set()
        await asyncio.wait_for(self.both.wait(), 5)
        if token in (self.fail or {}):
            raise self.fail[token]
        return [{"account_id": token, "name": token, "type": "credit", "balances": {"current": 1}}]

    async def transactions_sync(self, token, cursor):
        return page(added=[{**txn(f"{token}-1", 5), "account_id": token}])


def two_banks(tmp_path):
    db = Database(tmp_path / "f.db")
    with db.connect() as conn:
        conn.execute("INSERT INTO plaid_items (item_id, access_token, institution) VALUES ('i1', 'a', 'Acme'), ('i2', 'b', 'Beta')")
    return db


def test_banks_sync_at_the_same_time(tmp_path):
    db = two_banks(tmp_path)
    r = asyncio.run(_sync(db, None))
    assert r == {"Acme": {"added": 1, "modified": 0, "removed": 0}, "Beta": {"added": 1, "modified": 0, "removed": 0}}


async def _sync(db, fail):
    return await sync_all(db, TwoBanks(fail))


def test_one_bank_failing_leaves_the_other(tmp_path):
    db = two_banks(tmp_path)
    r = asyncio.run(_sync(db, {"a": httpx.ConnectTimeout("slow")}))
    assert r["Acme"] == {"error": "ConnectTimeout"} and r["Beta"]["added"] == 1 and db.get_kv("last_sync_at")
    r = asyncio.run(_sync(db, {"b": PlaidError(400, {"error_code": "ITEM_LOGIN_REQUIRED"})}))
    assert r["Beta"] == {"error": "ITEM_LOGIN_REQUIRED"}
    with db.connect() as conn:
        assert dict(conn.execute("SELECT institution, status FROM plaid_items").fetchall()) == {"Acme": "ok", "Beta": "login_required"}


def test_no_bank_answering_is_an_error(tmp_path):
    db = two_banks(tmp_path)
    slow = {"a": httpx.ConnectTimeout("slow"), "b": httpx.ConnectTimeout("slow")}
    try:
        asyncio.run(_sync(db, slow))
        raise AssertionError("expected the timeout")
    except httpx.ConnectTimeout:
        pass
    assert db.get_kv("last_sync_at") is None  # nothing came in, so it doesn't say it synced


def test_outlier_lists_its_merchants(tmp_path):
    from app.insights import _breakdown
    m = {"shops": {"4": [("Sofa Store", 500.0, 1), ("Lamp Works", 90.0, 3), ("Book Barn", 20.0, 2), ("Pine Rugs", 10.0, 1),
                         ("Tin Cup", 9.0, 1), ("Paper Shop", 6.0, 1), ("Yarn Co", 4.0, 1), ("Returned Chair", -30.0, 1)]}}
    b = _breakdown(m, "4", 639.0)
    assert [(t["name"], t["count"]) for t in b["top"]] == [("Sofa Store", 1), ("Lamp Works", 3), ("Book Barn", 2), ("Pine Rugs", 1), ("Tin Cup", 1)]
    assert b["others"] == {"count": 2, "amount": 10.0} and _breakdown(m, "4", 609.0)["others"] is None
    m["shops"]["4"] = m["shops"]["4"][:5]  # five or fewer are all named
    assert len(_breakdown(m, "4", 629.0)["top"]) == 5 and _breakdown(m, "4", 629.0)["others"] is None
    assert _breakdown(m, "9", 10.0) is None


def test_credit_on_its_way_once_its_charge_is_on_the_card(tmp_path, monkeypatch):
    now = date.today().isoformat()
    db, app = client_with(tmp_path, monkeypatch, [], CARD)
    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")
        c.post("/api/credits", json={"name": "Club", "amount": 12, "account_id": "card", "match": "club credit"}, headers=H)

        def club():
            return c.get("/api/credits").json()["groups"][0]["items"][0]

        def add(tid, amount, pending, name="CLUB MEMBERSHIP"):
            with db.connect() as conn:
                conn.execute("INSERT INTO transactions (source, id, account_id, date, name, merchant, amount, pending) "
                             "VALUES ('plaid', ?, 'card', ?, ?, 'Club', ?, ?)", (tid, now, name, amount, pending))
        add("shop", 64.20, 0)                       # shopping there isn't the membership
        add("fee", 13.24, 1)                        # with tax, still pending
        assert "charged" not in club()              # only for one that comes on its own
        c.post(f"/api/credits/{club()['id']}", json={"auto": True}, headers=H)
        got = club()
        assert got["charged"]["pending"] is True and got["charged"]["amount"] == "$13.24" and got["done"] is False
        add("back", -13.24, 1, "CLUB CREDIT")       # the credit itself counts while still pending
        got = club()
        assert got["done"] is True and "charged" not in got


def test_payday_waits_for_the_paycheck(tmp_path):
    """Midnight of payday isn't being paid: the next payday starts once the deposit is there."""
    db = Database(tmp_path / "f.db")
    seed(db, [pay("p1", "2026-11-27", 2000), pay("p2", "2026-12-11", 2000)], accounts=BANK)
    with db.connect() as conn:
        conn.execute("INSERT INTO bills (name, match, amount, cadence, kind, is_payday) "
                     "VALUES ('Paycheck', 'acme payroll', 2000, 'biweekly', 'income', 1)")
        for name, due in (("Today", "2026-12-25"), ("Later", "2026-12-30")):
            conn.execute("INSERT INTO bills (name, match, amount, cadence, next_due_override) VALUES (?, ?, 10, 'monthly', ?)",
                         (name, name.lower(), due))

    def on(day):
        c = coverage(db, SEMI, date(2026, 12, day))
        return c["payday"], c["waiting"], [b["name"] for b in c["due"]]
    payday, following = date(2026, 12, 25), date(2027, 1, 8)
    assert on(24) == (payday, False, [])
    assert on(25) == (payday, True, ["Today"])      # it's payday, but the money isn't there
    assert on(28) == (payday, True, [])             # still late
    assert on(30) == (payday, True, ["Later"])      # what's due that day still comes out of this money
    assert coverage(db, SEMI, date(2027, 1, 5))["payday"] == following  # given up on after ten days
    with db.connect() as conn:                      # a small refund from the employer isn't the paycheck
        conn.execute("INSERT INTO transactions (source, id, account_id, date, name, merchant, amount, pending) "
                     "SELECT source, 'small', account_id, '2026-12-25', name, merchant, -40, 0 FROM transactions WHERE id='p2'")
    assert on(25)[:2] == (payday, True)
    with db.connect() as conn:                      # pending counts, and so does one with a lot extra in it
        conn.execute("UPDATE transactions SET amount=-5000, pending=1 WHERE id='small'")
    assert on(25)[:2] == (following, False) and on(25)[2] == ["Today", "Later"]
    with db.connect() as conn:                      # a day early too
        conn.execute("UPDATE transactions SET date='2026-12-24' WHERE id='small'")
    assert on(24)[:2] == (following, False) and on(25)[:2] == (following, False)


def test_automatic_credits_say_when_they_run_next(tmp_path, monkeypatch):
    rows = [("s1", "card", "2026-11-15", "STREAM CO", "Stream Co", 19.99, 0, "ENTERTAINMENT", "X", 1),
            ("s0", "card", "2026-10-15", "STREAM CO", "Stream Co", 19.99, 0, "ENTERTAINMENT", "X", 1),
            ("n1", "card", "2026-10-18", "NEWS CREDIT", "News Credit", -8, 0, "OTHER", "X", 1),
            ("n2", "card", "2026-11-19", "NEWS CREDIT", "News Credit", -8, 0, "OTHER", "X", 1)]
    db = Database(tmp_path / "f.db")
    seed(db, rows, accounts=CARD)
    with db.connect() as conn:
        conn.execute("INSERT INTO bills (name, match, amount, cadence, due_day) VALUES ('Stream Co', 'stream co', 19.99, 'monthly', 15)")
        for name, amount, auto in (("Stream", 10, 1), ("News", 8, 1), ("Never seen", 5, 1), ("By hand", 5, 0)):
            conn.execute("INSERT INTO credits (name, account_id, amount, period, match, auto) VALUES (?, 'card', ?, 'month', ?, ?)",
                         (name, amount, f"{name.lower()} credit", auto))

    def on(day):
        found = {c["name"]: cc.next_time(c, bill_status(db, day), day) for c in cc.status(db, day)}
        return {n: (r["date"].isoformat(), r["about"]) if r else None for n, r in found.items()}
    got = on(date(2026, 12, 10))
    assert got == {"Stream": ("2026-12-15", False), "News": ("2026-12-19", True), "Never seen": None, "By hand": None}
    assert on(date(2026, 12, 22))["News"] == ("2026-12-19", True)  # past, and it hasn't come
    assert on(date(2026, 11, 20))["News"] == ("2026-12-19", True)  # came this month, so next month's


def test_credits_answer_has_the_next_run(tmp_path, monkeypatch):
    from datetime import timedelta
    last = date.today() - timedelta(days=5)
    db, app = client_with(tmp_path, monkeypatch, [("s1", "card", last.isoformat(), "STREAM CO", "Stream Co", 19.99, 0, "ENTERTAINMENT", "X", 1)], CARD)
    with db.connect() as conn:
        conn.execute("INSERT INTO bills (name, match, amount, cadence) VALUES ('Stream Co', 'stream co', 19.99, 'monthly')")
        conn.execute("INSERT INTO credits (name, account_id, amount, period, match, auto) VALUES ('Stream', 'card', 10, 'month', 'stream credit', 1)")
    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")
        got = c.get("/api/credits").json()["groups"][0]["items"][0]["next"]
        due = bill_status(db, main_today())[0]["next_due"]
        assert got == {"text": f"Next on {due:%b} {due.day}", "to_come": due <= cc.bounds("month", main_today())[1]}


def main_today():
    from datetime import datetime
    from zoneinfo import ZoneInfo
    return datetime.now(ZoneInfo("America/Los_Angeles")).date()
