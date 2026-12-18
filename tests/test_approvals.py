"""Two-person approval: large payments wait for someone else, and are paid exactly once."""
from collections import Counter

import pytest
from psycopg import errors

from ledger import approvals, controls, core, notifications
from tests.conftest import CLIENT, balance
from tests.test_concurrency import outcome, run_together

MAKER = {"id": "maker", "is_admin": False}
CHECKER = {"id": "checker", "is_admin": False}
OUTSIDER = {"id": "outsider", "is_admin": False}


@pytest.fixture
def setup(conn, owner_conn, make_account):
    """alice is owned by maker; checker has a grant on it; the bar is 1,000."""
    for c in ("maker", "checker", "outsider"):
        core.create_client(owner_conn, c)
    a = core.create_account(conn, "alice", "INR", owner="maker")["id"]
    b = make_account("bob")
    mint = make_account("mint", allow_negative=True)
    core.transfer(conn, client=CLIENT, key="fund", from_account=mint, to_account=a, amount=100_000)
    core.grant(owner_conn, "checker", "alice")
    controls.set_approval_threshold(conn, a, 1_000)
    return a, b


def pay(conn, key, src, dst, amount, client="maker"):
    return core.transfer(conn, client=client, key=key, from_account=src, to_account=dst, amount=amount)


def ask(conn, a, b, amount=5_000, key="r1", who=MAKER):
    return approvals.request(conn, who, key=key, from_account=a, to_account=b, amount=amount, memo="laptop")[0]


# ---------------------------------------------------------------- the rule

def test_under_the_bar_pays_directly_at_the_bar_it_needs_approval(conn, setup):
    a, b = setup
    pay(conn, "small", a, b, 999)
    with pytest.raises(core.NeedsApproval, match=r"payments of INR 10\.00 or more from account \d+ need a second person"):
        pay(conn, "big", a, b, 1_000)
    with pytest.raises(core.NeedsApproval):
        core.authorize(conn, client="maker", key="h", account=a, payee=b, amount=1_000)
    assert balance(conn, a) == 99_001


def test_approved_by_someone_else_it_is_paid(conn, setup):
    a, b = setup
    r = ask(conn, a, b)
    assert (r["status"], balance(conn, b)) == ("pending", 0)
    done = approvals.approve(conn, CHECKER, r["id"])
    assert (done["status"], done["decided_by"], balance(conn, b)) == ("approved", "checker", 5_000)
    assert core.get_transaction(conn, done["transaction_id"])["memo"] == "laptop"


def test_nobody_approves_their_own(conn, owner_conn, setup):
    a, b = setup
    r = ask(conn, a, b)
    with pytest.raises(core.Forbidden, match="someone else"):
        approvals.approve(conn, MAKER, r["id"])
    # And if the app skipped that check, the database still refuses the row.
    with pytest.raises(errors.CheckViolation, match="approver_is_not_maker"):
        conn.execute("UPDATE payment_requests SET status = 'approved', decided_by = 'maker', transaction_id = %s "
                     "WHERE id = %s", (pay(conn, "x", a, b, 1, client="maker").transaction_id, r["id"]))


def test_a_stranger_cannot_see_or_decide_it(conn, setup):
    a, b = setup
    r = ask(conn, a, b)
    with pytest.raises(core.NotFound):
        approvals.approve(conn, OUTSIDER, r["id"])
    assert approvals.list_for(conn, OUTSIDER) == []
    [mine] = approvals.list_for(conn, MAKER)
    [theirs] = approvals.list_for(conn, CHECKER)
    assert (mine["can_decide"], mine["can_cancel"], theirs["can_decide"], theirs["can_cancel"]) == (False, True, True, False)


def test_reject_and_cancel_move_nothing(conn, setup):
    a, b = setup
    r1, r2 = ask(conn, a, b, key="r1"), ask(conn, a, b, key="r2")
    assert approvals.reject(conn, CHECKER, r1["id"])["status"] == "rejected"
    with pytest.raises(core.Forbidden, match="only the person who made"):
        approvals.cancel(conn, CHECKER, r2["id"])
    assert approvals.cancel(conn, MAKER, r2["id"])["status"] == "cancelled"
    with pytest.raises(core.Conflict, match="already rejected"):
        approvals.approve(conn, CHECKER, r1["id"])
    assert balance(conn, b) == 0


def test_two_approvers_at_once_pay_once(pool, conn, owner_conn, setup):
    a, b = setup
    for i in range(7):
        core.create_client(owner_conn, f"approver{i}")
        core.grant(owner_conn, f"approver{i}", "alice")
    r = ask(conn, a, b)
    results = run_together(pool, 8, lambda c, i: approvals.approve(
        c, {"id": f"approver{i}" if i < 7 else "checker", "is_admin": False}, r["id"]))
    assert Counter(outcome(x) for x in results) == {"ok": 1, "Conflict": 7}
    assert balance(conn, b) == 5_000


def test_a_failed_payment_leaves_the_request_waiting(conn, setup):
    a, b = setup
    r = ask(conn, a, b, amount=200_000)  # more than alice has
    with pytest.raises(core.InsufficientFunds):
        approvals.approve(conn, CHECKER, r["id"])
    assert approvals.get(conn, r["id"])["status"] == "pending"
    controls.set_frozen(conn, a, True)
    r2 = ask(conn, a, b, key="r2")
    with pytest.raises(core.AccountFrozen):
        approvals.approve(conn, CHECKER, r2["id"])
    assert approvals.get(conn, r2["id"])["status"] == "pending"


def test_an_expired_request_cannot_be_approved(conn, owner_conn, setup):
    a, b = setup
    # The app cannot set an expiry, and the guard refuses edits even from the
    # owner, so the owner files one that is already a week old.
    rid = owner_conn.execute(
        """INSERT INTO payment_requests (client_id, idempotency_key, request_hash, from_account, to_account, currency,
                                         amount, created_at, expires_at)
           VALUES ('maker', 'old', 'h', %s, %s, 'INR', 5000, now() - interval '8 days', now() - interval '1 day')
           RETURNING id""", (a, b)).fetchone()[0]
    r = approvals.get(conn, rid)
    assert r["status"] == "expired"
    with pytest.raises(core.Conflict, match="expired"):
        approvals.approve(conn, CHECKER, r["id"])


# ------------------------------------------------- the database, not the app

def test_an_approval_pays_only_what_was_approved(conn, setup):
    # An approved request for 5,000 cannot carry a 9,000 payment, even if the
    # app writes the link itself.
    a, b = setup
    r = ask(conn, a, b)
    with pytest.raises(errors.CheckViolation, match="needs approval"):
        with conn.transaction():
            t = core.transfer(conn, client="maker", key="sneak", from_account=a, to_account=b, amount=9_000)
            conn.execute("UPDATE payment_requests SET status = 'approved', decided_by = 'checker', transaction_id = %s "
                         "WHERE id = %s", (t.transaction_id, r["id"]))
    assert balance(conn, b) == 0


def test_a_decided_request_never_changes(conn, setup):
    a, b = setup
    r = approvals.approve(conn, CHECKER, ask(conn, a, b)["id"])
    with pytest.raises(errors.RestrictViolation, match="already approved"):
        conn.execute("UPDATE payment_requests SET status = 'rejected' WHERE id = %s", (r["id"],))
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("UPDATE payment_requests SET amount = 1")
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("INSERT INTO payment_requests (client_id, idempotency_key, request_hash, from_account, to_account, "
                     "currency, amount, status) VALUES ('maker', 'k', 'h', %s, %s, 'INR', 5, 'approved')", (a, b))


def test_loosening_waits_a_day_tightening_is_instant(conn, owner_conn, setup):
    a, b = setup
    c = controls.set_approval_threshold(conn, a, None)
    assert (c["approval_threshold"], c["threshold_change_pending"]) == (1_000, True)
    with pytest.raises(core.NeedsApproval):
        pay(conn, "big", a, b, 5_000)
    owner_conn.execute("UPDATE account_controls SET threshold_from = now() - interval '1 second'")
    pay(conn, "big", a, b, 5_000)
    c = controls.set_approval_threshold(conn, a, 300)
    assert (c["approval_threshold"], c["threshold_change_pending"]) == (300, False)
    with pytest.raises(core.NeedsApproval):
        pay(conn, "mid", a, b, 300)


# ------------------------------------------------------------ alerts, API

def test_the_people_involved_are_told(conn, setup):
    a, b = setup
    r = ask(conn, a, b)
    assert notifications.inbox(conn, "checker")["notifications"][0]["message"] == \
        "maker asks to pay ₹50.00 from alice to bob: laptop: approve or reject it"
    assert all(n["kind"] != "approval.requested" for n in notifications.inbox(conn, "maker")["notifications"])
    approvals.approve(conn, CHECKER, r["id"])
    assert notifications.inbox(conn, "maker")["notifications"][0]["message"] == \
        "checker approved your payment of ₹50.00 from alice to bob; it is paid"


def test_api_request_and_approve(api, owner_conn):
    core.create_account(owner_conn, "bank", "INR", allow_negative=True)
    maker = api("shop-1", grants=["bank"])
    a = maker.post("/accounts", json={"name": "a", "currency": "INR"}).json()["id"]
    b = maker.post("/accounts", json={"name": "b", "currency": "INR"}).json()["id"]
    checker = api("shop-2", grants=["a"])
    stranger = api("shop-3")
    bank = core.account_id(owner_conn, "bank")
    maker.post("/transfers", headers={"Idempotency-Key": "f"}, json={"from_account": bank, "to_account": a, "amount": 50_000})
    assert maker.put(f"/accounts/{a}/approval-threshold", json={"approval_threshold": 10_000}).json()["approval_threshold"] == 10_000

    big = {"from_account": a, "to_account": b, "amount": 20_000, "memo": "rent"}
    refused = maker.post("/transfers", headers={"Idempotency-Key": "t"}, json=big)
    assert (refused.status_code, refused.json()["error"]) == (422, "needs_approval")
    made = maker.post("/payment-requests", headers={"Idempotency-Key": "r"}, json=big)
    again = maker.post("/payment-requests", headers={"Idempotency-Key": "r"}, json=big)
    assert (made.status_code, again.status_code, again.json()["id"]) == (201, 200, made.json()["id"])
    rid = made.json()["id"]
    assert maker.post(f"/payment-requests/{rid}/approve").status_code == 403
    assert stranger.post(f"/payment-requests/{rid}/approve").status_code == 404
    assert [x["can_decide"] for x in checker.get("/payment-requests?status=pending").json()] == [True]
    done = checker.post(f"/payment-requests/{rid}/approve").json()
    assert (done["status"], done["decided_by"]) == ("approved", "shop-2")
    assert maker.get(f"/accounts/{b}").json()["balance"] == 20_000
    assert checker.post(f"/payment-requests/{rid}/approve").status_code == 409
