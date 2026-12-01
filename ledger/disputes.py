"""Disputes (chargebacks): challenge a settled payment, then resolve it once.

    d = disputes.open_dispute(conn, client="ops", key="cb-881", transaction_id=42, reason="not received")
    disputes.resolve(conn, dispute_id=d.dispute_id, outcome="lost")   # the payer gets the money

Opening moves the disputed amount from the merchant into the suspense
account for its currency (`python -m ledger.migrate --dispute-suspense INR`).
`won` returns it to the merchant; `lost` pays it to the payer. The database
checks every one of those movements, lets a dispute resolve once, and keeps
a disputed payment from also being reversed.
"""
from __future__ import annotations

from dataclasses import dataclass

from psycopg import errors

from . import core

OUTCOMES = ("won", "lost")


@dataclass(frozen=True)
class Opened:
    dispute_id: int
    replayed: bool


class DisputeConflict(core.Conflict):
    code = "dispute_conflict"


def set_suspense(conn, currency: str) -> int:
    """Owner only. Opens `disputes:<CUR>` and makes it the suspense account for that currency."""
    row = conn.execute("SELECT account_id FROM dispute_suspense WHERE currency = %s", (currency,)).fetchone()
    if row:
        return row[0]
    acct = core.create_account(conn, f"disputes:{currency}", currency)["id"]
    try:
        conn.execute("INSERT INTO dispute_suspense (currency, account_id) VALUES (%s, %s)", (currency, acct))
    except errors.InsufficientPrivilege:
        raise core.Forbidden("only the database owner can set a suspense account") from None
    return acct


def get_dispute(conn, dispute_id: int) -> dict:
    row = core._cur(conn).execute("SELECT * FROM disputes WHERE id = %s", (dispute_id,)).fetchone()
    if row is None:
        raise core.NotFound(f"dispute {dispute_id} not found")
    return row


def _replay(conn, client: str, key: str, request_hash: str) -> Opened | None:
    row = conn.execute("SELECT id, request_hash FROM disputes WHERE client_id = %s AND idempotency_key = %s",
                       (client, key)).fetchone()
    if row is None:
        return None
    if row[1] != request_hash:
        raise core.IdempotencyConflict(f"idempotency key {key!r} was already used for a different request")
    return Opened(row[0], replayed=True)


def open_dispute(conn, *, client: str, key: str, transaction_id: int, amount: int | None = None,
                 reason: str | None = None) -> Opened:
    """Dispute a two-party payment, for all of it or part. The merchant must still hold the money."""
    core._check_text(client, "client id", 100, required=True)
    core._check_text(key, "idempotency key", 255, required=True)
    core._check_text(reason, "reason", 200, required=False)
    if amount is not None:
        core._check_amount(amount)
    request_hash = core._request_hash({"op": "dispute", "transaction": transaction_id, "amount": amount,
                                       "reason": reason})
    if (replay := _replay(conn, client, key, request_hash)):
        return replay

    txn = core.get_transaction(conn, transaction_id)
    if txn["reverses_id"] is not None:
        raise core.LedgerError(f"transaction {transaction_id} is a reversal and cannot be disputed")
    if len(txn["entries"]) != 2:
        raise core.LedgerError("only a payment between two accounts can be disputed")
    payer, merchant = sorted(txn["entries"], key=lambda e: e["amount"])
    amount = merchant["amount"] if amount is None else amount
    if amount > merchant["amount"]:
        raise core.LedgerError(f"cannot dispute {amount}; the payment was {merchant['amount']}")
    row = conn.execute("SELECT account_id FROM dispute_suspense WHERE currency = %s", (txn["currency"],)).fetchone()
    if row is None:
        raise core.LedgerError(f"no dispute suspense account for {txn['currency']}")
    suspense = row[0]

    try:
        with conn.transaction():
            cur = core._cur(conn)
            # The merchant's row is what a reversal of this payment locks too,
            # so a dispute and a reversal of one payment queue here.
            locked = {r["id"]: r for r in cur.execute(
                "SELECT id, balance, held FROM ledger_lock_accounts(%s)",
                (sorted({merchant["account_id"], suspense}),))}
            if (replay := _replay(conn, client, key, request_hash)):
                return replay
            if cur.execute("SELECT 1 FROM disputes WHERE transaction_id = %s", (transaction_id,)).fetchone():
                raise DisputeConflict(f"transaction {transaction_id} is already disputed")
            if cur.execute("SELECT 1 FROM transactions WHERE reverses_id = %s", (transaction_id,)).fetchone():
                raise DisputeConflict(f"transaction {transaction_id} was reversed; there is nothing to dispute")
            m = locked[merchant["account_id"]]
            if m["balance"] - m["held"] < amount:
                raise core.InsufficientFunds(
                    f"merchant account {merchant['account_id']} has {m['balance'] - m['held']} available "
                    f"and cannot cover a dispute of {amount}")
            open_txn = core._claim_transaction(cur, client, f"dispute-open-{transaction_id}", request_hash,
                                               txn["currency"], memo=f"dispute of transaction {transaction_id}")
            if open_txn is None:
                raise DisputeConflict(f"transaction {transaction_id} is already disputed")
            cur.executemany(
                "INSERT INTO entries (transaction_id, account_id, currency, amount) VALUES (%s, %s, %s, %s)",
                [(open_txn, merchant["account_id"], txn["currency"], -amount),
                 (open_txn, suspense, txn["currency"], amount)])
            dispute_id = cur.execute(
                """INSERT INTO disputes (client_id, idempotency_key, request_hash, transaction_id, payer_account,
                                         merchant_account, currency, amount, reason, open_transaction_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (client, key, request_hash, transaction_id, payer["account_id"], merchant["account_id"],
                 txn["currency"], amount, reason, open_txn),
            ).fetchone()["id"]
    except errors.UniqueViolation:
        if (replay := _replay(conn, client, key, request_hash)):
            return replay
        raise DisputeConflict(f"transaction {transaction_id} is already disputed") from None
    except errors.CheckViolation as exc:
        if exc.diag.constraint_name == "dispute_target":
            raise DisputeConflict(exc.diag.message_primary) from None
        if exc.diag.constraint_name == "balance_floor":
            raise core.InsufficientFunds("the merchant's balance would go below zero") from None
        raise
    return Opened(dispute_id, replayed=False)


def resolve(conn, *, dispute_id: int, outcome: str) -> dict:
    """Close an open dispute. Resolving it again the same way is a no-op, so retries are safe."""
    if outcome not in OUTCOMES:
        raise core.LedgerError(f"outcome must be one of {OUTCOMES}")
    d = get_dispute(conn, dispute_id)
    with conn.transaction():
        cur = core._cur(conn)
        suspense = cur.execute("SELECT account_id FROM dispute_suspense WHERE currency = %s",
                               (d["currency"],)).fetchone()["account_id"]
        to = d["merchant_account"] if outcome == "won" else d["payer_account"]
        # Accounts first, then the dispute row: the same order as holds.
        cur.execute("SELECT id FROM ledger_lock_accounts(%s)", (sorted({suspense, to}),)).fetchall()
        status = cur.execute("SELECT status FROM disputes WHERE id = %s FOR UPDATE", (dispute_id,)).fetchone()["status"]
        if status == outcome:
            return get_dispute(conn, dispute_id)
        if status != "open":
            raise DisputeConflict(f"dispute {dispute_id} is already {status}")
        close_txn = core._claim_transaction(
            cur, d["client_id"], f"dispute-{dispute_id}-{outcome}",
            core._request_hash({"op": "resolve", "dispute": dispute_id, "outcome": outcome}), d["currency"],
            memo=f"dispute {dispute_id} {outcome}")
        cur.executemany(
            "INSERT INTO entries (transaction_id, account_id, currency, amount) VALUES (%s, %s, %s, %s)",
            [(close_txn, suspense, d["currency"], -d["amount"]), (close_txn, to, d["currency"], d["amount"])])
        cur.execute("UPDATE disputes SET status = %s, close_transaction_id = %s, resolved_at = now() WHERE id = %s",
                    (outcome, close_txn, dispute_id))
    return get_dispute(conn, dispute_id)
