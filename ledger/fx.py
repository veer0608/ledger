"""Transfers between currencies: quote, then trade.

    q = fx.quote(conn, client="wallet-app", from_currency="USD", to_currency="INR", sell_amount=10_000)
    t = fx.trade(conn, client="wallet-app", key="pay-42", quote_id=q["id"],
                 from_account=usd_wallet, to_account=inr_wallet)

A quote is priced by the database from the latest rate the owner set
(`python -m ledger.migrate --fx-rate USD INR 83.25`) and lives 60 seconds.
A trade spends it: two transactions in one database transaction, the payer's
currency into its position account and the payee's currency out of its own,
each balanced in its own currency. A quote is spent once; retrying the trade
with the same idempotency key replays it.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal

from psycopg import errors

from . import core


@dataclass(frozen=True)
class Traded:
    trade_id: int
    replayed: bool


class QuoteUsed(core.Conflict):
    code = "quote_used"


class QuoteExpired(core.Conflict):
    code = "quote_expired"


def set_rate(conn, base: str, quote_currency: str, rate: str | Decimal) -> dict:
    """Owner only. Records a rate (units of quote per unit of base) and makes sure both positions exist."""
    rate = Decimal(str(rate))
    if rate <= 0:
        raise core.LedgerError("a rate must be positive")
    for code in (base, quote_currency):
        if conn.execute("SELECT 1 FROM fx_positions WHERE currency = %s", (code,)).fetchone() is None:
            acct = core.create_account(conn, f"fx:{code}", code, allow_negative=True)["id"]
            conn.execute("INSERT INTO fx_positions (currency, account_id) VALUES (%s, %s)", (code, acct))
    try:
        return core._cur(conn).execute(
            "INSERT INTO fx_rates (base, quote, rate) VALUES (%s, %s, %s) RETURNING *",
            (base, quote_currency, rate)).fetchone()
    except errors.ForeignKeyViolation:
        raise core.LedgerError(f"unknown currency in {base}/{quote_currency}") from None
    except errors.InsufficientPrivilege:
        raise core.Forbidden("only the database owner can set rates") from None


def quote(conn, *, client: str, from_currency: str, to_currency: str, sell_amount: int) -> dict:
    """Price `sell_amount` of from_currency (minor units) in to_currency. The database sets the rate."""
    core._check_text(client, "client id", 100, required=True)
    core._check_amount(sell_amount)
    try:
        return core._cur(conn).execute(
            """INSERT INTO fx_quotes (client_id, from_currency, to_currency, sell_amount)
               VALUES (%s, %s, %s, %s) RETURNING *""",
            (client, from_currency, to_currency, sell_amount)).fetchone()
    except errors.CheckViolation as exc:
        if exc.diag.constraint_name in ("fx_no_rate", "fx_too_small"):
            raise core.LedgerError(exc.diag.message_primary) from None
        raise core.LedgerError("from and to currency must differ") from None
    except errors.ForeignKeyViolation:
        raise core.LedgerError(f"unknown currency in {from_currency}/{to_currency}") from None


def get_quote(conn, quote_id: int) -> dict:
    row = core._cur(conn).execute("SELECT * FROM fx_quotes WHERE id = %s", (quote_id,)).fetchone()
    if row is None:
        raise core.NotFound(f"quote {quote_id} not found")
    return row


def get_trade(conn, trade_id: int) -> dict:
    row = core._cur(conn).execute("SELECT * FROM fx_trades WHERE id = %s", (trade_id,)).fetchone()
    if row is None:
        raise core.NotFound(f"trade {trade_id} not found")
    row["sell"] = core.get_transaction(conn, row["sell_transaction_id"])
    row["buy"] = core.get_transaction(conn, row["buy_transaction_id"])
    return row


def _replay(conn, client: str, key: str, request_hash: str) -> Traded | None:
    row = conn.execute("SELECT id, request_hash FROM fx_trades WHERE client_id = %s AND idempotency_key = %s",
                       (client, key)).fetchone()
    if row is None:
        return None
    if row[1] != request_hash:
        raise core.IdempotencyConflict(f"idempotency key {key!r} was already used for a different request")
    return Traded(row[0], replayed=True)


def trade(conn, *, client: str, key: str, quote_id: int, from_account: int, to_account: int) -> Traded:
    """Spend a quote: from_account pays sell_amount, to_account receives buy_amount."""
    core._check_text(client, "client id", 100, required=True)
    core._check_text(key, "idempotency key", 255, required=True)
    request_hash = core._request_hash({"op": "fx", "quote": quote_id, "from": from_account, "to": to_account})
    if (replay := _replay(conn, client, key, request_hash)):
        return replay
    q = get_quote(conn, quote_id)
    if q["client_id"] != client:
        raise core.NotFound(f"quote {quote_id} not found")
    positions = dict(conn.execute("SELECT currency, account_id FROM fx_positions WHERE currency IN (%s, %s)",
                                  (q["from_currency"], q["to_currency"])).fetchall())
    if len(positions) != 2:
        raise core.LedgerError(f"no position account for {q['from_currency']} or {q['to_currency']}")
    pos_from, pos_to = positions[q["from_currency"]], positions[q["to_currency"]]

    try:
        with conn.transaction():
            cur = core._cur(conn)
            ids = sorted({from_account, to_account, pos_from, pos_to})
            accounts = {r["id"]: r for r in cur.execute(
                "SELECT id, currency, balance, held, allow_negative, receives_for "
                "FROM ledger_lock_accounts(%s)", (ids,))}
            for acct in (from_account, to_account):
                if acct not in accounts:
                    raise core.NotFound(f"account {acct} not found")
            payer, payee = accounts[from_account], accounts[to_account]
            if payer["currency"] != q["from_currency"] or payee["currency"] != q["to_currency"]:
                raise core.CurrencyMismatch(
                    f"quote {quote_id} sells {q['from_currency']} for {q['to_currency']}; "
                    f"the accounts hold {payer['currency']} and {payee['currency']}")
            if payer["receives_for"] is not None:
                raise core.ReceiveOnly(f"account {from_account} is a receive buffer and cannot pay")
            # A concurrent identical request may have committed while we waited.
            if (replay := _replay(conn, client, key, request_hash)):
                return replay
            if cur.execute("SELECT 1 FROM fx_trades WHERE quote_id = %s", (quote_id,)).fetchone():
                raise QuoteUsed(f"quote {quote_id} has already been traded; ask for a new one")
            if cur.execute("SELECT expires_at <= now() AS gone FROM fx_quotes WHERE id = %s",
                           (quote_id,)).fetchone()["gone"]:
                raise QuoteExpired(f"quote {quote_id} expired at {q['expires_at']}; ask for a new one")
            available = payer["balance"] - payer["held"]
            if not payer["allow_negative"] and available < q["sell_amount"]:
                raise core.InsufficientFunds(
                    f"account {from_account} has {available} available and cannot pay {q['sell_amount']}")

            memo = f"fx quote {quote_id}: {q['sell_amount']} {q['from_currency']} at {q['rate']}"
            txns = {}
            for leg, currency in (("sell", q["from_currency"]), ("buy", q["to_currency"])):
                # The quote is spent once, so its id makes these keys unique for the client.
                txns[leg] = core._claim_transaction(cur, client, f"fx-quote-{quote_id}-{leg}", request_hash,
                                                    currency, memo=memo)
                if txns[leg] is None:
                    raise QuoteUsed(f"quote {quote_id} has already been traded; ask for a new one")
            cur.executemany(
                "INSERT INTO entries (transaction_id, account_id, currency, amount) VALUES (%s, %s, %s, %s)",
                [(txns["sell"], from_account, q["from_currency"], -q["sell_amount"]),
                 (txns["sell"], pos_from, q["from_currency"], q["sell_amount"]),
                 (txns["buy"], pos_to, q["to_currency"], -q["buy_amount"]),
                 (txns["buy"], to_account, q["to_currency"], q["buy_amount"])])
            trade_id = cur.execute(
                """INSERT INTO fx_trades (client_id, idempotency_key, request_hash, quote_id, from_account,
                                          to_account, sell_transaction_id, buy_transaction_id)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id""",
                (client, key, request_hash, quote_id, from_account, to_account, txns["sell"], txns["buy"]),
            ).fetchone()["id"]
    except errors.UniqueViolation:
        # Another request spent this quote, or used this key, at the same moment.
        if (replay := _replay(conn, client, key, request_hash)):
            return replay
        raise QuoteUsed(f"quote {quote_id} has already been traded; ask for a new one") from None
    except errors.CheckViolation as exc:
        if exc.diag.constraint_name == "fx_quote_expired":
            raise QuoteExpired(exc.diag.message_primary) from None
        if exc.diag.constraint_name == "balance_floor":
            raise core.InsufficientFunds("balance would go below zero") from None
        core.raise_if_blocked(exc)
        raise
    return Traded(trade_id, replayed=False)
