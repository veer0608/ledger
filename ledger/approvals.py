"""Two-person approval: a large payment is a request until someone else approves it.

The database decides what may be paid (see the two-person approval section
of schema.sql): at COMMIT, a debit at or over the account's threshold must
belong to an approved request for exactly that account and amount, decided
by a client other than the maker, and a decided request never changes. This
module files requests and decides them. Who may decide is checked here, from
the API key: anyone who may spend from the account, except the maker.
"""
from __future__ import annotations

from psycopg import errors

from . import core

COLUMNS = """r.id, r.client_id AS requested_by, r.from_account, r.to_account, r.currency, r.amount, r.memo,
             CASE WHEN r.status = 'pending' AND r.expires_at <= now() THEN 'expired' ELSE r.status END AS status,
             r.decided_by, r.transaction_id, r.created_at, r.expires_at, r.decided_at"""


def request(conn, client: dict, *, key: str, from_account: int, to_account: int, amount: int,
            memo: str | None = None) -> tuple[dict, bool]:
    """File a payment request. Returns (request, replayed)."""
    core._check_text(key, "idempotency key", 255, required=True)
    if not core.can_use(conn, client, from_account):
        raise core.NotFound(f"account {from_account} not found")
    request_hash = core._request_hash({"op": "payment_request", "from": from_account, "to": to_account,
                                       "amount": amount, "memo": memo})
    try:
        with conn.transaction():
            src = core.get_account(conn, from_account)
            dst = core.get_account(conn, to_account)
            if src["currency"] != dst["currency"]:
                raise core.LedgerError(f"account {from_account} holds {src['currency']} and {to_account} holds {dst['currency']}")
            rid = conn.execute(
                """INSERT INTO payment_requests (client_id, idempotency_key, request_hash, from_account, to_account,
                                                 currency, amount, memo)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (client["id"], key, request_hash, from_account, to_account, src["currency"], amount, memo)).fetchone()[0]
        return get(conn, rid), False
    except errors.UniqueViolation:
        row = conn.execute("SELECT id, request_hash FROM payment_requests WHERE client_id = %s AND idempotency_key = %s",
                           (client["id"], key)).fetchone()
        if row[1] != request_hash:
            raise core.IdempotencyConflict(f"idempotency key {key!r} was already used for a different request") from None
        return get(conn, row[0]), True
    except errors.CheckViolation as exc:
        raise core.LedgerError(exc.diag.message_primary) from None


def get(conn, request_id: int) -> dict:
    row = core._cur(conn).execute(f"SELECT {COLUMNS} FROM payment_requests r WHERE r.id = %s", (request_id,)).fetchone()
    if row is None:
        raise core.NotFound(f"payment request {request_id} not found")
    return row


def visible(conn, client: dict, request_id: int) -> dict:
    """The request, if this client made it or may spend from its account; else 404."""
    r = get(conn, request_id)
    if r["requested_by"] != client["id"] and not core.can_use(conn, client, r["from_account"]):
        raise core.NotFound(f"payment request {request_id} not found")
    return r


def list_for(conn, client: dict, status: str | None = None, limit: int = 100) -> list[dict]:
    rows = core._cur(conn).execute(
        f"""SELECT {COLUMNS} FROM payment_requests r
            WHERE %(admin)s OR r.client_id = %(c)s
               OR EXISTS (SELECT 1 FROM accounts a WHERE a.id = r.from_account AND a.owner_client = %(c)s)
               OR EXISTS (SELECT 1 FROM client_grants g WHERE g.client_id = %(c)s AND g.account_id = r.from_account)
            ORDER BY (r.status = 'pending' AND r.expires_at > now()) DESC, r.id DESC LIMIT %(n)s""",
        {"admin": client["is_admin"], "c": client["id"], "n": limit}).fetchall()
    for r in rows:
        r["can_decide"] = r["status"] == "pending" and r["requested_by"] != client["id"]
        r["can_cancel"] = r["status"] == "pending" and r["requested_by"] == client["id"]
    return [r for r in rows if status is None or r["status"] == status]


def _decide(conn, client: dict, request_id: int, status: str) -> dict:
    r = visible(conn, client, request_id)
    try:
        with conn.transaction():
            # Lock it: two approvers clicking at once queue here, and the second sees it decided.
            row = conn.execute("SELECT status, expires_at <= now() FROM payment_requests WHERE id = %s FOR UPDATE",
                               (request_id,)).fetchone()
            if row[0] != "pending":
                raise core.Conflict(f"payment request {request_id} is already {row[0]}")
            if status == "cancelled":
                if r["requested_by"] != client["id"]:
                    raise core.Forbidden("only the person who made a request can cancel it")
            elif r["requested_by"] == client["id"]:
                raise core.Forbidden("you made this request, so someone else has to approve or reject it")
            txn = None
            if status == "approved":
                if row[1]:
                    raise core.Conflict(f"payment request {request_id} has expired; make a new one")
                txn = core.transfer(conn, client=r["requested_by"], key=f"approval-{request_id}",
                                    from_account=r["from_account"], to_account=r["to_account"], amount=r["amount"],
                                    memo=r["memo"] or f"payment request {request_id}").transaction_id
            conn.execute("UPDATE payment_requests SET status = %s, decided_by = %s, transaction_id = %s WHERE id = %s",
                         (status, client["id"], txn, request_id))
    except errors.CheckViolation as exc:
        # Raised at COMMIT by the controls on the paying account: frozen, over the daily limit.
        core.raise_if_blocked(exc)
        raise
    return get(conn, request_id)


def approve(conn, client: dict, request_id: int) -> dict:
    """Pay it, in the same transaction as the approval. If the payment fails, the request stays pending."""
    return _decide(conn, client, request_id, "approved")


def reject(conn, client: dict, request_id: int) -> dict:
    return _decide(conn, client, request_id, "rejected")


def cancel(conn, client: dict, request_id: int) -> dict:
    return _decide(conn, client, request_id, "cancelled")
