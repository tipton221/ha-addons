"""When a bill or a paycheck is next, and which charges are its own."""
from datetime import date, datetime

from fastapi.testclient import TestClient

from test_app import H, client_with, seed  # first: it puts the app on the path
from test_answers import BANK, SEMI, add_bill, pay, shop

from app.bills import bill_status, coverage
from app.db import Database
from app.ledger import list_transactions, resolve


def bills_on(db, *day):
    return {b["name"]: b for b in bill_status(db, date(*day))}


def on_day(monkeypatch, *day):
    """The server's clock, at noon in Seattle that day."""
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(*day, 12, tzinfo=tz)
    monkeypatch.setattr("app.main.datetime", Clock)


def test_a_charge_in_the_next_month_is_for_the_due_date_near_it(tmp_path):
    """A bill due on the 31st often posts on the 1st. That was taken for the new month's, and it skipped one."""
    cases = [  # day of the month, charges, today, next
        (31, ["2026-11-30", "2027-01-01"], (2027, 1, 5), (2027, 1, 31)),
        (31, ["2026-11-30", "2027-01-04"], (2027, 2, 10), (2027, 2, 28)),   # and the next one is due as well
        (30, ["2026-10-30", "2026-12-01"], (2026, 12, 5), (2026, 12, 30)),
        (28, ["2027-01-28", "2027-03-01"], (2027, 3, 5), (2027, 3, 28)),
        (26, ["2026-11-27", "2027-01-02"], (2027, 1, 5), (2027, 1, 26)),
        (31, ["2027-01-31", "2027-02-28"], (2027, 3, 2), (2027, 3, 31)),    # February doesn't move it to the 28th
        (1, ["2026-12-01", "2026-12-24"], (2026, 12, 26), (2027, 2, 1)),    # a week early is January's
        (1, ["2026-12-01", "2026-12-17"], (2026, 12, 26), (2027, 1, 1)),    # an extra payment isn't
        (15, ["2026-12-15", "2027-01-15"], (2027, 1, 16), (2027, 2, 15)),
        (None, ["2026-12-04", "2027-01-05"], (2027, 1, 6), (2027, 2, 5)),   # no set day: it follows the charges
    ]
    for n, (day, charges, today, following) in enumerate(cases):
        db = Database(tmp_path / f"{n}.db")
        seed(db, [shop(str(i), d, "City Phone", 80) for i, d in enumerate(charges)], accounts=BANK)
        add_bill(db, "City Phone", 80, due_day=day)
        assert bills_on(db, *today)["City Phone"]["next_due"] == date(*following), (day, charges)
    db = Database(tmp_path / "year.db")
    seed(db, [shop("y", "2027-01-02", "Card Fee", 95)], accounts=BANK)
    add_bill(db, "Card Fee", 95, "yearly", due_day=30)
    assert bills_on(db, 2027, 1, 5)["Card Fee"]["next_due"] == date(2027, 12, 30)


def test_moving_one_payment_leaves_the_ones_after_it(tmp_path, monkeypatch):
    """A next date picked in the editor is for one payment. The schedule goes on from the date it had."""
    before = [shop("a", "2026-11-05", "City Phone", 80), shop("b", "2026-12-05", "City Phone", 80)]
    january, february, march = date(2027, 1, 5), date(2027, 2, 5), date(2027, 3, 5)

    def moved(name, to, *came, by=(2026, 12, 24)):
        """The bill's date moved on by, then these charges."""
        (tmp_path / name).mkdir()
        db, app = client_with(tmp_path / name, monkeypatch, before, BANK)
        add_bill(db, "City Phone", 80, due_day=5)
        on_day(monkeypatch, *by)
        c = TestClient(app)
        c.cookies.set("finance_session", "tok")
        form = c.get("/api/bills").json()["bills"][0]["form"]
        assert form["next_due"] is None
        assert c.post("/api/bills", json={**form, "id": 1, "next_due": to}, headers=H).status_code == 200
        seed(db, [shop(f"c{i}", day, "City Phone", 80) for i, day in enumerate(came)])
        return db, c

    def due(db, *day):
        return bills_on(db, *day)["City Phone"]["next_due"]
    db, c = moved("waits", "2027-01-12")
    assert due(db, 2026, 12, 24) == due(db, 2027, 1, 6) == due(db, 2027, 1, 19) == date(2027, 1, 12)
    assert bills_on(db, 2027, 1, 13)["City Phone"]["late"]
    assert due(db, 2027, 1, 20) == february                      # a week late: the next one, on its own day
    assert c.get("/api/bills").json()["bills"][0]["form"]["next_due"] == "2027-01-12"
    seed(db, [shop("c", "2027-01-13", "City Phone", 80)])        # charged about when you said
    assert due(db, 2027, 1, 14) == february
    on_day(monkeypatch, 2027, 1, 14)
    shown = c.get("/api/bills").json()["bills"][0]
    assert shown["next"] == "2027-02-05" and shown["form"]["next_due"] is None  # nothing is moved any more
    assert c.post("/api/bills", json={**shown["form"], "id": 1, "name": "City Phone"}, headers=H).status_code == 200
    seed(db, [shop("d", "2027-02-04", "City Phone", 80)])
    assert due(db, 2027, 2, 6) == march
    assert {t["id"] for t in resolve(db, list_transactions(db, limit=0), date(2027, 2, 6)) if t["bill"]} == {"a", "b", "c", "d"}

    assert due(moved("anyway", "2027-01-12", "2027-01-05")[0], 2027, 1, 6) == february   # charged on its own day after all
    assert due(moved("far", "2027-01-25", "2027-01-25")[0], 2027, 1, 26) == february
    assert due(moved("early", "2026-12-28", "2026-12-28")[0], 2026, 12, 29) == february
    # Both charged: the first was the one you moved, so the second, near the picked date, is the next.
    assert due(moved("once", "2027-01-28", "2027-01-05", "2027-01-31")[0], 2027, 2, 1) == march
    assert due(moved("late", "2027-01-08", by=(2027, 1, 6))[0], 2027, 1, 7) == date(2027, 1, 8)  # moved while it was late

    db, c = moved("undone", "2027-01-12")
    form = c.get("/api/bills").json()["bills"][0]["form"]
    assert c.post("/api/bills", json={**form, "id": 1, "next_due": None}, headers=H).status_code == 200
    assert due(db, 2026, 12, 25) == january                      # Follow the schedule

    db = Database(tmp_path / "older.db")                         # picked with the version before
    seed(db, before + [shop("c", "2027-01-12", "City Phone", 80), shop("d", "2027-02-05", "City Phone", 80)], accounts=BANK)
    add_bill(db, "City Phone", 80, due_day=5, next_due_override="2027-01-12")
    assert due(db, 2027, 2, 6) == march


def test_a_date_picked_for_a_bill_never_charged(tmp_path):
    db = Database(tmp_path / "f.db")
    seed(db, [], accounts=BANK)
    add_bill(db, "Card Fee", 95, "yearly", next_due_override="2027-03-31")
    assert bills_on(db, 2027, 1, 5)["Card Fee"]["next_due"] == date(2027, 3, 31)
    seed(db, [shop("a", "2027-04-02", "Card Fee", 95)])
    assert bills_on(db, 2027, 4, 5)["Card Fee"]["next_due"] == date(2028, 3, 31)


def test_the_last_day_to_pay_keeps_its_day(tmp_path, monkeypatch):
    """Paid any time in a window: the deadline on the 31st stays the last day of the month, and saving the
    bill again doesn't change it."""
    db, app = client_with(tmp_path, monkeypatch, [shop("a", "2026-08-20", "State Tax", 300)], BANK)
    add_bill(db, "State Tax", 300, "quarterly", window_months=1, next_due_override="2026-08-31")
    on_day(monkeypatch, 2026, 9, 5)
    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")
        form = c.get("/api/bills").json()["bills"][0]["form"]
        assert form["next_due"] == "2026-11-30"
        assert c.post("/api/bills", json={**form, "id": 1, "date_varies": True}, headers=H).status_code == 200
    seed(db, [shop("b", "2026-11-20", "State Tax", 300), shop("c", "2027-02-20", "State Tax", 300)])
    assert bills_on(db, 2027, 3, 5)["State Tax"]["next_due"] == date(2027, 5, 31)


def test_a_paycheck_twice_a_month(tmp_path, monkeypatch):
    """Paydays on the 10th and the 25th, not every 14 days from the last deposit, and 24 of them a year."""
    db, app = client_with(tmp_path, monkeypatch, [pay("p1", "2026-11-24", 2400), pay("p2", "2026-12-09", 2600),
                                                  pay("p3", "2026-12-23", 2500)], BANK)
    add_bill(db, "Acme Payroll", 2500, "biweekly", kind="income", varies=1, is_payday=1)
    add_bill(db, "Water", 40, next_due_override="2027-01-08")
    on_day(monkeypatch, 2026, 12, 28)
    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")

        def income():
            return c.get("/api/bills").json()["income"][0]

        def save(**change):
            return c.post("/api/bills", json={**income()["form"], "id": 1, **change}, headers=H).status_code
        assert income()["next"] == "2027-01-06" and coverage(db, SEMI, date(2026, 12, 28))["due"] == []
        assert save(cadence="semimonthly", days=[25, 10]) == 200
        d = c.get("/api/bills").json()
        assert d["income"][0]["next"] == "2027-01-11"                  # the 10th is a Sunday
        assert d["income"][0]["subtitle"].startswith("Twice a month · next Jan 11")
        assert d["paydays"]["paycheck"]["text"].startswith("Twice a month") and d["income_monthly"].startswith("≈ +$5,000.00")
        assert [b["name"] for b in d["due"]["items"]] == ["Water"]     # it was after the guessed payday
        assert (income()["form"]["cadence"], income()["form"]["days"]) == ("semimonthly", [10, 25])
        assert save(days=[5, 20]) == 200 and save(days=None) == 200    # an app that doesn't know the days keeps them
        assert income()["form"]["days"] == [5, 20] and income()["next"] == "2027-01-05"
        for wrong in ([10], [10, 10], [0, 15], [15, 32], [5, 15, 25]):
            assert save(days=wrong) == 400
        assert save(days=[10, 25]) == 200

    def on(*day):
        found = coverage(db, SEMI, date(*day))
        return found["payday"], found["waiting"]
    payday, following = date(2027, 1, 11), date(2027, 1, 25)
    assert on(2026, 12, 28) == on(2027, 1, 10) == (payday, False)
    assert on(2027, 1, 11) == on(2027, 1, 14) == (payday, True)        # it waits for the money
    seed(db, [pay("p4", "2027-01-07", 2500)])                          # a few days early is still that payday
    assert on(2027, 1, 7) == on(2027, 1, 12) == (following, False)
    seed(db, [pay("p5", "2027-01-27", 2500)])                          # and so is a couple of days late
    assert on(2027, 1, 28) == (date(2027, 2, 10), False)
    tagged = {t["id"] for t in resolve(db, list_transactions(db, limit=0), date(2027, 1, 28)) if t["bill"]}
    assert tagged == {"p1", "p2", "p3", "p4", "p5"}


def test_a_new_price_is_not_an_ended_bill(tmp_path):
    """A price more than 10% up was no charge of the bill: it read as ended, and the offer went away."""
    db = Database(tmp_path / "f.db")
    seed(db, [shop(f"s{m}", f"2026-{m:02d}-12", "Stream Co", 15.49) for m in (9, 10, 11)]
         + [shop("s12", "2026-12-12", "Stream Co", 17.99), shop("other", "2026-12-20", "Stream Co", 12.00)], accounts=BANK)
    add_bill(db, "Stream Co", 15.49, due_day=12)

    def on(*day):
        b = bills_on(db, *day)["Stream Co"]
        return b["last_date"], b["next_due"], b["stale"], (b["price_change"] or {}).get("to")
    january = date(2027, 1, 12)
    assert on(2026, 12, 13) == on(2026, 12, 23) == on(2027, 1, 11) == ("2026-12-12", january, False, 17.99)
    assert [b["name"] for b in coverage(db, SEMI, date(2027, 1, 11))["due"]] == ["Stream Co"]
    assert on(2027, 1, 23) == ("2026-12-12", date(2027, 2, 12), True, None)  # now it has ended
    seed(db, [shop("s13", "2027-01-13", "Stream Co", 17.99)])
    assert on(2027, 1, 23) == ("2027-01-13", date(2027, 2, 12), False, 17.99)  # still offered after a second month
    with db.connect() as conn:
        conn.execute("UPDATE bills SET price_ignored=17.99")
    assert on(2027, 1, 23) == ("2027-01-13", date(2027, 2, 12), False, None)   # Ignore only stops the offer
    # One order at a store isn't its membership's new price, and income goes up as well.
    db = Database(tmp_path / "g.db")
    seed(db, [shop("m1", "2026-10-12", "Bulkmart", 14.99), shop("m2", "2026-11-12", "Bulkmart", 14.99),
              shop("o1", "2026-11-28", "Bulkmart", 19.00), shop("r1", "2026-11-03", "Room Share", -500),
              shop("r2", "2026-12-03", "Room Share", -600)], accounts=BANK)
    add_bill(db, "Bulkmart", 14.99)
    add_bill(db, "Room Share", 500, kind="income")
    found = bills_on(db, 2026, 12, 24)
    assert found["Bulkmart"]["last_date"] == "2026-11-12" and found["Bulkmart"]["stale"] and not found["Bulkmart"]["price_change"]
    assert found["Room Share"]["last_date"] == "2026-12-03" and not found["Room Share"]["stale"]


def test_two_bills_at_one_merchant_each_have_their_own_charges(tmp_path):
    """A charge belongs to one bill, the one whose amount and day are closest, however the bills are stored."""
    def told_apart(name, bills, charges, today):
        """Each bill's (last charge, next date) and the charges tagged with it, the same in either order."""
        found = []
        for n, order in enumerate((bills, bills[::-1])):
            db = Database(tmp_path / f"{name}{n}.db")
            seed(db, [(f"{d} {a}", "chk", d, "BIG STORE", "Big Store", a, 0, "ENTERTAINMENT", "X", 1) for d, a in charges], accounts=BANK)
            for b in order:
                add_bill(db, b["name"], b["amount"], match="big store", **{k: v for k, v in b.items() if k not in ("name", "amount")})
            tags = {}
            for t in resolve(db, list_transactions(db, limit=0), date(*today)):
                tags.setdefault(t["bill"]["name"] if t["bill"] else None, []).append(t["id"][:10])
            found.append({k: (b["last_date"], b["next_due"], b["stale"], sorted(tags.get(k, []))) for k, b in bills_on(db, *today).items()})
        assert found[0] == found[1]
        return found[0]
    fifths, twentieths = [f"2026-{m:02d}-05" for m in (10, 11, 12)], [f"2026-{m:02d}-20" for m in (9, 10, 11)]
    music = ("2026-12-05", date(2027, 1, 5), False, fifths)
    space = ("2026-11-20", date(2026, 12, 20), False, twentieths)
    # Close in price: the 9.99 on December 5 isn't the 10.99 due on the 20th.
    assert told_apart("close", [dict(name="Cloud space", amount=10.99, due_day=20), dict(name="Music", amount=9.99, due_day=5)],
                      [(d, 9.99) for d in fifths] + [(d, 10.99) for d in twentieths], (2026, 12, 16)) == {"Cloud space": space, "Music": music}
    # The same price: the day tells.
    assert told_apart("same", [dict(name="A plan", amount=9.99, due_day=20), dict(name="B plan", amount=9.99, due_day=5)],
                      [(d, 9.99) for d in fifths + twentieths], (2026, 12, 16)) == {"A plan": space, "B plan": music}
    # A usage bill doesn't take the plan next to it.
    usage = told_apart("usage", [dict(name="Usage", amount=60, varies=1, due_day=18), dict(name="Plan", amount=30, due_day=6)],
                       [(d, 30.0) for d in fifths] + [("2026-10-20", 48.0), ("2026-11-20", 72.0)], (2026, 12, 16))
    assert usage["Usage"][3] == ["2026-10-20", "2026-11-20"] and usage["Plan"][3] == fifths
    # A new price on one of them is still that one's.
    risen = told_apart("risen", [dict(name="Cloud space", amount=10.99, due_day=20), dict(name="Music", amount=9.99, due_day=5)],
                       [(d, 9.99) for d in fifths[:2]] + [(fifths[2], 11.99)] + [(d, 10.99) for d in twentieths], (2026, 12, 16))
    assert risen["Music"][:2] == music[:2] and risen["Cloud space"] == space
