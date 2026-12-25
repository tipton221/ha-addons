"""Version 2.2.69: month reviews, Search in plain words, and the Claude key and spending limit.
Claude is a stand-in here: nothing is sent anywhere."""
import json
from datetime import date, datetime
from types import SimpleNamespace as NS

import anthropic
import httpx2
import pytest
from fastapi.testclient import TestClient

from test_app import H, seed, signed_in_client  # first: it puts the app on the path

from app import ask, reviews
from app.claude import MODEL, Claude, clean
from app.db import Database
from app.insights import monthly
from app.ledger import list_transactions, resolve, seed_categories

CARD = [("card", "Card A", "credit", 100.0, None)]


class FakeClaude:
    """Answers with what it's given, and keeps what it was asked."""

    def __init__(self, *answers, stop="end_turn"):
        self.answers, self.stop, self.asked = list(answers), stop, []
        self.beta = NS(messages=NS(create=self.create))

    def with_options(self, **_):
        return self

    async def create(self, **kw):
        self.asked.append(kw)
        a = self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]
        if isinstance(a, Exception):
            raise a
        return NS(content=[NS(type="thinking"), NS(type="text", text=json.dumps(a))], stop_reason=self.stop,
                  usage=NS(input_tokens=1000, output_tokens=500, iterations=None))


def history(db):
    rows, n = [], 0
    def add(day, name, amount, cat="GENERAL_MERCHANDISE"):
        nonlocal n
        n += 1
        rows.append((f"t{n}", "card", day, name.upper(), name, amount, 0, cat, "X", 1))
    for m in ("2026-06", "2026-07", "2026-08", "2026-09"):
        add(f"{m}-01", "Old Flat", 1000, "RENT_AND_UTILITIES")
        add(f"{m}-12", "Corner Market", 200, "FOOD_AND_DRINK")
    add("2026-10-03", "Big Van Movers", 1500)
    add("2026-10-04", "New Flat", 1800, "RENT_AND_UTILITIES")
    add("2026-10-12", "Corner Market", 210, "FOOD_AND_DRINK")
    seed(db, rows, accounts=CARD)
    return rows


ANSWER = {"headline": "You moved, which brought movers and a new rent.",
          "reasons": [{"title": "The move.", "text": "Movers cost $1,500. That is about $1,234 more. It was 40% of the month.", "lines": [1, 2, 99, 2]},
                      {"title": "Old rent stopped", "text": "Your old flat is gone \u2014 nothing charged there.", "lines": [3, 1]}],
          "watch": ["Your new rent repeats every month.", "Expect $9,999 more."]}


def review_of(db, m, today, out=ANSWER, noted=None):
    rows = resolve(db, list_transactions(db, limit=0))
    c = reviews.compare(reviews.entries(db, rows), m, today)
    text = reviews.prompt(c, monthly(db, rows, today)["months"][-1], noted or {}, [])
    return c, text, reviews.build(out, c, text)


def test_reasons_add_up_and_made_up_amounts_are_dropped(tmp_path):
    db = Database(tmp_path / "f.db")
    history(db)
    c, text, r = review_of(db, "2026-10", date(2026, 11, 20), noted={"2026-10": "Moved to a new city", "2026-01": "Too old"})
    # The first month on record is left out of what's usual, since it may start partway through.
    assert c["before"] == ["2026-07", "2026-08", "2026-09"] and c["spent"] == 3510 and round(c["usual"]) == 1200
    assert [x["name"] for x in c["lines"]] == ["New Flat", "Big Van Movers", "Old Flat", "Corner Market"]
    assert "Moved to a new city" in text and "Too old" not in text
    assert [x["title"] for x in r["reasons"]] == ["The move", "Old rent stopped"]
    assert [x["change"] for x in r["reasons"]] == [3300, -1000]     # a line counts once, and line 99 isn't one
    assert r["reasons"][0]["text"] == "Movers cost $1,500."          # not the made-up amount or the percentage
    assert r["reasons"][1]["text"] == "Your old flat is gone, nothing charged there."
    assert round(sum(x["change"] for x in r["reasons"]) + r["other"], 2) == r["change"] == 2310
    assert r["watch"] == ["Your new rent repeats every month."]


def test_current_month_compares_the_same_days(tmp_path):
    db = Database(tmp_path / "f.db")
    history(db)
    c, text, r = review_of(db, "2026-10", date(2026, 10, 5))
    assert c["partial"] and round(c["usual"]) == 1000 and "days 1 to 5" in text  # groceries come on the 12th


def test_no_review_without_enough_history(tmp_path):
    db = Database(tmp_path / "f.db")
    history(db)
    rows = reviews.entries(db, resolve(db, list_transactions(db, limit=0)))
    assert reviews.compare(rows, "2026-07", date(2026, 11, 20)) is None
    assert reviews.compare(rows, "2026-09", date(2026, 11, 20)) is not None


def test_reviews_are_written_once_until_something_changes(tmp_path):
    import asyncio
    db = Database(tmp_path / "f.db")
    history(db)
    fake = FakeClaude(ANSWER)
    claude = Claude(db, tmp_path / "claude.key", lambda: "2026-11", fake)
    rv = reviews.Reviews(db, claude)

    def due(today):
        rows = resolve(db, list_transactions(db, limit=0))
        return rv.due(reviews.entries(db, rows), monthly(db, rows, today)["months"], today, ["Club, $50 due December 1"])

    jobs = due(date(2026, 11, 20))
    assert [j["m"] for j in jobs] == ["2026-10", "2026-09"][:len(jobs)]
    assert "Coming up" in jobs[0]["text"] and all("Coming up" not in j["text"] for j in jobs[1:])
    for j in jobs:
        assert asyncio.run(rv.write(j, "2026-11-20"))
    assert due(date(2026, 11, 20)) == [] == due(date(2026, 11, 21))
    with db.connect() as conn:
        conn.execute("UPDATE transactions SET amount=1700 WHERE amount=1800")
    assert due(date(2026, 11, 20)) == []                                  # already written that day
    assert [j["m"] for j in due(date(2026, 11, 21))] == ["2026-10"]
    reviews.set_note(db, "2026-10", "Moved")
    assert [j["m"] for j in due(date(2026, 11, 20))] == ["2026-10"]       # a note doesn't wait
    # Sonnet at $2 and $10 per million tokens: 1,000 in and 500 out is $0.007.
    assert claude.usage()["insights"] == pytest.approx(0.007 * len(jobs))
    assert fake.asked[0]["model"] == MODEL and fake.asked[0]["output_config"]["effort"] == "medium"


def test_answers_that_cannot_be_used_stop_after_three_days(tmp_path):
    """They cost money too: one a day and three in all, until the month's notes change or it ends."""
    import asyncio
    db = Database(tmp_path / "f.db")
    history(db)
    fake = FakeClaude(ANSWER, stop="max_tokens")
    claude = Claude(db, tmp_path / "claude.key", lambda: "2026-10", fake)

    def sync(day):
        """What a sync right after a restart asks for, and what October's card says then."""
        rv, rows, n = reviews.Reviews(db, claude), resolve(db, list_transactions(db, limit=0)), len(fake.asked)
        flow = monthly(db, rows, day)["months"]
        for job in rv.due(reviews.entries(db, rows), flow, day, []):
            assert asyncio.run(rv.write(job, day.isoformat()))     # it goes on with the next month
        return len(fake.asked) - n, rv.why_not("2026-10", [m["m"] for m in flow if m["cats"]], reviews.notes(db), day)
    tomorrow = "Claude couldn't finish this month. It tries again tomorrow."
    assert sync(date(2026, 10, 12)) == (1, tomorrow) and sync(date(2026, 10, 12)) == (0, tomorrow)
    assert sync(date(2026, 10, 13)) == (1, tomorrow)
    fake.stop, fake.answers = "end_turn", [{"headline": "", "reasons": [], "watch": []}]   # whole, with nothing in it
    done = (0, "Claude tried 3 times and couldn't explain this month. Add or change the note below to ask again.")
    assert sync(date(2026, 10, 14)) == (1, done[1])
    assert [sync(date(2026, 10, d)) for d in range(15, 32)] == [done] * 17
    assert sync(date(2026, 11, 1)) == (1, tomorrow)                # the month ended, so it's a new question
    reviews.set_note(db, "2026-10", "Moved")
    assert sync(date(2026, 11, 1)) == (1, tomorrow)                # and a note doesn't wait
    fake.answers = [ANSWER]
    assert sync(date(2026, 11, 2))[0] == 1 and "2026-10" in reviews.saved(db) and reviews.failed(db) == {}


def test_a_month_without_a_review_says_why(tmp_path, monkeypatch):
    import time

    from app.main import create_app
    from test_app import insights_clock, make_settings
    signed_in_client(tmp_path, monkeypatch)
    db = Database(tmp_path / "finance.db")
    history(db)
    seed(db, [("n1", "card", "2026-11-04", "NEW FLAT", "New Flat", 1800, 0, "RENT_AND_UTILITIES", "X", 1),
              ("n2", "card", "2026-11-12", "CORNER MARKET", "Corner Market", 90, 0, "FOOD_AND_DRINK", "X", 1),
              ("d1", "card", "2026-12-01", "NEW FLAT", "New Flat", 1800, 0, "RENT_AND_UTILITIES", "X", 1)], accounts=[])
    insights_clock(monkeypatch, 2026, 12, 3)
    fake = FakeClaude(anthropic.APIConnectionError(request=httpx2.Request("POST", "http://x")))
    app = create_app(make_settings(tmp_path, monkeypatch), background_sync=False, claude_client=fake)

    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")

        def why(asked, path="/api/claude", body=None):
            c.post(path, json=body or {}, headers=H)
            for _ in range(100):
                if len(fake.asked) >= asked and not c.get("/api/claude").json()["writing"]:
                    assert len(fake.asked) == asked
                    return {m["m"]: m["no_review"] for m in c.get("/api/insights").json()["months"]}
                time.sleep(0.05)
            raise AssertionError("still writing")
        months = why(1)                                            # it stops when nobody answers
        assert months["2026-11"] == months["2026-10"] == "Couldn't reach Claude. It tries again after the next sync."
        assert months["2026-12"] == "Claude looks at a new month from the 5th on."
        assert months["2026-07"] == "There are too few months before this one to compare it with."
        fake.answers, fake.stop = [ANSWER], "max_tokens"
        months = why(3)                                            # an answer that can't be used doesn't stop the others
        assert months["2026-11"] == months["2026-10"] == "Claude couldn't finish this month. It tries again tomorrow."
        fake.stop = "end_turn"
        months = why(4, "/api/insights/note", {"m": "2026-11", "text": "First month in the new flat"})
        assert months["2026-11"] is None and months["2026-10"] is not None
        db.set_kv("claude_usage", json.dumps({"2026-12": {"insights": 10.0}}))
        months = why(4)
        assert months["2026-10"] == "This month's $10 for Claude is used up. It goes on next month."
        assert set(why(4, body={"insights": False}).values()) == {None}


def test_limit_switches_and_failures(tmp_path):
    import asyncio
    db = Database(tmp_path / "f.db")
    claude = Claude(db, tmp_path / "claude.key", lambda: "2026-11", FakeClaude({"a": 1}))
    go = lambda f="search": asyncio.run(claude.ask(f, "s", "u", {}, "low", 100, 5.0))  # noqa: E731
    assert go() == {"a": 1}
    claude.set_settings({"search": False, "other": True})
    assert go() is None and go("insights") == {"a": 1}
    db.set_kv("claude_usage", json.dumps({"2026-11": {"insights": 10.0}}))
    assert go("insights") is None
    db.set_kv("claude_usage", "{}")
    claude._client = FakeClaude({"a": 1}, stop="max_tokens")
    assert go("insights") is None and "max_tokens" in claude.last_error and claude.usage()["insights"] > 0
    claude._client = FakeClaude(anthropic.APIConnectionError(request=httpx2.Request("POST", "http://x")))
    assert go("insights") is None and claude.last_error == "Couldn't reach Claude"


def test_the_real_sdk_sends_what_we_mean(tmp_path):
    """Through the actual client, with the network replaced: the request's shape and headers."""
    import asyncio
    seen = {}

    def server(request):
        seen.update(body=json.loads(request.content), beta=request.headers.get("anthropic-beta"))
        return httpx2.Response(200, json={
            "id": "m", "type": "message", "role": "assistant", "model": MODEL, "stop_reason": "end_turn", "stop_sequence": None,
            "content": [{"type": "text", "text": "{\"ok\": true}"}],
            "usage": {"input_tokens": 1000, "output_tokens": 100, "iterations": [
                {"type": "message", "input_tokens": 1000, "output_tokens": 0, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0},
                {"type": "fallback_message", "input_tokens": 1000, "output_tokens": 100, "cache_read_input_tokens": 0, "cache_creation_input_tokens": 0}]}})

    db = Database(tmp_path / "f.db")
    client = anthropic.AsyncAnthropic(api_key="made-up", http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(server)))
    claude = Claude(db, tmp_path / "claude.key", lambda: "2026-11", client)
    assert asyncio.run(claude.ask("search", "s", "u", ask.SCHEMA, "low", 4000, 13.0)) == {"ok": True}
    assert seen["body"]["fallbacks"] == "default" and "server-side-fallback-2026-07-01" in seen["beta"]
    assert seen["body"]["output_config"]["format"]["type"] == "json_schema" and "thinking" not in seen["body"]
    assert claude.usage()["search"] == pytest.approx((2000 * 2 + 100 * 10) / 1e6)  # both attempts


def test_question_becomes_filters(tmp_path):
    cats, accts = [{"id": 7, "name": "Dining"}, {"id": 9, "name": "Travel"}], [{"account_id": "card", "label": "Card A"}]
    out = {"found": True, "say": "Dining \u2013 over $50", "words": "", "categories": [1, 5, 1], "accounts": [1], "start": "2026-12-31",
           "end": "2026-10-01", "min": 1250, "max": 0, "flow": "out", "only": ["pending"], "sort": "largest"}
    assert ask.filters(out, cats, accts) == [("start", "2026-10-01"), ("end", "2026-12-31"), ("min", "1,250.00"), ("flow", "out"),
                                             ("pending", "1"), ("account", "card"), ("category", "7"), ("sort", "largest")]
    assert ask.filters({**out, "start": "October", "min": -4, "sort": "nope"}, cats, accts)[0] == ("end", "2026-10-01")
    assert clean("a \u2014 b, 3\u20135") == "a, b, 3-5"


def test_app_search_notes_and_key(tmp_path, monkeypatch):
    c = TestClient(signed_in_client(tmp_path, monkeypatch))
    c.cookies.set("finance_session", "tok")
    db = Database(tmp_path / "finance.db")
    seed(db, [("a", "card", "2026-10-02", "UBER TRIP", "Uber", 20, 0, "X", "X", 1), ("b", "card", "2026-10-03", "LYFT RIDE", "Lyft", 15, 0, "X", "X", 1),
              ("d", "card", "2026-10-04", "BOOKS", "Books", 9, 0, "X", "X", 1)], accounts=CARD)
    assert c.get("/api/search?q=uber+|+lyft").json()["title"] == "2 results"
    assert c.get("/api/search").json()["ask"] is False
    assert c.post("/api/search/ask", json={"text": "rides"}, headers=H).status_code == 400
    s = c.get("/api/claude").json()
    assert s["configured"] is False and s["limit"] == "$10" and "key" not in json.dumps(s).replace("key_", "")

    async def accepted(self, key):
        self.key_path.write_text(key)
        return None if key == "good" else "Anthropic didn't accept that key."
    monkeypatch.setattr(Claude, "set_key", accepted)
    assert c.post("/api/claude/key", json={"key": "bad"}, headers=H).status_code == 400
    assert "good" not in c.post("/api/claude/key", json={"key": " good "}, headers=H).text
    assert c.get("/api/search").json()["ask"] is True
    fake = FakeClaude({"found": True, "say": "Rides", "words": "uber | lyft", "categories": [], "accounts": [], "start": "", "end": "",
                       "min": 0, "max": 0, "flow": "out", "only": [], "sort": "date"})
    monkeypatch.setattr(Claude, "_api", lambda self: fake)
    assert c.post("/api/insights/note", json={"m": "2026-10", "text": " Moved  away "}, headers=H).json() == {"ok": True}
    assert c.post("/api/insights/note", json={"m": "soon", "text": "x"}, headers=H).status_code == 400
    r = c.post("/api/search/ask", json={"text": "how much on rides since I moved"}, headers=H).json()
    assert r == {"found": True, "say": "Rides", "query": [{"name": "q", "value": "uber | lyft"}, {"name": "flow", "value": "out"}]}
    sent = fake.asked[-1]["messages"][0]["content"]
    assert "2026-10: Moved away" in sent and "Uber" not in sent and "20" + ".00" not in sent  # no transactions
    m = [x for x in c.get("/api/insights").json()["months"] if x["m"] == "2026-10"][0]
    assert m["note"] == "Moved away" and m["review"] is None


def test_review_reaches_the_app(tmp_path, monkeypatch):
    c = TestClient(signed_in_client(tmp_path, monkeypatch))
    c.cookies.set("finance_session", "tok")
    db = Database(tmp_path / "finance.db")
    history(db)
    _, _, r = review_of(db, "2026-10", date(2026, 11, 20))
    db.set_kv("month_reviews", json.dumps({"2026-10": r | {"sig": "x", "day": "2026-11-20", "note": "{}"}}))
    d = c.get("/api/insights").json()
    v = [x for x in d["months"] if x["m"] == "2026-10"][0]["review"]
    assert v["compared"] == "$2,310 more than usual" and v["basis"] == "Usual is $1,200, a typical month out of the 3 before it"
    assert [x["change"] for x in v["reasons"]] == ["+$3,300", "-$1,000"] and v["other"] == "+$10"
    assert v["total"] == "+$2,310" and v["watch"] == []                 # what was ahead of an older month has passed
    assert d["claude"] == {"on": False, "writing": []}
    c.post("/api/claude", json={"insights": False}, headers=H)
    assert all(x["review"] is None for x in c.get("/api/insights").json()["months"])


def test_receipt_adds_up_to_its_total(tmp_path, monkeypatch):
    """The reasons and "Everything else" make the total as they're shown. Each used to be rounded by itself, which
    was often $1 off."""
    c = TestClient(signed_in_client(tmp_path, monkeypatch))
    c.cookies.set("finance_session", "tok")
    db = Database(tmp_path / "finance.db")
    history(db)
    _, _, r = review_of(db, "2026-10", date(2026, 11, 20))

    def receipt(changes, other):
        made_up = {"reasons": [{"title": "Reason", "text": "", "change": v} for v in changes], "other": other,
                   "change": round(sum(changes) + other, 2), "sig": "x", "day": "2026-11-20", "note": "{}"}
        db.set_kv("month_reviews", json.dumps({"2026-10": r | made_up}))
        v = next(x for x in c.get("/api/insights").json()["months"] if x["m"] == "2026-10")["review"]
        lines = [x["change"] for x in v["reasons"]] + ([v["other"]] if v["other"] else [])
        assert sum(int(x.replace("$", "").replace(",", "")) for x in lines) == int(v["total"].replace("$", "").replace(",", ""))
        return v["total"], lines
    assert receipt([-731.42, -171.55, 131.31], 40.2) == ("-$731", ["-$731", "-$172", "+$131", "+$41"])
    # Money back: the reasons come to more than the total.
    assert receipt([900.4, 299.7], -460.3) == ("+$740", ["+$900", "+$300", "-$460"])
    # Nothing is left over, so the dollar lost in rounding goes to the reason that was rounded the most.
    assert receipt([120.4, 110.45, 109.35], 0.0) == ("+$340", ["+$120", "+$111", "+$109"])
    assert receipt([-1200.6, -110.55], 0.0) == ("-$1,311", ["-$1,201", "-$110"])


def test_recap_is_told_once_and_a_failure_changes_nothing(tmp_path, monkeypatch):
    import time

    from app import main
    from app.apns import APNs
    from app.main import create_app
    from test_app import make_settings
    signed_in_client(tmp_path, monkeypatch)
    db = Database(tmp_path / "finance.db")
    history(db)

    hour = 1

    class November(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 11, 2, hour, tzinfo=tz)
    monkeypatch.setattr(main, "datetime", November)
    sent = []

    async def push(_apns, _db, message, **_k):
        sent.append(message)
        return 1
    monkeypatch.setattr(APNs, "send", push)
    with db.connect() as conn:
        conn.execute("INSERT INTO apns_devices (token) VALUES ('ab')")
    fake = FakeClaude(anthropic.APIConnectionError(request=httpx2.Request("POST", "http://x")))
    app = create_app(make_settings(tmp_path, monkeypatch), background_sync=False, claude_client=fake)

    def settle(c, n):
        c.post("/api/claude", json={}, headers=H)
        for _ in range(100):
            if len(fake.asked) >= n and not c.get("/api/claude").json()["writing"]:
                return
            time.sleep(0.05)
        raise AssertionError("still writing")

    with TestClient(app) as c:
        c.cookies.set("finance_session", "tok")
        settle(c, 1)
        assert c.get("/api/claude").json()["error"] == "Couldn't reach Claude" and not sent
        assert len(fake.asked) == 1  # it stops at the first failure
        fake.answers = [ANSWER]
        settle(c, 2)
        months = {m["m"]: m for m in c.get("/api/insights").json()["months"]}
        assert months["2026-10"]["review"]["headline"] == ANSWER["headline"]
        assert not sent  # it's 1 AM
        hour = 9
        c.post("/api/claude", json={}, headers=H)
        for _ in range(100):
            if sent:
                break
            time.sleep(0.05)
        assert [m["title"] for m in sent] == ["Your October recap"]
        assert [x for x in c.get("/api/insights").json()["months"] if x["m"] == "2026-10"][0]["review"]["watch"]
        n = len(fake.asked)
        c.post("/api/insights/note", json={"m": "2026-10", "text": "Moved"}, headers=H)
        settle(c, n + 1)
        assert len(sent) == 1 and "October 2026: Moved" in fake.asked[-1]["messages"][0]["content"]


def test_a_large_one_time_purchase_does_not_raise_the_usual(tmp_path):
    db = Database(tmp_path / "f.db")
    rows = history(db)
    with db.connect() as conn:
        conn.execute("DELETE FROM transactions")
        conn.execute("DELETE FROM accounts")
    seed(db, rows + [("n1", "card", "2026-11-04", "NEW FLAT", "New Flat", 1800, 0, "RENT_AND_UTILITIES", "X", 1),
                     ("n2", "card", "2026-11-12", "CORNER MARKET", "Corner Market", 190, 0, "FOOD_AND_DRINK", "X", 1)], accounts=CARD)
    got = resolve(db, list_transactions(db, limit=0))
    c = reviews.compare(reviews.entries(db, got), "2026-11", date(2026, 12, 20))
    names = {x["name"]: round(x["usual"], 2) for x in c["every"]}
    assert not names.get("Big Van Movers")                            # October's movers aren't usual
    assert names["Old Flat"] == 1000 and names["Corner Market"] == 200 and names["New Flat"] == 0
    text = reviews.prompt(c, None, {}, [])
    assert "nothing this month; last in September 2026" in text and "| New Flat | $1,800 | $0 | $1,800 | 1 on day 4; $1,800 in October 2026" in text


def test_one_or_two_months_do_not_make_it_usual(tmp_path):
    """Sales that paid money back, furniture bought over two months, and dining places that keep changing."""
    db = Database(tmp_path / "f.db")
    rows, n = [], 0
    def add(day, name, amount, cat):
        nonlocal n
        n += 1
        rows.append((f"t{n}", "card", day, name.upper(), name, amount, 0, cat, "X", 1))
    months = ["2026-05", "2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11", "2026-12"]
    for i, m in enumerate(months):
        add(f"{m}-01", "Flat Co", 1000, "RENT_AND_UTILITIES")
        add(f"{m}-09", f"Diner {i}", 150, "FOOD_AND_DRINK")             # a different place every month
        if m in ("2026-08", "2026-09", "2026-10", "2026-11"):
            add(f"{m}-05", "Resale Site", -900, "GENERAL_MERCHANDISE")   # most of the months, and still no usual
        if m in ("2026-10", "2026-11"):
            add(f"{m}-06", "Sofa Store", 1500, "HOME_IMPROVEMENT")
            add(f"{m}-07", f"Lamp Shop {i}", 400, "HOME_IMPROVEMENT")
    seed(db, rows, accounts=CARD)
    seed_categories(db)
    c = reviews.compare(reviews.entries(db, resolve(db, list_transactions(db, limit=0))), "2026-12", date(2026, 12, 22))
    assert c["paid_back"] and round(c["usual"]) == 1150 and round(c["spent"]) == 1150
    names = {x["name"]: round(x["usual"]) for x in c["every"]}
    assert not {"Resale Site", "Sofa Store", "Lamp Shop 6"} & {k for k, v in names.items() if v}
    assert names[reviews.OTHERS] == 150 and names["Diner 7"] == 0        # the total is usual, the place isn't
    text = reviews.prompt(c, None, {}, [])
    assert "change from month to month, such as Diner" in text and "paid back more" in text
    # What no reason covers is named by category. The two dining lines cancel out, so nothing is left.
    r = reviews.build({"headline": "An ordinary month.", "watch": [],
                       "reasons": [{"title": "Dining", "text": "", "lines": [1]}]}, c, text)
    assert abs(r["other"]) == 150 and r["other_why"].endswith("$150")


def test_unusual_categories_follow_the_month(tmp_path, monkeypatch):
    """Each month has its own; the one still going is compared with the same days of the months before."""
    c = TestClient(signed_in_client(tmp_path, monkeypatch))
    c.cookies.set("finance_session", "tok")
    import app.main as main
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 12, 10, 12, tzinfo=tz)
    monkeypatch.setattr(main, "datetime", Clock)
    rows, n = [], 0
    def add(day, name, amount, cat):
        nonlocal n
        n += 1
        rows.append((f"t{n}", "card", day, name.upper(), name, amount, 0, cat, "X", 1))
    for m in ("2026-06", "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"):
        add(f"{m}-05", "Corner Market", 100, "FOOD_AND_DRINK")
        add(f"{m}-25", "Corner Market", 300, "FOOD_AND_DRINK")            # after the 10th
        add(f"{m}-06", "Resale Site", -400, "GENERAL_MERCHANDISE")        # money back isn't a usual
        add(f"{m}-07", "Book Barn", 60, "GENERAL_MERCHANDISE")
    add("2026-10-08", "Sofa Store", 900, "GENERAL_MERCHANDISE")
    add("2026-12-05", "Corner Market", 250, "FOOD_AND_DRINK")
    seed(Database(tmp_path / "finance.db"), rows, accounts=CARD)
    months = {m["m"]: m["unusual"] for m in c.get("/api/insights").json()["months"]}
    assert [(t["spent"], t["usual"]) for t in months["2026-12"]] == [(250, 100)] and months["2026-12"][0]["breakdown"]["top"][0]["name"] == "Corner Market"
    assert [(t["spent"], t["usual"], t["label"].split(" in ")[1]) for t in months["2026-10"]] == [(560, 60, "October")]
    assert months["2026-11"] == []
