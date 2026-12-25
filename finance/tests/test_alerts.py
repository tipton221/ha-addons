"""What the phone is told, once each, and that nothing is lost when it can't be sent."""
import asyncio
import hashlib
import json
import time
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from fastapi.testclient import TestClient
from jwt.algorithms import ECAlgorithm

from test_app import H, make_settings, seed  # first: it puts the app on the path
from test_sync import LOADED, Bank, acct, buy, day, rows

import app.main as main
from app import alerts, apns
from app.db import Database
from app.ledger import pair_transfers, set_no_transfer
from app.plaid import PlaidError
from app.sync import CLOSED, PACIFIC, sync_all
from app.transit import in_transit


class Phone:
    """Stands in for Apple: takes messages while it's on."""

    def __init__(self):
        self.on, self.got = True, []

    async def send(self, _db, message, skip="", client=None):
        await asyncio.sleep(0.01)  # long enough for two syncs to meet
        if self.on:
            self.got.append(message)
        return int(self.on)

    def titles(self):
        return [m["title"] for m in self.got]


@pytest.fixture
def phone(monkeypatch):
    phone = Phone()

    async def send(_self, *a, **k):
        return await phone.send(*a, **k)
    monkeypatch.setattr(apns.APNs, "send", send)
    return phone


def server(tmp_path, monkeypatch, bank=None, device=True, **more):
    """(database, app), with one bank that has synced before and one phone."""
    app_settings = make_settings(tmp_path, monkeypatch, public_url="https://finance.example.com", plaid_client_id="c",
                                 plaid_secret="s")
    db = Database(tmp_path / "finance.db")
    db.set_kv("inbox_initialized", "1")
    db.set_kv("bills_detected", "1")
    seed(db, [])
    with db.connect() as conn:
        conn.execute("UPDATE plaid_items SET cursor='c0', update_status=?, webhook='https://finance.example.com/plaid/webhook'",
                     (LOADED,))
        if device:
            conn.execute("INSERT INTO apns_devices (token) VALUES ('ab')")
    return db, main.create_app(app_settings, plaid=bank or Bank(), background_sync=False, **more)


def wait(done, what="that"):
    for _ in range(200):
        if done():
            return
        time.sleep(0.02)
    raise AssertionError(f"never saw {what}")


def client(app):
    c = TestClient(app)
    c.cookies.set("finance_session", "tok")
    return c


def synced(c):
    """A sync, with the alerts that follow it in the background done."""
    before = len(done)
    r = c.post("/api/sync", headers=H)
    wait(lambda: len(done) > before, "the alerts")
    return r


done: list = []


@pytest.fixture(autouse=True)
def watch_alerts(monkeypatch):
    done.clear()
    real = alerts.Alerts.send

    async def send(self, *kinds):
        r = await real(self, *kinds)
        if not kinds:
            done.append(r)
        return r
    monkeypatch.setattr(alerts.Alerts, "send", send)


def test_an_alert_that_could_not_be_sent_goes_out_later(tmp_path, monkeypatch, phone):
    bank = Bank()
    db, app = server(tmp_path, monkeypatch, bank)
    bank.pages = [{**page_of(buy("t1", 20, "Corner Cafe")), "transactions_update_status": LOADED}]
    with client(app) as c:
        phone.on = False
        synced(c)
        assert phone.got == [] and not rows(db, "id", "push_told") and db.get_kv("apns_badge") is None
        phone.on = True
        synced(c)
        assert phone.titles() == ["Corner Cafe"] and phone.got[0]["badge"] == 1 and db.get_kv("apns_badge") == "1"
        synced(c)
        assert len(phone.got) == 1


def page_of(*added):
    return {"added": list(added), "modified": [], "removed": [], "next_cursor": "c1", "has_more": False}


def test_without_a_phone_nothing_counts_as_told(tmp_path, monkeypatch, phone):
    bank = Bank()
    db, app = server(tmp_path, monkeypatch, bank, device=False)
    bank.pages = [{**page_of(buy("t1", 20)), "transactions_update_status": LOADED}]
    with client(app) as c:
        synced(c)
        assert phone.got == [] and not rows(db, "id", "push_told")
        # Turning them on: what's waiting is on screen already, so only what comes after is news.
        assert c.post("/api/apns/register", json={"token": "cd" * 32}, headers=H).status_code == 200
        synced(c)
        assert phone.got == []


def test_two_syncs_at_once_tell_it_once():
    async def run():
        told, sent = set(), []

        async def send(message):
            await asyncio.sleep(0.01)
            sent.append(message["title"])
            return 1
        a = alerts.Alerts(send, lambda: True)

        @a.source("x")
        def find():
            return None if "x" in told else ({"title": "X"}, lambda: told.add("x"))

        @a.source("broken")
        def broken():
            raise ValueError("no")
        await asyncio.gather(a.send(), a.send(), a.send("x"))
        return sent
    assert asyncio.run(run()) == ["X"]


def test_later_tries_come_less_often(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr(alerts.time, "monotonic", lambda: now[0])

    async def run():
        ok = [0]

        async def send(message):
            return ok[0]
        a = alerts.Alerts(send, lambda: True)
        a.source("x")(lambda: ({"title": "X"}, lambda: None))
        waits = []
        for _ in range(6):
            await a.send()
            assert not a.retry.due
            t = now[0]
            while not a.retry.due:
                now[0] += 30
            waits.append(now[0] - t)
        ok[0] = 1
        await a.send("x")
        assert a.retry.due  # one kind that went out says nothing about the others
        await a.send()
        assert not a.retry.due and not a.retry.waiting
        return waits
    assert asyncio.run(run()) == [60, 300, 900, 3600, 3600, 3600]


def test_apple_is_asked_again_when_it_is_busy_or_silent(tmp_path, monkeypatch):
    monkeypatch.setattr(apns, "RETRY_WAITS", (0, 0))
    key = ec.generate_private_key(ec.SECP256R1())
    (tmp_path / "apns.p8").write_bytes(key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    push = apns.APNs(tmp_path / "apns.p8", "KEY1234567", "TEAM123456.com.example.finance")
    db = Database(tmp_path / "f.db")
    with db.connect() as conn:
        conn.execute("INSERT INTO apns_devices (token) VALUES ('ab')")
    seen, answers = [], []

    def apple(request):
        seen.append(request)
        a = answers.pop(0)
        if a is None:
            raise httpx.ConnectError("down")
        return httpx.Response(a, json={"reason": "BadPath"} if a == 400 else None)

    def send(message, *said):
        seen.clear()
        answers[:] = said
        return asyncio.run(push.send(db, message, client=httpx.AsyncClient(transport=httpx.MockTransport(apple))))
    assert send({"title": "T"}, None, 503, 200) == 1 and len(seen) == 3
    assert send({"title": "T"}, 429, 200) == 1
    assert send({"title": "T"}, 500, None, 503) == 0 and len(seen) == 3
    assert send({"title": "T"}, 400) == 0 and len(seen) == 1            # asking again wouldn't help
    # Purchases replace each other; a reminder keeps to itself, and to its own thread.
    send({"title": "T", "kind": "transactions"}, 200)
    assert seen[0].headers["apns-collapse-id"] == "finance" and json.loads(seen[0].content)["aps"]["thread-id"] == "finance"
    ids = [alerts.alert_id("credits", keys) for keys in (["1:2026-12-01", "2:2026-12-01"], ["2:2026-12-01", "1:2026-12-01"], ["1:x"])]
    assert ids[0] == ids[1] != ids[2] and len(ids[0].encode()) <= 64
    send({"title": "T", "kind": "credits", "id": ids[0]}, 200)
    assert seen[0].headers["apns-collapse-id"] == ids[0] and json.loads(seen[0].content)["aps"]["thread-id"] == "credits"


def test_the_badge_and_clearing_share_a_connection(tmp_path, monkeypatch):
    push = apns.APNs(tmp_path / "apns.p8", "KEY1234567", "TEAM123456.com.example.finance")
    (tmp_path / "apns.p8").write_text("key")
    calls = []

    async def post(self, db, payload, push_type, priority, collapse, skip, client):
        calls.append((push_type, payload, client))
        return 1
    monkeypatch.setattr(apns.APNs, "_post", post)
    assert asyncio.run(push.settle(None, 3)) == 1 and [c[0] for c in calls] == ["alert"]
    calls.clear()
    assert asyncio.run(push.settle(None, 0)) == 1 and [c[0] for c in calls] == ["alert", "background"]
    assert calls[0][2] is calls[1][2] and calls[1][1]["finance"] == {"badge": 0, "clear": True}


def ago(**kw):
    return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat()


def test_a_bank_that_stops_syncing_is_told_whatever_the_reason(tmp_path, monkeypatch, phone):
    monkeypatch.setattr(main, "LATE_GRACE", 0)

    class Busy(Bank):
        trouble = None

        async def accounts(self, token):
            if self.trouble:
                raise PlaidError(400, {"error_code": self.trouble})
            return await super().accounts(token)
    bank = Busy()
    db, app = server(tmp_path, monkeypatch, bank)
    with client(app) as c:
        # An error at Plaid's or the bank's end isn't something to fix, and isn't shown as such.
        bank.trouble = "INTERNAL_SERVER_ERROR"
        edit_item(db, last_sync_at=ago(hours=1))
        synced(c)
        connection = c.get("/api/accounts").json()["connections"][0]
        assert connection["ok"] and connection["trouble"] is None and c.get("/api/inbox").json()["attention"] == 0
        assert phone.got == []
        # Half a day of it is.
        edit_item(db, last_sync_at=ago(hours=13))
        synced(c)
        assert phone.titles() == ["Bank hasn't synced"] and "Nothing new since" in phone.got[0]["body"]
        connection = c.get("/api/accounts").json()["connections"][0]
        assert connection["ok"] and connection["trouble"].startswith("Nothing new since ")
        synced(c)
        assert len(phone.got) == 1
        # A sign-in is. It stays that way when the next answer is some other error.
        bank.trouble = "ITEM_LOGIN_REQUIRED"
        synced(c)
        bank.trouble = "INTERNAL_SERVER_ERROR"
        synced(c)
        assert phone.titles()[1:] == ["Bank needs you to sign in"]
        d = c.get("/api/inbox").json()
        assert d["attention"] == 1 and d["attention_names"] == ["Bank"] and d["badges"]["accounts"] == 1
        connection = c.get("/api/accounts").json()["connections"][0]
        assert not connection["ok"] and connection["trouble"] == "Stopped syncing. Sign in again"
        bank.trouble = None
        synced(c)
        assert c.get("/api/accounts").json()["connections"][0]["trouble"] is None and len(phone.got) == 2


def edit_item(db, **values):
    with db.connect() as conn:
        conn.execute(f"UPDATE plaid_items SET {', '.join(f'{k}=?' for k in values)}", tuple(values.values()))


def test_a_total_outage_is_noticed_between_syncs(tmp_path, monkeypatch, phone):
    """Plaid can't be reached at all: every sync fails before the alerts, so the loop looks by itself."""
    monkeypatch.setattr(main, "BADGE_CHECK_SECONDS", 0.02)
    monkeypatch.setattr(main, "LATE_CHECK_SECONDS", 0)
    db, _ = server(tmp_path, monkeypatch)
    edit_item(db, last_sync_at=ago(days=2))
    settings = make_settings(tmp_path, monkeypatch, plaid_client_id="c", plaid_secret="s")
    with client(main.create_app(settings, plaid=Bank())):
        time.sleep(0.3)
        assert phone.got == []  # it has just started, and the first sync is still to come
    monkeypatch.setattr(main, "LATE_GRACE", 0)
    with client(main.create_app(settings, plaid=Bank())):
        wait(lambda: phone.got, "the alert")
        time.sleep(0.2)
    assert phone.titles() == ["Bank hasn't synced"] and phone.got[0]["id"].startswith("late-")


class HookBank(Bank):
    """A bank whose webhooks are signed, as Plaid's are."""

    def __init__(self, *accounts):
        super().__init__(*accounts)
        self.key, self.syncs = ec.generate_private_key(ec.SECP256R1()), 0

    async def webhook_key(self, key_id):
        return json.loads(ECAlgorithm.to_jwk(self.key.public_key())) | {"kid": "k1", "alg": "ES256", "expired_at": None}

    async def set_webhook(self, token, url):
        pass

    async def accounts(self, token):
        self.syncs += 1
        return await super().accounts(token)

    def post(self, c, **message):
        body = json.dumps({"item_id": "i1", **message}).encode()
        token = jwt.encode({"iat": int(time.time()), "request_body_sha256": hashlib.sha256(body).hexdigest()}, self.key,
                           algorithm="ES256", headers={"kid": "k1"})
        assert c.post("/plaid/webhook", content=body, headers={"Plaid-Verification": token}).status_code == 200


def test_a_bank_that_will_stop_says_so_ahead(tmp_path, monkeypatch, phone):
    monkeypatch.setattr(main, "WEBHOOK_DELAY", 0)
    bank = HookBank()
    db, app = server(tmp_path, monkeypatch, bank)
    end = datetime.now(PACIFIC).date() + timedelta(days=5)
    said = end.strftime("%b %-d") + ("" if end.year == datetime.now(PACIFIC).year else f", {end.year}")
    with client(app) as c:
        bank.post(c, webhook_type="ITEM", webhook_code="PENDING_DISCONNECT", disconnect_time=f"{end}T20:00:00Z")
        wait(lambda: phone.got and done, "the alert")
        assert phone.got[0]["body"] == f"Bank stops syncing on {said}. Open Settings to sign in again."
        assert rows(db, "ends_at", "plaid_items", "item_id") == {"i1": end.isoformat()}  # the sync since worked
        connection = c.get("/api/accounts").json()["connections"][0]
        assert not connection["ok"] and connection["trouble"] == f"Sign in by {said}, or it stops syncing"
        assert c.post("/api/plaid/updated", json={"item_id": "i1"}, headers=H).status_code == 200
        assert c.get("/api/accounts").json()["connections"][0]["ok"]
    assert len(phone.got) == 1
    soon = (datetime.now(PACIFIC).date() + timedelta(days=main.ENDS_AFTER_DAYS)).isoformat()
    assert main.ending_day({}) == main.ending_day({"disconnect_time": None}) == main.ending_day({"disconnect_time": "?"}) == soon
    assert main.ending_day({"consent_expiration_time": "2027-01-01T03:00:00Z"}) == "2026-12-31"
    edit_item(db, ends_at=day(1))  # the day went by, and it still syncs
    with client(app) as c:
        assert c.get("/api/accounts").json()["connections"][0]["ok"]


def test_a_webhook_during_a_sync_leads_to_another(tmp_path, monkeypatch):
    monkeypatch.setattr(main, "WEBHOOK_DELAY", 0)

    class Slow(HookBank):
        async def accounts(self, token):
            found = await super().accounts(token)
            await asyncio.sleep(0.15)
            return found
    bank = Slow()
    _, app = server(tmp_path, monkeypatch, bank)
    news = dict(webhook_type="TRANSACTIONS", webhook_code="SYNC_UPDATES_AVAILABLE")
    with client(app) as c:
        bank.post(c, **news)
        wait(lambda: bank.syncs == 1, "the sync")
        bank.post(c, **news)
        bank.post(c, **news)
        wait(lambda: bank.syncs == 2, "another sync")
        time.sleep(0.4)
        assert bank.syncs == 2  # one covers both


def test_an_account_its_bank_stopped_listing_is_told_once(tmp_path, monkeypatch, phone):
    bank = Bank(acct(), acct("trip", "Trip", "depository", 50.0, "2002"))
    db, app = server(tmp_path, monkeypatch, bank)
    with client(app) as c:
        synced(c)
        bank.listed.pop()
        synced(c)
        assert phone.got == []  # it may be back tomorrow
        gone = datetime.now(PACIFIC) - timedelta(days=1, hours=1)
        with db.connect() as conn:
            conn.execute("UPDATE accounts SET missing_since=? WHERE account_id='trip'", (gone.isoformat(timespec="seconds"),))
        synced(c)
        synced(c)
        assert phone.titles() == ["Bank no longer lists Trip"]
        accounts = {a["id"]: a for a in c.get("/api/accounts").json()["accounts"]}
        assert accounts["trip"]["connection"].startswith(CLOSED) and accounts["card"]["note"] is None
        assert accounts["trip"]["note"].startswith(f"Its bank stopped listing it on {gone:%b} {gone.day}")
        db.set_kv("closed_told", "[]")
        with db.connect() as conn:
            conn.execute("UPDATE accounts SET missing_since=? WHERE account_id='trip'", ((gone - timedelta(days=9)).isoformat(),))
        synced(c)
        assert len(phone.got) == 1  # no longer news


# ---------------------------------------------------------------- transfers

ACCOUNTS = [("chk", "Everyday", "depository", 900.0, 900.0), ("sav", "Savings Co", "depository", 100.0, 100.0),
            ("card", "Card A", "credit", 50.0, None)]
MOVE = ("TRANSFER_OUT", "TRANSFER_OUT_ACCOUNT_TRANSFER")
IN = ("TRANSFER_IN", "TRANSFER_IN_ACCOUNT_TRANSFER")


def put(tid, account, ago, amount, category, name="ONLINE TRANSFER", pending=0):
    return (tid, account, day(ago), name, None, amount, pending, *category, 1)


def peers(db):
    return {k: v for k, v in rows(db, "transfer_peer").items() if v}


def test_a_card_purchase_is_never_a_transfer(tmp_path):
    db = Database(tmp_path / "f.db")
    seed(db, [put("buy", "card", 3, 40.0, ("GENERAL_MERCHANDISE", "X"), "SHOP"), put("in", "chk", 3, -40.0, IN),
              put("pay", "chk", 2, 75.0, MOVE), put("paid", "card", 2, -75.0, ("LOAN_PAYMENTS", "LOAN_PAYMENTS_CREDIT_CARD_PAYMENT"))],
         accounts=ACCOUNTS)
    with db.connect() as conn:  # paired by an earlier version
        conn.execute("UPDATE transactions SET transfer_peer='in' WHERE id='buy'")
        conn.execute("UPDATE transactions SET transfer_peer='buy' WHERE id='in'")
        assert pair_transfers(conn) == 1
        assert pair_transfers(conn) == 0
    assert peers(db) == {"pay": "paid", "paid": "pay"}
    # Nor does a deposit wait for one: it goes by what earlier deposits like it were paired with.
    with db.connect() as conn:
        conn.execute("UPDATE transactions SET transfer_peer='pay' WHERE id='in'")
        conn.execute("UPDATE transactions SET account_id='card' WHERE id='pay'")
    seed(db, [put("in2", "chk", 1, -30.0, IN), put("buy2", "card", 1, 30.0, MOVE, "SHOP")])
    assert in_transit(db, datetime.now(PACIFIC).date())["items"] == []


def test_a_paycheck_is_never_a_transfer(tmp_path):
    db = Database(tmp_path / "f.db")
    seed(db, [put("out", "sav", 1, 500.0, MOVE), put("pay", "chk", 1, -500.0, ("INCOME", "INCOME_WAGES"))], accounts=ACCOUNTS)
    with db.connect() as conn:
        conn.execute("INSERT INTO bills (id, name, match, amount, cadence, next_due_override, kind) "
                     "VALUES (7, 'Pay', 'work', 500, 'monthly', NULL, 'income')")
        conn.execute("UPDATE transactions SET bill_id=7 WHERE id='pay'")
        assert pair_transfers(conn) == 0
        conn.execute("UPDATE transactions SET bill_id=NULL WHERE id='pay'")
        assert pair_transfers(conn) == 1


def test_not_a_transfer_stays_that_way(tmp_path, monkeypatch):
    db, app = server(tmp_path, monkeypatch)
    seed(db, [put("out", "chk", 2, 60.0, MOVE), put("in", "sav", 2, -60.0, IN)], accounts=ACCOUNTS)
    with db.connect() as conn:
        pair_transfers(conn)
    with client(app) as c:
        d = c.get("/api/transactions/plaid/out").json()
        assert d["transfer"] == {"account": "Savings Co", "out": True} and d["no_transfer"] is False
        assert c.post("/api/transactions/plaid/out", json={"no_transfer": True}, headers=H).status_code == 200
        d = c.get("/api/transactions/plaid/out").json()
        assert d["transfer"] is None and d["no_transfer"] is True and peers(db) == {}
        seed(db, [put("real", "chk", 1, 60.0, MOVE)])  # the deposit's real other side
        with db.connect() as conn:
            pair_transfers(conn)
        assert peers(db) == {"in": "real", "real": "in"}
        c.post("/api/transactions/plaid/real", json={"no_transfer": True}, headers=H)
        c.post("/api/transactions/plaid/out", json={"no_transfer": False}, headers=H)
        assert peers(db) == {"in": "out", "out": "in"} and rows(db, "no_transfer") == {"out": None, "in": None, "real": 1}


@pytest.mark.parametrize("together", [True, False], ids=["same sync", "later sync"])
def test_not_a_transfer_is_kept_when_the_charge_posts(tmp_path, together):
    db = Database(tmp_path / "f.db")
    seed(db, [])
    with db.connect() as conn:
        conn.execute("UPDATE plaid_items SET cursor='c0', update_status=?", (LOADED,))
    bank = Bank(acct("chk", "Everyday", "depository"))
    bank.sync(db, buy("p1", 60, "Pay App", pending=True, account="chk"))
    with db.connect() as conn:
        set_no_transfer(conn, "p1", True)
    if together:
        bank.sync(db, buy("t1", 60, "Pay App", account="chk"), removed=["p1"])
    else:
        bank.sync(db, removed=["p1"])
        bank.sync(db, buy("t1", 60, "Pay App", account="chk"))
    assert rows(db, "no_transfer") == {"t1": 1}
