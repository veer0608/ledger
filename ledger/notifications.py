"""The notification inbox: each client's alerts, as sentences.

Money notifications are written by the database, from the event outbox, in
the same transaction as the money (see the notifications section of
schema.sql). This module reads them, words them, and marks them read. The
recurring-payment runner adds its own two kinds (a payment skipped, a
schedule paused) through add().
"""
from __future__ import annotations

from . import core
SYSTEM_NAMES = {"fx:": "currency exchange", "disputes:": "dispute holding", "bank:": "your bank"}
EXPONENT = {"JPY": 0, "KWD": 3}
SYMBOL = {"INR": "\u20b9", "USD": "$", "EUR": "\u20ac", "GBP": "\u00a3", "JPY": "\u00a5"}


def money(minor: int, currency: str) -> str:
    """Rs 1,23,456.78 style for INR, 123,456.78 elsewhere; always from integers."""
    e = EXPONENT.get(currency, 2)
    whole, frac = divmod(abs(minor), 10 ** e)
    digits = str(whole)
    if currency == "INR" and len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        head = ",".join([head[max(0, i - 2):i] for i in range(len(head), 0, -2)][::-1])
        grouped = f"{head},{tail}"
    else:
        grouped = f"{whole:,}"
    return f"{SYMBOL.get(currency, currency + ' ')}{grouped}" + (f".{frac:0{e}d}" if e else "")


def add(conn, client_id: str, kind: str, *, account_id: int | None = None, amount: int | None = None,
        currency: str | None = None, data: dict | None = None) -> None:
    from psycopg.types.json import Jsonb
    conn.execute(
        "INSERT INTO notifications (client_id, kind, account_id, amount, currency, data) VALUES (%s, %s, %s, %s, %s, %s)",
        (client_id, kind, account_id, amount, currency, Jsonb(data or {})))


def unread_count(conn, client_id: str) -> int:
    return conn.execute("SELECT count(*) FROM notifications WHERE client_id = %s AND read_at IS NULL",
                        (client_id,)).fetchone()[0]


def mark_read(conn, client_id: str, ids: list[int] | None = None) -> int:
    """Mark these (or all) of the client's unread notifications read. Returns how many changed."""
    if ids is None:
        rows = conn.execute("UPDATE notifications SET read_at = now() WHERE client_id = %s AND read_at IS NULL RETURNING id",
                            (client_id,)).fetchall()
    else:
        rows = conn.execute(
            "UPDATE notifications SET read_at = now() WHERE client_id = %s AND read_at IS NULL AND id = ANY(%s) RETURNING id",
            (client_id, ids)).fetchall()
    return len(rows)


def inbox(conn, client_id: str, *, unread_only: bool = False, limit: int = 50) -> dict:
    rows = core._cur(conn).execute(
        f"""SELECT id, kind, account_id, amount, currency, data, created_at, read_at FROM notifications
            WHERE client_id = %s {"AND read_at IS NULL" if unread_only else ""}
            ORDER BY id DESC LIMIT %s""", (client_id, limit)).fetchall()
    ids = {r["account_id"] for r in rows if r["account_id"]}
    for r in rows:
        d = r["data"]
        ids.update(x for x in d.get("others", []) if x)
        ids.update(d[k] for k in ("payer", "payee", "merchant", "to_account") if d.get(k))
    names = dict(conn.execute("SELECT id, name FROM accounts WHERE id = ANY(%s)", (list(ids),)).fetchall()) if ids else {}
    for r in rows:
        r["message"] = message(r, names)
    return {"unread": unread_count(conn, client_id), "notifications": rows}


def _name(names: dict, account_id) -> str:
    name = names.get(account_id, f"account #{account_id}")
    for prefix, friendly in SYSTEM_NAMES.items():
        if name.startswith(prefix):
            return friendly
    return name


def message(n: dict, names: dict) -> str:
    """One sentence for a notification, from the point of view of the account it is about."""
    kind, d = n["kind"], n["data"]
    amt = money(n["amount"], n["currency"]) if n["amount"] is not None else ""
    me = _name(names, n["account_id"]) if n["account_id"] else ""
    others = ", ".join(_name(names, x) for x in d.get("others", [])) or "another account"
    memo = f": {d['memo']}" if d.get("memo") else ""
    if kind == "transaction.posted":
        return (f"Received {amt} in {me} from {others}{memo}" if n["amount"] > 0
                else f"Sent {amt} from {me} to {others}{memo}")
    if kind == "transaction.reversed":
        return (f"Refund of {amt} into {me} (transaction {d.get('reverses_id')} reversed)" if n["amount"] > 0
                else f"{amt} refunded out of {me} (transaction {d.get('reverses_id')} reversed)")
    hold = f"Hold #{d.get('hold_id')}"
    payer, payee = _name(names, d.get("payer")), _name(names, d.get("payee"))
    paying = n["account_id"] == d.get("payer")
    if kind == "hold.authorized":
        return f"{amt} put on hold in {me} for {payee}" if paying else f"{payer} authorised {amt} for {me}"
    if kind == "hold.captured":
        taken = money(d["captured_amount"], n["currency"]) if d.get("captured_amount") else amt
        return (f"{hold} captured: {taken} paid from {me} to {payee}" if paying
                else f"{hold} captured: {taken} received from {payer}")
    if kind in ("hold.voided", "hold.expired"):
        how = "released" if kind == "hold.voided" else "expired"
        return f"{hold} {how}: {amt} available again in {me}" if paying else f"{hold} from {payer} was {how}"
    txn = f"transaction {d.get('transaction_id')}"
    merchant_side = n["account_id"] == d.get("merchant")
    if kind == "dispute.opened":
        return (f"A dispute was opened on {txn}: {amt} moved out of {me} until it is decided" if merchant_side
                else f"Your dispute of {amt} on {txn} is open")
    if kind == "dispute.won":
        return (f"Dispute on {txn} decided for you: {amt} returned to {me}" if merchant_side
                else f"Your dispute on {txn} was not upheld")
    if kind == "dispute.lost":
        return (f"Dispute on {txn} upheld: {amt} refunded to the payer" if merchant_side
                else f"Dispute upheld: {amt} refunded into {me}")
    if kind == "controls.frozen":
        return f"{me} was frozen: no money can leave it until it is unfrozen"
    if kind == "controls.unfrozen":
        return f"{me} was unfrozen"
    if kind == "controls.limit_lowered":
        return f"Daily limit on {me} lowered to {money(d['limit'], n['currency'])}, starting now"
    if kind == "controls.limit_raise_pending":
        new = money(d["limit"], n["currency"]) if d.get("limit") is not None else "no limit"
        return f"Daily limit on {me} will change to {new} in 24 hours. If this was not you, freeze the account"
    if kind == "controls.approval_tightened":
        return f"Payments of {money(d['threshold'], n['currency'])} or more from {me} now need a second person's approval"
    if kind == "controls.approval_loosen_pending":
        new = f"{money(d['threshold'], n['currency'])} or more" if d.get("threshold") is not None else "no payments"
        return (f"In 24 hours, {new} from {me} will need a second approval. "
                "If this was not you, freeze the account")
    if kind == "approval.requested":
        return f"{d.get('maker')} asks to pay {amt} from {me} to {_name(names, d.get('to_account'))}{memo}: approve or reject it"
    if kind == "approval.approved":
        return f"{d.get('decided_by')} approved your payment of {amt} from {me} to {_name(names, d.get('to_account'))}; it is paid"
    if kind == "approval.rejected":
        return f"{d.get('decided_by')} rejected your payment of {amt} from {me} to {_name(names, d.get('to_account'))}"
    if kind == "schedule.skipped":
        return f"Recurring payment of {amt} to {_name(names, d.get('to_account'))} on {d.get('due')} was skipped: {d.get('reason')}"
    if kind == "schedule.paused":
        return f"Recurring payment to {_name(names, d.get('to_account'))} was paused: {d.get('reason')}"
    return kind
