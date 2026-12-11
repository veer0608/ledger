"""Saved payees and recurring payments.

    schedules.add_payee(conn, "wallet-app", "Landlord", account_id=6)
    schedules.create(conn, client, from_account=5, to_account=6, amount=1_200_00, every="month",
                     start=date(2026, 1, 1), memo="rent")
    schedules.run_due(conn)            # from a scheduler: python -m ledger.jobs pay-schedules

Payees are an address book per client. Checking an account before saving it
(check_account) shows the name the account is registered under, the way a
bank's "confirmation of payee" does, so a mistyped number is caught before
money goes to it. That is a deliberate exception to "another client's account
answers 404": it reveals the account's name and currency, never its balance.

The runner pays each due date of each schedule once. It takes the schedule's
row lock (SKIP LOCKED, so several runners share the work), posts the payment
under the key `schedule-<id>-<due date>`, and moves next_run on, all in one
database transaction. Running it twice, or two runners at once, pays nothing
twice. A payment that fails (not enough money, say) is skipped and recorded,
like a bank's standing instruction; three failures in a row pause the
schedule. If the runner itself was down for some days, each missed date is
paid when it next runs. Resuming a schedule the client paused does not pay
the dates it skipped while paused: it carries on from the next due date.
"""
from __future__ import annotations

import calendar
from datetime import date, timedelta

from psycopg import errors

from . import core, notifications, recon

EVERY = ("day", "week", "month")
FAILURES_BEFORE_PAUSE = 3
NEW_PAYEE_HOURS = 24


# ------------------------------------------------------------------ payees

def check_account(conn, account_id: int) -> dict:
    """The name and currency an account is registered under: confirmation of payee."""
    row = core._cur(conn).execute(
        "SELECT id, name, currency, receives_for IS NOT NULL AS receives_only FROM accounts WHERE id = %s",
        (account_id,)).fetchone()
    if row is None:
        raise core.NotFound(f"there is no account {account_id}")
    return row


def add_payee(conn, client_id: str, name: str, account_id: int) -> dict:
    core._check_text(name, "payee name", 100, required=True)
    try:
        return core._cur(conn).execute(
            "INSERT INTO payees (client_id, name, account_id) VALUES (%s, %s, %s) RETURNING id",
            (client_id, name.strip(), account_id)).fetchone() | {"name": name.strip()}
    except errors.UniqueViolation as exc:
        what = "that name" if "name" in (exc.diag.constraint_name or "") else "that account"
        raise core.Conflict(f"you already have a payee with {what}") from None
    except errors.ForeignKeyViolation:
        raise core.NotFound(f"there is no account {account_id}") from None


def list_payees(conn, client_id: str) -> list[dict]:
    return core._cur(conn).execute(
        """SELECT p.id, p.name, p.account_id, a.name AS account_name, a.currency, p.created_at,
                  p.created_at > now() - make_interval(hours => %(h)s) AS is_new
           FROM payees p JOIN accounts a ON a.id = p.account_id
           WHERE p.client_id = %(c)s ORDER BY lower(p.name)""",
        {"c": client_id, "h": NEW_PAYEE_HOURS}).fetchall()


def remove_payee(conn, client_id: str, payee_id: int) -> None:
    if conn.execute("DELETE FROM payees WHERE id = %s AND client_id = %s RETURNING id",
                    (payee_id, client_id)).fetchone() is None:
        raise core.NotFound(f"payee {payee_id} not found")


# --------------------------------------------------------------- schedules

def step(day: date, every: str, anchor_day: int) -> date:
    """The next due date after `day`. Monthly keeps its anchor day where the month has one."""
    if every == "day":
        return day + timedelta(days=1)
    if every == "week":
        return day + timedelta(days=7)
    year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    return date(year, month, min(anchor_day, calendar.monthrange(year, month)[1]))


def get(conn, schedule_id: int) -> dict:
    row = core._cur(conn).execute("SELECT * FROM schedules WHERE id = %s", (schedule_id,)).fetchone()
    if row is None:
        raise core.NotFound(f"schedule {schedule_id} not found")
    return row


def list_for(conn, client: dict) -> list[dict]:
    return core._cur(conn).execute(
        "SELECT * FROM schedules WHERE %(admin)s OR client_id = %(c)s ORDER BY status = 'active' DESC, next_run, id",
        {"admin": client["is_admin"], "c": client["id"]}).fetchall()


def create(conn, client: dict, *, from_account: int, to_account: int, amount: int, every: str, start: date,
           end: date | None = None, memo: str | None = None, today: date | None = None) -> dict:
    """A new recurring payment. The caller has already checked the client may use from_account."""
    today = today or recon.local_today()
    core._check_amount(amount)
    core._check_text(memo, "memo", 500, required=False)
    if every not in EVERY:
        raise core.LedgerError(f"every must be one of {EVERY}")
    if start < today:
        raise core.LedgerError("the first payment cannot be in the past")
    if end is not None and end < start:
        raise core.LedgerError("the last date cannot be before the first")
    if from_account == to_account:
        raise core.LedgerError("cannot pay an account to itself")
    src = core.get_account(conn, from_account)
    if src["receives_for"] is not None:
        raise core.ReceiveOnly(f"account {from_account} only receives payments")
    dst = core.get_account(conn, to_account)
    if dst["currency"] != src["currency"]:
        raise core.CurrencyMismatch(f"accounts are in different currencies: {src['currency']} and {dst['currency']}")
    return core._cur(conn).execute(
        """INSERT INTO schedules (client_id, from_account, to_account, currency, amount, memo, every, anchor_day,
                                  next_run, end_date)
           VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *""",
        (client["id"], from_account, to_account, src["currency"], amount, memo, every, start.day, start, end),
    ).fetchone()


def set_status(conn, client: dict, schedule_id: int, action: str, today: date | None = None) -> dict:
    """pause, resume or cancel. Only the client that made it (or an admin)."""
    today = today or recon.local_today()
    s = get(conn, schedule_id)
    if s["client_id"] != client["id"] and not client["is_admin"]:
        raise core.NotFound(f"schedule {schedule_id} not found")
    if s["status"] in ("cancelled", "finished"):
        raise core.Conflict(f"schedule {schedule_id} is {s['status']}")
    if action == "pause":
        conn.execute("UPDATE schedules SET status = 'paused' WHERE id = %s", (schedule_id,))
    elif action == "cancel":
        conn.execute("UPDATE schedules SET status = 'cancelled' WHERE id = %s", (schedule_id,))
    elif action == "resume":
        # Carry on from the next due date; dates skipped while paused are not paid.
        next_run = s["next_run"]
        while next_run < today:
            next_run = step(next_run, s["every"], s["anchor_day"])
        if s["end_date"] is not None and next_run > s["end_date"]:
            conn.execute("UPDATE schedules SET status = 'finished', last_result = 'ended while paused' WHERE id = %s",
                         (schedule_id,))
        else:
            conn.execute("UPDATE schedules SET status = 'active', next_run = %s, failures = 0 WHERE id = %s",
                         (next_run, schedule_id))
    else:
        raise core.LedgerError("action must be pause, resume or cancel")
    return get(conn, schedule_id)


def run_due(conn, today: date | None = None, limit: int = 10_000) -> dict:
    """Pay every due date of every active schedule, oldest first. Returns counts."""
    today = today or recon.local_today()
    counts = {"paid": 0, "failed": 0, "paused": 0, "finished": 0}
    for _ in range(limit):
        with conn.transaction():
            s = core._cur(conn).execute(
                """SELECT * FROM schedules WHERE status = 'active' AND next_run <= %s
                   ORDER BY next_run, id LIMIT 1 FOR UPDATE SKIP LOCKED""", (today,)).fetchone()
            if s is None:
                return counts
            due = s["next_run"]
            owner = core._cur(conn).execute("SELECT id, is_admin, revoked_at FROM api_clients WHERE id = %s",
                                            (s["client_id"],)).fetchone()
            status, failures, runs = "active", s["failures"], s["runs"]
            if owner is None or owner["revoked_at"] is not None or not core.can_use(conn, owner, s["from_account"]):
                status, result = "paused", f"{due}: paused, {s['client_id']} may no longer use account {s['from_account']}"
                counts["paused"] += 1
            else:
                try:
                    with conn.transaction():
                        posted = core.transfer(conn, client=s["client_id"], key=f"schedule-{s['id']}-{due.isoformat()}",
                                               from_account=s["from_account"], to_account=s["to_account"],
                                               amount=s["amount"], memo=f"{s['memo'] or 'recurring payment'} ({due})")
                        # Checks deferred to COMMIT would fire after this savepoint, failing the
                        # whole run instead of this one payment; run the controls check here.
                        try:
                            conn.execute("SET CONSTRAINTS entries_account_controls IMMEDIATE")
                        except errors.CheckViolation as exc:
                            core.raise_if_blocked(exc)
                            raise
                        conn.execute("SET CONSTRAINTS entries_account_controls DEFERRED")
                    runs, failures = runs + 1, 0
                    result = f"{due}: paid, transaction {posted.transaction_id}"
                    counts["paid"] += 1
                except core.PeriodClosed:
                    continue  # the books closed mid-payment: nothing changed, so the next pass retries it
                except core.LedgerError as exc:
                    failures += 1
                    result = f"{due}: not paid, {exc}"
                    counts["failed"] += 1
                    alert = {"schedule_id": s["id"], "due": due.isoformat(), "to_account": s["to_account"]}
                    notifications.add(conn, s["client_id"], "schedule.skipped", account_id=s["from_account"],
                                      amount=-s["amount"], currency=s["currency"], data=alert | {"reason": str(exc)})
                    if failures >= FAILURES_BEFORE_PAUSE:
                        status, result = "paused", result + f"; paused after {failures} failures in a row"
                        counts["paused"] += 1
                        notifications.add(conn, s["client_id"], "schedule.paused", account_id=s["from_account"],
                                          amount=-s["amount"], currency=s["currency"],
                                          data=alert | {"reason": f"{failures} payments in a row could not be made"})
            next_run = step(due, s["every"], s["anchor_day"])
            if status == "active" and s["end_date"] is not None and next_run > s["end_date"]:
                status = "finished"
                counts["finished"] += 1
            conn.execute(
                """UPDATE schedules SET next_run = %s, runs = %s, failures = %s, last_run_on = %s, last_result = %s,
                                        status = %s WHERE id = %s""",
                (next_run, runs, failures, due, result[:500], status, s["id"]))
    return counts
