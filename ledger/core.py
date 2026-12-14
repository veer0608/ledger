"""Ledger operations.

Every money movement is a transaction of two or more entries that sum to zero.
Amounts are integers in minor units (paise for INR). A positive balance is
what an account holds; a transfer is a negative entry on the sender and a
positive entry on the receiver.

Concurrency, in one paragraph: a posting locks every account it touches with
SELECT ... FOR NO KEY UPDATE in ascending id order (via ledger_lock_accounts), so two
transfers between the same pair of accounts in opposite directions queue
instead of deadlocking. The balance check happens after the lock, so two
withdrawals cannot both see the same old balance. The idempotency key is
claimed by INSERT ... ON CONFLICT inside the same transaction, so a retried
request either waits for the first attempt and replays its result, or (if
the first attempt rolled back) runs.

Idempotency keys are scoped per client: (client_id, key) is unique, not key
alone. In a deployment client_id comes from the auth layer in front of this.
"""
from __future__ import annotations

import hashlib
import json
import re
import secrets
from collections import defaultdict
from dataclasses import dataclass
from datetime import timedelta

import psycopg
from psycopg import errors
from psycopg.rows import dict_row

MAX_AMOUNT = 10**15  # ten trillion rupees in paise; far under bigint, far over anything real
CURRENCY_RE = re.compile(r"^[A-Z]{3}$")


class LedgerError(Exception):
    status = 400
    code = "bad_request"


class Unauthorized(LedgerError):
    status = 401
    code = "unauthorized"


class Forbidden(LedgerError):
    status = 403
    code = "forbidden"


class NotFound(LedgerError):
    status = 404
    code = "not_found"


class Conflict(LedgerError):
    status = 409
    code = "conflict"


class IdempotencyConflict(Conflict):
    code = "idempotency_conflict"


class AlreadyReversed(Conflict):
    code = "already_reversed"


class DuplicateReference(Conflict):
    code = "duplicate_external_ref"


class HoldClosed(Conflict):
    code = "hold_closed"


class InsufficientFunds(LedgerError):
    status = 422
    code = "insufficient_funds"


class AccountFrozen(LedgerError):
    status = 422
    code = "account_frozen"


class OverDailyLimit(LedgerError):
    status = 422
    code = "daily_limit"


class NeedsApproval(LedgerError):
    status = 422
    code = "needs_approval"


def raise_if_blocked(exc) -> None:
    """Turn the database's account-controls refusals into ledger errors."""
    name = exc.diag.constraint_name
    if name == "account_frozen":
        raise AccountFrozen(exc.diag.message_primary) from None
    if name == "daily_limit":
        raise OverDailyLimit(exc.diag.message_primary) from None
    if name == "needs_approval":
        raise NeedsApproval(exc.diag.message_primary) from None


class CurrencyMismatch(LedgerError):
    status = 422
    code = "currency_mismatch"


class Disputed(Conflict):
    """A disputed payment is refunded by the dispute's outcome, never by a reversal."""
    code = "disputed"


class PeriodClosed(Conflict):
    """The books closed while this request was in flight. Retrying with the same key is safe."""
    code = "period_closed"


class ReceiveOnly(LedgerError):
    """Money leaves a receive buffer only by a sweep to its own merchant."""
    status = 422
    code = "receive_buffer"


@dataclass(frozen=True)
class Posted:
    transaction_id: int
    replayed: bool  # True when this client had already used this key for the same request


@dataclass(frozen=True)
class Authorized:
    hold_id: int
    replayed: bool


def _cur(conn: psycopg.Connection) -> psycopg.Cursor:
    return conn.cursor(row_factory=dict_row)


def _request_hash(payload: dict) -> str:
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode()).hexdigest()


def _check_text(value: object, what: str, max_len: int, required: bool) -> None:
    if value is None and not required:
        return
    if not isinstance(value, str) or not value.strip() or len(value) > max_len:
        raise LedgerError(f"{what} must be 1 to {max_len} characters")
    # Postgres text cannot hold NUL; other control characters have no business in a key or reference.
    if any(ord(ch) < 32 and ch not in "\t" for ch in value):
        raise LedgerError(f"{what} contains a control character")


def _check_amount(amount: object) -> None:
    # bool is an int subclass; True must not mean one paisa.
    if isinstance(amount, bool) or not isinstance(amount, int):
        raise LedgerError("amount must be an integer number of minor units")
    if not 0 < amount <= MAX_AMOUNT:
        raise LedgerError(f"amount must be between 1 and {MAX_AMOUNT}")


# ---------------------------------------------------------------- accounts

def create_account(conn, name: str, currency: str, allow_negative: bool = False,
                   shard_group: str | None = None, owner: str | None = None) -> dict:
    """allow_negative accounts (mints, settlement accounts) and shards need the owner role.

    `owner` is the API client that opened the account; it alone may spend from it.
    """
    _check_text(name, "account name", 200, required=True)
    if not CURRENCY_RE.match(currency or ""):
        raise LedgerError("currency must be a 3-letter ISO code such as INR")
    # The app role has no INSERT grant on allow_negative, so the column is only
    # named when it is actually being set.
    cols, vals = ["name", "currency"], [name, currency]
    if allow_negative:
        cols.append("allow_negative")
        vals.append(True)
    if shard_group is not None:
        _check_text(shard_group, "shard group", 200, required=True)
        cols.append("shard_group")
        vals.append(shard_group)
    if owner is not None:
        cols.append("owner_client")
        vals.append(owner)
    query = f"""INSERT INTO accounts ({", ".join(cols)}) VALUES ({", ".join(["%s"] * len(cols))})
                RETURNING id, name, currency, allow_negative, shard_group, owner_client, balance, created_at"""
    try:
        return _cur(conn).execute(query, vals).fetchone()
    except errors.UniqueViolation:
        raise Conflict(f"account {name!r} already exists") from None
    except errors.InsufficientPrivilege:
        raise Forbidden("only the database owner can create an account that may go negative") from None


def get_account(conn, account_id: int) -> dict:
    row = _cur(conn).execute(
        """SELECT a.id, a.name, a.currency, a.allow_negative, a.shard_group, a.receives_for, a.owner_client,
                  a.balance, a.held,
                  a.balance - a.held AS available,
                  (SELECT coalesce(sum(b.balance), 0) FROM accounts b WHERE b.receives_for = a.id) AS unswept,
                  a.created_at
           FROM accounts a WHERE a.id = %s""",
        (account_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"account {account_id} not found")
    return row


# ----------------------------------------------------------------- clients
#
# The API authenticates a client by its key and then decides what it may
# touch. These functions are the owner's (create, rotate, revoke, grant) and
# the API's (authenticate, can_use). The core operations below them do not
# check ownership: jobs, the demo and migrations are trusted callers, and the
# API is the boundary where an outside request becomes one of them.

KEY_PREFIX = "lk_"


def _hash_key(key: str) -> str:
    return hashlib.sha256(key.encode()).hexdigest()


def create_client(conn, name: str, admin: bool = False) -> str:
    """Owner only. Returns the new client's key, which is not stored and cannot be shown again."""
    _check_text(name, "client name", 100, required=True)
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    try:
        conn.execute("INSERT INTO api_clients (id, key_hash, is_admin) VALUES (%s, %s, %s)",
                     (name, _hash_key(key), admin))
    except errors.UniqueViolation:
        raise Conflict(f"client {name!r} already exists; rotate its key instead") from None
    except errors.InsufficientPrivilege:
        raise Forbidden("only the database owner can create clients") from None
    return key


def rotate_key(conn, name: str) -> str:
    """Owner only. Issues a new key; the old one stops working at once. Also reinstates a revoked client."""
    key = KEY_PREFIX + secrets.token_urlsafe(32)
    if conn.execute("UPDATE api_clients SET key_hash = %s, revoked_at = NULL WHERE id = %s RETURNING id",
                    (_hash_key(key), name)).fetchone() is None:
        raise NotFound(f"client {name!r} not found")
    return key


def revoke_client(conn, name: str) -> None:
    """Owner only. The client's key stops working; its accounts and history stay."""
    if conn.execute("UPDATE api_clients SET revoked_at = now() WHERE id = %s RETURNING id",
                    (name,)).fetchone() is None:
        raise NotFound(f"client {name!r} not found")


def grant(conn, name: str, target: str) -> list[int]:
    """Owner only. Lets client `name` use an account, or every account of a shard group, by name."""
    ids = [r[0] for r in conn.execute(
        "SELECT id FROM accounts WHERE name = %s OR shard_group = %s ORDER BY id", (target, target))]
    if not ids:
        raise NotFound(f"no account or group named {target!r}")
    try:
        conn.cursor().executemany(
            "INSERT INTO client_grants (client_id, account_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
            [(name, i) for i in ids])
    except errors.ForeignKeyViolation:
        raise NotFound(f"client {name!r} not found") from None
    return ids


def authenticate(conn, key: str | None) -> dict | None:
    """The live client holding `key`, or None. Looked up by hash, so the key itself is never compared."""
    if not key or not key.startswith(KEY_PREFIX) or len(key) > 200:
        return None
    return _cur(conn).execute(
        "SELECT id, is_admin FROM api_clients WHERE key_hash = %s AND revoked_at IS NULL",
        (_hash_key(key),)).fetchone()


def can_use(conn, client: dict, account_id: int) -> bool:
    """May this client spend from, hold on, or read this account?"""
    if client["is_admin"]:
        return conn.execute("SELECT 1 FROM accounts WHERE id = %s", (account_id,)).fetchone() is not None
    return conn.execute(
        """SELECT 1 FROM accounts a
           WHERE a.id = %(a)s
             AND (a.owner_client = %(c)s
                  OR EXISTS (SELECT 1 FROM client_grants g WHERE g.client_id = %(c)s AND g.account_id = a.id))""",
        {"a": account_id, "c": client["id"]}).fetchone() is not None


def list_accounts(conn, client: dict) -> list[dict]:
    """Every account this client may use (all of them for an admin), with balances."""
    return _cur(conn).execute(
        """SELECT a.id, a.name, a.currency, a.allow_negative, a.shard_group, a.receives_for, a.owner_client,
                  a.balance, a.held, a.balance - a.held AS available,
                  (SELECT coalesce(sum(b.balance), 0) FROM accounts b WHERE b.receives_for = a.id) AS unswept,
                  EXISTS (SELECT 1 FROM account_controls k WHERE k.account_id = a.id AND k.frozen_at IS NOT NULL) AS frozen
           FROM accounts a
           WHERE %(admin)s
              OR a.owner_client = %(c)s
              OR EXISTS (SELECT 1 FROM client_grants g WHERE g.client_id = %(c)s AND g.account_id = a.id)
           ORDER BY a.id""",
        {"admin": client["is_admin"], "c": client["id"]}).fetchall()


def create_shard_group(conn, name: str, currency: str, shards: int) -> list[int]:
    """Owner only. Creates NAME#0 .. NAME#(shards-1), each allowed to go negative."""
    if not isinstance(shards, int) or not 1 <= shards <= 64:
        raise LedgerError("shards must be between 1 and 64")
    with conn.transaction():
        return [create_account(conn, f"{name}#{i}", currency, allow_negative=True, shard_group=name)["id"]
                for i in range(shards)]


def create_receive_buffers(conn, merchant: int, buffers: int) -> list[int]:
    """Owner only. Creates NAME#0 .. NAME#(buffers-1) that take payments for `merchant`.

    Payments to the group NAME land in a buffer, so concurrent payers lock
    different rows. The merchant's own balance only grows when sweep() moves
    a buffer into it, and only the merchant's own balance can be spent.
    """
    if not isinstance(buffers, int) or not 1 <= buffers <= 64:
        raise LedgerError("buffers must be between 1 and 64")
    m = get_account(conn, merchant)
    if m["receives_for"] is not None or m["shard_group"] is not None:
        raise LedgerError(f"account {merchant} is itself a shard or buffer")
    with conn.transaction():
        try:
            return [_cur(conn).execute(
                """INSERT INTO accounts (name, currency, shard_group, receives_for)
                   VALUES (%s, %s, %s, %s) RETURNING id""",
                (f"{m['name']}#{i}", m["currency"], m["name"], merchant)).fetchone()["id"]
                for i in range(buffers)]
        except errors.InsufficientPrivilege:
            raise Forbidden("only the database owner can create receive buffers") from None
        except errors.UniqueViolation:
            raise Conflict(f"buffers for {m['name']!r} already exist") from None


SWEEP_CLIENT = "ledger:sweep"


def sweep(conn, buffer: int) -> Posted | None:
    """Move everything in a receive buffer to its merchant. None if it was empty.

    The balance is read under the row locks, so two sweeps of one buffer
    queue and the second finds it empty. The key is the buffer and its last
    entry, which is unique under that lock.
    """
    with conn.transaction():
        cur = _cur(conn)
        row = cur.execute("SELECT receives_for FROM accounts WHERE id = %s", (buffer,)).fetchone()
        if row is None:
            raise NotFound(f"account {buffer} not found")
        merchant = row["receives_for"]
        if merchant is None:
            raise LedgerError(f"account {buffer} is not a receive buffer")
        locked = {r["id"]: r for r in cur.execute(
            "SELECT id, currency, balance FROM ledger_lock_accounts(%s)", ([buffer, merchant],))}
        amount = locked[buffer]["balance"]
        if amount == 0:
            return None
        last = cur.execute("SELECT max(id) AS id FROM entries WHERE account_id = %s", (buffer,)).fetchone()["id"]
        key = f"{buffer}:{last}"
        txn_id = _claim_transaction(cur, SWEEP_CLIENT, key,
                                    _request_hash({"op": "sweep", "buffer": buffer, "amount": amount}),
                                    locked[buffer]["currency"], memo=f"sweep of receive buffer {buffer}")
        cur.executemany(
            "INSERT INTO entries (transaction_id, account_id, currency, amount) VALUES (%s, %s, %s, %s)",
            [(txn_id, buffer, locked[buffer]["currency"], -amount),
             (txn_id, merchant, locked[buffer]["currency"], amount)])
    return Posted(txn_id, replayed=False)


def sweep_all(conn, merchant: int | None = None) -> int:
    """Sweep every non-empty buffer (of one merchant, or all). Returns how many moved money."""
    query = "SELECT id FROM accounts WHERE receives_for IS NOT NULL AND balance > 0"
    params: tuple = ()
    if merchant is not None:
        query += " AND receives_for = %s"
        params = (merchant,)
    return sum(1 for (b,) in conn.execute(query + " ORDER BY id", params).fetchall() if sweep(conn, b))


def shard_for(conn, group: str, *, client: str, key: str) -> int:
    """The shard a request posts to: a hash of (client, key), so a retry of
    the same request always lands on the same shard and replays. Picking at
    random would send the retry elsewhere and fail it as a key conflict.

    If a group's shard count changes, an in-flight retry may route to a new
    shard. It then fails as an idempotency conflict, never as a second posting.
    """
    shards = [r[0] for r in conn.execute(
        "SELECT id FROM accounts WHERE shard_group = %s ORDER BY id", (group,))]
    if not shards:
        raise NotFound(f"shard group {group!r} not found")
    digest = hashlib.sha256(f"{client}\x00{key}".encode()).digest()
    return shards[int.from_bytes(digest[:8], "big") % len(shards)]


def group_balance(conn, group: str) -> dict:
    row = _cur(conn).execute(
        """SELECT shard_group AS name, min(currency) AS currency, count(*) AS shards, sum(balance) AS balance
           FROM accounts WHERE shard_group = %s GROUP BY shard_group""",
        (group,),
    ).fetchone()
    if row is None:
        raise NotFound(f"shard group {group!r} not found")
    return row


def account_id(conn, name: str) -> int:
    row = conn.execute("SELECT id FROM accounts WHERE name = %s", (name,)).fetchone()
    if row is None:
        raise NotFound(f"account {name!r} not found")
    return row[0]


def statement(conn, account_id: int, limit: int = 100) -> dict:
    """Latest entries on an account, newest first, each with the balance after it.

    Works back from the current balance, so it reads `limit` entries however
    long the history is. Balance and entries are read in one REPEATABLE READ
    snapshot, so a posting that commits in between cannot skew the arithmetic.
    """
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        account = get_account(conn, account_id)
        rows = _cur(conn).execute(
            """SELECT e.id AS entry_id, e.transaction_id, e.amount, t.memo, t.external_ref, e.created_at,
                      %(balance)s - coalesce(sum(e.amount) OVER (ORDER BY e.id DESC
                                     ROWS BETWEEN UNBOUNDED PRECEDING AND 1 PRECEDING), 0) AS balance_after
               FROM (SELECT * FROM entries WHERE account_id = %(id)s ORDER BY id DESC LIMIT %(limit)s) e
               JOIN transactions t ON t.id = e.transaction_id
               ORDER BY e.id DESC""",
            {"balance": account["balance"], "id": account_id, "limit": limit},
        ).fetchall()
    return {"account": account, "entries": rows}


# ------------------------------------------------------------------ periods

def close_period(conn, through) -> int:
    """Close the books through `through` (a past, timezone-aware datetime).

    Waits for postings in flight, snapshots every account that moved since
    the last close, and returns how many snapshots it wrote. Must run in its
    own READ COMMITTED transaction, which an autocommit connection gives it.
    """
    if getattr(through, "tzinfo", None) is None:
        raise LedgerError("through must be a timezone-aware datetime")
    try:
        return conn.execute("SELECT ledger_close_period(%s)", (through,)).fetchone()[0]
    except errors.CheckViolation as exc:
        raise Conflict(exc.diag.message_primary) from None


def closed_through(conn):
    return conn.execute("SELECT max(through) FROM ledger_closes").fetchone()[0]


_AS_OF = """
    SELECT a.id, a.name, a.currency,
           coalesce(s.balance, 0) + coalesce(
               (SELECT sum(e.amount) FROM entries e
                WHERE e.account_id = a.id
                  AND e.created_at > coalesce(s.as_of, '-infinity') AND e.created_at <= %(at)s), 0) AS balance
    FROM accounts a
    LEFT JOIN LATERAL (SELECT b.as_of, b.balance FROM balance_snapshots b
                       WHERE b.account_id = a.id AND b.as_of <= %(at)s
                       ORDER BY b.as_of DESC LIMIT 1) s ON true
"""


def balance_at(conn, account_id: int, at) -> dict:
    """An account's balance at a moment: its latest snapshot then, plus the entries after.

    `final` is True when the books are closed through `at`. Otherwise a
    posting still in flight could yet commit with an earlier timestamp.
    """
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        row = _cur(conn).execute(_AS_OF + " WHERE a.id = %(id)s", {"at": at, "id": account_id}).fetchone()
        if row is None:
            raise NotFound(f"account {account_id} not found")
        closed = closed_through(conn)
    return {**row, "at": at, "final": closed is not None and at <= closed}


def trial_balance(conn, at) -> dict:
    """Every account's balance at a moment, and the total per currency, which must be zero."""
    with conn.transaction():
        conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
        rows = _cur(conn).execute(f"SELECT * FROM ({_AS_OF}) x WHERE balance <> 0 ORDER BY id", {"at": at}).fetchall()
        closed = closed_through(conn)
    totals: dict[str, int] = defaultdict(int)
    for r in rows:
        totals[r["currency"]] += r["balance"]
    return {"at": at, "final": closed is not None and at <= closed, "accounts": rows,
            "totals": dict(sorted(totals.items())), "balanced": all(v == 0 for v in totals.values())}


# ------------------------------------------------------------ transactions

def get_transaction(conn, transaction_id: int) -> dict:
    cur = _cur(conn)
    txn = cur.execute(
        """SELECT id, client_id, idempotency_key, currency, memo, external_ref, reverses_id, created_at
           FROM transactions WHERE id = %s""",
        (transaction_id,),
    ).fetchone()
    if txn is None:
        raise NotFound(f"transaction {transaction_id} not found")
    txn["entries"] = cur.execute(
        "SELECT account_id, amount FROM entries WHERE transaction_id = %s ORDER BY id",
        (transaction_id,),
    ).fetchall()
    return txn


def transfer(conn, *, client: str, key: str, from_account: int, to_account: int, amount: int,
             memo: str | None = None, external_ref: str | None = None) -> Posted:
    _check_text(client, "client id", 100, required=True)
    _check_text(key, "idempotency key", 255, required=True)
    _check_text(memo, "memo", 500, required=False)
    _check_text(external_ref, "external_ref", 200, required=False)
    _check_amount(amount)
    if from_account == to_account:
        raise LedgerError("cannot transfer an account to itself")
    payload = {"op": "transfer", "from": from_account, "to": to_account, "amount": amount,
               "memo": memo, "external_ref": external_ref}
    return _post(conn, client=client, key=key, request_hash=_request_hash(payload),
                 legs=[(from_account, -amount), (to_account, amount)],
                 memo=memo, external_ref=external_ref)


def reverse(conn, *, client: str, key: str, transaction_id: int) -> Posted:
    """Post the mirror image of a transaction. History is never edited."""
    _check_text(client, "client id", 100, required=True)
    _check_text(key, "idempotency key", 255, required=True)
    request_hash = _request_hash({"op": "reverse", "transaction_id": transaction_id})
    replay = _replay(conn, client, key, request_hash)
    if replay:
        return replay
    original = get_transaction(conn, transaction_id)
    if original["reverses_id"] is not None:
        raise LedgerError("cannot reverse a reversal; post a new transfer instead")
    if conn.execute("SELECT 1 FROM disputes WHERE transaction_id = %s", (transaction_id,)).fetchone():
        raise Disputed(f"transaction {transaction_id} is disputed; its outcome decides any refund")
    legs = [(e["account_id"], -e["amount"]) for e in original["entries"]]
    return _post(conn, client=client, key=key, request_hash=request_hash, legs=legs,
                 memo=f"reversal of transaction {transaction_id}",
                 external_ref=original["external_ref"], reverses_id=transaction_id)


def _replay(conn, client: str, key: str, request_hash: str) -> Posted | None:
    row = conn.execute(
        "SELECT id, request_hash FROM transactions WHERE client_id = %s AND idempotency_key = %s",
        (client, key),
    ).fetchone()
    if row is None:
        return None
    if row[1] != request_hash:
        raise IdempotencyConflict(f"idempotency key {key!r} was already used for a different request")
    return Posted(row[0], replayed=True)


def _claim_transaction(cur, client: str, key: str, request_hash: str, currency: str, *,
                       memo: str | None = None, external_ref: str | None = None,
                       reverses_id: int | None = None) -> int | None:
    """Insert the transaction row, claiming the key. None if the key is already taken."""
    try:
        row = cur.execute(
            """INSERT INTO transactions
                   (client_id, idempotency_key, request_hash, currency, memo, external_ref, reverses_id)
               VALUES (%s, %s, %s, %s, %s, %s, %s)
               ON CONFLICT (client_id, idempotency_key) DO NOTHING
               RETURNING id""",
            (client, key, request_hash, currency, memo, external_ref, reverses_id),
        ).fetchone()
    except errors.CheckViolation as exc:
        if exc.diag.constraint_name == "period_closed":
            raise PeriodClosed(exc.diag.message_primary) from None
        if exc.diag.constraint_name == "reversal_of_disputed":
            raise Disputed(exc.diag.message_primary) from None
        raise
    return None if row is None else row["id"]


def _post(conn, *, client: str, key: str, request_hash: str, legs: list[tuple[int, int]],
          memo: str | None, external_ref: str | None, reverses_id: int | None = None) -> Posted:
    # Fast path for the common retry: no locks needed to replay.
    replay = _replay(conn, client, key, request_hash)
    if replay:
        return replay

    ids = sorted({acct for acct, _ in legs})
    try:
        with conn.transaction():
            cur = _cur(conn)
            accounts = {r["id"]: r for r in cur.execute(
                "SELECT id, currency, balance, held, allow_negative, receives_for "
                "FROM ledger_lock_accounts(%s)", (ids,))}
            missing = sorted(set(ids) - accounts.keys())
            if missing:
                raise NotFound(f"account {missing[0]} not found")
            currencies = {a["currency"] for a in accounts.values()}
            if len(currencies) != 1:
                raise CurrencyMismatch(f"accounts are in different currencies: {sorted(currencies)}")
            currency = currencies.pop()

            # Claim the key before checking funds: a retry of a transfer that
            # already succeeded must replay, not fail for lack of the money it moved.
            txn_id = _claim_transaction(cur, client, key, request_hash, currency,
                                        memo=memo, external_ref=external_ref, reverses_id=reverses_id)
            if txn_id is None:
                # A concurrent request with this key committed while we waited.
                replay = _replay(conn, client, key, request_hash)
                if replay is None:  # pragma: no cover - would mean the key vanished
                    raise RuntimeError(f"idempotency key {key!r} conflicted but no row is visible")
                return replay

            net: dict[int, int] = defaultdict(int)
            for acct, amount in legs:
                net[acct] += amount
            for acct, delta in sorted(net.items()):
                a = accounts[acct]
                if delta < 0 and a["receives_for"] is not None:
                    raise ReceiveOnly(f"account {acct} is a receive buffer for account {a['receives_for']}: "
                                      f"it takes payments and is swept, it never pays. Pay or refund from "
                                      f"account {a['receives_for']}")
                available = a["balance"] - a["held"]
                if not a["allow_negative"] and available + delta < 0:
                    raise InsufficientFunds(
                        f"account {acct} has {available} available and cannot pay {-delta}")

            cur.executemany(
                "INSERT INTO entries (transaction_id, account_id, currency, amount) VALUES (%s, %s, %s, %s)",
                [(txn_id, acct, currency, amount) for acct, amount in legs],
            )
    except errors.UniqueViolation as exc:
        name = exc.diag.constraint_name
        if name == "transactions_reverses_id_key":
            raise AlreadyReversed(f"transaction {reverses_id} has already been reversed") from None
        if name == "transactions_external_ref_live":
            # The same request retried at the same instant also lands here: it
            # waited on the reference lock, not the key. Replay it if so.
            replay = _replay(conn, client, key, request_hash)
            if replay:
                return replay
            raise DuplicateReference(exc.diag.message_primary) from None
        raise
    except errors.CheckViolation as exc:
        # Backstop: the explicit check above should always fire first.
        if exc.diag.constraint_name == "balance_floor":
            raise InsufficientFunds("balance would go below zero") from None
        if exc.diag.constraint_name == "buffer_pays_only_its_merchant":
            raise ReceiveOnly(exc.diag.message_primary) from None
        raise_if_blocked(exc)
        raise
    except errors.NumericValueOutOfRange:
        raise LedgerError("balance would exceed the largest representable amount") from None
    return Posted(txn_id, replayed=False)


# ------------------------------------------------------------------- holds
#
# Lock order everywhere is accounts first (via ledger_lock_accounts, in id
# order), then the hold row. A void that locked the hold first and reached the
# account second, through the held-balance trigger, would deadlock against a
# capture taking them the other way round.

DEFAULT_HOLD_TTL = timedelta(days=7)
MAX_HOLD_TTL = timedelta(days=30)


def list_holds(conn, account_id: int, status: str | None = None, limit: int = 100) -> list[dict]:
    """Holds on an account, as payer or payee, newest first."""
    return _cur(conn).execute(
        """SELECT id, client_id, account_id, payee_id, currency, amount, status, captured_amount,
                  capture_transaction_id, expires_at, created_at, resolved_at,
                  (status = 'pending' AND expires_at <= now()) AS lapsed
           FROM holds
           WHERE (account_id = %(a)s OR payee_id = %(a)s) AND (%(s)s::text IS NULL OR status = %(s)s)
           ORDER BY id DESC LIMIT %(n)s""",
        {"a": account_id, "s": status, "n": limit}).fetchall()


def get_hold(conn, hold_id: int) -> dict:
    row = _cur(conn).execute(
        """SELECT id, client_id, idempotency_key, account_id, payee_id, currency, amount, status,
                  captured_amount, capture_transaction_id, expires_at, created_at, resolved_at,
                  (status = 'pending' AND expires_at <= now()) AS lapsed
           FROM holds WHERE id = %s""",
        (hold_id,),
    ).fetchone()
    if row is None:
        raise NotFound(f"hold {hold_id} not found")
    return row


def _hold_replay(conn, client: str, key: str, request_hash: str) -> Authorized | None:
    row = conn.execute(
        "SELECT id, request_hash FROM holds WHERE client_id = %s AND idempotency_key = %s", (client, key)
    ).fetchone()
    if row is None:
        return None
    if row[1] != request_hash:
        raise IdempotencyConflict(f"idempotency key {key!r} was already used for a different hold")
    return Authorized(row[0], replayed=True)


def authorize(conn, *, client: str, key: str, account: int, payee: int, amount: int,
              expires_in: timedelta = DEFAULT_HOLD_TTL) -> Authorized:
    """Reserve `amount` on `account` for `payee`. Nothing moves until capture."""
    _check_text(client, "client id", 100, required=True)
    _check_text(key, "idempotency key", 255, required=True)
    _check_amount(amount)
    if account == payee:
        raise LedgerError("an account cannot hold money for itself")
    if not isinstance(expires_in, timedelta) or not timedelta(0) < expires_in <= MAX_HOLD_TTL:
        raise LedgerError(f"expires_in must be more than zero and at most {MAX_HOLD_TTL.days} days")
    request_hash = _request_hash({"op": "authorize", "account": account, "payee": payee, "amount": amount,
                                  "expires_in": expires_in.total_seconds()})
    replay = _hold_replay(conn, client, key, request_hash)
    if replay:
        return replay

    try:
        with conn.transaction():
            cur = _cur(conn)
            payer = cur.execute(
                "SELECT id, currency, balance, held, allow_negative, receives_for "
                "FROM ledger_lock_accounts(%s)", ([account],)
            ).fetchone()
            if payer is None:
                raise NotFound(f"account {account} not found")
            if payer["receives_for"] is not None:
                raise ReceiveOnly(f"account {account} is a receive buffer and cannot hold money for anyone")
            payee_row = cur.execute("SELECT currency FROM accounts WHERE id = %s", (payee,)).fetchone()
            if payee_row is None:
                raise NotFound(f"account {payee} not found")
            if payee_row["currency"] != payer["currency"]:
                raise CurrencyMismatch(f"accounts are in different currencies: "
                                       f"{sorted({payer['currency'], payee_row['currency']})}")
            # An identical request may have committed while we waited for the
            # lock; it must replay rather than be refused for lack of the money
            # it reserved.
            replay = _hold_replay(conn, client, key, request_hash)
            if replay:
                return replay
            available = payer["balance"] - payer["held"]
            if not payer["allow_negative"] and available < amount:
                raise InsufficientFunds(f"account {account} has {available} available and cannot hold {amount}")
            row = cur.execute(
                """INSERT INTO holds (client_id, idempotency_key, request_hash, account_id, payee_id,
                                      currency, amount, expires_at)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, now() + %s)
                   ON CONFLICT (client_id, idempotency_key) DO NOTHING
                   RETURNING id""",
                (client, key, request_hash, account, payee, payer["currency"], amount, expires_in),
            ).fetchone()
            if row is None:  # same key, different account: we waited on the key, not the lock
                replay = _hold_replay(conn, client, key, request_hash)
                if replay is None:  # pragma: no cover
                    raise RuntimeError(f"idempotency key {key!r} conflicted but no hold is visible")
                return replay
            return Authorized(row["id"], replayed=False)
    except errors.CheckViolation as exc:
        if exc.diag.constraint_name == "balance_floor":
            raise InsufficientFunds("available balance would go below zero") from None
        raise_if_blocked(exc)
        raise


def capture(conn, *, client: str, key: str, hold_id: int, amount: int | None = None) -> Posted:
    """Move a pending hold's money to its payee. Less than the hold is a partial
    capture; the rest is released. Either way the hold is finished."""
    _check_text(client, "client id", 100, required=True)
    _check_text(key, "idempotency key", 255, required=True)
    if amount is not None:
        _check_amount(amount)
    request_hash = _request_hash({"op": "capture", "hold": hold_id, "amount": amount})
    replay = _replay(conn, client, key, request_hash)
    if replay:
        return replay
    hold = get_hold(conn, hold_id)
    payer, payee = hold["account_id"], hold["payee_id"]

    try:
        with conn.transaction():
            cur = _cur(conn)
            cur.execute("SELECT id FROM ledger_lock_accounts(%s)", (sorted([payer, payee]),)).fetchall()
            locked = cur.execute(
                """SELECT status, amount, currency, expires_at <= now() AS lapsed
                   FROM holds WHERE id = %s FOR UPDATE""",
                (hold_id,),
            ).fetchone()
            replay = _replay(conn, client, key, request_hash)
            if replay:
                return replay
            if locked["status"] != "pending":
                raise HoldClosed(f"hold {hold_id} is already {locked['status']}")
            if locked["lapsed"]:
                raise HoldClosed(f"hold {hold_id} has expired")
            take = locked["amount"] if amount is None else amount
            if take > locked["amount"]:
                raise LedgerError(f"cannot capture {take}; hold {hold_id} is for {locked['amount']}")
            txn_id = _claim_transaction(cur, client, key, request_hash, locked["currency"],
                                        memo=f"capture of hold {hold_id}")
            if txn_id is None:
                replay = _replay(conn, client, key, request_hash)
                if replay is None:  # pragma: no cover
                    raise RuntimeError(f"idempotency key {key!r} conflicted but no row is visible")
                return replay
            # Release first, then debit: the balance floor is checked on every
            # row update, so debiting while the reservation still counted
            # would trip it on a hold that used the whole balance.
            cur.execute(
                """UPDATE holds SET status = 'captured', captured_amount = %s,
                                    capture_transaction_id = %s, resolved_at = now()
                   WHERE id = %s""",
                (take, txn_id, hold_id),
            )
            cur.executemany(
                "INSERT INTO entries (transaction_id, account_id, currency, amount) VALUES (%s, %s, %s, %s)",
                [(txn_id, payer, locked["currency"], -take), (txn_id, payee, locked["currency"], take)],
            )
    except errors.CheckViolation as exc:
        if exc.diag.constraint_name == "balance_floor":
            raise InsufficientFunds("available balance would go below zero") from None
        raise_if_blocked(exc)
        raise
    return Posted(txn_id, replayed=False)


def void(conn, *, hold_id: int) -> dict:
    """Release a pending hold. Voiding a voided hold is a no-op, so retries are safe."""
    hold = get_hold(conn, hold_id)
    with conn.transaction():
        cur = _cur(conn)
        cur.execute("SELECT id FROM ledger_lock_accounts(%s)", ([hold["account_id"]],)).fetchall()
        status = cur.execute("SELECT status FROM holds WHERE id = %s FOR UPDATE", (hold_id,)).fetchone()["status"]
        if status == "pending":
            cur.execute("UPDATE holds SET status = 'voided', resolved_at = now() WHERE id = %s", (hold_id,))
        elif status != "voided":
            raise HoldClosed(f"hold {hold_id} is already {status}")
    return get_hold(conn, hold_id)


def expire_holds(conn, limit: int = 1000) -> int:
    """Release pending holds past their expiry. Run it on a schedule; returns how many expired.

    Until this runs, a lapsed hold still counts against the available
    balance. That errs the safe way: money is reserved a little too long,
    never released early. A lapsed hold can no longer be captured either way.
    """
    due = conn.execute(
        """SELECT id, account_id FROM holds
           WHERE status = 'pending' AND expires_at <= now() ORDER BY id LIMIT %s""",
        (limit,),
    ).fetchall()
    expired = 0
    for hold_id, account in due:
        with conn.transaction():
            cur = _cur(conn)
            cur.execute("SELECT id FROM ledger_lock_accounts(%s)", ([account],)).fetchall()
            row = cur.execute(
                "SELECT status, expires_at <= now() AS lapsed FROM holds WHERE id = %s FOR UPDATE", (hold_id,)
            ).fetchone()
            if row["status"] == "pending" and row["lapsed"]:
                cur.execute("UPDATE holds SET status = 'expired', resolved_at = now() WHERE id = %s", (hold_id,))
                expired += 1
    return expired


# -------------------------------------------------------------- invariants

def outbox_status(conn) -> dict:
    """Delivery backlog. Not an invariant: a receiver being down is an outage, not corruption."""
    return _cur(conn).execute(
        """SELECT count(*) FILTER (WHERE delivered_at IS NULL AND dead_at IS NULL) AS pending,
                  count(*) FILTER (WHERE dead_at IS NOT NULL) AS dead,
                  coalesce(extract(epoch FROM now() - min(created_at)
                                   FILTER (WHERE delivered_at IS NULL AND dead_at IS NULL)), 0)::int
                      AS oldest_pending_seconds
           FROM outbox"""
    ).fetchone()


def check_invariants(conn) -> dict:
    """Audit the whole ledger. Every list should be empty and `ok` true."""
    cur = _cur(conn)
    drift = cur.execute("SELECT * FROM ledger_drift ORDER BY id").fetchall()
    unbalanced = cur.execute(
        """SELECT transaction_id, sum(amount) AS total FROM entries
           GROUP BY transaction_id HAVING sum(amount) <> 0 ORDER BY transaction_id"""
    ).fetchall()
    currency_totals = cur.execute(
        "SELECT currency, sum(amount) AS total FROM entries GROUP BY currency ORDER BY currency"
    ).fetchall()
    nonzero = [c for c in currency_totals if c["total"] != 0]
    held_drift = cur.execute("SELECT * FROM ledger_held_drift ORDER BY id").fetchall()
    missing_events = cur.execute("SELECT * FROM ledger_missing_events ORDER BY subject, id").fetchall()
    snapshot_drift = cur.execute("SELECT * FROM ledger_snapshot_drift ORDER BY account_id, as_of").fetchall()
    dispute_drift = cur.execute("SELECT * FROM ledger_dispute_drift ORDER BY currency").fetchall()
    return {
        "ok": not (drift or unbalanced or nonzero or held_drift or missing_events or snapshot_drift
                   or dispute_drift),
        "dispute_drift": dispute_drift,
        "snapshot_drift": snapshot_drift,
        "missing_events": missing_events,
        "balance_drift": drift,
        "held_drift": held_drift,
        "unbalanced_transactions": unbalanced,
        "nonzero_currency_totals": nonzero,
    }
