"""Account controls: freeze an account, cap what leaves it per day.

The rules live in the database (see the account controls section of
schema.sql): a deferred trigger checks every outgoing entry at COMMIT and a
trigger checks every new hold, so no path that moves money can skip them.
This module reads the state and calls the two functions that change it.
"""
from __future__ import annotations

from psycopg import errors

from . import core


def get(conn, account_id: int) -> dict:
    row = core._cur(conn).execute(
        """SELECT c.frozen_at, ledger_effective_limit(c) AS daily_limit,
                  CASE WHEN c.pending_from > now() THEN c.pending_limit END AS pending_limit,
                  CASE WHEN c.pending_from > now() THEN c.pending_from END AS pending_from,
                  ledger_effective_threshold(c) AS approval_threshold,
                  CASE WHEN c.threshold_from > now() THEN c.pending_threshold END AS pending_threshold,
                  CASE WHEN c.threshold_from > now() THEN c.threshold_from END AS threshold_from
           FROM account_controls c WHERE c.account_id = %s""", (account_id,)).fetchone()
    row = row or {"frozen_at": None, "daily_limit": None, "pending_limit": None, "pending_from": None,
                  "approval_threshold": None, "pending_threshold": None, "threshold_from": None}
    spent = conn.execute("SELECT ledger_spent_today(%s)", (account_id,)).fetchone()[0]
    limit = row["daily_limit"]
    return {"account_id": account_id, "frozen": row["frozen_at"] is not None, **row,
            "raise_pending": row["pending_from"] is not None,
            "threshold_change_pending": row["threshold_from"] is not None,
            "spent_today": spent, "left_today": None if limit is None else max(0, limit - spent)}


def _call(conn, sql: str, args: tuple, account_id: int) -> dict:
    try:
        with conn.transaction():
            conn.execute(sql, args)
    except errors.NoDataFound:
        raise core.NotFound(f"account {account_id} not found") from None
    except errors.CheckViolation as exc:
        raise core.LedgerError(exc.diag.message_primary) from None
    return get(conn, account_id)


def set_frozen(conn, account_id: int, frozen: bool) -> dict:
    return _call(conn, "SELECT ledger_set_frozen(%s, %s)", (account_id, frozen), account_id)


def set_approval_threshold(conn, account_id: int, threshold: int | None) -> dict:
    """Payments of THRESHOLD or more need a second person. Lower: now; higher or None: after 24 hours."""
    return _call(conn, "SELECT ledger_set_approval_threshold(%s, %s)", (account_id, threshold), account_id)


def set_daily_limit(conn, account_id: int, limit: int | None) -> dict:
    """Lower takes effect now; raise (or None, no limit) after 24 hours."""
    return _call(conn, "SELECT ledger_set_daily_limit(%s, %s)", (account_id, limit), account_id)
