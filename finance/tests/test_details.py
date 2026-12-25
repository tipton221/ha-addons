"""Names, dates and amounts at their edges: what is matched, counted, sorted and said."""
import subprocess
from datetime import date, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from test_app import H, client_with, seed  # first: it puts the app on the path
from test_server_scripts import SERVER, Sandbox
from test_sync import Bank, buy, day, db, edit, rows  # noqa: F401  (db is a fixture)

import app.main as main
from app import credits as cc
from app.bills import normalize
from app.db import Database
from app.ledger import group_by_date, list_transactions, move_nameless_rule, resolve
from app.loans import payments
from app.refunds import check_refunds
from app.sync import PACIFIC
from app.transit import in_transit

CARD = [("card", "Card A", "credit", 100, None)]
BANK = [("chk", "Checking", "depository", 1000, 1000), *CARD]
TODAY = datetime.now(PACIFIC).date


def t(tid, amount, shop, on, account="card", category="GENERAL_MERCHANDISE", reviewed=1, pending=0):
    return (tid, account, on, shop.upper(), shop, amount, pending, category, "X", reviewed)


@pytest.fixture
def site(tmp_path, monkeypatch):
    """site(rows, accounts) is the app over those rows, signed in."""
    opened = []

    def make(rows, accounts=BANK):
        database, app = client_with(tmp_path, monkeypatch, rows, accounts)
        c = TestClient(app).__enter__()
        c.cookies.set("finance_session", "tok")
        c.headers.update(H)
        opened.append(c)
        return database, c
    yield make
    for c in opened:
        c.__exit__(None, None, None)


# ---------------------------------------------------------------- names

def test_a_renamed_category_keeps_its_transactions(site):
    database, c = site([t("r", 60, "Noodle House", day(1), category="FOOD_AND_DRINK"),
                        t("m", 25, "Card Payment", day(1), "chk", "TRANSFER_OUT"), t("s", 9, "Toy Town", day(1))])
    edit(database, "r", pending_amount=50)
    cats = {x["name"]: x for x in c.get("/api/categories").json()["categories"]}
    for old, new in (("Restaurants", "Eating out"), ("Transfers and payments", "Moves"), ("Shopping", "Stuff")):
        body = {"id": cats[old]["id"], "name": new, "color": "blue", "kind": cats[old]["kind"]}
        assert c.post("/api/categories", json=body).status_code == 200
    got = {x["id"]: x for x in resolve(database, list_transactions(database))}
    assert {k: v["category_info"]["name"] for k, v in got.items()} == {"r": "Eating out", "m": "Moves", "s": "Stuff"}
    assert got["r"]["tip_info"]["amount"] == 10  # still a restaurant
    assert c.get("/api/search?q=a").json()["sums"].endswith("not counting 1 transfer")
    counts = {x["name"]: x["count"] for x in c.get("/api/accounts").json()["categories"]}
    assert (counts["Eating out"], counts["Moves"], counts["Stuff"], counts["Other"]) == (1, 1, 1, 0)
    # A new category with the old name is another one.
    assert c.post("/api/categories", json={"name": "Restaurants", "color": "red"}).status_code == 200
    assert resolve(database, list_transactions(database, where="t.id='r'"))[0]["category_info"]["name"] == "Eating out"


def test_shops_without_letters_are_told_apart(site):
    assert normalize("24") == "24" and normalize("7-11 #123") == "7-11 #123" and normalize("Corner Cafe 24") == "corner cafe"
    assert normalize("Autopay") == "autopay" and normalize("") == ""
    database, c = site([t("a", 40, "24", day(2)), t("b", 5, "365", day(2)), t("c", 7, "Cafe", day(2))])
    with database.connect() as conn:
        conn.execute("INSERT INTO merchant_rules (merchant_key, display_name) VALUES ('', 'Gas')")
        move_nameless_rule(conn)
        move_nameless_rule(conn)
    assert rows(database, "display_name", "merchant_rules", "merchant_key") == {"24": "Gas", "365": "Gas"}
    c.post("/api/transactions/plaid/b", json={"display_name": "Snacks", "scope": "merchant"})
    names = {x["id"]: x["display_name"] for x in resolve(database, list_transactions(database))}
    assert names == {"a": "Gas", "b": "Snacks", "c": "Cafe"}


@pytest.mark.parametrize("typed, found", [
    ("barneys", "a"), ("Barney’s", "a"), ("barney's", "a"), ("BARNEY'S B", "a"), ("7 eleven", "b"), ("7-eleven", "b"),
    ("a.b", "c"), ("barneys | eleven", "ab"), ("'", "a"), ("%", ""), ("…", "")])
def test_search_without_punctuation(site, typed, found):
    _, c = site([t("a", 1, "Barney's Books", day(3)), t("b", 2, "7-Eleven", day(2)), t("c", 3, "A.B Shop", day(1))])
    got = c.get("/api/search", params={"q": typed}).json()
    assert sorted(x["id"] for g in got["groups"] for x in g["items"]) == sorted(found)


def test_another_order_looks_at_everything(site):
    many = [t(f"n{i}", 10 + i / 100, "Corner Cafe", day(1)) for i in range(120)]
    _, c = site([t("old", 900, "Big Shop", day(400)), t("first", 1, "Aardvark", day(500)), *many])

    def first(sort):
        d = c.get("/api/search", params={"sort": sort}).json()
        items = [x for g in d["groups"] for x in g["items"]]
        assert len(items) == 100 and not d["searched"]
        return items[0]["id"], d["title"]
    assert first("largest") == ("old", "Largest transactions")
    assert first("oldest") == ("first", "Oldest transactions")
    assert first("smallest") == ("first", "Smallest transactions")
    assert first("name") == ("first", "First transactions")
    assert first("date") == ("n119", "Latest transactions")


# ---------------------------------------------------------------- dates and amounts

def test_a_few_days_ago_is_a_weekday_in_january_too():
    now = date(2027, 1, 2)
    label = lambda d: group_by_date([{"date": d}], now)[0][0]
    assert label("2026-12-30") == "Wednesday, December 30" and label("2027-01-01") == "Yesterday"
    assert label("2026-12-20") == "December 20, 2026"
    at = datetime(2027, 1, 2, 9, tzinfo=PACIFIC)
    assert main.shortdate("2026-12-30", at) == "Dec 30" and main.shortdate("2026-12-20", at) == "Dec 20, 2026"
    assert main.shortdate("2027-01-03", datetime(2026, 12, 30, 9, tzinfo=PACIFIC)) == "Jan 3"


def test_what_is_taken_off_has_one_minus_at_most(site):
    _, c = site([], [("chk", "Checking", "depository", 1000, 1000), ("card", "Card A", "credit", -25, None)])
    values = {r["label"]: r["value"] for r in c.get("/api/bills").json()["coverage"]["rows"]}
    assert values == {"Cash": "$1,000.00", "Card balances": "$25.00", "Pending card charges": "$0.00",
                      "Bills due before payday": "$0.00"}


def test_a_tip_is_offered_only_on_something_bought(site):
    database, c = site([t("eat", 40, "Noodle House", day(1), category="FOOD_AND_DRINK"), t("tv", 11, "Stream Plus", day(1)),
                        t("in", -40, "Someone", day(1), "chk", "INCOME"), t("rent", 900, "Maple Rent", day(1), "chk"),
                        t("move", 25, "Card Payment", day(1), "chk", "TRANSFER_OUT")])
    cats = {x["name"]: x["id"] for x in c.get("/api/categories").json()["categories"]}
    c.post("/api/transactions/plaid/tv", json={"category_id": cats["Subscriptions"]})
    c.post("/api/bills", json={"name": "Rent", "amount": "900", "cadence": "monthly", "match": "maple rent"})
    assert {x: c.get(f"/api/transactions/plaid/{x}").json()["tips"] for x in ("eat", "tv", "in", "rent", "move")} == {
        "eat": True, "tv": False, "in": False, "rent": False, "move": False}


def credit(database, **values):
    with database.connect() as conn:
        conn.execute(f"INSERT INTO credits ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()))


def test_a_credit_counts_for_the_period_of_its_purchase(tmp_path):
    database = Database(tmp_path / "f.db")
    seed(database, [t("buy", 180, "Bistro Example", "2026-12-28"), t("got", -100, "Bistro Example Credit", "2027-01-05")], accounts=CARD)
    credit(database, name="Dining", account_id="card", amount=100, period="quarter", match="bistro credit")
    now = lambda: cc.status(database, date(2027, 1, 20))[0]
    assert (now()["used"], now()["left"]) == (0, 100)
    # A purchase of this quarter uses this quarter's, also in its first days.
    seed(database, [t("buy2", 120, "Bistro Example", "2027-01-01"), t("got2", -100, "Bistro Example Credit", "2027-01-08")], accounts=[])
    assert now()["used"] == 100
    # Last year's credit was used already: what comes in January is this year's.
    seed(database, [t("early", -100, "Bistro Example Credit", "2026-11-02")], accounts=[])
    with database.connect() as conn:
        conn.execute("DELETE FROM transactions WHERE id IN ('buy2', 'got2')")
    assert now()["used"] == 100


@pytest.mark.parametrize("amount, used, told", [(20, 18.5, False), (20, 14, True), (3, 0, True), (200, 190, False), (200, 175, True)])
def test_no_reminder_for_a_dollar_or_two(tmp_path, amount, used, told):
    database = Database(tmp_path / "f.db")
    seed(database, [t("a", -used, "Stream Credit", "2026-12-10")] if used else [], accounts=CARD)
    credit(database, name="Streaming", account_id="card", amount=amount, match="stream credit")
    assert bool(cc.soon(cc.status(database, date(2026, 12, 28)))) is told


# ---------------------------------------------------------------- refunds and loans

def test_a_refund_gives_back_about_all_of_the_charge(db):  # noqa: F811
    bank, today = Bank(), TODAY()
    bank.sync(db, buy("big", 200, "Shoe Barn", ago=6), buy("small", 30, "Shoe Barn", ago=5), buy("two", 90, "Toy Town", ago=6))
    for tid in ("big", "small", "two"):
        edit(db, tid, refund_due=day(-9))
    # The small one's refund doesn't close the big one, and half of a refund closes nothing.
    bank.sync(db, buy("r1", -30, "Shoe Barn", ago=2), buy("r2", -45, "Toy Town", ago=2))
    assert check_refunds(db, today)["found"] == 1 and rows(db, "refund_id")["small"] == "r1"
    # The other half, first pending: both are its refund, also once that one has posted.
    bank.sync(db, buy("r3p", -40, "Toy Town", ago=1, pending=True), buy("r4", -195, "Shoe Barn", ago=1))
    assert check_refunds(db, today)["found"] == 2
    bank.sync(db, buy("r3", -40, "Toy Town", ago=1, pending_id="r3p"), removed=["r3p"])
    assert {k: v for k, v in rows(db, "refund_id").items() if v} == {"small": "r1", "two": "r2 r3", "big": "r4"}
    # None of them counts for another charge.
    bank.sync(db, buy("later", 45, "Toy Town", ago=3))
    edit(db, "later", refund_due=day(-9))
    assert check_refunds(db, today)["found"] == 0


def test_a_higher_loan_payment_still_counts(site):
    pay = lambda tid, amount, on, shop="Loan Servicer": t(tid, amount, shop, on, "chk", "LOAN_PAYMENTS")
    database, _ = site([pay("m1", 250, day(80)), pay("m2", 250, day(50)), pay("m3", 340, day(20)),
                        pay("no", 340, day(19)), pay("else", 340, day(18), "Car Loan"), pay("wait", 340, day(1))])
    with database.connect() as conn:
        bill = conn.execute("INSERT INTO bills (name, match, amount) VALUES ('Loan', 'loan servicer', 250)").lastrowid
        conn.execute("UPDATE transactions SET bill_id=0 WHERE id='no'")  # "not a bill"
        conn.execute("UPDATE transactions SET pending=1 WHERE id='wait'")
    assert [p["id"] for p in payments(database, bill, day(90))] == ["m1", "m2", "m3"]


def test_deleting_a_bill_lets_go_of_what_used_it(site):
    database, c = site([])
    bill = c.post("/api/bills", json={"name": "Loan Servicer", "amount": "250", "cadence": "monthly"}).json()["id"]
    c.post("/api/bills", json={"name": "Rent", "amount": "900", "cadence": "monthly"})
    loan = c.post("/api/loans", json={"name": "Student loan", "balance": "9,000", "day": day(2), "rate": "3", "payment": "250",
                                      "bill_id": str(bill)}).json()["id"]
    with database.connect() as conn:
        conn.execute("UPDATE accounts SET contribution_bill=? WHERE account_id='chk'", (bill,))
    assert {b["name"]: b["used_by"] for b in c.get("/api/bills").json()["bills"]} == {
        "Loan Servicer": ["Checking", "Student loan"], "Rent": []}
    assert c.post(f"/api/bills/{bill}/delete").status_code == 200
    assert rows(database, "bill_id", "loans", "account_id") == {loan: None}
    assert rows(database, "contribution_bill", "accounts", "account_id")["chk"] is None


# ---------------------------------------------------------------- the Inbox

def test_only_the_posted_charges_on_screen_are_dismissed(site):
    database, c = site([t(x, 5, "Cafe", day(1)) for x in ("a", "b", "c")])
    at = (datetime.now(PACIFIC) - timedelta(hours=1)).astimezone(main.timezone.utc).isoformat(timespec="seconds")
    for tid in ("a", "b"):
        edit(database, tid, posted_at=at)
    listed = lambda: sorted(x["id"] for x in c.get("/api/inbox").json()["posted"])
    assert listed() == ["a", "b"]
    edit(database, "c", posted_at=at)  # posts while the list is open
    assert c.post("/api/posted/seen", json={"ids": ["a", "b"]}).status_code == 200 and listed() == ["c"]
    assert c.post("/api/posted/seen").status_code == 200 and listed() == []  # an older app: everything


def test_the_inbox_says_what_is_wrong_with_a_bank(site, monkeypatch):
    database, c = site([])
    now = datetime.now(main.timezone.utc)
    with database.connect() as conn:
        conn.executemany("INSERT INTO plaid_items (item_id, access_token, institution, status, ends_at, investments, last_sync_at) "
                         "VALUES (?, 'x', ?, ?, ?, ?, ?)",
                         [("1", "Bank One", "login_required", None, None, now.isoformat()),
                          ("2", "Bank Two", "ok", day(-3), None, now.isoformat()),
                          ("3", "Bank Three", "ok", None, "consent", now.isoformat()),
                          ("4", "Bank Four", "ok", None, None, (now - timedelta(days=2)).isoformat())])
    notices = c.get("/api/inbox").json()["notices"]
    assert [(n["text"].split(" since ")[0].split(" on ")[0], n["urgent"]) for n in notices] == [
        ("Bank One stopped syncing", True), ("Bank Two stops syncing", False),
        ("Bank Three stopped sharing investments", False), ("Nothing new from Bank Four", False)]
    banks = {x["id"]: x for x in c.get("/api/accounts").json()["connections"]}
    assert {k: (v["ok"], v["urgent"]) for k, v in banks.items() if k != "i1"} == {
        "1": (False, True), "2": (False, False), "3": (True, False), "4": (True, False)}
    three = banks["3"]
    assert three["ok"] and three["trouble"].startswith("Stopped sharing investments") and three["add_investments"] == "Allow investments"


def test_payments_in_transit_are_worked_out_once(site, monkeypatch):
    from app import transit
    database, c = site([t("a", 5, "Cafe", day(1), reviewed=0)])
    seen, real = [], transit._in_transit
    monkeypatch.setattr(transit, "_in_transit", lambda *a: seen.append(a[1]) or real(*a))
    c.get("/api/inbox")
    assert seen == [TODAY()]
    in_transit(database, TODAY())["items"].append("mine")  # a caller's own copy
    assert in_transit(database, TODAY())["items"] == [] and len(seen) == 1
    edit(database, "a", note="changed")
    in_transit(database, TODAY())
    assert len(seen) == 2


@pytest.mark.parametrize("sql, index", [
    ("SELECT COUNT(*) FROM transactions WHERE source='plaid' AND reviewed=0", "transactions_review"),
    ("SELECT COUNT(*) AS n FROM transactions WHERE source='plaid' AND pending=1", "transactions_pending"),
    ("UPDATE transactions SET reviewed=1 WHERE source='plaid' AND reviewed=0 AND transfer_peer='x'", "transactions_peer")])
def test_what_is_asked_all_the_time_reads_few_rows(tmp_path, sql, index):
    with Database(tmp_path / "f.db").connect() as conn:
        assert index in " ".join(r["detail"] for r in conn.execute(f"EXPLAIN QUERY PLAN {sql}"))


def test_mark_all_reviewed_takes_the_other_side_along(site):
    database, c = site([t(x, 5, "Cafe", day(1), reviewed=0) for x in ("a", "b", "c", "d")])
    edit(database, "a", transfer_peer="b")
    edit(database, "b", transfer_peer="a")
    assert c.post("/api/inbox/review-all", json={"ids": ["a", "c"]}).json()["count"] == 2
    assert rows(database) == {"a": 1, "b": 1, "c": 1, "d": 0}


# ---------------------------------------------------------------- setting up again

def test_setup_again_leaves_the_code_cleared(tmp_path):
    s, etc = Sandbox(tmp_path), tmp_path / "systemd"
    etc.mkdir()
    s.script(s.base / "setup.sh", (s.base / "setup.sh").read_text().replace("/etc/systemd/system", str(etc)))
    for name in ("git", "curl", "apt-get"):
        s.script(s.bin / name, "#!/bin/bash\n")
    (s.base / "src" / ".git").mkdir()
    (s.base / "src" / "server").mkdir()
    for name in ("update.sh", "status.sh", "restore.sh"):
        s.script(s.base / "src" / "server" / name, "#!/bin/bash\n")
    s.script(s.base / "src" / "server" / "restart.sh", "#!/bin/bash\n")
    options = s.data / "options.json"

    def setup(code, again=True):
        typed = "\n".join((["y"] if again else []) + ["https://finance.example.com", "", "", "", *code, "", "", "", ""]) + "\n"
        r = subprocess.run([str(s.base / "setup.sh")], input=typed, env=s.env, capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        return main.json.loads(options.read_text())["setup_code"]
    # A new server insists on a code.
    assert setup(["", "short", "a long enough code"], again=False) == "a long enough code"
    database = Database(s.db)
    assert setup(["-", "another long code"]) == "another long code"  # no passkey yet
    with database.connect() as conn:
        conn.execute("INSERT INTO passkeys (credential_id, public_key) VALUES (x'01', x'02')")
    assert setup(["-"]) == "" and setup([""]) == ""
