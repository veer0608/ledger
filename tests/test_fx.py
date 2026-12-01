"""Transfers between currencies: priced by the database, spent once, balanced per currency."""
from collections import Counter

import pytest
from psycopg import errors

from ledger import core, fx
from tests.conftest import CLIENT, balance
from tests.test_concurrency import outcome, run_together


@pytest.fixture
def rates(owner_conn):
    fx.set_rate(owner_conn, "USD", "INR", "83.25")
    fx.set_rate(owner_conn, "USD", "JPY", "151.4")


@pytest.fixture
def wallets(rates, make_account):
    return {"usd": make_account("alice:USD", 100_00, currency="USD"),
            "inr": make_account("bob:INR", currency="INR"),
            "jpy": make_account("carol:JPY", currency="JPY")}


def quote(conn, sell, to="INR", frm="USD", client=CLIENT):
    return fx.quote(conn, client=client, from_currency=frm, to_currency=to, sell_amount=sell)


def trade(conn, key, q, frm, to, client=CLIENT):
    return fx.trade(conn, client=client, key=key, quote_id=q["id"], from_account=frm, to_account=to)


def position(conn, code):
    return balance(conn, core.account_id(conn, f"fx:{code}"))


# ---------------------------------------------------------------- pricing

def test_the_database_prices_a_quote_in_minor_units(conn, wallets):
    q = quote(conn, 10_00)  # $10.00
    assert (q["rate"], q["buy_amount"]) == (pytest.approx(83.25), 83_250)  # Rs 832.50
    j = quote(conn, 3_33, to="JPY")  # $3.33 at 151.4 is 504.16 yen; yen has no minor unit
    assert j["buy_amount"] == 504
    assert (q["expires_at"] - q["created_at"]).total_seconds() == 60


def test_rounding_is_half_away_from_zero(owner_conn, conn, make_account):
    fx.set_rate(owner_conn, "USD", "INR", "0.5")
    assert quote(conn, 1)["buy_amount"] == 1  # 0.5 paise rounds up, not to even


def test_the_latest_rate_wins_and_a_quote_keeps_its_own(owner_conn, conn, wallets):
    early = quote(conn, 10_00)
    fx.set_rate(owner_conn, "USD", "INR", "90")
    assert quote(conn, 10_00)["buy_amount"] == 90_000
    trade(conn, "t1", early, wallets["usd"], wallets["inr"])
    assert balance(conn, wallets["inr"]) == 83_250  # what was quoted, not today's rate


def test_no_rate_or_too_small_is_refused(owner_conn, conn, wallets):
    with pytest.raises(core.LedgerError, match="no rate"):
        quote(conn, 100, frm="INR", to="USD")  # rates are directional; only USD to INR was set
    fx.set_rate(owner_conn, "INR", "JPY", "1.8")
    with pytest.raises(core.LedgerError, match="too small"):
        quote(conn, 1, frm="INR", to="JPY")  # one paisa is 0.018 yen, which rounds to nothing


def test_the_app_cannot_name_its_own_rate(conn, wallets):
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("INSERT INTO fx_quotes (client_id, from_currency, to_currency, sell_amount, rate, buy_amount) "
                     "VALUES ('x', 'USD', 'INR', 100, 1000, 100000)")
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("INSERT INTO fx_rates (base, quote, rate) VALUES ('USD', 'INR', 1000)")


# ------------------------------------------------------------------ trades

def test_a_trade_balances_in_each_currency(conn, wallets):
    q = quote(conn, 10_00)
    t = trade(conn, "t1", q, wallets["usd"], wallets["inr"])
    assert (balance(conn, wallets["usd"]), balance(conn, wallets["inr"])) == (90_00, 83_250)
    assert (position(conn, "USD"), position(conn, "INR")) == (10_00, -83_250)  # the ledger's exposure
    got = fx.get_trade(conn, t.trade_id)
    assert {got["sell"]["currency"], got["buy"]["currency"]} == {"USD", "INR"}
    report = core.check_invariants(conn)
    assert report["ok"] and report["nonzero_currency_totals"] == []


def test_a_retry_replays_and_a_quote_is_spent_once(conn, wallets):
    q = quote(conn, 10_00)
    first = trade(conn, "t1", q, wallets["usd"], wallets["inr"])
    assert trade(conn, "t1", q, wallets["usd"], wallets["inr"]) == fx.Traded(first.trade_id, True)
    with pytest.raises(fx.QuoteUsed):
        trade(conn, "t2", q, wallets["usd"], wallets["inr"])
    assert balance(conn, wallets["inr"]) == 83_250


def test_an_expired_quote_is_refused(owner_conn, conn, wallets):
    q = quote(conn, 10_00)
    with owner_conn.transaction():  # age the quote, as 61 seconds would
        owner_conn.execute("SET LOCAL session_replication_role = replica")
        owner_conn.execute("UPDATE fx_quotes SET created_at = created_at - interval '61 seconds', "
                           "expires_at = expires_at - interval '61 seconds' WHERE id = %s", (q["id"],))
    with pytest.raises(fx.QuoteExpired):
        trade(conn, "t1", q, wallets["usd"], wallets["inr"])
    assert balance(conn, wallets["usd"]) == 100_00


def test_another_clients_quote_cannot_be_spent(conn, wallets):
    q = quote(conn, 10_00, client="someone-else")
    with pytest.raises(core.NotFound):
        trade(conn, "t1", q, wallets["usd"], wallets["inr"])


def test_accounts_must_match_the_quoted_currencies(conn, wallets):
    q = quote(conn, 10_00)
    with pytest.raises(core.CurrencyMismatch):
        trade(conn, "t1", q, wallets["usd"], wallets["jpy"])


def test_a_trade_needs_the_money(conn, wallets):
    q = quote(conn, 500_00)
    with pytest.raises(core.InsufficientFunds):
        trade(conn, "t1", q, wallets["usd"], wallets["inr"])


def test_racing_trades_spend_a_quote_once(pool, conn, wallets):
    q = quote(conn, 10_00)
    results = run_together(pool, 12, lambda c, i: trade(c, f"t{i}", q, wallets["usd"], wallets["inr"]))
    assert Counter(map(outcome, results)) == {"ok": 1, "QuoteUsed": 11}
    assert balance(conn, wallets["inr"]) == 83_250
    assert core.check_invariants(conn)["ok"]


def test_the_database_refuses_a_trade_that_does_not_match_its_quote(conn, wallets):
    # Raw SQL as the app role: a quote for $10 recorded against a trade that pays Rs 900.
    q = quote(conn, 10_00)
    pos = dict(conn.execute("SELECT currency, account_id FROM fx_positions").fetchall())
    with pytest.raises(errors.CheckViolation, match="does not move what quote"):
        with conn.transaction():
            ids = {}
            for leg, ccy in (("sell", "USD"), ("buy", "INR")):
                ids[leg] = conn.execute("INSERT INTO transactions (client_id, idempotency_key, request_hash, currency) "
                                        "VALUES (%s, %s, 'h', %s) RETURNING id", (CLIENT, f"raw-{leg}", ccy)).fetchone()[0]
            conn.execute("INSERT INTO entries (transaction_id, account_id, currency, amount) VALUES "
                         "(%s, %s, 'USD', -1000), (%s, %s, 'USD', 1000), (%s, %s, 'INR', -90000), (%s, %s, 'INR', 90000)",
                         (ids["sell"], wallets["usd"], ids["sell"], pos["USD"],
                          ids["buy"], pos["INR"], ids["buy"], wallets["inr"]))
            conn.execute("INSERT INTO fx_trades (client_id, idempotency_key, request_hash, quote_id, from_account, "
                         "to_account, sell_transaction_id, buy_transaction_id) VALUES (%s, 'raw', 'h', %s, %s, %s, %s, %s)",
                         (CLIENT, q["id"], wallets["usd"], wallets["inr"], ids["sell"], ids["buy"]))
    assert balance(conn, wallets["inr"]) == 0


# --------------------------------------------------------------------- API

def test_api_quote_then_trade(api, conn, wallets):
    client = api("wallet-app", grants=["alice:USD"])
    q = client.post("/fx/quotes", json={"from_currency": "USD", "to_currency": "INR", "sell_amount": 10_00})
    assert (q.status_code, q.json()["buy_amount"]) == (201, 83_250)
    body = {"quote_id": q.json()["id"], "from_account": wallets["usd"], "to_account": wallets["inr"]}
    t = client.post("/fx/trades", headers={"Idempotency-Key": "pay-1"}, json=body)
    assert t.status_code == 201
    assert t.json()["buy"]["entries"][1] == {"account_id": wallets["inr"], "amount": 83_250}
    again = client.post("/fx/trades", headers={"Idempotency-Key": "pay-1"}, json=body)
    assert (again.status_code, again.headers["Idempotent-Replayed"]) == (200, "true")
    other = client.post("/fx/trades", headers={"Idempotency-Key": "pay-2"}, json=body)
    assert (other.status_code, other.json()["error"]) == (409, "quote_used")
    stranger = api("stranger")
    assert stranger.get(f"/fx/trades/{t.json()['id']}").status_code == 404
    assert stranger.post("/fx/trades", headers={"Idempotency-Key": "x"}, json=body).status_code == 404
