"""Notifications: one alert per thing that happened, to each account owner, never faked."""
from datetime import date, timedelta

import psycopg
import pytest
from psycopg import errors

from ledger import core, disputes, notifications, schedules

A, B = "shop-1", "shop-2"


@pytest.fixture
def world(conn, owner_conn):
    for c in (A, B):
        core.create_client(owner_conn, c)
    mint = core.create_account(owner_conn, "mint", "INR", allow_negative=True)["id"]
    a = core.create_account(conn, "alice", "INR", owner=A)["id"]
    b = core.create_account(conn, "bob", "INR", owner=B)["id"]
    core.transfer(conn, client=A, key="fund", from_account=mint, to_account=a, amount=10_000)
    notifications.mark_read(conn, A)
    return {"mint": mint, "a": a, "b": b}


def inbox(conn, client):
    return notifications.inbox(conn, client)["notifications"]


def kinds(conn, client):
    return [(n["kind"], n["amount"]) for n in reversed(inbox(conn, client))]


def pay(conn, key, src, dst, amount, client=A, **kw):
    return core.transfer(conn, client=client, key=key, from_account=src, to_account=dst, amount=amount, **kw)


# ------------------------------------------------------------- what is sent

def test_a_payment_tells_both_owners_and_nobody_else(conn, world):
    pay(conn, "p1", world["a"], world["b"], 2_500, memo="rent")
    [sent] = inbox(conn, A)[:1]
    [got] = inbox(conn, B)
    assert (sent["amount"], got["amount"]) == (-2_500, 2_500)
    assert sent["message"] == "Sent ₹25.00 from alice to bob: rent"
    assert got["message"] == "Received ₹25.00 in bob from alice: rent"
    assert conn.execute("SELECT count(*) FROM notifications WHERE account_id = %s", (world["mint"],)).fetchone()[0] == 0


def test_the_first_deposit_is_from_your_bank_not_a_mint(conn, world):
    funded = [n for n in inbox(conn, A) if n["kind"] == "transaction.posted"][-1]
    assert funded["message"].startswith("Received ₹100.00 in alice from mint")


def test_a_rolled_back_payment_leaves_no_notification(conn, world):
    before = len(inbox(conn, B))
    with conn.transaction():
        pay(conn, "p1", world["a"], world["b"], 100)
        raise psycopg.Rollback()
    assert len(inbox(conn, B)) == before


def test_a_refund_is_its_own_alert(conn, world):
    t = pay(conn, "p1", world["a"], world["b"], 700).transaction_id
    core.reverse(conn, client=A, key="r1", transaction_id=t)
    assert inbox(conn, A)[0]["message"] == f"Refund of ₹7.00 into alice (transaction {t} reversed)"
    assert inbox(conn, B)[0]["message"] == f"₹7.00 refunded out of bob (transaction {t} reversed)"


def test_a_hold_and_its_capture_are_one_alert_each(conn, world):
    h = core.authorize(conn, client=A, key="h1", account=world["a"], payee=world["b"], amount=500)
    core.capture(conn, client=A, key="c1", hold_id=h.hold_id, amount=300)
    assert kinds(conn, B) == [("hold.authorized", 500), ("hold.captured", 500)]  # no separate "payment received"
    assert inbox(conn, B)[0]["message"] == f"Hold #{h.hold_id} captured: ₹3.00 received from alice"
    assert inbox(conn, A)[0]["message"] == f"Hold #{h.hold_id} captured: ₹3.00 paid from alice to bob"
    h2 = core.authorize(conn, client=A, key="h2", account=world["a"], payee=world["b"], amount=200)
    core.void(conn, hold_id=h2.hold_id)
    assert inbox(conn, A)[0]["message"] == f"Hold #{h2.hold_id} released: ₹2.00 available again in alice"


def test_a_dispute_is_told_once_per_step(conn, owner_conn, world):
    disputes.set_suspense(owner_conn, "INR")
    t = pay(conn, "p1", world["a"], world["b"], 600).transaction_id
    d = disputes.open_dispute(conn, client="ops", key="cb1", transaction_id=t)
    disputes.resolve(conn, dispute_id=d.dispute_id, outcome="lost")
    assert [k for k, _ in kinds(conn, B)] == ["transaction.posted", "dispute.opened", "dispute.lost"]
    assert inbox(conn, A)[0]["message"] == "Dispute upheld: ₹6.00 refunded into alice"
    assert inbox(conn, B)[1]["message"] == f"A dispute was opened on transaction {t}: ₹6.00 moved out of bob until it is decided"


def test_a_skipped_recurring_payment_is_an_alert(conn, world):
    s = schedules.create(conn, {"id": A, "is_admin": False}, from_account=world["a"], to_account=world["b"],
                         amount=999_999, every="day", start=date(2026, 1, 1), today=date(2026, 1, 1))
    schedules.run_due(conn, today=date(2026, 1, 3))
    msgs = [n["message"] for n in inbox(conn, A)]
    assert msgs[0] == "Recurring payment to bob was paused: 3 payments in a row could not be made"
    assert msgs[1].startswith("Recurring payment of ₹9,999.99 to bob on 2026-01-03 was skipped:")
    assert s["id"]


# ------------------------------------------------------------ who may write

def test_the_app_cannot_fake_a_money_alert(conn, world):
    with pytest.raises(errors.InsufficientPrivilege, match="only add schedule"):
        conn.execute("INSERT INTO notifications (client_id, kind, account_id, amount, currency) "
                     "VALUES (%s, 'transaction.posted', %s, 1000000, 'INR')", (B, world["b"]))
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("INSERT INTO notifications (client_id, event_id, kind) VALUES (%s, 1, 'schedule.skipped')", (B,))
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("UPDATE notifications SET amount = 1")
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("DELETE FROM notifications")


def test_read_is_once_and_only_your_own(conn, world):
    pay(conn, "p1", world["a"], world["b"], 100)
    assert notifications.unread_count(conn, B) == 1
    [n] = inbox(conn, B)
    assert notifications.mark_read(conn, A, [n["id"]]) == 0  # not A's to mark
    assert notifications.mark_read(conn, B, [n["id"]]) == 1
    assert notifications.unread_count(conn, B) == 0
    with pytest.raises(errors.RestrictViolation, match="unread to read, once"):
        conn.execute("UPDATE notifications SET read_at = NULL WHERE id = %s", (n["id"],))


def test_a_payment_committing_after_mark_all_read_stays_unread(pool, conn, world):
    # Its id is assigned before "mark all read" runs, its row becomes visible
    # after. A "read up to id N" marker would swallow it; a per-row one cannot.
    # The two payments use different accounts so neither waits on the other's locks.
    c = core.create_account(conn, "carol", "INR", owner=A)["id"]
    d = core.create_account(conn, "dave", "INR", owner=B)["id"]
    core.transfer(conn, client=A, key="fund-c", from_account=world["mint"], to_account=c, amount=1_000)
    with pool.connection() as late:
        with late.transaction():
            pay(late, "late", world["a"], world["b"], 100)  # in flight
            pay(conn, "early", c, d, 50)                   # committed
            assert notifications.mark_read(conn, B) == 1   # marks only what it can see
        assert notifications.unread_count(conn, B) == 1    # the late one arrived unread
        assert inbox(conn, B)[0]["message"] == "Received \u20b91.00 in bob from alice"


# --------------------------------------------------------------------- API

def test_api_inbox_and_mark_read(api):
    shop, other = api("shop-1"), api("shop-2")
    a = shop.post("/accounts", json={"name": "a", "currency": "INR"}).json()["id"]
    b = other.post("/accounts", json={"name": "b", "currency": "INR"}).json()["id"]
    assert shop.post("/transfers", headers={"Idempotency-Key": "k"},
                     json={"from_account": a, "to_account": b, "amount": 1}).status_code == 422  # a is empty
    assert other.get("/notifications").json() == {"unread": 0, "notifications": []}
    assert other.post("/transfers", headers={"Idempotency-Key": "k"},
                      json={"from_account": b, "to_account": a, "amount": 1}).status_code == 422
    assert shop.post("/notifications/read").json() == {"marked": 0, "unread": 0}


def test_api_alerts_reach_the_payee_and_only_the_payee(api, owner_conn):
    core.create_account(owner_conn, "bank", "INR", allow_negative=True)
    shop, other, stranger = api("shop-1", grants=["bank"]), api("shop-2"), api("shop-3")
    a = shop.post("/accounts", json={"name": "a", "currency": "INR"}).json()["id"]
    b = other.post("/accounts", json={"name": "b", "currency": "INR"}).json()["id"]
    bank = core.account_id(owner_conn, "bank")
    shop.post("/transfers", headers={"Idempotency-Key": "f"}, json={"from_account": bank, "to_account": a, "amount": 5_000})
    shop.post("/transfers", headers={"Idempotency-Key": "p"},
              json={"from_account": a, "to_account": b, "amount": 1_200, "memo": "rent"})
    got = other.get("/notifications").json()
    assert got["unread"] == 1 and got["notifications"][0]["message"] == "Received \u20b912.00 in b from a: rent"
    assert stranger.get("/notifications").json()["unread"] == 0
    assert other.post("/notifications/read", json={"ids": [got["notifications"][0]["id"]]}).json() == {"marked": 1, "unread": 0}
