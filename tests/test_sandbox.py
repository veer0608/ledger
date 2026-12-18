"""The public demo: what a stranger with a demo key can and cannot do, the
daily reset, keys after a restart, and the per-address rate limit."""
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from ledger import core, sandbox
from ledger.api import create_app


@pytest.fixture
def box(owner_url, owner_conn):
    owner_conn.execute("DROP TABLE IF EXISTS demo_state")
    b = sandbox.Sandbox(owner_url)
    yield b
    owner_conn.execute("DROP TABLE IF EXISTS demo_state")


def as_person(conn, key):
    return core.authenticate(conn, key)


def accounts(conn, who):
    return {a["name"]: a for a in core.list_accounts(conn, who)}


def test_the_seed_gives_two_ordinary_people_some_history(conn, owner_conn, box):
    box.tick()
    asha = as_person(conn, box.keys["asha"])
    ravi = as_person(conn, box.keys["ravi"])
    assert asha and ravi and not asha["is_admin"] and not ravi["is_admin"]
    mine = accounts(conn, asha)
    assert set(mine) == {"Asha savings", "Asha dollars", "Home (joint)"}
    assert set(accounts(conn, ravi)) == {"Ravi current", "Home (joint)"}  # the joint account is shared
    assert mine["Asha savings"]["balance"] == 50_000_00 - 1_250_00 + 400_00
    assert core.check_invariants(owner_conn)["ok"]


def test_a_demo_key_cannot_mint_money(pool, conn, box):
    box.tick()
    asha = as_person(conn, box.keys["asha"])
    mine = accounts(conn, asha)
    bank = conn.execute("SELECT id FROM accounts WHERE name = 'bank:demo'").fetchone()[0]
    assert not core.can_use(conn, asha, bank)
    with TestClient(create_app(pool), headers={"Authorization": f"Bearer {box.keys['asha']}"}) as web:
        r = web.post("/transfers", headers={"Idempotency-Key": "mint"},
                     json={"from_account": bank, "to_account": mine["Asha savings"]["id"], "amount": 10_00})
        assert r.status_code == 404
        assert web.get("/accounts").status_code == 200


def test_the_joint_account_needs_a_second_person_for_big_payments(conn, box):
    box.tick()
    asha = as_person(conn, box.keys["asha"])
    home = accounts(conn, asha)["Home (joint)"]["id"]
    ravi_acct = conn.execute("SELECT id FROM accounts WHERE name = 'Ravi current'").fetchone()[0]
    with pytest.raises(core.NeedsApproval):
        core.transfer(conn, client=asha["id"], key="big", from_account=home, to_account=ravi_acct, amount=5_000_00)


def test_it_resets_after_a_day_and_not_before(conn, owner_conn, box):
    t0 = datetime.now(timezone.utc)
    box.tick(t0)
    asha = as_person(conn, box.keys["asha"])
    mine = accounts(conn, asha)
    ravi_acct = conn.execute("SELECT id FROM accounts WHERE name = 'Ravi current'").fetchone()[0]
    core.transfer(conn, client=asha["id"], key="visitor", from_account=mine["Asha savings"]["id"], to_account=ravi_acct,
                  amount=999_00, memo="a visitor was here")
    owner_conn.execute("UPDATE demo_state SET reset_at = %s", (t0,))

    box.tick(t0 + timedelta(hours=23))
    assert conn.execute("SELECT count(*) FROM transactions WHERE memo = 'a visitor was here'").fetchone()[0] == 1

    old_key = box.keys["asha"]
    box.tick(t0 + timedelta(hours=24, minutes=1))
    assert conn.execute("SELECT count(*) FROM transactions WHERE memo = 'a visitor was here'").fetchone()[0] == 0
    assert as_person(conn, old_key) is None  # the reset issues new keys
    assert as_person(conn, box.keys["asha"])["id"] == "demo-asha"


def test_a_restart_keeps_the_data_and_issues_fresh_keys(conn, owner_url, box):
    box.tick()
    asha = as_person(conn, box.keys["asha"])
    mine = accounts(conn, asha)
    ravi_acct = conn.execute("SELECT id FROM accounts WHERE name = 'Ravi current'").fetchone()[0]
    core.transfer(conn, client=asha["id"], key="before-restart", from_account=mine["Asha savings"]["id"],
                  to_account=ravi_acct, amount=100_00)

    again = sandbox.Sandbox(owner_url)  # a new process: it cannot read the old keys back from their hashes
    again.tick()
    assert as_person(conn, box.keys["asha"]) is None
    assert as_person(conn, again.keys["asha"])["id"] == "demo-asha"
    assert conn.execute("SELECT count(*) FROM transactions WHERE idempotency_key = 'before-restart'").fetchone()[0] == 1


def test_the_rate_limit_counts_each_address_and_kind_per_minute():
    limit = sandbox.RateLimit(writes_per_minute=3, reads_per_minute=5)
    t = 1_000_020.0
    assert all(limit.allow("1.2.3.4", "write", t) for _ in range(3))
    assert not limit.allow("1.2.3.4", "write", t)
    assert limit.allow("5.6.7.8", "write", t)      # another address has its own count
    assert limit.allow("1.2.3.4", "read", t)       # reads are counted apart
    assert limit.allow("1.2.3.4", "write", t + 60)  # the next minute starts again


def test_the_api_hands_out_demo_keys_only_in_demo_mode(pool, box, monkeypatch):
    box.tick()
    monkeypatch.setattr(sandbox, "_sandbox", box)
    monkeypatch.delenv("LEDGER_DEMO", raising=False)
    with TestClient(create_app(pool)) as plain:  # even with demo data present, a normal server hands out nothing
        assert plain.get("/demo").status_code == 404

    monkeypatch.setenv("LEDGER_DEMO", "1")
    with TestClient(create_app(pool)) as web:
        d = web.get("/demo").json()
        assert [p["name"] for p in d["people"]] == ["Asha", "Ravi"]
        key = d["people"][0]["key"]
        me = web.get("/me", headers={"Authorization": f"Bearer {key}"}).json()
        assert me["client_id"] == "demo-asha" and not me["is_admin"]


def test_the_api_refuses_a_flood_from_one_address(pool, box, monkeypatch):
    monkeypatch.setenv("LEDGER_DEMO", "1")
    box.tick()
    monkeypatch.setattr(sandbox, "_sandbox", box)
    with TestClient(create_app(pool)) as web:
        codes = [web.post("/transfers", json={}, headers={"X-Forwarded-For": "9.9.9.9"}).status_code
                 for _ in range(31)]
        assert 429 not in codes[:30] and codes[30] == 429
        assert web.post("/transfers", json={}, headers={"X-Forwarded-For": "8.8.8.8"}).status_code != 429
