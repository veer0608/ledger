# ledger

A double-entry ledger on Postgres: the part of a payments company that decides
whether money moved. Transfers are idempotent, balances stay correct under
concurrent load (including on the one account every payment touches),
history is append-only, a bank reference is credited at most once, money can be held and captured later the way a card authorisation works,
money can move between currencies at a rate the database sets, a settled
payment can be disputed and refunded at most once,
every change is published as a signed webhook event that cannot be lost or
invented, the books close daily into snapshots that answer "what was the
balance then", and a reconciliation job checks the ledger against a bank
statement.

The rules that keep money correct live in the database, not only in Python.
They are claimed against **the role the service connects as** (`ledger_app`):
a bug in the service, or someone holding its credentials, cannot create money
or rewrite history. The schema owner is trusted, as a DBA always is; an owner
can disable any trigger.

## What it guarantees, and the test that proves each one

| Guarantee | How | Test |
|---|---|---|
| Every transaction sums to zero | deferred constraint trigger, checked at COMMIT | `test_db_guards::test_unbalanced_transaction_fails_at_commit` |
| A balance never drifts from its entries | balance is written only by a `SECURITY DEFINER` trigger on `entries`; the app role has no `UPDATE` on accounts | `test_app_role_is_refused[write a balance]` |
| No overdraft under a race | row locks (`SELECT ... FOR NO KEY UPDATE`) plus a `CHECK (balance >= 0)` backstop | `test_concurrency::test_overdraft_race_cannot_go_negative` |
| A retried request never pays twice | idempotency key claimed with `INSERT ... ON CONFLICT` in the same transaction | `test_same_key_storm_moves_money_once` |
| Keys never collide between clients | `UNIQUE (client_id, idempotency_key)` | `test_identical_requests_from_two_clients_both_run` |
| A bank reference (UTR) is credited at most once | trigger + advisory lock per reference; allowed again only after the first posting is reversed | `test_same_utr_race_across_unrelated_accounts` |
| Opposite transfers do not deadlock | accounts locked in ascending id order | `test_opposing_transfers_do_not_deadlock` |
| A transaction is reversed at most once | `UNIQUE (reverses_id)` | `test_double_reversal_race` |
| History cannot be edited or wiped | no `UPDATE`/`DELETE`/`TRUNCATE` grant; row triggers also stop the owner's edits | `test_app_role_is_refused[truncate history]` |
| The app cannot make a mint | column-level `INSERT` grant excludes `allow_negative` | `test_app_role_is_refused[open a mint]` |
| Entries are written with their transaction, never added to it later | composite foreign key on `(transaction_id, currency, created_at)` | `test_cannot_append_entries_to_an_old_transaction` |
| A client spends only from accounts it owns or was granted | the API authenticates a key (only its SHA-256 is stored) and checks ownership before any debit, hold or read | `test_auth::test_a_shop_cannot_spend_from_anothers_account` |
| Another client's ids cannot be probed | an account, transaction or hold the caller may not see answers exactly like a missing one: 404 `not_found` | `test_another_shops_account_answers_404_like_a_missing_one` |
| A cross-currency trade moves exactly what its quote says, once | the database prices the quote from the latest rate; a deferred trigger checks both transactions against it; `UNIQUE (quote_id)` | `test_fx::test_racing_trades_spend_a_quote_once` |
| A disputed payment is refunded at most once | a dispute resolves once (guard trigger); a disputed payment cannot be reversed and a reversed one cannot be disputed, checked by the app and by triggers on both tables | `test_disputes::test_disputes_and_reversals_racing_never_both_win` |
| No currency mixing | composite foreign keys tie each entry's currency to its account and transaction | `test_entry_currency_must_match_account` |
| Money on hold cannot be spent | the balance floor is `balance - held >= 0`; `held` is derived from pending holds by trigger | `test_holds::test_holds_and_transfers_race_for_the_same_money` |
| A hold resolves exactly once | guard trigger allows only pending to captured, voided or expired | `test_capture_versus_void_race` |
| A capture pays exactly what it says to the hold's payee | deferred trigger checks the capture transaction's entries at COMMIT | `test_capture_without_paying_the_payee_is_refused` |
| An expired hold cannot be captured | the guard trigger compares `expires_at` to the database clock | `test_expired_hold_cannot_be_captured_and_is_released_by_the_job` |
| A busy merchant's receive buffer pays only that merchant | deferred trigger at COMMIT: a debit from a buffer must be exactly a sweep into its merchant; only the owner creates buffers | `test_buffers::test_the_database_refuses_a_buffer_debit_the_app_did_not_check` |
| A closed period's snapshot includes every posting stamped inside it | postings hold a shared lock to COMMIT; a close takes it exclusively and waits; a posting that started before the close and arrives after is refused | `test_periods::test_a_close_waits_for_a_posting_already_in_flight` |
| Snapshots and closes cannot be forged, edited or undone | written only by a `SECURITY DEFINER` function; append-only triggers, even for the owner | `test_app_role_cannot_forge_or_undo_a_close` |
| Every committed posting and hold change has exactly one event, and a rolled-back one has none | a trigger writes the event in the same database transaction; `UNIQUE (event_type, subject_id)` | `test_outbox::test_a_rolled_back_transfer_writes_no_event` |
| The app cannot forge, rewrite or delete an event | no `INSERT` grant on the outbox; a guard trigger freezes content, even for the owner | `test_app_role_cannot_tamper_with_events` |
| Relays running together do not send an event twice at once | claim with `FOR UPDATE SKIP LOCKED`, then a lease | `test_relays_running_together_deliver_each_event_once` |

Amounts are `bigint` paise everywhere. There is no float in the schema, the
code, or the API (the API rejects `1.5`, `1.0`, `"100"` and `true`).

## Flaws found in the first version, and what fixed them

The first version passed all 72 of its tests and still had these. Each was
found by attacking it, then fixed, then the attack was rerun:

| Flaw | Attack that worked | Fix |
|---|---|---|
| The "database guarantees" were bypassable: the app connected as a superuser that owned the tables | `UPDATE accounts SET allow_negative = true` then overdraw; `ALTER TABLE ... DISABLE TRIGGER`; `TRUNCATE entries`; `SET session_replication_role = replica` | separate owner and `ledger_app` roles; the app gets `SELECT`, column-level `INSERT` and two `SECURITY DEFINER` functions, nothing else |
| One UTR could be credited twice | webhook redelivered under a fresh idempotency key: alice credited 500 twice | one live posting per `external_ref`, enforced in the database |
| Reconciliation could report "all clean" while hiding a missing deposit | the period was inferred from the first and last bank lines, so a ledger entry dated before the first one was silently dropped, exit code 0 | `--from` / `--to` are required; a statement line outside the period is an error |
| Idempotency keys were global | two shops both sending `checkout-1`: the second shop's identical payment got a "success" replay and never ran | keys are scoped per client (now the authenticated client, not a header) |
| A NUL byte in `memo` was a 500 | `"memo": "a\u0000b"` | control characters rejected with a 400 |
| Balance overflow was a 500 | about 9,300 maximum-size deposits into one account | mapped to a 400 |
| Money could move inside an old transaction (found later, while designing period close) | as the app role, append a -700 and a +700 entry to a transaction committed earlier: the sum stays zero, so the balance check passed, and 700 moved with no new posting, no idempotency key and no event, while the audit still said ok | an entry must carry its transaction's `created_at` through a composite foreign key; `now()` is fixed for a database transaction and the app cannot set `created_at`, so only the transaction that wrote the row can add entries to it. On a database where it already happened, the upgrade fails and names the entry |

## The race tests can fail

A concurrency test that passes proves little unless it fails when the
protection is removed. Each one was checked by breaking the code on purpose:

| Change | Result |
|---|---|
| Lock accounts in sender-then-receiver order instead of id order | 49 of 50 opposing transfers die with `DeadlockDetected` |
| Remove the row lock | the opposing-transfer and stress tests fail with `DeadlockDetected` (the balance trigger's row updates now take locks in leg order) |
| Remove `ON CONFLICT` from the key claim | 20 of 30 identical retries crash with `UniqueViolation` |
| Remove the advisory lock from the reference rule | 13 to 16 of 20 racers credit the same UTR (three runs) |
| Remove the replay check on a duplicate reference | 19 of 20 identical retries are refused instead of replayed |
| Run the guard tests as the owner instead of `ledger_app` | 16 of 24 fail: the role is doing the work |
| Remove the application's funds check | **all tests still pass**: the database `CHECK` stops the overdraft by itself |
| `void` locks the hold before the account | 8 to 19 of 20 racing captures and voids die with `DeadlockDetected` (three runs) |
| `capture` debits before releasing the hold | a hold on the whole balance can no longer be captured |
| Remove the deferred capture-matches check | a hold can be marked captured against an unrelated transaction |
| `authorize` skips the replay check after taking the lock | 18 of 20 identical retries are refused for lack of the money the first one reserved |
| `capture` skips its own expiry check | still refused: the database guard raises instead, with a less friendly error |
| `authorize` skips its funds check | **all tests still pass**: the balance floor refuses the hold |
| `sweep` reads the buffer's balance before taking its lock | 19 of 20 concurrent sweeps of one buffer crash; the buffer's floor stops the money moving twice (three runs) |
| Postings skip the shared period lock | a close does not wait for a posting in flight; the race test's audit finds a snapshot that missed money (3 runs of 3) |
| Remove the refusal of a posting that started before the close | it lands inside the closed period and the snapshot no longer matches its entries |
| Lock accounts `FOR UPDATE` instead of `FOR NO KEY UPDATE` | postings racing a close deadlock, 5 runs of 5: see below |
| The API skips the ownership check on a transfer's source | a shop spends another shop's money, and mints itself a million from the settlement account |
| The API lets any client reverse, capture or void | another client undoes a payment or captures a hold it did not open |
| `fx.trade` skips its own "quote already used" check | **all tests still pass**: the trade's transaction keys are derived from the quote, so a second spend collides on them, and `UNIQUE (quote_id)` is behind that |
| ...and the derived keys and `UNIQUE (quote_id)` go too | 11 racing trades spend one quote more than once |
| Remove the deferred check that a trade matches its quote | raw SQL records a $10 quote against a trade that pays Rs 900 |
| Dispute and reversal skip their cross-checks, in the app and the database | a payment is both disputed and reversed: refunded twice |
| ...only the app's cross-checks | money stays safe, the triggers refuse; one test fails because the refusal now arrives as `insufficient_funds` |
| Remove the deferred check that a dispute moves its amount | raw SQL opens a dispute of 600 that moves 100 |
| Drop the `created_at` foreign key on entries | a balanced pair appended to an old transaction moves 700 |
| Remove the database's sweep-only rule for buffers | two raw-SQL tests pay a stranger out of a buffer |
| Remove the application's check that a buffer cannot pay | **all money tests still pass**: the database refuses; only the API's error code changes, to `insufficient_funds` |
| The relay claims events without `FOR UPDATE SKIP LOCKED` | 8 relays send 151 events 211 times; fails 5 runs of 5 |
| The relay's failure write is not fenced on `attempts` | a relay whose lease ran out pushes back the retry clock of the relay that took over |
| The event trigger fires at once instead of at COMMIT | events carry no entries, because they are inserted after the transaction row |

One of these needed a second test. The first duplicate-UTR race sent all 20
deposits between the same two accounts. The account row locks serialised them
before the reference rule was ever reached, so removing the advisory lock
changed nothing. `test_same_utr_race_across_unrelated_accounts` gives each
racer its own accounts, so only the reference lock stands between them.

The last row is the point of putting the rules in the database. The
application check exists for a clear error message. It is not what keeps the
balance non-negative.

The tests run real concurrent sessions: each thread takes its own connection
and all of them are released at once from a barrier.

## Holds

A hold reserves money now and moves it later: a card authorisation, a UPI
mandate, a hotel pre-auth. While it is pending, the account's `held` goes up
and `available` (`balance - held`) goes down, but nothing moves. It ends
exactly once:

| Ending | What happens |
|---|---|
| `captured` | money moves to the payee named when the hold was opened. Capturing less than the hold is a partial capture: the rest is released |
| `voided` | released, nothing moves. Voiding twice is a no-op, so retries are safe |
| `expired` | released by `python -m ledger.jobs expire-holds`, run on a schedule |

A refund after capture is an ordinary reversal of the capture transaction.

Every path takes locks in the same order, accounts then the hold. A `void`
that took them the other way round (the hold first, then the account through
the held-balance trigger) deadlocks against a concurrent capture; the
mutation table above shows the race test catching it. Between a hold
lapsing and the job running, the money stays reserved. That errs the safe way:
reserved a little too long, never released early. A lapsed hold cannot be
captured either way, because the database checks the clock itself.

## Busy accounts: shard groups

Every deposit debits the bank settlement account, so every deposit wants the
same row lock. Postings to it queue one behind another however many workers
there are. A shard group splits that account into several rows
(`bank:hdfc#0` to `bank:hdfc#7`), and each posting picks one:

```powershell
.venv\Scripts\python -m ledger.migrate --system-account bank:hdfc INR --shards 8
```

A posting holds its row locks across several round trips to Postgres, so
the one-account ceiling is set by network latency more than by Postgres.
`python -m ledger.bench --rtt-ms 0,0.01,5` puts a delaying TCP proxy between
the app and the database and reports the round trip it actually measured.
20 threads, 1,000 deposits a round, median of 3 rounds, transfers/s:

| Round trip (measured) | one settlement account | 8 shards | no shared account | shards vs one |
|---|---|---|---|---|
| 0.08 ms (direct) | 553 | 898 | 873 | 1.6x |
| 3.0 ms | 151 | 624 | 646 | 4.1x |
| 7.0 ms | 88 | 632 | 619 | 7.2x |

How to read it:

- **The one-account column is the problem.** Every added millisecond of
  round trip is a millisecond the bank row stays locked, so it falls from
  553 to 88. The shards barely move.
- **At 3 ms and above, the shards and the no-shared-account column both sit
  near 620 to 650.** That is this harness's own limit (one Python process
  and the proxy), not Postgres's, so read those rows as "the shards removed
  the contention", not as a throughput figure.
- **The proxy cannot go below about 3 ms.** Asking for 0.5, 1 or 2 ms all
  measured 2.98 ms, because sleeps round up even with the Windows timer at
  1 ms (at the default 15.6 ms, a requested 1 ms came out as 31). Same-region
  cloud round trips of 0.2 to 1 ms fall between the first two rows and are
  not measured here.
- **Absolute numbers move with machine load.** The day before, a direct run
  of 3,000 deposits a round measured 965, 1,209 and 1,325. Compare columns
  within one row, not across runs.
- **The one-account cells at 3 ms and 7 ms did not reproduce.** A rerun on
  2026-11-27 at 3 ms gave 30 to 35 a second, three rounds, with the outbox's
  triggers switched off too, against 151 the day before; one round of another
  run gave 179. About 31 ms a posting is twice the default Windows timer
  tick of 15.6 ms, so under lock contention the proxy's sleeps probably fall
  back to the coarse timer some of the time. That is not established. Treat
  those two cells as unreliable in either direction. The shard and
  no-shared-account columns held steady across every run (540 to 780).

The details that make it safe:

- **The shard is picked by a hash of (client, key), not at random.** A retry
  must land on the same shard to replay. Picked at random, a retry would go
  to a different shard, its request hash would differ, and it would fail as
  an idempotency conflict.
- **Only accounts that may go negative can be shards** (a `CHECK` enforces
  it). They have no balance floor, so no posting ever needs the group's total.
- **The UTR rule still spans the group**, since it is keyed on the reference,
  not the account. A test sends two deliveries of one UTR to different shards.
- **Reconciliation takes the group name** and reads every shard;
  `GET /groups/{name}` returns the total.

## Busy merchants: receive buffers

A merchant taking thousands of payments is a hot row too, but it cannot be a
shard group: a merchant may not go negative, and checking a floor across
shards needs the group's total under a lock, which is the contention the
shards were meant to remove.

The way out is that **money arriving can never break a floor**. Only money
leaving can. So the merchant keeps its one real account, and payments land in
buffer rows beside it (`merchant:hotel#0` to `#7`), picked by the same hash of
(client, key) as shards, so retries replay. A sweep moves each buffer into the
merchant:

```powershell
.venv\Scripts\python -m ledger.migrate --receive-buffers merchant:hotel 8
.venv\Scripts\python -m ledger.jobs sweep    # from a scheduler, every minute or so
```

Payers send to the group (`"to_group": "merchant:hotel"`). The merchant's
`GET /accounts/{id}` shows `balance`, which it can spend, and `unswept`, which
has arrived but not yet been swept.

What keeps it safe:

- **A buffer pays only its own merchant.** A deferred trigger checks at
  COMMIT that any transaction debiting a buffer is exactly a sweep: that debit
  and an equal credit to its merchant, nothing else. A payout, a hold or a
  reversal out of a buffer is refused, by the app with a clear error and by
  the database if the app is bypassed.
- **Buffers have a floor like any customer account.** A sweep reads the
  buffer's balance under its row lock, so two sweeps of one buffer queue and
  the second finds it empty. A mutation test moves that read before the lock:
  19 of 20 concurrent sweeps then try to move money that is already gone, and
  the floor refuses every one.
- **Only the owner creates buffers**, as with shards and mints.

**Throughput.** `python -m ledger.bench --only merchant`, direct (no latency
proxy), 20 threads, 3,000 payments a round from 400 customers, median of 5
rounds, transfers/s:

| | one merchant account | 8 receive buffers |
|---|---|---|
| first run | 713 | 1,037 |
| second run | 638 | 898 |

About 1.4 times, close to what shards gave the settlement account with no
added latency. Behind the 3 ms latency proxy the buffers held 700 to 1,000 a
second; the one-account figure there is not reported, for the reason in the
last bullet of the shard section.

## Events: the outbox

Other services need to know when money moves: a wallet app to notify the
user, a risk system to score the payment, a warehouse to load it. Publishing
from the application after the database commit is the dual-write problem: a
crash between the two loses the event, and publishing before the commit can
announce a transfer that then rolls back.

Here the event is written **by a trigger, in the same database transaction as
the money**. If the transfer commits, its event exists; if it rolls back, so
does the event. The application cannot skip it, and since the app role has no
`INSERT` on the outbox, it cannot invent one either.

| Event | When |
|---|---|
| `transaction.posted` | a transfer or capture commits; carries its entries |
| `transaction.reversed` | a reversal commits; carries `reverses_id` |
| `hold.authorized`, `hold.captured`, `hold.voided`, `hold.expired` | a hold opens or resolves |

The transaction event fires at COMMIT, from a deferred trigger, because the
transaction row is inserted before its entries; fired at once, it would carry
none. A mutation test pins that.

A relay delivers them:

```powershell
$env:LEDGER_WEBHOOK_SECRET = "a long random string shared with the receiver"
.venv\Scripts\python -m ledger.relay --url https://receiver.example/ledger-events
```

- **At least once.** A relay that crashes after the receiver answered but
  before recording it sends the event again. Every attempt has the same body
  and the same `Ledger-Event-Id`, so the receiver dedupes on that id.
- **Signed.** `Ledger-Signature: t=<unix time>,v1=<hex>` is HMAC-SHA256 over
  `"<t>.<body>"`. The timestamp is inside the signature, so a captured request
  cannot be replayed later. `relay.verify(secret, body, header)` is the
  receiver's side, and it refuses anything older than five minutes.
- **Retried with backoff.** A non-2xx, a refused connection or a timeout is
  retried after 2 s, 4 s, 8 s and so on, with jitter, capped at six hours.
  After 12 attempts (about a day and a half) the event is marked dead, with
  its last error, for a human.
- **Several relays can run.** One `UPDATE` claims a batch with
  `FOR UPDATE SKIP LOCKED` and leases it, so no transaction stays open while
  sending. If a relay dies, its events come due again when the lease ends.
  A relay that finishes after its lease ran out cannot overwrite the retry
  schedule of the relay that took over: its write is fenced on the attempt
  number.
- **Not ordered.** A failing event does not hold back the ones behind it.
  Each payload carries its ids and `created_at`; the statement endpoint is the
  ordered record of an account.

There is no "events after id N" feed for consumers to poll. Ids are assigned
when the row is inserted, but rows become visible when their transaction
commits, and those orders differ: a consumer that saw event 11 and then asked
for "after 11" would skip an event 10 that committed a moment later. The relay
has no such gap, because it asks for "everything not yet delivered".

`GET /health` reports the backlog (pending, dead, age of the oldest pending
event) next to the invariants, and the invariant audit checks that every
transaction and hold state has its event.

**What it costs.** The event is one more insert, made at COMMIT while the
posting's row locks are still held. `ledger.bench` direct, 20 threads, 3,000
transfers a round, median of 5 rounds, transfers/s:

| | one settlement account | 8 shards | no shared account |
|---|---|---|---|
| without events (two runs) | 1,007 and 994 | 1,408 and 1,305 | 1,422 and 1,330 |
| with events | 895 | 1,313 | 1,342 |

On the one busy account it costs about 10%, because every posting now holds
the bank row a little longer. Where no row is shared, the difference is
inside the run-to-run noise. The first run with events was disturbed (its
one-account rounds ranged from 285 to 906) and was run again; the table shows
the rerun.

## Disputes

```powershell
.venv\Scripts\python -m ledger.migrate --dispute-suspense INR    # owner; opens disputes:INR
```

A dispute (a chargeback) challenges a payment after it settled. An admin
client opens it with `POST /disputes {"transaction_id", "amount"?, "reason"?}`
and an `Idempotency-Key`, and the disputed amount moves from the merchant into
`disputes:INR`, where it waits. `POST /disputes/{id}/resolve` with
`{"outcome": "won"}` returns it to the merchant; `"lost"` pays it to the payer.

- **It resolves once.** A guard trigger allows only open to won or lost, even
  for the owner. Resolving it again the same way is a no-op, so retries are
  safe; 16 racing resolutions move the money once.
- **A payment is refunded at most once.** A disputed payment cannot be
  reversed, and a reversed one cannot be disputed. Both postings lock the
  merchant's account first, so they queue, and each side checks the other in
  the app and in a trigger. The race test gives each merchant other money, so
  the funds check cannot be what stops the second refund.
- **The money matches the dispute.** At COMMIT a trigger checks that opening
  moved exactly the amount from the merchant into suspense, and that the
  outcome moved it to the right party. The audit checks that each suspense
  account holds exactly its open disputes.
- **Events:** `dispute.opened`, `dispute.won`, `dispute.lost`. The merchant
  and payer can read their dispute; anyone else gets a 404.

## Between currencies

```powershell
.venv\Scripts\python -m ledger.migrate --fx-rate USD INR 83.25    # owner; opens fx:USD and fx:INR
```

A payment from a USD wallet to an INR wallet is a quote, then a trade:

1. `POST /fx/quotes {"from_currency": "USD", "to_currency": "INR", "sell_amount": 1000}`.
   The app names only the pair and the amount. A trigger fills in the latest
   rate, the amount bought (83,250 paise for $10.00 at 83.25) and an expiry 60
   seconds out; the app role cannot write those columns.
2. `POST /fx/trades {"quote_id", "from_account", "to_account"}` with an
   `Idempotency-Key`. Two transactions commit together: $10.00 from the wallet
   into `fx:USD`, and Rs 832.50 out of `fx:INR` to the payee.

Each transaction balances in its own currency, so the ledger still sums to
zero per currency, and the position accounts show what the ledger is long or
short in each. Amounts convert between minor units with each currency's
exponent (2 for INR and USD, 0 for JPY, 3 for KWD), rounding half away from
zero: $3.33 at 151.4 is 504 yen.

- **A quote is spent once.** A retry with the same key replays the trade;
  any other trade of that quote is a 409 `quote_used`. Three layers stop a
  second spend, and the mutation table shows each one alone is enough.
- **A quote is priced once.** A rate set after the quote does not change it.
- **The trade must match the quote.** At COMMIT a trigger checks that the two
  transactions move exactly the quoted amounts, through the position
  accounts, for the client that asked, before the quote expired.

## Closing the books

```powershell
.venv\Scripts\python -m ledger.jobs close     # daily, after midnight: through the end of yesterday, IST
```

A close records, for every account that moved since the last one, its
balance at the cutoff. After that:

- `GET /accounts/{id}/balance?at=...` is the latest snapshot at or before that
  moment plus the entries after it, not a scan of the account's history.
  `final` says whether the books are closed through that moment.
- `GET /trial-balance?at=...` lists every non-zero balance at a moment and the
  total per currency, which is zero or the response says `balanced: false`.
- The invariant audit recomputes every snapshot from the entries.

**The part that is easy to get wrong.** A posting's entries are stamped with
the time its database transaction *started*, but other sessions only see them
once it *commits*. A posting that started at 23:59:59.9 and commits at
00:00:00.3 is stamped inside yesterday. A close that ran at 00:00:00.1 could
not see it, and the snapshot would be short by exactly that amount, forever,
with nothing failing. This is the same gap that rules out an "events after id
N" feed, from the other side.

So every posting takes a shared advisory lock when it inserts its
transaction row and holds it to COMMIT, and a close takes that lock
exclusively. The close waits for every posting in flight, and new postings
wait for the close. A posting that started before the cutoff but reached its
insert after the close is refused with `period_closed` (409), and its client
retries with the same key, which now runs in a new transaction stamped after
the cutoff. The lock is shared, so postings never wait on each other for it,
only on a close.

**A deadlock the race test found.** With row locks taken `FOR UPDATE`, a
posting holding an account's row waited on the close's lock, while the close,
writing that account's snapshot, waited on the row: the snapshot's foreign key
takes a `KEY SHARE` lock on the account, and `FOR UPDATE` blocks it. Postings
never change an account's key, so they now lock `FOR NO KEY UPDATE`, which
still makes postings to one account queue and does not block foreign-key
checks. Put back, `FOR UPDATE` deadlocks the race test 5 runs of 5.

**The statement endpoint no longer rescans history.** It reads the newest
`limit` entries and works back from the current balance, in one `REPEATABLE
READ` snapshot so a posting committing in between cannot skew it.

**What the lock costs: nothing measurable.** `ledger.bench` direct, 20
threads, 3,000 transfers a round, median of 5 rounds, run back to back with
the lock off, on, off, on, transfers/s:

| period lock | one settlement account | 8 shards | no shared account | one merchant | 8 buffers |
|---|---|---|---|---|---|
| off | 670, 703 | 1,043, 1,040 | 1,017, 1,018 | 697, 692 | 1,014, 977 |
| on | 670, 679 | 1,008, 1,022 | 1,026, 1,008 | 684, 692 | 1,009, 1,008 |

Every column is inside run-to-run noise. Every figure here is lower than the
morning's runs in the outbox table, lock on or off: the machine was slower
in the afternoon, which is why each comparison in this README is made back
to back, never across sessions.

## Reconciliation

```powershell
.venv\Scripts\python -m ledger.recon statement.csv --account bank:hdfc --from 2026-11-01 --to 2026-11-30
```

It matches a bank statement against the ledger's settlement account in two passes:

1. **By reference** (UTR, RRN): same reference and amount is `matched`; same
   reference, different amount is `amount_mismatch`.
2. **By amount within a date window** (default 2 days), closest date first,
   one to one. Only when at least one side has no reference, so two payments
   with different UTRs are never paired because their amounts agree.

What is left is `bank_only` (the money moved and the ledger never heard, such
as a dropped webhook) or `ledger_only` (recorded, not yet at the bank). Every
ledger entry dated inside the period is reported. The command writes
`recon_report.csv` and exits non-zero unless everything matched, so it can
gate a nightly job.

## Run it

Needs Python 3.11+. With no `DATABASE_URL` set, it starts a bundled Postgres 16
from the `pgserver` package under `.pgdata/`, so nothing has to be installed.

```powershell
python -m venv .venv
.venv\Scripts\pip install -r requirements-dev.txt
.venv\Scripts\python -m pytest
.venv\Scripts\python -m ledger.demo
```

The demo runs a day of a small wallet business (deposits, a payment between
users, a fee and its reversal, withdrawals, a retried deposit that replays, a
redelivered webhook that is refused, a hotel pre-auth captured for less, a
cancelled ride, a ride still on hold), delivers the day's events to a local
receiver that is down for its first request, and reconciles the ledger
against a statement with problems planted in it:

```
app role refused a mint: only the database owner can create an account that may go negative
redelivered webhook refused: external_ref UTR001 is already posted as transaction 1
hold refused (amounts in paise): account 3 has 120500 available and cannot hold 130000
balances (held is reserved by open holds; available = balance - held)
                    balance     held  available
  bank:hdfc        -6150.00     0.00   -6150.00
  wallet:asha       3050.00     0.00    3050.00
  wallet:ravi       1300.00    95.00    1205.00
  revenue:fees         0.00     0.00       0.00
  merchant:hotel    1800.00     0.00    1800.00
  merchant:rides       0.00     0.00       0.00
invariants ok: True

events: 15 delivered, signatures checked; the receiver's one outage (HTTP 503) was retried
  hold.authorized        3
  hold.captured          1
  hold.voided            1
  transaction.posted     9
  transaction.reversed   1

reconciliation of bank:hdfc
  matched            3
  matched_by_amount  1
  amount_mismatch    1
  bank_only          1
  ledger_only        1
  ! amount_mismatch: statement line 5, 745.00, UTR004 (bank 745.00 vs ledger 750.00, difference -5.00)
  ! bank_only: statement line 7, 1000.00, UTR006
  ! ledger_only: ledger txn 8, -400.00, UTR005
```

`bank:hdfc` is negative because it is the outside world's side of the bank
account: money that came in through the bank is a transfer out of it. Its
balance is minus what the bank should be holding for everyone else: 6,150.00,
the sum of every other account's balance.

### Deploying

Two roles, two URLs:

```powershell
$env:DATABASE_URL = "postgresql://owner@db-host/ledger"
.venv\Scripts\python -m ledger.migrate --system-account bank:hdfc INR
```

That applies the schema as the owner, gives `ledger_app` a login (password
from `LEDGER_APP_PASSWORD`), and creates the settlement account, which only
the owner can do. The service then runs with `APP_DATABASE_URL` pointing at
`ledger_app` and never sees the owner's credentials. Locally, with neither
set, all of this happens automatically against the bundled Postgres.

API clients are the owner's too. Each gets a key, printed once; only its
SHA-256 is stored (the key is 32 random bytes, so there is nothing to
brute-force and a slow password hash would only add latency):

```powershell
.venv\Scripts\python -m ledger.migrate --client wallet-app
.venv\Scripts\python -m ledger.migrate --client webhooks --grant webhooks bank:hdfc
.venv\Scripts\python -m ledger.migrate --client ops --admin
.venv\Scripts\python -m ledger.migrate --rotate wallet-app    # new key; the old one stops at once
.venv\Scripts\python -m ledger.migrate --revoke wallet-app
```

What a client may do:

- **Its own accounts** (opened through the API with its key), and accounts
  it is granted, it may spend from, hold money on and read. Any other
  account it may only pay into.
- **A transaction it posted** it may reverse; **a hold it opened** it may
  capture or void. A transaction is visible to its poster and to the owners
  of the accounts it moved.
- **Anything else answers 404**, exactly as a missing id does, so a client
  cannot learn which ids exist.
- **Admin clients** also get the ledger-wide views: `/audit`, `/groups/...`,
  `/trial-balance`.

The core functions do not check ownership. Jobs, migrations and the demo
are trusted callers; the API is where an outside request becomes one of them.

### The public demo

`LEDGER_DEMO=1` turns a deployment into a sandbox anyone can try:

- **Two people, made-up money.** Asha and Ravi each have an account and
  share "Home (joint)", which needs a second person for ₹5,000 or more. A
  few payments, a payee and a recurring payment are seeded so nothing starts
  empty.
- **One-click sign-in.** `GET /demo` hands out both people's keys and the
  sign-in page shows a button for each. They are ordinary clients, not
  admins, and the bank account that funds everyone belongs to the owner, so
  a visitor gets what any customer would get and cannot mint money.
- **A daily reset.** Every 15 minutes the service checks the data's age;
  after 24 hours it wipes and seeds again with new keys. A restart keeps the
  data but issues new keys, since a key is stored only as its hash.
- **The timers run in-process**: due recurring payments, expired holds,
  buffer sweeps.
- **A per-address limit** of 30 writes and 240 reads a minute (429 after).

`render.yaml` deploys it on Render's free plan with a free
[Neon](https://neon.com) Postgres (Render deletes its own free databases
after 30 days). Paste Neon's direct connection string as `DATABASE_URL`;
Render generates `LEDGER_APP_PASSWORD`. Neon's owner is not a superuser;
against such an owner the schema migrates and every test passes except five
that need a superuser setting to stage a corrupted ledger for the audit to
catch. The free web
service sleeps when idle, so the first visit after a quiet spell takes a
minute.

### The web page

`.venv\Scripts\uvicorn ledger.api:app`, then open `http://127.0.0.1:8000/` and
sign in with an API key. One self-contained page, served by the API itself:
no build step, no framework, nothing loaded from another site. It does what a
person using a bank account expects:

- **Accounts** with balances and what is available, per-currency totals, and
  a tag on anything on hold.
- **A statement** for each account, with search, a money in / money out
  filter, a running balance, and **CSV download** of what is shown (a
  description starting with `=`, `+`, `-` or `@` is quoted, so a spreadsheet
  cannot run it as a formula).
- **Send money** in three steps: choose (nobody is pre-selected as the
  payee), **review** with the amount and what will be left, then confirm, and
  a receipt. Each payment carries one idempotency key, so pressing Confirm
  twice, or retrying after a dropped connection, cannot pay twice.
- **Receipts** for every line: print them, **refund** a payment you made, and,
  for admins, **dispute** one and decide the dispute later from the same
  receipt.
- **Convert** between currencies: a quote with a live 60-second countdown,
  then convert or get a new one.
- **Hold money** for someone (a hotel or fuel pre-authorisation), see pending
  holds, then capture all or part of one or release it.
- **Balance on a date**, marked final once the books are closed for that day.
- **Saved payees**: add one by account number, see the name that account is
  registered under before saving (confirmation of payee), and pay it from
  the list. Sending to someone new offers to save them. A payee added in the
  last day, or an account never paid before, gets a warning at the review
  step, because that is when most payment fraud happens.
- **Recurring payments**: the same amount every day, week or month, with the
  next three dates shown before it is set up; pause, resume or cancel it, and
  see what its last run did.
- **Notifications**: a bell with the unread count ("Received ₹12.00 in bob from
  alice: rent", "Hold #3 captured", "Recurring payment to Bob was skipped").
  Tap one to open its receipt; mark one or all read.
- **Controls**: freeze an account, or set a daily limit, from its page. The
  page shows what is left today and when a raised limit starts.
- **Approvals**: on an account with a second-approval rule, a large payment
  becomes a request; someone else approves or rejects it on the Approvals
  screen.

Money never passes through a float on the page: amounts are parsed from and
printed to strings in minor units. The key lives in `sessionStorage`, so it
is gone when the tab closes. Text from the ledger is inserted as text, never
as HTML. A test checks the page loads nothing from elsewhere and never uses
`innerHTML`. It works on a phone: narrow screens fold the date under each
description.

### Recurring payments

```powershell
.venv\Scripts\python -m ledger.jobs pay-schedules    # from a timer, every few minutes
```

A recurring payment (a standing instruction) pays the same amount between the
same accounts every day, week or month. The runner pays each due date of
each schedule exactly once:

- **One transaction.** It takes the schedule's row lock with `SKIP LOCKED`,
  posts the payment under the key `schedule-<id>-<due date>`, and moves the
  next date on, all in one database transaction. Running it twice, or two
  runners at once, pays nothing twice. Mutation-checked: without the row lock,
  8 racing runners report 183 payments for 24 due dates (the keys still stop
  the money moving twice); without the lock and the keys, it does move twice.
- **Months keep their day.** One set for the 31st pays on 28 February (29th
  in a leap year) and on 31 March again.
- **A failed payment is skipped**, as a bank's would be, and recorded; three
  in a row pause the schedule. A success resets the count.
- **Missed and paused dates differ.** If the runner was down for some days,
  each missed date is paid when it next runs. If the client paused the
  schedule, resuming carries on from the next due date and does not pay the
  ones it skipped.
- **It checks access every time.** If the client is revoked or loses the
  account, the schedule pauses instead of paying.
- **What it pays cannot change.** Amount, accounts and frequency are fixed
  when it is made, even for the owner; cancel it and make a new one.

Saved payees are each client's own address book. `GET /payee-check/{id}`
shows the name and currency an account is registered under, so a mistyped
number is caught before money goes to it. That is a deliberate exception to
"another client's account answers 404": it reveals the name and currency of
an account, never its balance or history, as a bank's confirmation of payee
does.

### Notifications

Every account owner gets an alert for each thing that happens to their
money, both sides of it: the sender is told it was sent, the receiver that it
arrived.

- **Written with the money.** A trigger on the event outbox writes each
  owner's notification in the same database transaction as the payment, so a
  rolled-back transfer leaves none and a committed one always has one.
- **One alert per thing that happened.** A hold capture and each dispute step
  also move money; their own hold and dispute alerts describe them, so the
  bare payment alert is not sent as well. Mutation-checked: without that
  rule, the hold and dispute tests see two alerts for one event.
- **Read one by one, not "up to here".** Each notification is marked read on
  its own. A bookmark of the newest id read would swallow a payment that got
  its id first and committed after "mark all read"; a test makes exactly that
  happen and checks it arrives unread.
- **Never faked.** The app role may add only its own kinds (a recurring
  payment skipped or paused) and cannot write a money notification, so it
  cannot tell anyone "you were paid". Mutation-checked.

`GET /notifications` returns each alert as a sentence with the unread count;
`POST /notifications/read` marks some (`{"ids": [...]}`) or all of them read.

### Account controls

The owner of an account can freeze it or cap what leaves it per day, as a
bank app lets you do when a card goes missing.

- **Freeze**: nothing leaves (payments, holds, conversions, recurring
  payments); money can still arrive. Unfreezing is instant.
- **Daily limit**: a cap on what leaves per Indian calendar day. A hold counts
  when it is placed, at what was captured once captured, and not at all once
  released. Refunds do not count.
- **Lowering is instant, raising waits 24 hours.** Someone who has taken
  over an account raises the limit first; the delay gives the owner a day,
  and an alert ("If this was not you, freeze the account"), to stop it.
  Removing the limit counts as a raise. A lower limit cancels a waiting raise.
- **What was already promised still goes through**: capturing a hold placed
  before the freeze, refunding a payment the account received, and a
  chargeback. That money is the payee's or the payer's, not the owner's to
  stop.

How it holds:

- **Checked by the database at COMMIT**, after the payment's own entries
  exist, for every path that moves money, and before every new hold. A
  payment counts against the account row it has already locked, so 20
  simultaneous payments of 100 against a limit of 1,000 give exactly 10
  successes. Mutation-checked.
- **The app cannot skip the wait.** It has no write on the controls table;
  two SECURITY DEFINER functions are the only way in, and they apply the
  24-hour rule. Mutation-checked: given UPDATE, the test raises the limit
  directly.
- **One frozen account does not stop the payment run.** The runner pays each
  schedule inside its own savepoint, but a check deferred to COMMIT would
  fire after that savepoint, at the end of the whole run. The runner fires
  the controls check inside the savepoint, so the frozen account's payment
  is skipped and the others are paid. Mutation-checked.
- Seven mutations in all (limit check, freeze check, exemptions, the delay,
  the grant, counting holds, the runner fix); each fails at least one test.

| Endpoint | |
|---|---|
| `GET /accounts/{id}/controls` | frozen, the limit, a waiting raise, spent and left today |
| `POST /accounts/{id}/freeze`, `/unfreeze` | owner or admin; instant |
| `PUT /accounts/{id}/approval-threshold` | `{"approval_threshold": 100000}` or `null`; stricter now, looser after 24 hours |
| `PUT /accounts/{id}/daily-limit` | `{"daily_limit": 50000}` or `null`; lower now, raise after 24 hours |

### Two-person approval

An owner can require a second person for any payment of a set amount or more
from an account, as company bank accounts do. Such a payment is first a
request; it is paid only when someone else who may use the account approves
it, and the approval and the payment are one database transaction.

- **The database decides what may be paid.** At COMMIT, a debit at or over
  the threshold must belong to an approved request for exactly that account
  and amount, decided by a client other than the maker. A hold that large is
  refused outright. Mutation-checked: without the check, a direct payment
  over the threshold goes through, and without the amount match an approval
  for 5,000 carries a payment of 9,000.
- **Nobody approves their own.** The API refuses it, and a CHECK on the row
  refuses it again if the API did not. Mutation-checked.
- **Paid at most once.** Eight approvers clicking at once give one payment
  and seven "already approved" answers. A decided request never changes,
  enforced by a trigger, and the app cannot file a request that is already
  approved, because it has no grant on the status column at insert.
  Mutation-checked.
- **A failed payment leaves it waiting.** If the account is short of money,
  frozen or over its daily limit when someone approves, nothing changes and
  the request stays pending. Requests expire after 7 days.
- **Stricter now, looser in a day**, as for the daily limit: lowering the
  threshold is instant, raising or removing it waits 24 hours and alerts the
  owner.
- **Alerts**: everyone who may approve is told when a request is made, and
  the maker when it is decided. For the maker, "approved, it is paid"
  replaces the bare "sent" alert, so one payment is one alert.

Known limit: the threshold is per payment, so several payments just under it
are not caught; the daily limit is the control for that. Who is the maker and
who the approver comes from the API key, which the app checks, as it does for
every other request.

| Endpoint | |
|---|---|
| `POST /payment-requests` | `{from_account, to_account, amount, memo}` with an Idempotency-Key |
| `GET /payment-requests?status=` | requests this key made or may decide, waiting first, with `can_decide` and `can_cancel` |
| `POST /payment-requests/{id}/approve` | pay it; not your own; 409 if already decided or expired |
| `POST /payment-requests/{id}/reject`, `/cancel` | reject (not your own) or withdraw (only your own) |

### API

`.venv\Scripts\uvicorn ledger.api:app`, then open `/docs`. Every route except `/health` needs `Authorization: Bearer <key>`; a missing, unknown or revoked key is a 401.

| Endpoint | |
|---|---|
| `POST /accounts` | create an account (never one that may go negative) |
| `GET /me` | which client the key belongs to |
| `GET /accounts` | every account the key may use, with balances |
| `GET /accounts/{id}` | balance, held, available, and for a merchant with buffers, `unswept` |
| `GET /accounts/{id}/holds?status=` | holds on the account, as payer or payee |
| `GET /transactions/{id}/dispute` | the payment's dispute, or null |
| `GET /payees`, `POST /payees`, `DELETE /payees/{id}` | the key's saved payees |
| `GET /payee-check/{account_id}` | the name and currency an account is registered under |
| `GET /schedules`, `POST /schedules` | recurring payments: `{from_account, to_account, amount, every, start_date, end_date?, memo?}` |
| `POST /schedules/{id}/pause`, `/resume`, `/cancel` | only the client that made it |
| `GET /notifications?unread_only=&limit=` | the key's alerts as sentences, newest first, with the unread count |
| `POST /notifications/read` | mark `{"ids": [...]}` or, with no body, everything read |
| `POST /admin/run-schedules` | admin: pay what is due now (a deployment runs the job instead) |
| `GET /accounts/{id}/statement` | entries with running balance |
| `POST /transfers` | requires `Idempotency-Key`; each side is `from_account`/`to_account` (an id) or `from_group`/`to_group` (a shard group, or a merchant with receive buffers, which can only be paid into); 201 when new, 200 plus `Idempotent-Replayed: true` on a retry, 409 for a reused key or an already-posted `external_ref` |
| `GET /groups/{name}` | a shard group's total balance |
| `GET /accounts/{id}/balance?at=` | balance at a moment (with a timezone); `final` once the books are closed through it |
| `GET /trial-balance?at=` | every non-zero balance at a moment, totals per currency |
| `GET /periods` | how far the books are closed |
| `POST /fx/quotes` | `{from_currency, to_currency, sell_amount}`; the database sets the rate; lives 60 s |
| `POST /fx/trades` | `{quote_id, from_account, to_account}`; requires `Idempotency-Key`; 409 `quote_used` or `quote_expired` |
| `GET /fx/trades/{id}` | the trade and its two transactions; only the client that made it |
| `POST /disputes` | admin; `{transaction_id, amount?, reason?}`; requires `Idempotency-Key`; moves the amount into suspense |
| `POST /disputes/{id}/resolve` | admin; `{"outcome": "won" or "lost"}`; once |
| `GET /disputes/{id}` | admin, or the merchant or payer |
| `POST /transactions/{id}/reverse` | requires `Idempotency-Key`; only the client that posted it |
| `POST /holds` | `{account, payee, amount, expires_in_seconds}`; requires `Idempotency-Key`; default expiry 7 days, at most 30 |
| `GET /holds/{id}` | status, amounts, expiry, `lapsed` |
| `POST /holds/{id}/capture` | optional `{amount}` for a partial capture; requires `Idempotency-Key`; only the client that opened the hold; returns the transaction |
| `POST /holds/{id}/void` | release; 409 if already captured or expired |
| `GET /health` | public: `{"ok": true}`, or 500 if any invariant fails |
| `GET /audit` | admin: the full invariant report and the event backlog |

## Decisions

- **A failed transfer does not use up its key.** If a transfer is refused for
  insufficient funds, the same key can be retried once the account is funded.
  Stripe stores the failure against the key instead. Either is defensible;
  this one is simpler and a test pins it.
- **The key is claimed before the funds check.** A retry of a transfer that
  succeeded must replay. It must not fail for lack of the money it already moved.
- **A duplicate UTR is refused, not replayed.** A redelivered webhook with a
  new key gets a 409 naming the transaction that already holds the reference.
  Treating it as a replay would hide a client that is minting fresh keys for
  retries.
- **External references are global**, not per settlement account. A UTR is
  meant to identify one payment; if two banks ever produced the same string,
  this would refuse the second for a human to look at, which is the safe
  direction.
- **Corrections are reversals.** A reversal is a new transaction that mirrors
  the original. It needs the money to still be there, as a real refund does.
- **IST is hard-coded for statement dates.** It is a fixed +05:30 with no DST,
  so no timezone database is needed (the bundled Postgres has none).

## Known limits

Measured or seen, not fixed:

- **A merchant can spend only what has been swept.** Payments sit in
  buffers, shown as `unswept`, until the sweep job runs. A payout or refund
  that needs them waits for the next sweep, or the job is run first.
- **A payment into a buffer cannot be reversed**, since a reversal would debit
  the buffer. Refund it from the merchant's account, as a new transfer.
- **Captures still lock the merchant's row.** A hold names its payee when it is
  opened, and the capture credits that account directly, not a buffer.
- **Latency is simulated, not real.** The benchmark's proxy adds delay on one
  machine; it is not a network between two hosts, and it cannot simulate
  round trips under about 3 ms.
- **Ownership is enforced at the API, not in the database.** Every client
  shares the one `ledger_app` role, so the database cannot tell clients
  apart; it records the owner, and the API checks it. Someone holding the
  app role's credentials is not limited by ownership (they still cannot mint
  money or rewrite history).
- **No rate limiting, and no key expiry.** Keys last until rotated or revoked.
- **A merchant that has spent the money cannot be disputed here.** Opening a
  dispute needs the amount available, since a customer account may not go
  negative. A card processor would let the merchant go negative and collect
  later; that needs a receivable this ledger does not model.
- **One dispute per payment**, for all or part of it. No second dispute after
  a first is resolved, no evidence trail, no deadlines.
- **FX rates are typed in by the owner**, one direction at a time, with no
  spread, fee or feed. The position accounts record exposure; nothing hedges it.
- **Every trade in a pair locks both position accounts**, so trades in one
  pair queue on them. They may go negative, so they could be shard groups;
  that is not built.
- **The schema is re-applied on local startup**, which briefly locks tables.
  In a deployment, `ledger.migrate` runs once and the service only connects.
- **A close holds every posting back while it runs.** It waits for postings in
  flight and new ones wait for it. Once a day that is short; how short at
  scale is not measured here.
- **One ledger-wide period.** There is no per-currency or per-entity close,
  and no reopening a closed period: a correction after the close is a new
  posting in the open period.
- **The relay connects as the app role**, so that role can also mark an event
  delivered without sending it. It still cannot forge, edit or delete one. A
  separate relay role would close this.
- **One receiver.** Every event goes to one URL; fan-out to several
  subscribers, each with its own progress, is not built.
- **The outbox only grows.** Delivered events are never deleted, by design,
  and there is no archiving yet.

## Layout

```
ledger/schema.sql   tables, triggers, roles and grants, the outbox, the audit views
ledger/core.py      transfer, reverse, holds, statement, invariant audit
ledger/api.py       FastAPI
ledger/recon.py     statement parser and two-pass matcher
ledger/migrate.py   owner-side setup and system accounts
ledger/jobs.py      scheduled jobs (hold expiry, buffer sweep, daily close)
ledger/relay.py     delivers outbox events as signed webhooks
ledger/fx.py        quotes and trades between currencies
ledger/disputes.py  chargebacks: open into suspense, resolve once
ledger/schedules.py saved payees and recurring payments, and their runner
ledger/notifications.py  the alert inbox, worded
ledger/controls.py  freeze, daily limit and approval threshold
ledger/approvals.py  payment requests and their decisions
ledger/sandbox.py   the public demo: seed, daily reset, rate limit
ledger/static/      the web page (one HTML file)
ledger/bench.py     throughput: one hot account vs shards or buffers vs none
ledger/demo.py      end-to-end run
tests/              337 tests: core, holds, shard groups, receive buffers, currencies, payees, recurring payments, notifications, controls, approvals, the demo, disputes, closing the books, events and the relay, API keys and ownership, raw-SQL attacks as the app role, races, API, reconciliation
```
