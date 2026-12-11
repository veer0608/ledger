"""Account controls: a freeze stops money leaving, a daily limit caps it, a raise waits a day."""
from collections import Counter
from datetime import date

import pytest
from psycopg import errors

from ledger import controls, core, disputes, fx, notifications, schedules
from tests.conftest import CLIENT, balance
from tests.test_concurrency import outcome, run_together


@pytest.fixture
def ab(make_account):
    return make_account("alice", 100_000), make_account("bob", 100_000)


def pay(conn, key, src, dst, amount):
    return core.transfer(conn, client=CLIENT, key=key, from_account=src, to_account=dst, amount=amount)


# ------------------------------------------------------------------ freeze

def test_a_frozen_account_receives_but_cannot_send(conn, ab):
    a, b = ab
    controls.set_frozen(conn, a, True)
    with pytest.raises(core.AccountFrozen, match="frozen"):
        pay(conn, "out", a, b, 100)
    pay(conn, "in", b, a, 100)  # money can still arrive
    assert balance(conn, a) == 100_100
    controls.set_frozen(conn, a, False)
    pay(conn, "out-again", a, b, 100)
    assert balance(conn, a) == 100_000


def test_a_freeze_stops_holds_and_conversions_too(conn, owner_conn, ab, make_account):
    a, b = ab
    fx.set_rate(owner_conn, "INR", "USD", "0.012")
    usd = make_account("alice:USD", currency="USD")
    controls.set_frozen(conn, a, True)
    with pytest.raises(core.AccountFrozen):
        core.authorize(conn, client=CLIENT, key="h", account=a, payee=b, amount=100)
    q = fx.quote(conn, client=CLIENT, from_currency="INR", to_currency="USD", sell_amount=10_000)
    with pytest.raises(core.AccountFrozen):
        fx.trade(conn, client=CLIENT, key="t", quote_id=q["id"], from_account=a, to_account=usd)
    assert balance(conn, a) == 100_000 and balance(conn, usd) == 0


def test_what_was_already_promised_still_goes_through(conn, owner_conn, ab):
    # A hold placed before the freeze is captured; a payment the frozen
    # account received is refunded or charged back. Those are the payee's and
    # the payer's money, not the frozen owner's to stop.
    a, b = ab
    h = core.authorize(conn, client=CLIENT, key="h", account=a, payee=b, amount=500)
    got = pay(conn, "got", b, a, 700).transaction_id
    disputed = pay(conn, "disputed", b, a, 300).transaction_id
    disputes.set_suspense(owner_conn, "INR")
    controls.set_frozen(conn, a, True)
    core.capture(conn, client=CLIENT, key="c", hold_id=h.hold_id)
    core.reverse(conn, client=CLIENT, key="r", transaction_id=got)
    disputes.open_dispute(conn, client=CLIENT, key="d", transaction_id=disputed)
    assert balance(conn, a) == 100_000 - 500 + 700 - 700 + 300 - 300


# ------------------------------------------------------------- daily limit

def test_the_daily_limit_counts_what_left_today(conn, ab):
    a, b = ab
    controls.set_daily_limit(conn, a, 1_000)
    pay(conn, "p1", a, b, 600)
    with pytest.raises(core.OverDailyLimit, match=r"only INR 4\.00 more can leave account \d+ today \(the limit is INR 10\.00 a day\)"):
        pay(conn, "p2", a, b, 401)
    pay(conn, "p3", a, b, 400)
    assert controls.get(conn, a)["left_today"] == 0


def test_refunds_do_not_count_and_released_holds_give_back(conn, ab):
    a, b = ab
    controls.set_daily_limit(conn, a, 1_000)
    got = pay(conn, "got", b, a, 900).transaction_id
    core.reverse(conn, client=CLIENT, key="r", transaction_id=got)  # 900 out of a, but a refund
    h = core.authorize(conn, client=CLIENT, key="h", account=a, payee=b, amount=800)
    with pytest.raises(core.OverDailyLimit):
        pay(conn, "p", a, b, 300)  # the hold counts
    core.void(conn, hold_id=h.hold_id)
    pay(conn, "p", a, b, 1_000)  # released, so all of it is back
    assert controls.get(conn, a)["spent_today"] == 1_000


def test_a_captured_hold_counts_once_at_what_was_taken(conn, ab):
    a, b = ab
    controls.set_daily_limit(conn, a, 1_000)
    h = core.authorize(conn, client=CLIENT, key="h", account=a, payee=b, amount=800)
    core.capture(conn, client=CLIENT, key="c", hold_id=h.hold_id, amount=300)
    assert controls.get(conn, a)["spent_today"] == 300
    pay(conn, "p", a, b, 700)


def test_simultaneous_payments_cannot_pass_the_limit_together(pool, conn, ab):
    # 20 payments of 100 at once against a limit of 1,000 and plenty of money:
    # only the limit can stop them, and exactly 10 fit.
    a, b = ab
    controls.set_daily_limit(conn, a, 1_000)
    results = run_together(pool, 20, lambda c, i: pay(c, f"r{i}", a, b, 100))
    assert Counter(outcome(r) for r in results) == {"ok": 10, "OverDailyLimit": 10}
    assert balance(conn, a) == 99_000


def test_lowering_is_instant_raising_waits_a_day(conn, owner_conn, ab):
    a, b = ab
    controls.set_daily_limit(conn, a, 1_000)
    c = controls.set_daily_limit(conn, a, 5_000)
    assert (c["daily_limit"], c["pending_limit"], c["raise_pending"]) == (1_000, 5_000, True)
    with pytest.raises(core.OverDailyLimit):
        pay(conn, "p", a, b, 2_000)
    owner_conn.execute("UPDATE account_controls SET pending_from = now() - interval '1 second'")
    assert controls.get(conn, a)["daily_limit"] == 5_000
    pay(conn, "p", a, b, 2_000)
    c = controls.set_daily_limit(conn, a, 500)  # lower: now, and drops nothing that is waiting
    assert (c["daily_limit"], c["raise_pending"]) == (500, False)
    c = controls.set_daily_limit(conn, a, None)  # removing the limit is a raise
    assert (c["daily_limit"], c["raise_pending"]) == (500, True)


def test_a_lower_limit_cancels_a_raise_that_was_waiting(conn, ab):
    a, _ = ab
    controls.set_daily_limit(conn, a, 1_000)
    controls.set_daily_limit(conn, a, 50_000)
    c = controls.set_daily_limit(conn, a, 800)
    assert (c["daily_limit"], c["raise_pending"]) == (800, False)


def test_the_app_cannot_skip_the_wait_by_writing_the_row(conn, ab):
    a, _ = ab
    controls.set_daily_limit(conn, a, 1_000)
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("UPDATE account_controls SET daily_limit = 1000000 WHERE account_id = %s", (a,))
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("DELETE FROM account_controls")


# ------------------------------------------------------- recurring payments

def test_a_frozen_account_skips_its_recurring_payment_and_the_run_goes_on(conn, owner_conn, ab, make_account):
    a, b = ab
    core.create_client(owner_conn, CLIENT, admin=True)
    c = make_account("carol", 10_000)
    who = {"id": CLIENT, "is_admin": True}
    stuck = schedules.create(conn, who, from_account=a, to_account=b, amount=100, every="day",
                             start=date(2026, 1, 1), today=date(2026, 1, 1))
    fine = schedules.create(conn, who, from_account=c, to_account=b, amount=100, every="day",
                            start=date(2026, 1, 1), today=date(2026, 1, 1))
    controls.set_frozen(conn, a, True)
    counts = schedules.run_due(conn, today=date(2026, 1, 1))
    assert (counts["paid"], counts["failed"], counts["paused"]) == (1, 1, 0)
    assert balance(conn, c) == 9_900 and balance(conn, a) == 100_000
    rows = {s["id"]: s for s in schedules.list_for(conn, who)}
    assert "frozen" in rows[stuck["id"]]["last_result"]
    assert rows[fine["id"]]["last_result"].startswith("2026-01-01: paid")


# ------------------------------------------------------------ alerts, API

def test_the_owner_is_told(conn, owner_conn):
    core.create_client(owner_conn, "shop")
    a = core.create_account(conn, "till", "INR", owner="shop")["id"]
    controls.set_frozen(conn, a, True)
    controls.set_daily_limit(conn, a, 20_000)
    controls.set_daily_limit(conn, a, 90_000)
    msgs = [n["message"] for n in notifications.inbox(conn, "shop")["notifications"]]
    assert msgs == ["Daily limit on till will change to ₹900.00 in 24 hours. If this was not you, freeze the account",
                    "Daily limit on till lowered to ₹200.00, starting now",
                    "till was frozen: no money can leave it until it is unfrozen"]


def test_api_controls_belong_to_the_owner(api, owner_conn):
    core.create_account(owner_conn, "bank", "INR", allow_negative=True)
    shop = api("shop-1", grants=["bank"])
    other = api("shop-2")
    a = shop.post("/accounts", json={"name": "a", "currency": "INR"}).json()["id"]
    b = other.post("/accounts", json={"name": "b", "currency": "INR"}).json()["id"]
    bank = core.account_id(owner_conn, "bank")
    shop.post("/transfers", headers={"Idempotency-Key": "f"}, json={"from_account": bank, "to_account": a, "amount": 5_000})

    assert shop.post(f"/accounts/{bank}/freeze").status_code == 403  # may use it, does not own it
    assert other.post(f"/accounts/{a}/freeze").status_code == 404    # cannot even see it
    r = shop.put(f"/accounts/{a}/daily-limit", json={"daily_limit": 1_000}).json()
    assert (r["daily_limit"], r["left_today"]) == (1_000, 1_000)
    over = shop.post("/transfers", headers={"Idempotency-Key": "p"},
                     json={"from_account": a, "to_account": b, "amount": 1_500})
    assert (over.status_code, over.json()["error"]) == (422, "daily_limit")
    assert shop.post(f"/accounts/{a}/freeze").json()["frozen"] is True
    assert shop.get("/accounts").json()[-1]["frozen"] is True
    out = shop.post("/transfers", headers={"Idempotency-Key": "q"}, json={"from_account": a, "to_account": b, "amount": 10})
    assert (out.status_code, out.json()["error"]) == (422, "account_frozen")
    assert shop.put(f"/accounts/{a}/daily-limit", json={"daily_limit": 0}).status_code == 422
