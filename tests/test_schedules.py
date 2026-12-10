"""Saved payees and recurring payments."""
from collections import Counter
from datetime import date, timedelta

import pytest
from psycopg import errors

from ledger import core, schedules
from tests.conftest import CLIENT, balance
from tests.test_concurrency import outcome, run_together

D0 = date(2026, 1, 1)
ME = {"id": CLIENT, "is_admin": False}


@pytest.fixture
def me(owner_conn):
    core.create_client(owner_conn, CLIENT)
    return ME


@pytest.fixture
def owned(conn, owner_conn, me):
    """Accounts the client owns, funded from a mint."""
    mint = core.create_account(owner_conn, "mint", "INR", allow_negative=True)["id"]

    def make(name, funds=0, currency="INR"):
        a = core.create_account(conn, name, currency, owner=CLIENT)["id"]
        if funds:
            core.transfer(conn, client=CLIENT, key=f"fund-{name}", from_account=mint, to_account=a, amount=funds)
        return a
    return make


def new(conn, src, dst, amount=100, every="day", start=D0, end=None, today=D0, memo="rent"):
    return schedules.create(conn, ME, from_account=src, to_account=dst, amount=amount, every=every, start=start,
                            end=end, memo=memo, today=today)


def paid_keys(conn):
    return [r[0] for r in conn.execute(
        "SELECT idempotency_key FROM transactions WHERE idempotency_key LIKE 'schedule-%' ORDER BY id")]


# -------------------------------------------------------------------- dates

@pytest.mark.parametrize("start, every, expected", [
    (date(2026, 1, 31), "month", [date(2026, 2, 28), date(2026, 3, 31), date(2026, 4, 30)]),
    (date(2028, 1, 31), "month", [date(2028, 2, 29), date(2028, 3, 31)]),  # a leap year
    (date(2026, 12, 15), "month", [date(2027, 1, 15)]),
    (date(2026, 1, 1), "week", [date(2026, 1, 8), date(2026, 1, 15)]),
    (date(2026, 2, 28), "day", [date(2026, 3, 1)]),
])
def test_next_dates_keep_their_day(start, every, expected):
    got, d = [], start
    for _ in expected:
        d = schedules.step(d, every, start.day)
        got.append(d)
    assert got == expected


# ---------------------------------------------------------------- creating

def test_a_schedule_cannot_start_in_the_past_or_end_before_it_starts(conn, owned):
    a, b = owned("a", 1_000), owned("b")
    with pytest.raises(core.LedgerError, match="past"):
        new(conn, a, b, start=D0 - timedelta(days=1))
    with pytest.raises(core.LedgerError, match="before the first"):
        new(conn, a, b, end=D0 - timedelta(days=1))


def test_a_schedule_needs_two_accounts_in_one_currency(conn, owned):
    a, usd = owned("a", 1_000), owned("usd", currency="USD")
    with pytest.raises(core.CurrencyMismatch):
        new(conn, a, usd)
    with pytest.raises(core.LedgerError, match="itself"):
        new(conn, a, a)


# ----------------------------------------------------------------- running

def test_a_due_payment_is_paid_once_however_often_the_runner_runs(conn, owned):
    a, b = owned("a", 1_000), owned("b")
    s = new(conn, a, b, amount=250)
    assert schedules.run_due(conn, today=D0)["paid"] == 1
    assert schedules.run_due(conn, today=D0)["paid"] == 0
    assert (balance(conn, a), balance(conn, b)) == (750, 250)
    after = schedules.get(conn, s["id"])
    assert (after["runs"], after["next_run"], after["last_run_on"]) == (1, D0 + timedelta(days=1), D0)
    assert "paid, transaction" in after["last_result"]


def test_days_the_runner_missed_are_each_paid_once(conn, owned):
    a, b = owned("a", 1_000), owned("b")
    s = new(conn, a, b, amount=100)
    assert schedules.run_due(conn, today=D0 + timedelta(days=2))["paid"] == 3
    assert paid_keys(conn) == [f"schedule-{s['id']}-{D0 + timedelta(days=i)}" for i in range(3)]
    assert balance(conn, b) == 300


def test_monthly_payments_follow_the_calendar(conn, owned):
    a, b = owned("a", 10_000), owned("b")
    s = new(conn, a, b, amount=1_000, every="month", start=date(2026, 1, 31), today=date(2026, 1, 1))
    schedules.run_due(conn, today=date(2026, 4, 30))
    assert balance(conn, b) == 4_000  # 31 Jan, 28 Feb, 31 Mar, 30 Apr
    assert schedules.get(conn, s["id"])["next_run"] == date(2026, 5, 31)


def test_a_failed_payment_is_skipped_and_three_in_a_row_pause_it(conn, owned):
    a, b = owned("a", 150), owned("b")
    s = new(conn, a, b, amount=100)
    counts = schedules.run_due(conn, today=D0 + timedelta(days=5))
    assert counts == {"paid": 1, "failed": 3, "paused": 1, "finished": 0}  # day 1 paid, days 2-4 failed, paused
    after = schedules.get(conn, s["id"])
    assert (after["status"], after["failures"], after["runs"]) == ("paused", 3, 1)
    assert "not paid" in after["last_result"] and "paused after 3" in after["last_result"]
    assert balance(conn, a) == 50


def test_a_success_resets_the_failure_count(conn, owned):
    a, b = owned("a", 100), owned("b")
    s = new(conn, a, b, amount=100)
    schedules.run_due(conn, today=D0 + timedelta(days=1))  # day 0 paid, day 1 fails
    assert schedules.get(conn, s["id"])["failures"] == 1
    core.transfer(conn, client=CLIENT, key="top-up", from_account=core.account_id(conn, "mint"), to_account=a,
                  amount=100)
    schedules.run_due(conn, today=D0 + timedelta(days=2))  # day 2 paid
    after = schedules.get(conn, s["id"])
    assert (after["failures"], after["runs"], after["status"]) == (0, 2, "active")


def test_a_schedule_finishes_on_its_last_date(conn, owned):
    a, b = owned("a", 1_000), owned("b")
    s = new(conn, a, b, amount=100, end=D0 + timedelta(days=1))
    counts = schedules.run_due(conn, today=D0 + timedelta(days=10))
    assert (counts["paid"], counts["finished"]) == (2, 1)
    assert schedules.get(conn, s["id"])["status"] == "finished"


def test_resuming_does_not_pay_the_dates_skipped_while_paused(conn, owned):
    a, b = owned("a", 1_000), owned("b")
    s = new(conn, a, b, amount=100)
    schedules.set_status(conn, ME, s["id"], "pause")
    schedules.run_due(conn, today=D0 + timedelta(days=3))
    assert balance(conn, b) == 0
    resumed = schedules.set_status(conn, ME, s["id"], "resume", today=D0 + timedelta(days=3))
    assert resumed["next_run"] == D0 + timedelta(days=3)
    schedules.run_due(conn, today=D0 + timedelta(days=3))
    assert balance(conn, b) == 100  # only today's, not the three it skipped


def test_cancelled_is_final_and_only_the_owner_may_change_it(conn, owned):
    a, b = owned("a", 1_000), owned("b")
    s = new(conn, a, b)
    with pytest.raises(core.NotFound):
        schedules.set_status(conn, {"id": "someone-else", "is_admin": False}, s["id"], "pause")
    schedules.set_status(conn, ME, s["id"], "cancel")
    with pytest.raises(core.Conflict, match="cancelled"):
        schedules.set_status(conn, ME, s["id"], "resume")
    assert schedules.run_due(conn, today=D0)["paid"] == 0


def test_losing_access_to_the_account_pauses_it(conn, owner_conn, owned):
    a, b = owned("a", 1_000), owned("b")
    s = new(conn, a, b)
    core.revoke_client(owner_conn, CLIENT)
    assert schedules.run_due(conn, today=D0)["paused"] == 1
    assert schedules.get(conn, s["id"])["status"] == "paused"
    assert balance(conn, b) == 0


def test_what_a_schedule_pays_cannot_be_rewritten_even_by_the_owner(owner_conn, conn, owned):
    a, b = owned("a", 1_000), owned("b")
    new(conn, a, b)
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("UPDATE schedules SET amount = 1")
    with pytest.raises(errors.RestrictViolation, match="cannot change"):
        owner_conn.execute("UPDATE schedules SET amount = 1")
    with pytest.raises(errors.RestrictViolation, match="never deleted"):
        owner_conn.execute("DELETE FROM schedules")


def test_runners_racing_pay_each_due_date_once(pool, conn, owned):
    a = owned("a", 100_000)
    payees = [owned(f"p{i}") for i in range(12)]
    for p in payees:
        new(conn, a, p, amount=7)
    results = run_together(pool, 8, lambda c, i: schedules.run_due(c, today=D0 + timedelta(days=1)))
    assert Counter(map(outcome, results)) == {"ok": 8}
    assert sum(r["paid"] for r in results) == 24  # 12 schedules x 2 days
    assert len(paid_keys(conn)) == len(set(paid_keys(conn))) == 24
    assert all(balance(conn, p) == 14 for p in payees)
    assert all(s["runs"] == 2 for s in schedules.list_for(conn, ME))
    assert core.check_invariants(conn)["ok"]


# ------------------------------------------------------------------ payees

def test_payees_are_a_per_client_address_book(conn, owned, owner_conn):
    a, b = owned("a"), owned("b")
    p = schedules.add_payee(conn, CLIENT, "Landlord", b)
    with pytest.raises(core.Conflict, match="name"):
        schedules.add_payee(conn, CLIENT, "Landlord", a)
    with pytest.raises(core.Conflict, match="account"):
        schedules.add_payee(conn, CLIENT, "Also landlord", b)
    with pytest.raises(core.NotFound):
        schedules.add_payee(conn, CLIENT, "Nobody", 999_999)
    [listed] = schedules.list_payees(conn, CLIENT)
    assert (listed["name"], listed["account_name"], listed["is_new"]) == ("Landlord", "b", True)
    core.create_client(owner_conn, "other")
    assert schedules.list_payees(conn, "other") == []
    with pytest.raises(core.NotFound):
        schedules.remove_payee(conn, "other", p["id"])
    schedules.remove_payee(conn, CLIENT, p["id"])
    assert schedules.list_payees(conn, CLIENT) == []


def test_confirmation_of_payee_shows_the_name_never_the_balance(conn, owned):
    b = owned("b", 5_000)
    assert schedules.check_account(conn, b) == {"id": b, "name": "b", "currency": "INR", "receives_only": False}
    with pytest.raises(core.NotFound):
        schedules.check_account(conn, 999_999)


# --------------------------------------------------------------------- API

def test_api_payees_and_schedules(api, conn):
    shop = api("shop-1")
    a = shop.post("/accounts", json={"name": "a", "currency": "INR"}).json()["id"]
    b = api("shop-2").post("/accounts", json={"name": "b", "currency": "INR"}).json()["id"]
    assert shop.get(f"/payee-check/{b}").json()["name"] == "b"  # another client's account: name only
    assert "balance" not in shop.get(f"/payee-check/{b}").json()
    assert shop.post("/payees", json={"name": "Bee", "account_id": b}).status_code == 201
    assert [p["name"] for p in shop.get("/payees").json()] == ["Bee"]
    today = schedules.recon.local_today().isoformat()
    s = shop.post("/schedules", json={"from_account": a, "to_account": b, "amount": 100, "every": "month",
                                      "start_date": today})
    assert s.status_code == 201
    assert shop.post(f"/schedules/{s.json()['id']}/pause").json()["status"] == "paused"
    stolen = shop.post("/schedules", json={"from_account": b, "to_account": a, "amount": 100, "every": "day",
                                           "start_date": today})
    assert stolen.status_code == 404  # may not schedule payments out of another client's account
    assert shop.post("/admin/run-schedules").status_code == 403
