"""The public demo: made-up money, two people, a daily reset.

Turned on with LEDGER_DEMO=1. On start, and then every few minutes:

- if the data is more than a day old (or missing), wipe it and seed it again;
- otherwise issue the two demo people fresh keys (a key is stored only as a
  hash, so a restarted process cannot recover the old ones);
- run what a deployment's timers would run: pay due recurring payments,
  expire holds, sweep receive buffers.

The keys are not secrets here: GET /demo hands them out so a visitor can sign
in with one click. They belong to ordinary clients (no admin), so a visitor
gets exactly what any customer of the ledger would get, and nothing that lets
them mint money: the bank account that funds everyone is the owner's.
"""
from __future__ import annotations

import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone

import psycopg

from . import controls, core, db, disputes, fx, schedules

log = logging.getLogger("ledger.sandbox")

PEOPLE = {"asha": "Asha", "ravi": "Ravi"}
RESET_EVERY = timedelta(hours=24)
TICK_SECONDS = 900  # a 5-minute tick would stop a hosted database that sleeps when idle from ever sleeping
TABLES = ("payment_requests, account_controls, notifications, schedules, payees, disputes, dispute_suspense, "
          "fx_trades, fx_quotes, fx_rates, fx_positions, ledger_closes, outbox, entries, transactions, "
          "client_grants, accounts, api_clients")


def enabled() -> bool:
    return os.environ.get("LEDGER_DEMO") == "1"


class Sandbox:
    def __init__(self, owner_url: str):
        self.owner_url = owner_url
        self.keys: dict[str, str] = {}
        self.reset_at: datetime | None = None
        self._lock = threading.Lock()
        self._stop = threading.Event()

    # ------------------------------------------------------------ lifecycle

    def start(self) -> None:
        self.tick()
        threading.Thread(target=self._loop, name="ledger-demo", daemon=True).start()

    def stop(self) -> None:
        self._stop.set()

    def _loop(self) -> None:
        while not self._stop.wait(TICK_SECONDS):
            try:
                self.tick()
            except Exception:  # keep the demo alive; the next tick tries again
                log.exception("demo tick failed")

    def tick(self, now: datetime | None = None) -> None:
        now = now or datetime.now(timezone.utc)
        with self._lock, psycopg.connect(self.owner_url, autocommit=True) as c:
            c.execute("CREATE TABLE IF NOT EXISTS demo_state (id int PRIMARY KEY CHECK (id = 1), reset_at timestamptz NOT NULL)")
            row = c.execute("SELECT reset_at FROM demo_state").fetchone()
            if row is None or now - row[0] >= RESET_EVERY:
                self.keys = reset(c)
                c.execute("INSERT INTO demo_state VALUES (1, %s) ON CONFLICT (id) DO UPDATE SET reset_at = excluded.reset_at",
                          (now,))
                self.reset_at = now
                log.info("demo data reset")
            else:
                self.reset_at = row[0]
                if not self.keys:
                    self.keys = {who: core.rotate_key(c, f"demo-{who}") for who in PEOPLE}
            run_jobs(c)

    def public(self) -> dict:
        nxt = (self.reset_at + RESET_EVERY) if self.reset_at else None
        return {"demo": True,
                "people": [{"name": PEOPLE[who], "client": f"demo-{who}", "key": key} for who, key in self.keys.items()],
                "next_reset": nxt}


def run_jobs(c) -> dict:
    """What a deployment's timers would do, run as the owner."""
    return {"expired": core.expire_holds(c), "swept": core.sweep_all(c),
            "schedules": schedules.run_due(c)}


def reset(c) -> dict[str, str]:
    """Wipe everything and seed the demo. Returns the people's keys."""
    with c.transaction():
        c.execute(f"TRUNCATE {TABLES} RESTART IDENTITY CASCADE")
    return seed(c)


def seed(c) -> dict[str, str]:
    keys = {who: core.create_client(c, f"demo-{who}") for who in PEOPLE}
    asha = {"id": "demo-asha", "is_admin": False}

    bank = core.create_account(c, "bank:demo", "INR", allow_negative=True)["id"]
    bank_usd = core.create_account(c, "bank:demo-usd", "USD", allow_negative=True)["id"]
    a = core.create_account(c, "Asha savings", "INR", owner="demo-asha")["id"]
    a_usd = core.create_account(c, "Asha dollars", "USD", owner="demo-asha")["id"]
    r = core.create_account(c, "Ravi current", "INR", owner="demo-ravi")["id"]
    home = core.create_account(c, "Home (joint)", "INR", owner="demo-asha")["id"]
    core.grant(c, "demo-ravi", "Home (joint)")

    fx.set_rate(c, "INR", "USD", "0.012")  # made-up demo rates
    fx.set_rate(c, "USD", "INR", "83.33")
    disputes.set_suspense(c, "INR")

    def pay(client, key, src, dst, amount, memo):
        core.transfer(c, client=client, key=key, from_account=src, to_account=dst, amount=amount, memo=memo)

    pay("demo-bank", "seed-1", bank, a, 50_000_00, "Salary")
    pay("demo-bank", "seed-2", bank, r, 20_000_00, "Salary")
    pay("demo-bank", "seed-3", bank, home, 1_00_000_00, "Joint savings")
    pay("demo-bank", "seed-4", bank_usd, a_usd, 200_00, "Travel money")
    pay("demo-asha", "seed-5", a, r, 1_250_00, "Dinner split")
    pay("demo-ravi", "seed-6", r, a, 400_00, "Cab back")
    pay("demo-asha", "seed-7", home, r, 3_200_00, "Groceries for the month")

    schedules.add_payee(c, "demo-asha", "Ravi", r)
    schedules.add_payee(c, "demo-ravi", "Asha", a)
    today = date.today()
    schedules.create(c, asha, from_account=a, to_account=r, amount=1_500_00, every="month",
                     start=today + timedelta(days=7), memo="Wi-Fi share", today=today)

    # The joint account shows the controls: a second person for ₹5,000 or more.
    controls.set_approval_threshold(c, home, 5_000_00)
    return keys


_sandbox: Sandbox | None = None


def get() -> Sandbox | None:
    return _sandbox


def start() -> Sandbox:
    global _sandbox
    _sandbox = Sandbox(db.database_url())
    _sandbox.start()
    return _sandbox


class RateLimit:
    """A fixed-window counter per (address, kind). One process, so in memory is enough."""

    def __init__(self, writes_per_minute: int = 30, reads_per_minute: int = 240):
        self.limits = {"write": writes_per_minute, "read": reads_per_minute}
        self.counts: dict[tuple[str, str, int], int] = {}
        self._lock = threading.Lock()

    def allow(self, address: str, kind: str, now: float | None = None) -> bool:
        window = int((now if now is not None else time.time()) // 60)
        with self._lock:
            if len(self.counts) > 10_000:  # forget old windows
                self.counts = {k: v for k, v in self.counts.items() if k[2] == window}
            key = (address, kind, window)
            self.counts[key] = self.counts.get(key, 0) + 1
            return self.counts[key] <= self.limits[kind]
