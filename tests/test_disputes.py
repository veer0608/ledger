"""Disputes: the money waits in suspense, goes one way once, and a payment is never refunded twice."""
from collections import Counter

import pytest
from psycopg import errors

from ledger import core, disputes
from tests.conftest import CLIENT, balance
from tests.test_concurrency import outcome, run_together


@pytest.fixture
def sale(owner_conn, make_account):
    """Alice paid the shop 600 of her 1,000."""
    disputes.set_suspense(owner_conn, "INR")
    alice, shop = make_account("alice", 1_000), make_account("shop")
    return alice, shop


def pay(conn, key, src, dst, amount):
    return core.transfer(conn, client=CLIENT, key=key, from_account=src, to_account=dst, amount=amount).transaction_id


def dispute(conn, txn, key="cb1", **kw):
    return disputes.open_dispute(conn, client="ops", key=key, transaction_id=txn, **kw)


def suspense(conn):
    return balance(conn, core.account_id(conn, "disputes:INR"))


# ------------------------------------------------------------------ open

def test_opening_moves_the_money_into_suspense(conn, sale):
    alice, shop = sale
    p = pay(conn, "p1", alice, shop, 600)
    d = dispute(conn, p, reason="not received")
    got = disputes.get_dispute(conn, d.dispute_id)
    assert (got["status"], got["amount"], got["payer_account"], got["merchant_account"]) == ("open", 600, alice, shop)
    assert (balance(conn, shop), suspense(conn)) == (0, 600)
    assert conn.execute("SELECT 1 FROM outbox WHERE event_type = 'dispute.opened' AND subject_id = %s",
                        (d.dispute_id,)).fetchone()
    assert core.check_invariants(conn)["ok"]


def test_a_retry_replays_and_a_payment_is_disputed_once(conn, sale):
    p = pay(conn, "p1", *sale, 600)
    first = dispute(conn, p)
    assert dispute(conn, p) == disputes.Opened(first.dispute_id, True)
    with pytest.raises(disputes.DisputeConflict, match="already disputed"):
        dispute(conn, p, key="cb2")
    assert suspense(conn) == 600


def test_part_of_a_payment_can_be_disputed_but_not_more(conn, sale):
    alice, shop = sale
    p = pay(conn, "p1", alice, shop, 600)
    with pytest.raises(core.LedgerError, match="the payment was 600"):
        dispute(conn, p, amount=601)
    dispute(conn, p, amount=250)
    assert (balance(conn, shop), suspense(conn)) == (350, 250)


def test_a_merchant_that_spent_the_money_cannot_be_disputed_here(conn, sale, make_account):
    alice, shop = sale
    p = pay(conn, "p1", alice, shop, 600)
    pay(conn, "spend", shop, make_account("supplier"), 500)
    with pytest.raises(core.InsufficientFunds):
        dispute(conn, p)


# --------------------------------------------------------------- resolve

def test_won_returns_the_money_to_the_merchant(conn, sale):
    alice, shop = sale
    d = dispute(conn, pay(conn, "p1", alice, shop, 600))
    assert disputes.resolve(conn, dispute_id=d.dispute_id, outcome="won")["status"] == "won"
    assert (balance(conn, alice), balance(conn, shop), suspense(conn)) == (400, 600, 0)
    assert core.check_invariants(conn)["ok"]


def test_lost_pays_the_payer_and_a_dispute_resolves_once(conn, sale):
    alice, shop = sale
    d = dispute(conn, pay(conn, "p1", alice, shop, 600))
    disputes.resolve(conn, dispute_id=d.dispute_id, outcome="lost")
    assert disputes.resolve(conn, dispute_id=d.dispute_id, outcome="lost")["status"] == "lost"  # retry: no-op
    with pytest.raises(disputes.DisputeConflict, match="already lost"):
        disputes.resolve(conn, dispute_id=d.dispute_id, outcome="won")
    assert (balance(conn, alice), balance(conn, shop), suspense(conn)) == (1_000, 0, 0)
    assert core.check_invariants(conn)["ok"]


def test_racing_resolutions_move_the_money_once(pool, conn, sale):
    d = dispute(conn, pay(conn, "p1", *sale, 600))
    results = run_together(pool, 16, lambda c, i: disputes.resolve(c, dispute_id=d.dispute_id,
                                                                    outcome="won" if i % 2 else "lost"))
    winner = disputes.get_dispute(conn, d.dispute_id)["status"]
    assert Counter(map(outcome, results)) == {"ok": 8, "DisputeConflict": 8}
    assert suspense(conn) == 0 and core.check_invariants(conn)["ok"]
    alice, shop = sale
    assert (balance(conn, alice), balance(conn, shop)) == ((400, 600) if winner == "won" else (1_000, 0))


def test_even_the_owner_cannot_reopen_or_flip_a_dispute(owner_conn, conn, sale):
    d = dispute(conn, pay(conn, "p1", *sale, 600))
    disputes.resolve(conn, dispute_id=d.dispute_id, outcome="won")
    with pytest.raises(errors.RestrictViolation, match="already won"):
        owner_conn.execute("UPDATE disputes SET status = 'lost' WHERE id = %s", (d.dispute_id,))
    with pytest.raises(errors.RestrictViolation):
        owner_conn.execute("DELETE FROM disputes")


# ----------------------------------------------------- never refunded twice

def test_a_disputed_payment_cannot_be_reversed(conn, sale):
    p = pay(conn, "p1", *sale, 600)
    dispute(conn, p)
    with pytest.raises(core.Disputed):
        core.reverse(conn, client=CLIENT, key="r1", transaction_id=p)


def test_the_database_refuses_that_reversal_too(conn, sale):
    p = pay(conn, "p1", *sale, 600)
    dispute(conn, p)
    with pytest.raises(errors.CheckViolation, match="is disputed"):
        conn.execute("INSERT INTO transactions (client_id, idempotency_key, request_hash, currency, reverses_id) "
                     "VALUES ('x', 'raw', 'h', 'INR', %s)", (p,))


def test_a_reversed_payment_or_a_reversal_cannot_be_disputed(conn, sale):
    p = pay(conn, "p1", *sale, 600)
    r = core.reverse(conn, client=CLIENT, key="r1", transaction_id=p).transaction_id
    with pytest.raises(disputes.DisputeConflict, match="was reversed"):
        dispute(conn, p)
    with pytest.raises(core.LedgerError, match="is a reversal"):
        dispute(conn, r)


def test_disputes_and_reversals_racing_never_both_win(pool, conn, owner_conn, make_account):
    # Ten payments; each gets a dispute and a reversal released together. The
    # shops hold other money too, so the funds check cannot be what stops the
    # second refund: only the dispute/reversal rule can.
    disputes.set_suspense(owner_conn, "INR")
    pays = []
    for i in range(10):
        payer, shop = make_account(f"payer{i}", 1_000), make_account(f"shop{i}", 5_000)
        pays.append(pay(conn, f"p{i}", payer, shop, 600))

    def work(c, i):
        txn = pays[i // 2]
        if i % 2:
            return core.reverse(c, client=CLIENT, key=f"r{i}", transaction_id=txn)
        return dispute(c, txn, key=f"cb{i}")

    results = run_together(pool, 20, work)
    for i in range(10):
        pair = [outcome(results[2 * i]), outcome(results[2 * i + 1])]
        assert pair.count("ok") == 1, (i, pair)
    assert core.check_invariants(conn)["ok"]


# ------------------------------------------------------------- the money

def test_the_database_refuses_a_dispute_that_moves_the_wrong_amount(conn, sale):
    alice, shop = sale
    p = pay(conn, "p1", alice, shop, 600)
    sus = core.account_id(conn, "disputes:INR")
    with pytest.raises(errors.CheckViolation, match="does not move"):
        with conn.transaction():
            t = conn.execute("INSERT INTO transactions (client_id, idempotency_key, request_hash, currency) "
                             "VALUES ('x', 'raw', 'h', 'INR') RETURNING id").fetchone()[0]
            conn.execute("INSERT INTO entries (transaction_id, account_id, currency, amount) VALUES "
                         "(%s, %s, 'INR', -100), (%s, %s, 'INR', 100)", (t, shop, t, sus))
            conn.execute("INSERT INTO disputes (client_id, idempotency_key, request_hash, transaction_id, "
                         "payer_account, merchant_account, currency, amount, open_transaction_id) "
                         "VALUES ('x', 'raw', 'h', %s, %s, %s, 'INR', 600, %s)", (p, alice, shop, t))


def test_the_audit_catches_suspense_that_disagrees_with_open_disputes(owner_conn, conn, sale, make_account):
    alice, shop = sale
    dispute(conn, pay(conn, "p1", alice, shop, 600))
    sus = core.account_id(conn, "disputes:INR")
    with owner_conn.transaction():  # money leaves suspense outside any dispute
        owner_conn.execute("SET LOCAL session_replication_role = replica")
        owner_conn.execute("UPDATE accounts SET balance = balance - 1 WHERE id = %s", (sus,))
    report = core.check_invariants(conn)
    assert not report["ok"] and report["dispute_drift"][0]["open_disputes"] == 600


# --------------------------------------------------------------------- API

def test_api_disputes_are_opened_and_resolved_by_admins(api, conn, sale):
    alice, shop = sale
    p = pay(conn, "p1", alice, shop, 600)
    ops = api("ops", admin=True)
    merchant = api("shop-app", grants=["shop"])
    assert merchant.post("/disputes", headers={"Idempotency-Key": "cb1"}, json={"transaction_id": p}).status_code == 403
    r = ops.post("/disputes", headers={"Idempotency-Key": "cb1"}, json={"transaction_id": p, "reason": "fraud"})
    assert (r.status_code, r.json()["status"]) == (201, "open")
    did = r.json()["id"]
    assert merchant.get(f"/disputes/{did}").json()["amount"] == 600  # the merchant can see its dispute
    assert api("stranger").get(f"/disputes/{did}").status_code == 404
    lost = ops.post(f"/disputes/{did}/resolve", json={"outcome": "lost"})
    assert (lost.status_code, lost.json()["status"]) == (200, "lost")
    assert ops.post(f"/disputes/{did}/resolve", json={"outcome": "maybe"}).status_code == 422
    assert balance(conn, alice) == 1_000


def test_api_a_payments_dispute_is_found_from_the_payment(api, conn, sale):
    alice, shop = sale
    p = pay(conn, "p1", alice, shop, 600)
    ops = api("ops", admin=True)
    assert ops.get(f"/transactions/{p}/dispute").json() is None
    d = ops.post("/disputes", headers={"Idempotency-Key": "cb1"}, json={"transaction_id": p}).json()
    assert ops.get(f"/transactions/{p}/dispute").json()["id"] == d["id"]
    assert api("stranger").get(f"/transactions/{p}/dispute").status_code == 404
