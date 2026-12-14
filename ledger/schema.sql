-- Double-entry ledger schema. Run as the OWNER role (see db.migrate). Safe to re-run.
--
-- Amounts are bigint minor units (paise for INR). There are no floats anywhere.
--
-- Two roles:
--   owner       runs this file, owns the tables. Trusted, like any DBA.
--   ledger_app  what the service connects as. It can read, insert, and call
--               two SECURITY DEFINER functions. It cannot UPDATE, DELETE,
--               TRUNCATE, ALTER, disable triggers, or create an account that
--               may go negative. Every rule below holds against this role.
--
-- The rules:
--   1. every transaction's entries sum to zero, checked at COMMIT
--   2. an account's balance is derived from its entries by a trigger and
--      cannot be written directly
--   3. entries and transactions are append-only; mistakes are fixed by reversal
--   4. an entry's currency must match both its account and its transaction
--   5. an external reference (UTR) is posted at most once, unless reversed
--   6. money on hold cannot be spent, a hold resolves exactly once, and a
--      capture moves exactly what it says to the hold's payee
--   7. a receive buffer pays nobody but its own merchant, and only by a sweep

CREATE TABLE IF NOT EXISTS accounts (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    name           text        NOT NULL UNIQUE,
    currency       char(3)     NOT NULL CHECK (currency ~ '^[A-Z]{3}$'),
    allow_negative boolean     NOT NULL DEFAULT false,
    balance        bigint      NOT NULL DEFAULT 0,
    -- Sum of this account's pending holds. Available = balance - held.
    held           bigint      NOT NULL DEFAULT 0 CONSTRAINT held_nonnegative CHECK (held >= 0),
    -- Shards of one busy account share a group name (see "Shard groups" below).
    shard_group    text,
    created_at     timestamptz NOT NULL DEFAULT now(),
    UNIQUE (id, currency),
    CONSTRAINT balance_floor CHECK (allow_negative OR balance - held >= 0),
    CONSTRAINT shard_needs_negative CHECK (shard_group IS NULL OR allow_negative)
);

-- Shard groups: one busy account (a bank settlement account, a mint) split
-- into several rows so concurrent postings lock different rows. Only for
-- accounts that may go negative: they have no balance floor, so no posting
-- ever needs the group's total under a lock.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = current_schema() AND table_name = 'accounts' AND column_name = 'shard_group') THEN
        ALTER TABLE accounts ADD COLUMN shard_group text,
                             ADD CONSTRAINT shard_needs_negative CHECK (shard_group IS NULL OR allow_negative);
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS accounts_shard_group_idx ON accounts (shard_group, id) WHERE shard_group IS NOT NULL;

-- Receive buffers: the same trick for a busy account that may NOT go
-- negative, such as a merchant taking thousands of payments. Its floor rules
-- out ordinary shards, but money arriving can never break a floor. So
-- payments land in buffer rows (NAME#0..N-1, receives_for = the merchant),
-- each with its own row lock, and a sweep moves them into the merchant.
-- The only way money leaves a buffer is a sweep to its own merchant
-- (ledger_check_buffer_debit, below), so a buffer can never pay anyone else.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = current_schema() AND table_name = 'accounts' AND column_name = 'receives_for') THEN
        ALTER TABLE accounts
            ADD COLUMN receives_for bigint,
            ADD CONSTRAINT receives_for_same_currency
                FOREIGN KEY (receives_for, currency) REFERENCES accounts (id, currency),
            DROP CONSTRAINT IF EXISTS shard_needs_negative,
            -- A shard either may go negative (a settlement shard) or is a
            -- receive buffer, which has a floor like any customer account.
            ADD CONSTRAINT shard_kind CHECK (
                shard_group IS NULL OR allow_negative OR receives_for IS NOT NULL),
            ADD CONSTRAINT buffer_shape CHECK (
                receives_for IS NULL OR (shard_group IS NOT NULL AND NOT allow_negative AND receives_for <> id));
    END IF;
END $$;
CREATE INDEX IF NOT EXISTS accounts_receives_for_idx ON accounts (receives_for) WHERE receives_for IS NOT NULL;

-- Upgrade a database created before holds existed.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = current_schema() AND table_name = 'accounts' AND column_name = 'held') THEN
        ALTER TABLE accounts ADD COLUMN held bigint NOT NULL DEFAULT 0 CONSTRAINT held_nonnegative CHECK (held >= 0);
        ALTER TABLE accounts DROP CONSTRAINT balance_floor,
                             ADD CONSTRAINT balance_floor CHECK (allow_negative OR balance - held >= 0);
    END IF;
END $$;

-- API clients. Each holds one key; only its SHA-256 is stored. The key is
-- 32 random bytes, so a fast hash is enough: there is nothing to brute-force,
-- unlike a password. Created, rotated and revoked by the owner only.
CREATE TABLE IF NOT EXISTS api_clients (
    id         text        PRIMARY KEY CHECK (length(id) BETWEEN 1 AND 100),
    key_hash   text        NOT NULL UNIQUE CHECK (key_hash ~ '^[0-9a-f]{64}$'),
    is_admin   boolean     NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    revoked_at timestamptz
);

-- The client that opened an account owns it. System accounts (settlement,
-- mints, shards, buffers) have no owner and are used through grants.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM information_schema.columns
                   WHERE table_schema = current_schema() AND table_name = 'accounts' AND column_name = 'owner_client') THEN
        ALTER TABLE accounts ADD COLUMN owner_client text REFERENCES api_clients (id);
    END IF;
END $$;

-- A grant lets a client use an account it does not own: debit it, hold on
-- it, read it. A payment webhook client is granted the bank settlement shards.
CREATE TABLE IF NOT EXISTS client_grants (
    client_id  text   NOT NULL REFERENCES api_clients (id),
    account_id bigint NOT NULL REFERENCES accounts (id),
    PRIMARY KEY (client_id, account_id)
);

CREATE TABLE IF NOT EXISTS transactions (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    -- Idempotency keys are scoped to the client that sent them, so two
    -- clients that both number their requests from 1 never collide.
    client_id       text        NOT NULL CHECK (length(client_id) BETWEEN 1 AND 100),
    idempotency_key text        NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 255),
    request_hash    text        NOT NULL,
    currency        char(3)     NOT NULL,
    memo            text,
    external_ref    text,
    -- A transaction can be reversed at most once: the UNIQUE makes a second
    -- reversal fail even when two arrive at the same instant.
    reverses_id     bigint UNIQUE REFERENCES transactions (id),
    created_at      timestamptz NOT NULL DEFAULT now(),
    UNIQUE (client_id, idempotency_key),
    UNIQUE (id, currency)
);

CREATE TABLE IF NOT EXISTS entries (
    id             bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    transaction_id bigint      NOT NULL,
    account_id     bigint      NOT NULL,
    currency       char(3)     NOT NULL,
    amount         bigint      NOT NULL CHECK (amount <> 0),
    created_at     timestamptz NOT NULL DEFAULT now(),
    -- Composite keys tie the entry's currency to both parents, so a USD entry
    -- can never land on an INR account or inside an INR transaction.
    FOREIGN KEY (transaction_id, currency) REFERENCES transactions (id, currency),
    FOREIGN KEY (account_id, currency)     REFERENCES accounts (id, currency)
);

CREATE INDEX IF NOT EXISTS entries_account_idx     ON entries (account_id, id);
CREATE INDEX IF NOT EXISTS entries_transaction_idx ON entries (transaction_id);
CREATE INDEX IF NOT EXISTS transactions_ref_idx    ON transactions (external_ref) WHERE external_ref IS NOT NULL;

-- An entry is written in the same database transaction as its transaction
-- row, never later. Without this, the app role could append a balanced pair
-- (-700 here, +700 there) to an old transaction: the sum stays zero, so the
-- balance check passes, and money moves with no new posting, no idempotency
-- key and no event. now() is fixed for a whole database transaction and the
-- app cannot set created_at, so matching created_at proves it is the same one.
DO $$
BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'transactions_id_currency_created_key') THEN
        ALTER TABLE transactions
            ADD CONSTRAINT transactions_id_currency_created_key UNIQUE (id, currency, created_at);
    END IF;
    IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'entries_written_with_their_transaction') THEN
        ALTER TABLE entries
            ADD CONSTRAINT entries_written_with_their_transaction
            FOREIGN KEY (transaction_id, currency, created_at)
            REFERENCES transactions (id, currency, created_at);
    END IF;
END $$;


-- Rule 2a: inserting an entry moves its account's balance. SECURITY DEFINER
-- because the app role has no UPDATE on accounts; this function is the only
-- path by which a balance changes.
CREATE OR REPLACE FUNCTION ledger_apply_entry() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    UPDATE accounts SET balance = balance + NEW.amount WHERE id = NEW.account_id;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS entries_apply ON entries;
CREATE TRIGGER entries_apply
    AFTER INSERT ON entries
    FOR EACH ROW EXECUTE FUNCTION ledger_apply_entry();


-- Rule 2b: nothing else may write accounts.balance, not even the owner short
-- of disabling triggers. The update issued by ledger_apply_entry runs at
-- trigger depth 2; a direct UPDATE runs at depth 1.
CREATE OR REPLACE FUNCTION ledger_guard_balance() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' AND (NEW.balance <> 0 OR NEW.held <> 0) THEN
        RAISE EXCEPTION 'accounts open at balance 0 with nothing held; post a transaction to fund one'
            USING ERRCODE = 'check_violation';
    END IF;
    IF TG_OP = 'UPDATE' AND pg_trigger_depth() < 2
       AND (NEW.balance IS DISTINCT FROM OLD.balance OR NEW.held IS DISTINCT FROM OLD.held) THEN
        RAISE EXCEPTION 'balance and held are derived from entries and holds; post a transaction instead'
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS accounts_guard_balance ON accounts;
CREATE TRIGGER accounts_guard_balance
    BEFORE INSERT OR UPDATE ON accounts
    FOR EACH ROW EXECUTE FUNCTION ledger_guard_balance();


-- Rule 3: history is append-only. The app role has no UPDATE/DELETE/TRUNCATE
-- grant at all; these triggers also stop the owner's row-level edits.
CREATE OR REPLACE FUNCTION ledger_append_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION '% is append-only; post a reversal instead', TG_TABLE_NAME
        USING ERRCODE = 'restrict_violation';
END $$;

DROP TRIGGER IF EXISTS entries_append_only ON entries;
CREATE TRIGGER entries_append_only
    BEFORE UPDATE OR DELETE ON entries
    FOR EACH ROW EXECUTE FUNCTION ledger_append_only();

DROP TRIGGER IF EXISTS transactions_append_only ON transactions;
CREATE TRIGGER transactions_append_only
    BEFORE UPDATE OR DELETE ON transactions
    FOR EACH ROW EXECUTE FUNCTION ledger_append_only();


-- Rule 1: at COMMIT, every transaction has two or more entries summing to zero.
-- Deferred so the entries of one transaction can be inserted one at a time.
-- It fires from both tables so a transaction with no entries at all is caught too.
CREATE OR REPLACE FUNCTION ledger_check_balanced() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    txn   bigint;
    total bigint;
    legs  int;
BEGIN
    IF TG_TABLE_NAME = 'entries' THEN
        txn := NEW.transaction_id;
    ELSE
        txn := NEW.id;
    END IF;

    SELECT coalesce(sum(amount), 0), count(*) INTO total, legs
    FROM entries WHERE transaction_id = txn;

    IF legs < 2 THEN
        RAISE EXCEPTION 'transaction % has % entries; needs at least 2', txn, legs
            USING ERRCODE = 'check_violation';
    END IF;
    IF total <> 0 THEN
        RAISE EXCEPTION 'transaction % does not balance: entries sum to %', txn, total
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS entries_balanced ON entries;
CREATE CONSTRAINT TRIGGER entries_balanced
    AFTER INSERT ON entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_balanced();

DROP TRIGGER IF EXISTS transactions_balanced ON transactions;
CREATE CONSTRAINT TRIGGER transactions_balanced
    AFTER INSERT ON transactions
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_balanced();


-- Receive buffers pay only their merchant. At COMMIT, a transaction that
-- debits a buffer must be exactly a sweep: that debit and an equal credit to
-- the buffer's own merchant, nothing else. So a payment into a buffer cannot
-- be reversed out of it, a hold cannot be captured from it, and the app
-- cannot route a payout through it.
CREATE OR REPLACE FUNCTION ledger_check_buffer_debit() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    merchant bigint;
BEGIN
    IF NEW.amount >= 0 THEN
        RETURN NULL;
    END IF;
    SELECT receives_for INTO merchant FROM accounts WHERE id = NEW.account_id;
    IF merchant IS NULL THEN
        RETURN NULL;
    END IF;
    IF (SELECT array_agg(ARRAY[account_id, amount] ORDER BY account_id, amount)
        FROM entries WHERE transaction_id = NEW.transaction_id)
       IS DISTINCT FROM
       (SELECT array_agg(ARRAY[a, m] ORDER BY a, m)
        FROM (VALUES (NEW.account_id, NEW.amount), (merchant, -NEW.amount)) v (a, m)) THEN
        RAISE EXCEPTION 'account % is a receive buffer: money leaves it only by a sweep to account %',
            NEW.account_id, merchant
            USING ERRCODE = 'check_violation', CONSTRAINT = 'buffer_pays_only_its_merchant';
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS entries_buffer_debit ON entries;
CREATE CONSTRAINT TRIGGER entries_buffer_debit
    AFTER INSERT ON entries
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_buffer_debit();


-- Rule 5: one live posting per external reference. A webhook redelivered
-- under a fresh idempotency key must not credit the same UTR twice. A plain
-- UNIQUE index cannot express "unless that posting was reversed" (the usual
-- fix for money sent to the wrong account), so a trigger checks it,
-- serialised per reference by an advisory lock so two arriving together
-- cannot both pass. Reversals carry the original's reference and are exempt.
CREATE OR REPLACE FUNCTION ledger_one_live_ref() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    existing bigint;
BEGIN
    IF NEW.external_ref IS NULL OR NEW.reverses_id IS NOT NULL THEN
        RETURN NEW;
    END IF;
    PERFORM pg_advisory_xact_lock(724502, hashtext(NEW.external_ref));
    -- Read committed: this statement's snapshot is taken after the lock is
    -- granted, so it sees a competing posting that just committed.
    SELECT t.id INTO existing
    FROM transactions t
    WHERE t.external_ref = NEW.external_ref
      AND t.reverses_id IS NULL
      AND NOT EXISTS (SELECT 1 FROM transactions r WHERE r.reverses_id = t.id)
    LIMIT 1;
    IF existing IS NOT NULL THEN
        RAISE EXCEPTION 'external_ref % is already posted as transaction %', NEW.external_ref, existing
            USING ERRCODE = 'unique_violation', CONSTRAINT = 'transactions_external_ref_live';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS transactions_one_live_ref ON transactions;
CREATE TRIGGER transactions_one_live_ref
    BEFORE INSERT ON transactions
    FOR EACH ROW EXECUTE FUNCTION ledger_one_live_ref();


-- ------------------------------------------------------------------ holds
-- A hold reserves money now and moves it later: a card authorisation, a UPI
-- mandate, a hotel pre-auth. While pending it lowers the account's available
-- balance (balance - held) without moving anything. It ends exactly once:
--   captured  money moves to the payee (all of it, or less: a partial capture)
--   voided    released, nothing moves
--   expired   released by the expiry job after expires_at
CREATE TABLE IF NOT EXISTS holds (
    id                     bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id              text        NOT NULL CHECK (length(client_id) BETWEEN 1 AND 100),
    idempotency_key        text        NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 255),
    request_hash           text        NOT NULL,
    account_id             bigint      NOT NULL,
    payee_id               bigint      NOT NULL,
    currency               char(3)     NOT NULL,
    amount                 bigint      NOT NULL CHECK (amount > 0),
    status                 text        NOT NULL DEFAULT 'pending'
                           CHECK (status IN ('pending', 'captured', 'voided', 'expired')),
    captured_amount        bigint      CHECK (captured_amount > 0 AND captured_amount <= amount),
    capture_transaction_id bigint      UNIQUE REFERENCES transactions (id),
    expires_at             timestamptz NOT NULL,
    created_at             timestamptz NOT NULL DEFAULT now(),
    resolved_at            timestamptz,
    UNIQUE (client_id, idempotency_key),
    FOREIGN KEY (account_id, currency) REFERENCES accounts (id, currency),
    FOREIGN KEY (payee_id, currency)   REFERENCES accounts (id, currency),
    CHECK (account_id <> payee_id),
    CHECK (expires_at > created_at),
    CHECK ((status = 'captured') = (capture_transaction_id IS NOT NULL AND captured_amount IS NOT NULL)),
    CHECK ((status = 'pending') = (resolved_at IS NULL))
);

CREATE INDEX IF NOT EXISTS holds_pending_expiry_idx ON holds (expires_at) WHERE status = 'pending';


-- A hold changes state once, from pending, and nothing but its resolution
-- may change. The clock rules live here too, so no code path can capture an
-- expired hold or expire a live one.
CREATE OR REPLACE FUNCTION ledger_hold_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'holds are never deleted; void one instead' USING ERRCODE = 'restrict_violation';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'pending' THEN
            RAISE EXCEPTION 'a hold starts pending' USING ERRCODE = 'check_violation';
        END IF;
        RETURN NEW;
    END IF;
    IF OLD.status <> 'pending' THEN
        RAISE EXCEPTION 'hold % is already %', OLD.id, OLD.status USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status = 'pending' THEN
        RAISE EXCEPTION 'an update to hold % must resolve it', OLD.id USING ERRCODE = 'restrict_violation';
    END IF;
    IF (NEW.id, NEW.client_id, NEW.idempotency_key, NEW.request_hash, NEW.account_id, NEW.payee_id,
        NEW.currency, NEW.amount, NEW.expires_at, NEW.created_at)
       IS DISTINCT FROM
       (OLD.id, OLD.client_id, OLD.idempotency_key, OLD.request_hash, OLD.account_id, OLD.payee_id,
        OLD.currency, OLD.amount, OLD.expires_at, OLD.created_at) THEN
        RAISE EXCEPTION 'only the resolution of hold % can change', OLD.id USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status = 'captured' AND now() >= OLD.expires_at THEN
        RAISE EXCEPTION 'hold % expired at %', OLD.id, OLD.expires_at USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.status = 'expired' AND now() < OLD.expires_at THEN
        RAISE EXCEPTION 'hold % does not expire until %', OLD.id, OLD.expires_at USING ERRCODE = 'check_violation';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS holds_guard ON holds;
CREATE TRIGGER holds_guard
    BEFORE INSERT OR UPDATE OR DELETE ON holds
    FOR EACH ROW EXECUTE FUNCTION ledger_hold_guard();


-- accounts.held is derived from pending holds, the same way balance is
-- derived from entries. Opening a hold raises it; resolving one lowers it.
CREATE OR REPLACE FUNCTION ledger_hold_apply() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        UPDATE accounts SET held = held + NEW.amount WHERE id = NEW.account_id;
    ELSIF OLD.status = 'pending' AND NEW.status <> 'pending' THEN
        UPDATE accounts SET held = held - OLD.amount WHERE id = OLD.account_id;
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS holds_apply ON holds;
CREATE TRIGGER holds_apply
    AFTER INSERT OR UPDATE ON holds
    FOR EACH ROW EXECUTE FUNCTION ledger_hold_apply();


-- At COMMIT, a captured hold must point at a transaction that moved exactly
-- captured_amount from the hold's account to its payee. Without this, the app
-- role could mark a hold captured against any transaction and release the
-- reservation without paying the payee.
CREATE OR REPLACE FUNCTION ledger_check_capture() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.status <> 'captured' THEN
        RETURN NULL;
    END IF;
    IF (SELECT array_agg(ARRAY[account_id, amount] ORDER BY account_id, amount)
        FROM entries WHERE transaction_id = NEW.capture_transaction_id)
       IS DISTINCT FROM
       (SELECT array_agg(ARRAY[a, m] ORDER BY a, m)
        FROM (VALUES (NEW.account_id, -NEW.captured_amount), (NEW.payee_id, NEW.captured_amount)) v (a, m)) THEN
        RAISE EXCEPTION 'hold % is marked captured but transaction % does not move % from account % to %',
            NEW.id, NEW.capture_transaction_id, NEW.captured_amount, NEW.account_id, NEW.payee_id
            USING ERRCODE = 'check_violation';
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS holds_capture_matches ON holds;
CREATE CONSTRAINT TRIGGER holds_capture_matches
    AFTER UPDATE ON holds
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_capture();


CREATE OR REPLACE VIEW ledger_held_drift AS
SELECT a.id, a.name, a.held,
       coalesce(sum(h.amount) FILTER (WHERE h.status = 'pending'), 0) AS pending_sum
FROM accounts a
LEFT JOIN holds h ON h.account_id = a.id
GROUP BY a.id
HAVING a.held <> coalesce(sum(h.amount) FILTER (WHERE h.status = 'pending'), 0);


-- Row locks for a posting, taken in id order so opposite transfers queue
-- instead of deadlocking. SECURITY DEFINER because a row lock needs UPDATE
-- privilege, which the app role deliberately does not have.
--
-- NO KEY UPDATE, not FOR UPDATE: postings never change an account's key, and
-- FOR UPDATE also blocks the KEY SHARE lock every foreign-key check takes on
-- the row it references. With FOR UPDATE, a close writing a snapshot (whose
-- foreign key points at the account) waited on a posting's row lock while the
-- posting waited on the close's period lock: a deadlock the close race test
-- found. NO KEY UPDATE still makes postings to one account queue.
CREATE OR REPLACE FUNCTION ledger_lock_accounts(ids bigint[]) RETURNS SETOF accounts
LANGUAGE sql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
    SELECT * FROM accounts WHERE id = ANY(ids) ORDER BY id FOR NO KEY UPDATE
$$;


-- Audit view: any row here means a stored balance disagrees with its entries.
-- It should always be empty; /health reports it.
CREATE OR REPLACE VIEW ledger_drift AS
SELECT a.id, a.name, a.balance, coalesce(sum(e.amount), 0) AS entries_sum
FROM accounts a
LEFT JOIN entries e ON e.account_id = a.id
GROUP BY a.id
HAVING a.balance <> coalesce(sum(e.amount), 0);


-- ----------------------------------------------------------------- outbox
-- Every posting and every hold change writes an event row here, in the same
-- database transaction, from a trigger. So an event exists if and only if
-- its fact committed: a rolled-back transfer leaves no event, and no code path
-- can commit money without one. The relay (ledger/relay.py) delivers them.
--
-- Delivery state is the only thing that changes after insert:
--   attempts / next_attempt_at  a relay's claim (a lease) and the retry clock
--   delivered_at                set once, on a 2xx from the receiver
--   dead_at                     set once, when attempts run out
CREATE TABLE IF NOT EXISTS outbox (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    event_type      text        NOT NULL,
    subject_id      bigint      NOT NULL,
    payload         jsonb       NOT NULL,
    created_at      timestamptz NOT NULL DEFAULT now(),
    attempts        int         NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    next_attempt_at timestamptz NOT NULL DEFAULT now(),
    delivered_at    timestamptz,
    dead_at         timestamptz,
    last_error      text,
    -- One event per fact: a transaction is posted once, a hold reaches each status once.
    UNIQUE (event_type, subject_id),
    CHECK (delivered_at IS NULL OR dead_at IS NULL)
);

CREATE INDEX IF NOT EXISTS outbox_due_idx ON outbox (next_attempt_at, id)
    WHERE delivered_at IS NULL AND dead_at IS NULL;


CREATE OR REPLACE FUNCTION ledger_emit_transaction() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    -- Deferred to COMMIT, so the entries inserted after this row are all there.
    INSERT INTO outbox (event_type, subject_id, payload)
    SELECT CASE WHEN t.reverses_id IS NULL THEN 'transaction.posted' ELSE 'transaction.reversed' END,
           t.id,
           jsonb_build_object(
               'transaction_id', t.id, 'client_id', t.client_id, 'currency', t.currency,
               'memo', t.memo, 'external_ref', t.external_ref, 'reverses_id', t.reverses_id,
               'created_at', t.created_at,
               'entries', (SELECT jsonb_agg(jsonb_build_object('account_id', e.account_id, 'amount', e.amount)
                                            ORDER BY e.id)
                           FROM entries e WHERE e.transaction_id = t.id))
    FROM transactions t WHERE t.id = NEW.id;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS transactions_emit ON transactions;
CREATE CONSTRAINT TRIGGER transactions_emit
    AFTER INSERT ON transactions
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_emit_transaction();


CREATE OR REPLACE FUNCTION ledger_emit_hold() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    INSERT INTO outbox (event_type, subject_id, payload)
    VALUES (CASE NEW.status WHEN 'pending' THEN 'hold.authorized' ELSE 'hold.' || NEW.status END,
            NEW.id,
            jsonb_build_object(
                'hold_id', NEW.id, 'client_id', NEW.client_id, 'account_id', NEW.account_id,
                'payee_id', NEW.payee_id, 'currency', NEW.currency, 'amount', NEW.amount,
                'status', NEW.status, 'captured_amount', NEW.captured_amount,
                'capture_transaction_id', NEW.capture_transaction_id,
                'expires_at', NEW.expires_at, 'resolved_at', NEW.resolved_at));
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS holds_emit ON holds;
CREATE TRIGGER holds_emit
    AFTER INSERT OR UPDATE ON holds
    FOR EACH ROW EXECUTE FUNCTION ledger_emit_hold();


-- An event's content never changes and it is never deleted; delivery state
-- moves forward only. Nobody, the owner included, can rewrite what a
-- receiver was told or quietly drop an event.
CREATE OR REPLACE FUNCTION ledger_outbox_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'outbox events are never deleted' USING ERRCODE = 'restrict_violation';
    END IF;
    IF (NEW.id, NEW.event_type, NEW.subject_id, NEW.payload, NEW.created_at)
       IS DISTINCT FROM (OLD.id, OLD.event_type, OLD.subject_id, OLD.payload, OLD.created_at) THEN
        RAISE EXCEPTION 'event % is immutable; only its delivery state changes', OLD.id
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.delivered_at IS NOT NULL OR OLD.dead_at IS NOT NULL THEN
        RAISE EXCEPTION 'event % is already %', OLD.id,
            CASE WHEN OLD.delivered_at IS NOT NULL THEN 'delivered' ELSE 'dead' END
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.attempts < OLD.attempts THEN
        RAISE EXCEPTION 'event % attempts cannot go down', OLD.id USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS outbox_guard ON outbox;
CREATE TRIGGER outbox_guard
    BEFORE UPDATE OR DELETE ON outbox
    FOR EACH ROW EXECUTE FUNCTION ledger_outbox_guard();


-- Upgrading a database that has history from before the outbox: record an
-- event for each old fact, marked dead with the reason, so the audit below
-- holds without replaying old money movements to a receiver as if new.
INSERT INTO outbox (event_type, subject_id, payload, dead_at, last_error)
SELECT CASE WHEN t.reverses_id IS NULL THEN 'transaction.posted' ELSE 'transaction.reversed' END, t.id,
       jsonb_build_object('transaction_id', t.id), now(), 'recorded before the outbox existed; never sent'
FROM transactions t
WHERE NOT EXISTS (SELECT 1 FROM outbox o WHERE o.subject_id = t.id AND o.event_type LIKE 'transaction.%');
INSERT INTO outbox (event_type, subject_id, payload, dead_at, last_error)
SELECT 'hold.authorized', h.id, jsonb_build_object('hold_id', h.id), now(),
       'recorded before the outbox existed; never sent'
FROM holds h
WHERE NOT EXISTS (SELECT 1 FROM outbox o WHERE o.subject_id = h.id AND o.event_type = 'hold.authorized');
INSERT INTO outbox (event_type, subject_id, payload, dead_at, last_error)
SELECT 'hold.' || h.status, h.id, jsonb_build_object('hold_id', h.id), now(),
       'recorded before the outbox existed; never sent'
FROM holds h
WHERE h.status <> 'pending'
  AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.subject_id = h.id AND o.event_type = 'hold.' || h.status);


-- Audit view: committed facts with no event. Should always be empty.
-- ------------------------------------------------------- payees and schedules
-- A payee is a client's name for an account it pays: an address book entry,
-- not money, so the app may add and remove them.
CREATE TABLE IF NOT EXISTS payees (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id  text        NOT NULL REFERENCES api_clients (id),
    name       text        NOT NULL CHECK (length(name) BETWEEN 1 AND 100),
    account_id bigint      NOT NULL REFERENCES accounts (id),
    created_at timestamptz NOT NULL DEFAULT now(),
    UNIQUE (client_id, name),
    UNIQUE (client_id, account_id)
);

-- A schedule pays the same amount between the same accounts every day, week
-- or month (a standing instruction). The runner pays each due date once: it
-- locks the schedule row, posts the payment, and moves next_run on in the
-- same database transaction, under an idempotency key made of the schedule
-- and the due date. anchor_day keeps a monthly schedule on its day: one set
-- for the 31st pays on 28 February and on 31 March again.
CREATE TABLE IF NOT EXISTS schedules (
    id           bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id    text        NOT NULL REFERENCES api_clients (id),
    from_account bigint      NOT NULL,
    to_account   bigint      NOT NULL,
    currency     char(3)     NOT NULL,
    amount       bigint      NOT NULL CHECK (amount > 0),
    memo         text        CHECK (length(memo) <= 500),
    every        text        NOT NULL CHECK (every IN ('day', 'week', 'month')),
    anchor_day   smallint    NOT NULL CHECK (anchor_day BETWEEN 1 AND 31),
    next_run     date        NOT NULL,
    end_date     date,
    status       text        NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'paused', 'cancelled', 'finished')),
    runs         int         NOT NULL DEFAULT 0 CHECK (runs >= 0),
    failures     int         NOT NULL DEFAULT 0 CHECK (failures >= 0),  -- in a row; three pause it
    last_run_on  date,
    last_result  text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    FOREIGN KEY (from_account, currency) REFERENCES accounts (id, currency),
    FOREIGN KEY (to_account, currency)   REFERENCES accounts (id, currency),
    CHECK (from_account <> to_account),
    CHECK (end_date IS NULL OR end_date >= next_run OR status <> 'active')
);
CREATE INDEX IF NOT EXISTS schedules_due_idx ON schedules (next_run) WHERE status = 'active';

-- What a schedule pays never changes after it is made (cancel it and make a
-- new one), it is never deleted, and cancelled or finished is final.
CREATE OR REPLACE FUNCTION ledger_schedule_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'schedules are never deleted; cancel one instead' USING ERRCODE = 'restrict_violation';
    END IF;
    IF OLD.status IN ('cancelled', 'finished') THEN
        RAISE EXCEPTION 'schedule % is %', OLD.id, OLD.status USING ERRCODE = 'restrict_violation';
    END IF;
    IF (NEW.client_id, NEW.from_account, NEW.to_account, NEW.currency, NEW.amount, NEW.memo, NEW.every,
        NEW.anchor_day, NEW.created_at)
       IS DISTINCT FROM
       (OLD.client_id, OLD.from_account, OLD.to_account, OLD.currency, OLD.amount, OLD.memo, OLD.every,
        OLD.anchor_day, OLD.created_at) THEN
        RAISE EXCEPTION 'what schedule % pays cannot change; cancel it and make a new one', OLD.id
            USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.runs < OLD.runs OR NEW.next_run < OLD.next_run THEN
        RAISE EXCEPTION 'schedule % cannot run backwards', OLD.id USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS schedules_guard ON schedules;
CREATE TRIGGER schedules_guard
    BEFORE UPDATE OR DELETE ON schedules
    FOR EACH ROW EXECUTE FUNCTION ledger_schedule_guard();


-- ----------------------------------------------------------- notifications
-- An inbox per client: one row per client per account touched by an event,
-- for the client that owns the account. The money notifications are written
-- by a trigger on the outbox, so in the same database transaction as the
-- money: a rolled-back transfer leaves none, a committed one always has one.
-- Each row is read or unread on its own, rather than "read up to id N",
-- because ids are assigned before commit and a late-committing payment would
-- otherwise be marked read without ever being shown.
--
-- The app role may add only its own kinds (a recurring payment skipped or
-- paused); it cannot write a money notification, so it cannot fake
-- "you were paid".
CREATE TABLE IF NOT EXISTS notifications (
    id         bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id  text        NOT NULL REFERENCES api_clients (id),
    event_id   bigint      REFERENCES outbox (id),
    kind       text        NOT NULL CHECK (length(kind) BETWEEN 1 AND 60),
    account_id bigint      REFERENCES accounts (id),
    amount     bigint,     -- signed, as seen from account_id
    currency   char(3),
    data       jsonb       NOT NULL DEFAULT '{}',
    created_at timestamptz NOT NULL DEFAULT now(),
    read_at    timestamptz,
    UNIQUE (client_id, event_id, account_id)
);
CREATE INDEX IF NOT EXISTS notifications_inbox_idx ON notifications (client_id, id DESC);
CREATE INDEX IF NOT EXISTS notifications_unread_idx ON notifications (client_id) WHERE read_at IS NULL;


CREATE OR REPLACE FUNCTION ledger_notify() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    p jsonb := NEW.payload;
BEGIN
    -- One alert per thing that happened: a capture or a dispute step also moves
    -- money, and its own hold or dispute event describes it better than the
    -- bare payment would.
    IF NEW.event_type LIKE 'transaction.%'
       AND (EXISTS (SELECT 1 FROM holds WHERE capture_transaction_id = NEW.subject_id)
            OR EXISTS (SELECT 1 FROM disputes WHERE NEW.subject_id IN (open_transaction_id, close_transaction_id))) THEN
        RETURN NULL;
    END IF;
    IF NEW.event_type LIKE 'transaction.%' AND p ? 'entries' THEN
        INSERT INTO notifications (client_id, event_id, kind, account_id, amount, currency, data)
        SELECT a.owner_client, NEW.id, NEW.event_type, a.id, (e ->> 'amount')::bigint, p ->> 'currency',
               jsonb_build_object(
                   'transaction_id', NEW.subject_id, 'memo', p -> 'memo', 'reverses_id', p -> 'reverses_id',
                   'others', (SELECT coalesce(jsonb_agg((x ->> 'account_id')::bigint), '[]')
                              FROM jsonb_array_elements(p -> 'entries') x
                              WHERE (x ->> 'account_id')::bigint <> a.id))
        FROM jsonb_array_elements(p -> 'entries') e
        JOIN accounts a ON a.id = (e ->> 'account_id')::bigint
        WHERE a.owner_client IS NOT NULL
          -- The maker of an approved payment request hears "approved, it is
          -- paid" from the request instead (one alert per thing that happened).
          AND NOT EXISTS (SELECT 1 FROM payment_requests r
                          WHERE r.transaction_id = NEW.subject_id AND r.client_id = a.owner_client
                            AND r.from_account = a.id)
        ON CONFLICT DO NOTHING;
    ELSIF NEW.event_type LIKE 'hold.%' AND p ? 'account_id' THEN
        INSERT INTO notifications (client_id, event_id, kind, account_id, amount, currency, data)
        SELECT a.owner_client, NEW.id, NEW.event_type, a.id,
               CASE WHEN a.id = (p ->> 'account_id')::bigint THEN -(p ->> 'amount')::bigint ELSE (p ->> 'amount')::bigint END,
               p ->> 'currency',
               jsonb_build_object('hold_id', NEW.subject_id, 'payer', (p ->> 'account_id')::bigint,
                                  'payee', (p ->> 'payee_id')::bigint, 'captured_amount', p -> 'captured_amount',
                                  'expires_at', p -> 'expires_at')
        FROM accounts a
        WHERE a.id IN ((p ->> 'account_id')::bigint, (p ->> 'payee_id')::bigint) AND a.owner_client IS NOT NULL
        ON CONFLICT DO NOTHING;
    ELSIF NEW.event_type LIKE 'dispute.%' AND p ? 'payer_account' THEN
        INSERT INTO notifications (client_id, event_id, kind, account_id, amount, currency, data)
        SELECT a.owner_client, NEW.id, NEW.event_type, a.id, (p ->> 'amount')::bigint, p ->> 'currency',
               jsonb_build_object('dispute_id', NEW.subject_id, 'transaction_id', p -> 'transaction_id',
                                  'payer', (p ->> 'payer_account')::bigint, 'merchant', (p ->> 'merchant_account')::bigint,
                                  'reason', p -> 'reason')
        FROM accounts a
        WHERE a.id IN ((p ->> 'payer_account')::bigint, (p ->> 'merchant_account')::bigint)
          AND a.owner_client IS NOT NULL
        ON CONFLICT DO NOTHING;
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS outbox_notify ON outbox;
CREATE TRIGGER outbox_notify
    AFTER INSERT ON outbox
    FOR EACH ROW EXECUTE FUNCTION ledger_notify();


-- Who may write what. Rows the trigger writes run as the owner; a row the app
-- role inserts directly must be one of its own kinds, with no event behind it.
-- After that, only read_at moves, once.
CREATE OR REPLACE FUNCTION ledger_notification_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF current_user = 'ledger_app' AND (NEW.event_id IS NOT NULL OR NEW.kind NOT LIKE 'schedule.%') THEN
            RAISE EXCEPTION 'the app may only add schedule notifications; money notifications come from the ledger'
                USING ERRCODE = 'insufficient_privilege';
        END IF;
        RETURN NEW;
    END IF;
    IF TG_OP = 'DELETE' THEN
        RETURN OLD;  -- the owner may prune old notifications; the app has no DELETE grant
    END IF;
    IF OLD.read_at IS NOT NULL OR NEW.read_at IS NULL THEN
        RAISE EXCEPTION 'notification % can only go from unread to read, once', OLD.id USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS notifications_guard ON notifications;
CREATE TRIGGER notifications_guard
    BEFORE INSERT OR UPDATE OR DELETE ON notifications
    FOR EACH ROW EXECUTE FUNCTION ledger_notification_guard();


-- ---------------------------------------------------------------- disputes
-- A dispute (a chargeback) challenges a payment after it settled. Opening one
-- moves the disputed amount out of the merchant into a suspense account for
-- its currency, where it waits for the outcome:
--   won   the merchant proved the payment: the money goes back to it
--   lost  the payer was right: the money goes to the payer
-- A dispute resolves once, and a payment cannot be both disputed and
-- reversed, either of which would refund it twice.
CREATE TABLE IF NOT EXISTS dispute_suspense (
    currency   char(3) PRIMARY KEY,
    account_id bigint  NOT NULL UNIQUE,
    FOREIGN KEY (account_id, currency) REFERENCES accounts (id, currency)
);

CREATE TABLE IF NOT EXISTS disputes (
    id                   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id            text        NOT NULL CHECK (length(client_id) BETWEEN 1 AND 100),
    idempotency_key      text        NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 255),
    request_hash         text        NOT NULL,
    transaction_id       bigint      NOT NULL UNIQUE REFERENCES transactions (id),  -- one dispute per payment
    payer_account        bigint      NOT NULL,
    merchant_account     bigint      NOT NULL,
    currency             char(3)     NOT NULL,
    amount               bigint      NOT NULL CHECK (amount > 0),
    reason               text        CHECK (length(reason) <= 200),
    status               text        NOT NULL DEFAULT 'open' CHECK (status IN ('open', 'won', 'lost')),
    open_transaction_id  bigint      NOT NULL UNIQUE REFERENCES transactions (id),
    close_transaction_id bigint      UNIQUE REFERENCES transactions (id),
    opened_at            timestamptz NOT NULL DEFAULT now(),
    resolved_at          timestamptz,
    UNIQUE (client_id, idempotency_key),
    FOREIGN KEY (payer_account, currency)    REFERENCES accounts (id, currency),
    FOREIGN KEY (merchant_account, currency) REFERENCES accounts (id, currency),
    CHECK (payer_account <> merchant_account),
    CHECK ((status = 'open') = (close_transaction_id IS NULL)),
    CHECK ((status = 'open') = (resolved_at IS NULL))
);


-- What may be disputed, and how a dispute may change. Disputing a payment
-- reads its reversal state, and reversing one reads its dispute state (the
-- trigger after this); both postings lock the merchant's row first, so the
-- two cannot both pass.
CREATE OR REPLACE FUNCTION ledger_dispute_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'disputes are never deleted' USING ERRCODE = 'restrict_violation';
    END IF;
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'open' THEN
            RAISE EXCEPTION 'a dispute starts open' USING ERRCODE = 'check_violation';
        END IF;
        IF EXISTS (SELECT 1 FROM transactions WHERE id = NEW.transaction_id AND reverses_id IS NOT NULL) THEN
            RAISE EXCEPTION 'transaction % is itself a reversal', NEW.transaction_id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'dispute_target';
        END IF;
        IF EXISTS (SELECT 1 FROM transactions WHERE reverses_id = NEW.transaction_id) THEN
            RAISE EXCEPTION 'transaction % was reversed; there is nothing left to dispute', NEW.transaction_id
                USING ERRCODE = 'check_violation', CONSTRAINT = 'dispute_target';
        END IF;
        IF NOT EXISTS (SELECT 1 FROM entries WHERE transaction_id = NEW.transaction_id
                       AND account_id = NEW.merchant_account AND amount >= NEW.amount)
           OR NOT EXISTS (SELECT 1 FROM entries WHERE transaction_id = NEW.transaction_id
                          AND account_id = NEW.payer_account AND amount < 0) THEN
            RAISE EXCEPTION 'transaction % did not pay % from account % to account %', NEW.transaction_id,
                NEW.amount, NEW.payer_account, NEW.merchant_account
                USING ERRCODE = 'check_violation', CONSTRAINT = 'dispute_target';
        END IF;
        RETURN NEW;
    END IF;
    IF OLD.status <> 'open' THEN
        RAISE EXCEPTION 'dispute % is already %', OLD.id, OLD.status USING ERRCODE = 'restrict_violation';
    END IF;
    IF NEW.status = 'open' THEN
        RAISE EXCEPTION 'an update to dispute % must resolve it', OLD.id USING ERRCODE = 'restrict_violation';
    END IF;
    IF (NEW.id, NEW.client_id, NEW.idempotency_key, NEW.request_hash, NEW.transaction_id, NEW.payer_account,
        NEW.merchant_account, NEW.currency, NEW.amount, NEW.reason, NEW.open_transaction_id, NEW.opened_at)
       IS DISTINCT FROM
       (OLD.id, OLD.client_id, OLD.idempotency_key, OLD.request_hash, OLD.transaction_id, OLD.payer_account,
        OLD.merchant_account, OLD.currency, OLD.amount, OLD.reason, OLD.open_transaction_id, OLD.opened_at) THEN
        RAISE EXCEPTION 'only the resolution of dispute % can change', OLD.id USING ERRCODE = 'restrict_violation';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS disputes_guard ON disputes;
CREATE TRIGGER disputes_guard
    BEFORE INSERT OR UPDATE OR DELETE ON disputes
    FOR EACH ROW EXECUTE FUNCTION ledger_dispute_guard();


CREATE OR REPLACE FUNCTION ledger_not_disputed() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.reverses_id IS NOT NULL AND EXISTS (SELECT 1 FROM disputes WHERE transaction_id = NEW.reverses_id) THEN
        RAISE EXCEPTION 'transaction % is disputed; its outcome decides any refund', NEW.reverses_id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'reversal_of_disputed';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS transactions_not_disputed ON transactions;
CREATE TRIGGER transactions_not_disputed
    BEFORE INSERT ON transactions
    FOR EACH ROW EXECUTE FUNCTION ledger_not_disputed();


-- At COMMIT, the money moved is exactly the dispute: open takes amount from
-- the merchant into suspense; won returns it to the merchant; lost pays the payer.
CREATE OR REPLACE FUNCTION ledger_check_dispute_money() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    suspense bigint;
    txn      bigint;
    expect   bigint[][];
BEGIN
    SELECT account_id INTO suspense FROM dispute_suspense WHERE currency = NEW.currency;
    IF TG_OP = 'INSERT' THEN
        txn := NEW.open_transaction_id;
        expect := ARRAY[[NEW.merchant_account, -NEW.amount], [suspense, NEW.amount]];
    ELSIF NEW.status = 'won' THEN
        txn := NEW.close_transaction_id;
        expect := ARRAY[[suspense, -NEW.amount], [NEW.merchant_account, NEW.amount]];
    ELSE
        txn := NEW.close_transaction_id;
        expect := ARRAY[[suspense, -NEW.amount], [NEW.payer_account, NEW.amount]];
    END IF;
    IF (SELECT array_agg(ARRAY[account_id, amount] ORDER BY account_id, amount) FROM entries WHERE transaction_id = txn)
       IS DISTINCT FROM
       (SELECT array_agg(ARRAY[expect[i][1], expect[i][2]] ORDER BY expect[i][1], expect[i][2])
        FROM generate_subscripts(expect, 1) i) THEN
        RAISE EXCEPTION 'dispute % is % but transaction % does not move % as that requires',
            NEW.id, NEW.status, txn, NEW.amount
            USING ERRCODE = 'check_violation', CONSTRAINT = 'dispute_moves_its_amount';
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS disputes_money ON disputes;
CREATE CONSTRAINT TRIGGER disputes_money
    AFTER INSERT OR UPDATE ON disputes
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_dispute_money();


CREATE OR REPLACE FUNCTION ledger_emit_dispute() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    INSERT INTO outbox (event_type, subject_id, payload)
    VALUES (CASE NEW.status WHEN 'open' THEN 'dispute.opened' ELSE 'dispute.' || NEW.status END,
            NEW.id,
            jsonb_build_object(
                'dispute_id', NEW.id, 'transaction_id', NEW.transaction_id, 'payer_account', NEW.payer_account,
                'merchant_account', NEW.merchant_account, 'currency', NEW.currency, 'amount', NEW.amount,
                'reason', NEW.reason, 'status', NEW.status, 'opened_at', NEW.opened_at,
                'resolved_at', NEW.resolved_at));
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS disputes_emit ON disputes;
CREATE TRIGGER disputes_emit
    AFTER INSERT OR UPDATE ON disputes
    FOR EACH ROW EXECUTE FUNCTION ledger_emit_dispute();


-- Audit view: a suspense account holding anything but its open disputes.
CREATE OR REPLACE VIEW ledger_dispute_drift AS
SELECT s.currency, a.balance,
       coalesce((SELECT sum(d.amount) FROM disputes d WHERE d.currency = s.currency AND d.status = 'open'), 0)
           AS open_disputes
FROM dispute_suspense s
JOIN accounts a ON a.id = s.account_id
WHERE a.balance <> coalesce((SELECT sum(d.amount) FROM disputes d
                             WHERE d.currency = s.currency AND d.status = 'open'), 0);


CREATE OR REPLACE VIEW ledger_missing_events AS
SELECT 'transaction' AS subject, t.id
FROM transactions t
WHERE NOT EXISTS (SELECT 1 FROM outbox o WHERE o.subject_id = t.id AND o.event_type LIKE 'transaction.%')
UNION ALL
SELECT 'hold', h.id
FROM holds h
WHERE NOT EXISTS (SELECT 1 FROM outbox o WHERE o.subject_id = h.id AND o.event_type = 'hold.authorized')
   OR (h.status <> 'pending'
       AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.subject_id = h.id AND o.event_type = 'hold.' || h.status))
UNION ALL
SELECT 'dispute', d.id
FROM disputes d
WHERE NOT EXISTS (SELECT 1 FROM outbox o WHERE o.subject_id = d.id AND o.event_type = 'dispute.opened')
   OR (d.status <> 'open'
       AND NOT EXISTS (SELECT 1 FROM outbox o WHERE o.subject_id = d.id AND o.event_type = 'dispute.' || d.status));


-- ----------------------------------------------------------- currencies
-- A trade between currencies is two transactions, one per currency, each
-- summing to zero in its own currency, committed together and joined by an
-- fx_trades row. Money crosses through two position accounts: the INR the
-- customer pays lands in fx:INR, the USD the payee gets leaves fx:USD.
-- Their balances are the ledger's exposure in each currency.
--
-- The database, not the app, prices a quote: the app names the currencies
-- and the amount to sell, and a trigger fills in the latest rate, the amount
-- bought and a 60-second expiry. A quote is used at most once, and a
-- deferred check confirms the trade moved exactly what the quote says.
CREATE TABLE IF NOT EXISTS currencies (
    code     char(3)  PRIMARY KEY CHECK (code ~ '^[A-Z]{3}$'),
    exponent smallint NOT NULL CHECK (exponent BETWEEN 0 AND 4)  -- minor units: 2 for INR, 0 for JPY
);
INSERT INTO currencies (code, exponent) VALUES
    ('INR', 2), ('USD', 2), ('EUR', 2), ('GBP', 2), ('SGD', 2), ('AED', 2), ('JPY', 0), ('KWD', 3)
ON CONFLICT (code) DO NOTHING;

CREATE TABLE IF NOT EXISTS fx_rates (
    base   char(3)        NOT NULL REFERENCES currencies (code),
    quote  char(3)        NOT NULL REFERENCES currencies (code),
    rate   numeric(24, 12) NOT NULL CHECK (rate > 0),  -- units of quote per unit of base, in major units
    set_at timestamptz    NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (base, quote, set_at),
    CHECK (base <> quote)
);

CREATE TABLE IF NOT EXISTS fx_positions (
    currency   char(3) PRIMARY KEY REFERENCES currencies (code),
    account_id bigint  NOT NULL UNIQUE,
    FOREIGN KEY (account_id, currency) REFERENCES accounts (id, currency)
);

CREATE TABLE IF NOT EXISTS fx_quotes (
    id            bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id     text        NOT NULL CHECK (length(client_id) BETWEEN 1 AND 100),
    from_currency char(3)     NOT NULL REFERENCES currencies (code),
    to_currency   char(3)     NOT NULL REFERENCES currencies (code),
    sell_amount   bigint      NOT NULL CHECK (sell_amount > 0),
    rate          numeric(24, 12) NOT NULL,
    buy_amount    bigint      NOT NULL CHECK (buy_amount > 0),
    created_at    timestamptz NOT NULL DEFAULT now(),
    expires_at    timestamptz NOT NULL,
    CHECK (from_currency <> to_currency),
    CHECK (expires_at > created_at)
);

CREATE TABLE IF NOT EXISTS fx_trades (
    id                  bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id           text        NOT NULL,
    idempotency_key     text        NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 255),
    request_hash        text        NOT NULL,
    quote_id            bigint      NOT NULL UNIQUE REFERENCES fx_quotes (id),  -- a quote is used once
    from_account        bigint      NOT NULL REFERENCES accounts (id),
    to_account          bigint      NOT NULL REFERENCES accounts (id),
    sell_transaction_id bigint      NOT NULL UNIQUE REFERENCES transactions (id),
    buy_transaction_id  bigint      NOT NULL UNIQUE REFERENCES transactions (id),
    created_at          timestamptz NOT NULL DEFAULT now(),
    UNIQUE (client_id, idempotency_key),
    CHECK (sell_transaction_id <> buy_transaction_id)
);

DROP TRIGGER IF EXISTS fx_rates_append_only ON fx_rates;
CREATE TRIGGER fx_rates_append_only BEFORE UPDATE OR DELETE ON fx_rates
    FOR EACH ROW EXECUTE FUNCTION ledger_append_only();
DROP TRIGGER IF EXISTS fx_quotes_append_only ON fx_quotes;
CREATE TRIGGER fx_quotes_append_only BEFORE UPDATE OR DELETE ON fx_quotes
    FOR EACH ROW EXECUTE FUNCTION ledger_append_only();
DROP TRIGGER IF EXISTS fx_trades_append_only ON fx_trades;
CREATE TRIGGER fx_trades_append_only BEFORE UPDATE OR DELETE ON fx_trades
    FOR EACH ROW EXECUTE FUNCTION ledger_append_only();


-- Price a quote from the latest rate. Whatever the inserter put in rate,
-- buy_amount or expires_at is overwritten (the app role cannot name those
-- columns anyway). Rounding is half away from zero, to the target's minor unit.
CREATE OR REPLACE FUNCTION ledger_price_quote() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    r      numeric;
    e_from smallint;
    e_to   smallint;
BEGIN
    SELECT rate INTO r FROM fx_rates
    WHERE base = NEW.from_currency AND quote = NEW.to_currency
    ORDER BY set_at DESC LIMIT 1;
    IF r IS NULL THEN
        RAISE EXCEPTION 'no rate for % to %', NEW.from_currency, NEW.to_currency
            USING ERRCODE = 'check_violation', CONSTRAINT = 'fx_no_rate';
    END IF;
    SELECT exponent INTO e_from FROM currencies WHERE code = NEW.from_currency;
    SELECT exponent INTO e_to FROM currencies WHERE code = NEW.to_currency;
    NEW.rate := r;
    NEW.buy_amount := round(NEW.sell_amount * r * power(10::numeric, e_to - e_from));
    NEW.created_at := now();
    NEW.expires_at := now() + interval '60 seconds';
    IF NEW.buy_amount <= 0 THEN
        RAISE EXCEPTION '% % is too small to buy any %', NEW.sell_amount, NEW.from_currency, NEW.to_currency
            USING ERRCODE = 'check_violation', CONSTRAINT = 'fx_too_small';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS fx_quotes_price ON fx_quotes;
CREATE TRIGGER fx_quotes_price BEFORE INSERT ON fx_quotes
    FOR EACH ROW EXECUTE FUNCTION ledger_price_quote();


-- At COMMIT: the trade's quote is this client's and still live, and its two
-- transactions are exactly the quote: the payer gives sell_amount to the
-- from-currency position, and the to-currency position gives buy_amount to
-- the payee, each in its own currency.
CREATE OR REPLACE FUNCTION ledger_check_fx_trade() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    q        fx_quotes;
    pos_from bigint;
    pos_to   bigint;
BEGIN
    SELECT * INTO q FROM fx_quotes WHERE id = NEW.quote_id;
    IF q.client_id <> NEW.client_id THEN
        RAISE EXCEPTION 'quote % belongs to another client', q.id USING ERRCODE = 'check_violation';
    END IF;
    IF NEW.created_at > q.expires_at THEN
        RAISE EXCEPTION 'quote % expired at %', q.id, q.expires_at
            USING ERRCODE = 'check_violation', CONSTRAINT = 'fx_quote_expired';
    END IF;
    SELECT account_id INTO pos_from FROM fx_positions WHERE currency = q.from_currency;
    SELECT account_id INTO pos_to FROM fx_positions WHERE currency = q.to_currency;
    IF (SELECT currency FROM transactions WHERE id = NEW.sell_transaction_id) <> q.from_currency
       OR (SELECT currency FROM transactions WHERE id = NEW.buy_transaction_id) <> q.to_currency
       OR (SELECT array_agg(ARRAY[account_id, amount] ORDER BY account_id, amount)
           FROM entries WHERE transaction_id = NEW.sell_transaction_id)
          IS DISTINCT FROM
          (SELECT array_agg(ARRAY[a, m] ORDER BY a, m)
           FROM (VALUES (NEW.from_account, -q.sell_amount), (pos_from, q.sell_amount)) v (a, m))
       OR (SELECT array_agg(ARRAY[account_id, amount] ORDER BY account_id, amount)
           FROM entries WHERE transaction_id = NEW.buy_transaction_id)
          IS DISTINCT FROM
          (SELECT array_agg(ARRAY[a, m] ORDER BY a, m)
           FROM (VALUES (pos_to, -q.buy_amount), (NEW.to_account, q.buy_amount)) v (a, m)) THEN
        RAISE EXCEPTION 'trade % does not move what quote % says', NEW.id, q.id
            USING ERRCODE = 'check_violation', CONSTRAINT = 'fx_trade_matches_quote';
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS fx_trades_match_quote ON fx_trades;
CREATE CONSTRAINT TRIGGER fx_trades_match_quote
    AFTER INSERT ON fx_trades
    DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_check_fx_trade();


-- ---------------------------------------------------------- closing periods
-- Closing the books through a moment T records every account's balance as of
-- T (a snapshot) and makes it final. A balance at any past date is then the
-- latest snapshot before it plus the entries after it, not a scan of history.
--
-- The trap is that time order and commit order differ. A posting stamps its
-- entries with the time its database transaction STARTED. One that started
-- before T can still be in flight when the close runs, invisible to it, and
-- commit a moment later with a timestamp inside the closed period: the
-- snapshot would silently miss it. So every posting holds a shared lock from
-- its first insert to its commit, and a close takes that lock exclusively:
-- it waits for every posting in flight, and holds new ones back until it has
-- committed. A posting that started before T but reached its first insert
-- after the close is refused, and its client retries with the same key.
CREATE TABLE IF NOT EXISTS ledger_closes (
    through   timestamptz PRIMARY KEY,
    closed_at timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS balance_snapshots (
    account_id bigint      NOT NULL REFERENCES accounts (id),
    as_of      timestamptz NOT NULL REFERENCES ledger_closes (through),
    balance    bigint      NOT NULL,
    -- Written only for accounts that moved since the previous close; an
    -- account with no row at a close kept its earlier balance.
    PRIMARY KEY (account_id, as_of)
);

CREATE INDEX IF NOT EXISTS entries_account_time_idx ON entries (account_id, created_at);

DROP TRIGGER IF EXISTS ledger_closes_append_only ON ledger_closes;
CREATE TRIGGER ledger_closes_append_only
    BEFORE UPDATE OR DELETE ON ledger_closes
    FOR EACH ROW EXECUTE FUNCTION ledger_append_only();

DROP TRIGGER IF EXISTS balance_snapshots_append_only ON balance_snapshots;
CREATE TRIGGER balance_snapshots_append_only
    BEFORE UPDATE OR DELETE ON balance_snapshots
    FOR EACH ROW EXECUTE FUNCTION ledger_append_only();


CREATE OR REPLACE FUNCTION ledger_period_open() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    closed timestamptz;
BEGIN
    -- Held until COMMIT: a close cannot start while this posting is in flight.
    PERFORM pg_advisory_xact_lock_shared(724503, 0);
    -- Read after the lock, so a close that just committed is seen.
    SELECT max(through) INTO closed FROM ledger_closes;
    IF closed IS NOT NULL AND NEW.created_at <= closed THEN
        RAISE EXCEPTION 'the books are closed through %, and this request started at %; retry it',
            closed, NEW.created_at
            USING ERRCODE = 'check_violation', CONSTRAINT = 'period_closed';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS transactions_period_open ON transactions;
CREATE TRIGGER transactions_period_open
    BEFORE INSERT ON transactions
    FOR EACH ROW EXECUTE FUNCTION ledger_period_open();


CREATE OR REPLACE FUNCTION ledger_close_period(p_through timestamptz) RETURNS integer
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    prev    timestamptz;
    written integer;
BEGIN
    -- Each statement below must see what committed while it waited for the
    -- lock; under REPEATABLE READ it would read an older snapshot instead.
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'close a period under READ COMMITTED, not %', current_setting('transaction_isolation')
            USING ERRCODE = 'invalid_transaction_state';
    END IF;
    IF p_through >= now() THEN
        RAISE EXCEPTION 'cannot close through %: it is not over yet', p_through USING ERRCODE = 'check_violation';
    END IF;
    PERFORM pg_advisory_xact_lock(724503, 0);
    SELECT max(through) INTO prev FROM ledger_closes;
    IF prev IS NOT NULL AND p_through <= prev THEN
        RAISE EXCEPTION 'the books are already closed through %', prev
            USING ERRCODE = 'check_violation', CONSTRAINT = 'period_already_closed';
    END IF;
    INSERT INTO ledger_closes (through) VALUES (p_through);
    INSERT INTO balance_snapshots (account_id, as_of, balance)
    SELECT w.account_id, p_through, coalesce(s.balance, 0) + w.moved
    FROM (SELECT account_id, sum(amount) AS moved
          FROM entries
          WHERE created_at > coalesce(prev, '-infinity') AND created_at <= p_through
          GROUP BY account_id) w
    LEFT JOIN LATERAL (SELECT b.balance FROM balance_snapshots b
                       WHERE b.account_id = w.account_id ORDER BY b.as_of DESC LIMIT 1) s ON true;
    GET DIAGNOSTICS written = ROW_COUNT;
    RETURN written;
END $$;


-- Audit view: a snapshot that disagrees with its entries. Always empty.
CREATE OR REPLACE VIEW ledger_snapshot_drift AS
SELECT s.account_id, s.as_of, s.balance,
       (SELECT coalesce(sum(e.amount), 0) FROM entries e
        WHERE e.account_id = s.account_id AND e.created_at <= s.as_of) AS entries_sum
FROM balance_snapshots s
WHERE s.balance <> (SELECT coalesce(sum(e.amount), 0) FROM entries e
                    WHERE e.account_id = s.account_id AND e.created_at <= s.as_of);


-- -------------------------------------------------------- account controls
-- An owner can freeze an account (nothing leaves it; money can still
-- arrive) and cap what leaves it per day (Indian calendar day). Lowering the
-- cap is instant; raising or removing it waits 24 hours, because someone who
-- has taken over an account raises the limit first. The app has no write on
-- this table: the two functions below are the only way in, so the delay
-- cannot be skipped by writing the row.
--
-- "Leaves" means a payment or transfer, a currency conversion, a
-- hold (counted when it is placed, at its amount; at what was captured once
-- captured; not at all once released). Not counted, and not stopped by a
-- freeze: a capture (its hold was checked), a reversal (money goes back to
-- where it came from), and a dispute step (the network takes it back).
CREATE TABLE IF NOT EXISTS account_controls (
    account_id    bigint PRIMARY KEY REFERENCES accounts (id),
    frozen_at     timestamptz,
    daily_limit   bigint CHECK (daily_limit > 0),
    -- A raise waiting out its delay. pending_from set with pending_limit
    -- NULL means "no limit" is waiting.
    pending_limit bigint CHECK (pending_limit > 0),
    pending_from  timestamptz,
    updated_at    timestamptz NOT NULL DEFAULT now()
);

CREATE OR REPLACE FUNCTION ledger_day_start() RETURNS timestamptz LANGUAGE sql STABLE AS $$
    -- India keeps +05:30 all year, so a fixed offset is exact (and needs no tz database).
    SELECT (date_trunc('day', (now() AT TIME ZONE 'UTC') + interval '5 hours 30 minutes')
            - interval '5 hours 30 minutes') AT TIME ZONE 'UTC'
$$;

CREATE OR REPLACE FUNCTION ledger_effective_limit(c account_controls) RETURNS bigint LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN c.pending_from IS NOT NULL AND c.pending_from <= now() THEN c.pending_limit ELSE c.daily_limit END
$$;

-- Is this transaction one that controls do not apply to?
CREATE OR REPLACE FUNCTION ledger_control_exempt(txn bigint) RETURNS boolean LANGUAGE sql STABLE AS $$
    SELECT EXISTS (SELECT 1 FROM transactions WHERE id = txn AND reverses_id IS NOT NULL)
        OR EXISTS (SELECT 1 FROM holds WHERE capture_transaction_id = txn)
        OR EXISTS (SELECT 1 FROM disputes WHERE txn IN (open_transaction_id, close_transaction_id))
$$;

CREATE OR REPLACE FUNCTION ledger_spent_today(account bigint) RETURNS bigint LANGUAGE sql STABLE AS $$
    SELECT (SELECT coalesce(-sum(e.amount), 0) FROM entries e
            WHERE e.account_id = account AND e.amount < 0 AND e.created_at >= ledger_day_start()
              AND NOT ledger_control_exempt(e.transaction_id))
         + (SELECT coalesce(sum(CASE status WHEN 'pending' THEN amount WHEN 'captured' THEN captured_amount ELSE 0 END), 0)
            FROM holds WHERE account_id = account AND created_at >= ledger_day_start())
$$;

-- Raises if money may not leave ACCOUNT now. Called at COMMIT for postings
-- (after the payment's own entries count) and before a hold is placed.
DROP FUNCTION IF EXISTS ledger_check_controls(bigint, bigint);
CREATE OR REPLACE FUNCTION ledger_check_controls(account bigint, adding bigint, txn bigint) RETURNS void
LANGUAGE plpgsql AS $$
DECLARE
    c account_controls;
    cap bigint;
    spent bigint;
    this bigint;
    cur text;
    e int;
BEGIN
    SELECT * INTO c FROM account_controls WHERE account_id = account;
    IF NOT FOUND THEN
        RETURN;
    END IF;
    IF c.frozen_at IS NOT NULL THEN
        RAISE EXCEPTION 'account % is frozen: money cannot leave it until it is unfrozen', account
            USING ERRCODE = 'check_violation', CONSTRAINT = 'account_frozen';
    END IF;
    cap := ledger_effective_limit(c);
    IF cap IS NOT NULL THEN
        spent := ledger_spent_today(account) + adding;
        IF spent > cap THEN
            -- Say it the way the owner thinks of it: how much more may go today.
            this := adding + coalesce((SELECT -sum(amount) FROM entries
                                       WHERE transaction_id = txn AND account_id = account AND amount < 0), 0);
            SELECT a.currency, k.exponent INTO cur, e FROM accounts a JOIN currencies k ON k.code = a.currency
            WHERE a.id = account;
            RAISE EXCEPTION 'daily limit: only % % more can leave account % today (the limit is % % a day)',
                cur, round(greatest(cap - (spent - this), 0)::numeric / 10::numeric ^ e, e), account,
                cur, round(cap::numeric / 10::numeric ^ e, e)
                USING ERRCODE = 'check_violation', CONSTRAINT = 'daily_limit';
        END IF;
    END IF;
END $$;

CREATE OR REPLACE FUNCTION ledger_controls_on_entry() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF NEW.amount < 0 AND NOT ledger_control_exempt(NEW.transaction_id) THEN
        PERFORM ledger_check_controls(NEW.account_id, 0, NEW.transaction_id);
        PERFORM ledger_check_approval(NEW.account_id, NEW.transaction_id);  -- two-person approval, below
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS entries_account_controls ON entries;
CREATE CONSTRAINT TRIGGER entries_account_controls
    AFTER INSERT ON entries DEFERRABLE INITIALLY DEFERRED
    FOR EACH ROW EXECUTE FUNCTION ledger_controls_on_entry();

CREATE OR REPLACE FUNCTION ledger_controls_on_hold() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    c account_controls;
BEGIN
    PERFORM ledger_check_controls(NEW.account_id, NEW.amount, NULL);
    SELECT * INTO c FROM account_controls WHERE account_id = NEW.account_id;
    IF ledger_effective_threshold(c) <= NEW.amount THEN  -- two-person approval, below
        RAISE EXCEPTION 'needs approval: a hold this large on account % needs a second person; make a payment request',
            NEW.account_id USING ERRCODE = 'check_violation', CONSTRAINT = 'needs_approval';
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS holds_account_controls ON holds;
CREATE TRIGGER holds_account_controls BEFORE INSERT ON holds
    FOR EACH ROW EXECUTE FUNCTION ledger_controls_on_hold();

-- The only writers. Each tells the account's owner, as a bank would.
CREATE OR REPLACE FUNCTION ledger_set_frozen(account bigint, frozen boolean) RETURNS account_controls
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    c account_controls;
    owner text;
BEGIN
    SELECT owner_client INTO owner FROM accounts WHERE id = account;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'account % not found', account USING ERRCODE = 'no_data_found';
    END IF;
    INSERT INTO account_controls (account_id) VALUES (account) ON CONFLICT DO NOTHING;
    SELECT * INTO c FROM account_controls WHERE account_id = account FOR UPDATE;
    IF (c.frozen_at IS NOT NULL) = frozen THEN
        RETURN c;
    END IF;
    UPDATE account_controls SET frozen_at = CASE WHEN frozen THEN now() END, updated_at = now()
    WHERE account_id = account RETURNING * INTO c;
    IF owner IS NOT NULL THEN
        INSERT INTO notifications (client_id, kind, account_id, data)
        VALUES (owner, CASE WHEN frozen THEN 'controls.frozen' ELSE 'controls.unfrozen' END, account, '{}');
    END IF;
    RETURN c;
END $$;

CREATE OR REPLACE FUNCTION ledger_set_daily_limit(account bigint, new_limit bigint) RETURNS account_controls
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    c account_controls;
    cur bigint;
    owner text;
    cur_name text;
    kind text;
BEGIN
    SELECT owner_client, currency INTO owner, cur_name FROM accounts WHERE id = account;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'account % not found', account USING ERRCODE = 'no_data_found';
    END IF;
    IF new_limit IS NOT NULL AND new_limit <= 0 THEN
        RAISE EXCEPTION 'a daily limit must be more than zero' USING ERRCODE = 'check_violation',
            CONSTRAINT = 'account_controls_daily_limit_check';
    END IF;
    INSERT INTO account_controls (account_id) VALUES (account) ON CONFLICT DO NOTHING;
    SELECT * INTO c FROM account_controls WHERE account_id = account FOR UPDATE;
    -- A raise whose wait is over becomes the limit first.
    cur := ledger_effective_limit(c);
    IF c.pending_from IS NOT NULL AND c.pending_from <= now() THEN
        c.daily_limit := cur;
    END IF;
    IF new_limit IS NOT DISTINCT FROM cur THEN
        kind := NULL;  -- same as now: just drop any raise that was waiting
        UPDATE account_controls SET daily_limit = cur, pending_limit = NULL, pending_from = NULL, updated_at = now()
        WHERE account_id = account RETURNING * INTO c;
    ELSIF new_limit IS NOT NULL AND (cur IS NULL OR new_limit < cur) THEN
        kind := 'controls.limit_lowered';
        UPDATE account_controls SET daily_limit = new_limit, pending_limit = NULL, pending_from = NULL, updated_at = now()
        WHERE account_id = account RETURNING * INTO c;
    ELSE
        kind := 'controls.limit_raise_pending';
        UPDATE account_controls SET daily_limit = cur, pending_limit = new_limit,
               pending_from = now() + interval '24 hours', updated_at = now()
        WHERE account_id = account RETURNING * INTO c;
    END IF;
    IF owner IS NOT NULL AND kind IS NOT NULL THEN
        INSERT INTO notifications (client_id, kind, account_id, currency, data)
        VALUES (owner, kind, account, cur_name,
                jsonb_build_object('limit', new_limit, 'from', c.pending_from));
    END IF;
    RETURN c;
END $$;


-- ------------------------------------------------------ two-person approval
-- An owner can require a second person for any payment of THRESHOLD or more
-- from an account. Such a payment is first a request; it is paid only when a
-- different client approves it, and the approval and the payment are one
-- transaction. At COMMIT, any debit of THRESHOLD or more must belong to the
-- transaction of an approved request for exactly that account and amount,
-- approved by someone other than the maker. Holds of THRESHOLD or more are
-- refused outright. Exempt, as for the other controls: reversals, hold
-- captures, dispute steps.
--
-- Like the daily limit, lowering the threshold (stricter) is instant and
-- raising or removing it waits 24 hours.
ALTER TABLE account_controls ADD COLUMN IF NOT EXISTS approval_threshold bigint CHECK (approval_threshold > 0);
ALTER TABLE account_controls ADD COLUMN IF NOT EXISTS pending_threshold bigint CHECK (pending_threshold > 0);
ALTER TABLE account_controls ADD COLUMN IF NOT EXISTS threshold_from timestamptz;

CREATE OR REPLACE FUNCTION ledger_effective_threshold(c account_controls) RETURNS bigint LANGUAGE sql STABLE AS $$
    SELECT CASE WHEN c.threshold_from IS NOT NULL AND c.threshold_from <= now() THEN c.pending_threshold
                ELSE c.approval_threshold END
$$;

CREATE TABLE IF NOT EXISTS payment_requests (
    id              bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    client_id       text        NOT NULL REFERENCES api_clients (id),   -- the maker
    idempotency_key text        NOT NULL CHECK (length(idempotency_key) BETWEEN 1 AND 255),
    request_hash    text        NOT NULL,
    from_account    bigint      NOT NULL,
    to_account      bigint      NOT NULL,
    currency        char(3)     NOT NULL,
    amount          bigint      NOT NULL CHECK (amount > 0),
    memo            text        CHECK (length(memo) <= 500),
    status          text        NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'approved', 'rejected', 'cancelled')),
    decided_by      text        REFERENCES api_clients (id),
    transaction_id  bigint      UNIQUE REFERENCES transactions (id),     -- paid at most once
    created_at      timestamptz NOT NULL DEFAULT now(),
    expires_at      timestamptz NOT NULL DEFAULT now() + interval '7 days',
    decided_at      timestamptz,
    UNIQUE (client_id, idempotency_key),
    FOREIGN KEY (from_account, currency) REFERENCES accounts (id, currency),
    FOREIGN KEY (to_account, currency)   REFERENCES accounts (id, currency),
    CHECK (from_account <> to_account),
    CHECK ((status = 'pending') = (decided_at IS NULL AND decided_by IS NULL)),
    CHECK ((status = 'approved') = (transaction_id IS NOT NULL)),
    -- The maker may cancel their own request; nobody approves their own.
    CONSTRAINT approver_is_not_maker CHECK (status <> 'approved' OR decided_by <> client_id),
    CHECK (status <> 'rejected' OR decided_by <> client_id),
    CHECK (status <> 'cancelled' OR decided_by = client_id)
);
CREATE INDEX IF NOT EXISTS payment_requests_pending_idx ON payment_requests (from_account) WHERE status = 'pending';

-- A request is decided once, while it is live, and never changes after.
CREATE OR REPLACE FUNCTION ledger_request_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF OLD.status <> 'pending' THEN
        RAISE EXCEPTION 'payment request % is already %', OLD.id, OLD.status
            USING ERRCODE = 'restrict_violation', CONSTRAINT = 'request_decided_once';
    END IF;
    IF (NEW.client_id, NEW.idempotency_key, NEW.request_hash, NEW.from_account, NEW.to_account, NEW.currency,
        NEW.amount, NEW.memo, NEW.created_at, NEW.expires_at)
       IS DISTINCT FROM
       (OLD.client_id, OLD.idempotency_key, OLD.request_hash, OLD.from_account, OLD.to_account, OLD.currency,
        OLD.amount, OLD.memo, OLD.created_at, OLD.expires_at) THEN
        RAISE EXCEPTION 'a payment request cannot be edited, only decided'
            USING ERRCODE = 'restrict_violation', CONSTRAINT = 'request_decided_once';
    END IF;
    IF NEW.status = 'approved' AND OLD.expires_at <= now() THEN
        RAISE EXCEPTION 'payment request % expired at %', OLD.id, OLD.expires_at
            USING ERRCODE = 'check_violation', CONSTRAINT = 'request_expired';
    END IF;
    IF NEW.status <> 'pending' THEN
        NEW.decided_at := now();
    END IF;
    RETURN NEW;
END $$;

DROP TRIGGER IF EXISTS payment_requests_guard ON payment_requests;
CREATE TRIGGER payment_requests_guard BEFORE UPDATE ON payment_requests
    FOR EACH ROW EXECUTE FUNCTION ledger_request_guard();

CREATE OR REPLACE FUNCTION ledger_check_approval(account bigint, txn bigint) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    c account_controls;
    bar bigint;
    debit bigint;
    cur text;
    e int;
BEGIN
    SELECT * INTO c FROM account_controls WHERE account_id = account;
    bar := ledger_effective_threshold(c);
    IF bar IS NULL THEN
        RETURN;
    END IF;
    debit := coalesce((SELECT -sum(amount) FROM entries WHERE transaction_id = txn AND account_id = account AND amount < 0), 0);
    IF debit < bar OR EXISTS (
        SELECT 1 FROM payment_requests r
        WHERE r.transaction_id = txn AND r.status = 'approved' AND r.from_account = account
          AND r.amount = debit AND r.decided_by <> r.client_id) THEN
        RETURN;
    END IF;
    SELECT a.currency, k.exponent INTO cur, e FROM accounts a JOIN currencies k ON k.code = a.currency WHERE a.id = account;
    RAISE EXCEPTION 'needs approval: payments of % % or more from account % need a second person to approve them',
        cur, round(bar::numeric / 10::numeric ^ e, e), account
        USING ERRCODE = 'check_violation', CONSTRAINT = 'needs_approval';
END $$;

CREATE OR REPLACE FUNCTION ledger_set_approval_threshold(account bigint, new_bar bigint) RETURNS account_controls
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    c account_controls;
    cur bigint;
    owner text;
    cur_name text;
    kind text;
BEGIN
    SELECT owner_client, currency INTO owner, cur_name FROM accounts WHERE id = account;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'account % not found', account USING ERRCODE = 'no_data_found';
    END IF;
    IF new_bar IS NOT NULL AND new_bar <= 0 THEN
        RAISE EXCEPTION 'an approval threshold must be more than zero' USING ERRCODE = 'check_violation',
            CONSTRAINT = 'account_controls_approval_threshold_check';
    END IF;
    INSERT INTO account_controls (account_id) VALUES (account) ON CONFLICT DO NOTHING;
    SELECT * INTO c FROM account_controls WHERE account_id = account FOR UPDATE;
    cur := ledger_effective_threshold(c);
    IF new_bar IS NOT DISTINCT FROM cur THEN
        kind := NULL;
        UPDATE account_controls SET approval_threshold = cur, pending_threshold = NULL, threshold_from = NULL,
               updated_at = now() WHERE account_id = account RETURNING * INTO c;
    ELSIF new_bar IS NOT NULL AND (cur IS NULL OR new_bar < cur) THEN
        kind := 'controls.approval_tightened';  -- more payments need a second person: safe, so now
        UPDATE account_controls SET approval_threshold = new_bar, pending_threshold = NULL, threshold_from = NULL,
               updated_at = now() WHERE account_id = account RETURNING * INTO c;
    ELSE
        kind := 'controls.approval_loosen_pending';
        UPDATE account_controls SET approval_threshold = cur, pending_threshold = new_bar,
               threshold_from = now() + interval '24 hours', updated_at = now()
        WHERE account_id = account RETURNING * INTO c;
    END IF;
    IF owner IS NOT NULL AND kind IS NOT NULL THEN
        INSERT INTO notifications (client_id, kind, account_id, currency, data)
        VALUES (owner, kind, account, cur_name, jsonb_build_object('threshold', new_bar, 'from', c.threshold_from));
    END IF;
    RETURN c;
END $$;

-- Tell the people involved: everyone who may approve when a request is made
-- (the owner and grantees of the paying account, not the maker), and the
-- maker when someone else decides it.
CREATE OR REPLACE FUNCTION ledger_notify_request() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    d jsonb := jsonb_build_object('request_id', NEW.id, 'maker', NEW.client_id, 'decided_by', NEW.decided_by,
                                  'to_account', NEW.to_account, 'memo', NEW.memo, 'transaction_id', NEW.transaction_id);
BEGIN
    IF TG_OP = 'INSERT' THEN
        INSERT INTO notifications (client_id, kind, account_id, amount, currency, data)
        SELECT who, 'approval.requested', NEW.from_account, -NEW.amount, NEW.currency, d
        FROM (SELECT owner_client AS who FROM accounts WHERE id = NEW.from_account AND owner_client IS NOT NULL
              UNION SELECT client_id FROM client_grants WHERE account_id = NEW.from_account) people
        WHERE who <> NEW.client_id;
    ELSIF NEW.status IN ('approved', 'rejected') THEN
        INSERT INTO notifications (client_id, kind, account_id, amount, currency, data)
        VALUES (NEW.client_id, 'approval.' || NEW.status, NEW.from_account, -NEW.amount, NEW.currency, d);
    END IF;
    RETURN NULL;
END $$;

DROP TRIGGER IF EXISTS payment_requests_notify ON payment_requests;
CREATE TRIGGER payment_requests_notify AFTER INSERT OR UPDATE ON payment_requests
    FOR EACH ROW EXECUTE FUNCTION ledger_notify_request();


-- The app role. Created without LOGIN; db.migrate sets its password.
DO $$
BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'ledger_app') THEN
        CREATE ROLE ledger_app NOLOGIN;
    END IF;
END $$;

REVOKE CREATE ON SCHEMA public FROM PUBLIC;
GRANT USAGE ON SCHEMA public TO ledger_app;

REVOKE ALL ON accounts, transactions, entries, ledger_drift FROM PUBLIC, ledger_app;
GRANT SELECT ON accounts, transactions, entries, ledger_drift TO ledger_app;
-- Column-level INSERT grants: the app cannot set a balance, cannot backdate
-- created_at, and cannot create an account with allow_negative (a mint).
-- Those are created by the owner.
GRANT INSERT (name, currency, owner_client) ON accounts TO ledger_app;

-- Clients: the service reads them to authenticate and authorise. Only the
-- owner creates a client, rotates a key, revokes one or grants an account.
REVOKE ALL ON api_clients, client_grants FROM PUBLIC, ledger_app;
GRANT SELECT ON api_clients, client_grants TO ledger_app;
GRANT INSERT (client_id, idempotency_key, request_hash, currency, memo, external_ref, reverses_id)
    ON transactions TO ledger_app;
GRANT INSERT (transaction_id, account_id, currency, amount) ON entries TO ledger_app;

-- Holds: the app opens them, and resolves them by changing only the
-- resolution columns. The guard trigger decides which changes are legal.
REVOKE ALL ON holds, ledger_held_drift FROM PUBLIC, ledger_app;
GRANT SELECT ON holds, ledger_held_drift TO ledger_app;
GRANT INSERT (client_id, idempotency_key, request_hash, account_id, payee_id, currency, amount, expires_at)
    ON holds TO ledger_app;
GRANT UPDATE (status, captured_amount, capture_transaction_id, resolved_at) ON holds TO ledger_app;

-- Outbox: no INSERT for the app at all, so it cannot forge an event; only the
-- triggers above write one. The relay connects as the app role and may change
-- delivery state, which the guard trigger keeps moving forward.
REVOKE ALL ON outbox, ledger_missing_events FROM PUBLIC, ledger_app;
GRANT SELECT ON outbox, ledger_missing_events TO ledger_app;
GRANT UPDATE (attempts, next_attempt_at, delivered_at, dead_at, last_error) ON outbox TO ledger_app;

-- Notifications: read your own, mark them read, add schedule ones. The trigger
-- writes the rest.
REVOKE ALL ON notifications FROM PUBLIC, ledger_app;
GRANT SELECT ON notifications TO ledger_app;
GRANT INSERT (client_id, kind, account_id, amount, currency, data) ON notifications TO ledger_app;
GRANT UPDATE (read_at) ON notifications TO ledger_app;

-- Payees are the client's address book. Schedules are made by the app and
-- then only move forward (next run, counts, status); the guard holds the rest.
REVOKE ALL ON payees, schedules FROM PUBLIC, ledger_app;
GRANT SELECT, DELETE ON payees TO ledger_app;
GRANT INSERT (client_id, name, account_id) ON payees TO ledger_app;
GRANT SELECT ON schedules TO ledger_app;
GRANT INSERT (client_id, from_account, to_account, currency, amount, memo, every, anchor_day, next_run, end_date)
    ON schedules TO ledger_app;
GRANT UPDATE (status, next_run, runs, failures, last_run_on, last_result) ON schedules TO ledger_app;

-- Disputes: the app opens and resolves them through the resolution columns;
-- the guard and the money check decide what is legal. Suspense accounts are
-- the owner's.
REVOKE ALL ON disputes, dispute_suspense, ledger_dispute_drift FROM PUBLIC, ledger_app;
GRANT SELECT ON disputes, dispute_suspense, ledger_dispute_drift TO ledger_app;
GRANT INSERT (client_id, idempotency_key, request_hash, transaction_id, payer_account, merchant_account, currency,
              amount, reason, open_transaction_id) ON disputes TO ledger_app;
GRANT UPDATE (status, close_transaction_id, resolved_at) ON disputes TO ledger_app;

-- FX: the app asks for quotes (naming only the pair and the amount) and
-- records trades; rates and positions are the owner's.
REVOKE ALL ON currencies, fx_rates, fx_positions, fx_quotes, fx_trades FROM PUBLIC, ledger_app;
GRANT SELECT ON currencies, fx_rates, fx_positions, fx_quotes, fx_trades TO ledger_app;
GRANT INSERT (client_id, from_currency, to_currency, sell_amount) ON fx_quotes TO ledger_app;
GRANT INSERT (client_id, idempotency_key, request_hash, quote_id, from_account, to_account,
              sell_transaction_id, buy_transaction_id) ON fx_trades TO ledger_app;

-- Controls: the app reads them and changes them only through the two
-- functions, so a limit raise always waits its 24 hours.
REVOKE ALL ON account_controls FROM PUBLIC, ledger_app;
GRANT SELECT ON account_controls TO ledger_app;
REVOKE ALL ON FUNCTION ledger_set_frozen(bigint, boolean), ledger_set_daily_limit(bigint, bigint) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ledger_set_frozen(bigint, boolean), ledger_set_daily_limit(bigint, bigint) TO ledger_app;

-- Payment requests: the app files them (pending, with the default expiry)
-- and decides them through three columns; the guard and the CHECKs decide
-- what is legal, and the COMMIT check decides what may be paid.
REVOKE ALL ON payment_requests FROM PUBLIC, ledger_app;
GRANT SELECT ON payment_requests TO ledger_app;
GRANT INSERT (client_id, idempotency_key, request_hash, from_account, to_account, currency, amount, memo)
    ON payment_requests TO ledger_app;
GRANT UPDATE (status, decided_by, transaction_id) ON payment_requests TO ledger_app;
REVOKE ALL ON FUNCTION ledger_set_approval_threshold(bigint, bigint), ledger_notify_request() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ledger_set_approval_threshold(bigint, bigint) TO ledger_app;

-- Periods: the app reads snapshots and may close a past period through the
-- function, which is the only writer. It cannot write a snapshot itself.
REVOKE ALL ON ledger_closes, balance_snapshots, ledger_snapshot_drift FROM PUBLIC, ledger_app;
GRANT SELECT ON ledger_closes, balance_snapshots, ledger_snapshot_drift TO ledger_app;

REVOKE ALL ON FUNCTION ledger_apply_entry(), ledger_hold_apply(), ledger_lock_accounts(bigint[]),
    ledger_emit_transaction(), ledger_emit_hold(), ledger_emit_dispute(), ledger_notify(), ledger_close_period(timestamptz) FROM PUBLIC;
GRANT EXECUTE ON FUNCTION ledger_close_period(timestamptz) TO ledger_app;
GRANT EXECUTE ON FUNCTION ledger_lock_accounts(bigint[]) TO ledger_app;
