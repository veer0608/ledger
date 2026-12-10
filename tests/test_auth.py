"""Who may do what: keys, ownership, grants, and ids that cannot be probed."""
import pytest
from fastapi.testclient import TestClient
from psycopg import errors

from ledger import core
from ledger.api import create_app


@pytest.fixture
def world(api, owner_conn):
    """Two shops with an account each, and a bank account only the webhook client may spend."""
    bank = core.create_account(owner_conn, "bank:hdfc", "INR", allow_negative=True)["id"]
    shop1, shop2 = api("shop-1"), api("shop-2")
    hooks = api("webhooks", grants=["bank:hdfc"])
    a1 = shop1.post("/accounts", json={"name": "a1", "currency": "INR"}).json()["id"]
    a2 = shop2.post("/accounts", json={"name": "a2", "currency": "INR"}).json()["id"]
    for i, acct in enumerate((a1, a2)):
        r = hooks.post("/transfers", headers={"Idempotency-Key": f"dep{i}"},
                       json={"from_account": bank, "to_account": acct, "amount": 1_000})
        assert r.status_code == 201, r.text
    return {"bank": bank, "shop1": shop1, "shop2": shop2, "hooks": hooks, "a1": a1, "a2": a2}


def pay(client, key, src, dst, amount):
    return client.post("/transfers", headers={"Idempotency-Key": key},
                       json={"from_account": src, "to_account": dst, "amount": amount})


# ------------------------------------------------------------------ keys

@pytest.mark.parametrize("auth", [None, "Bearer", "Bearer lk_not-a-real-key", "Basic abc", "lk_raw-key-no-scheme"])
def test_no_valid_key_is_401(pool, auth):
    headers = {"Authorization": auth} if auth else {}
    with TestClient(create_app(pool), headers=headers) as anon:
        r = anon.get("/periods")
    assert r.status_code == 401
    assert r.headers["WWW-Authenticate"] == "Bearer"


def test_a_revoked_key_stops_working_and_a_rotated_one_replaces_it(world, owner_conn, pool):
    assert world["shop1"].get(f"/accounts/{world['a1']}").status_code == 200
    core.revoke_client(owner_conn, "shop-1")
    assert world["shop1"].get(f"/accounts/{world['a1']}").status_code == 401
    new = core.rotate_key(owner_conn, "shop-1")
    assert world["shop1"].get(f"/accounts/{world['a1']}").status_code == 401  # old key, still dead
    with TestClient(create_app(pool), headers={"Authorization": f"Bearer {new}"}) as c:
        assert c.get(f"/accounts/{world['a1']}").json()["balance"] == 1_000


def test_only_the_hash_of_a_key_is_stored(owner_conn, api):
    key = core.create_client(owner_conn, "probe")
    row = owner_conn.execute("SELECT key_hash FROM api_clients WHERE id = 'probe'").fetchone()[0]
    assert key not in row and len(row) == 64


def test_the_app_role_cannot_make_or_promote_a_client(conn):
    with pytest.raises(core.Forbidden):
        core.create_client(conn, "sneaky")
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("UPDATE api_clients SET is_admin = true")
    with pytest.raises(errors.InsufficientPrivilege):
        conn.execute("INSERT INTO client_grants (client_id, account_id) VALUES ('x', 1)")


# ------------------------------------------------------------- ownership

def test_a_shop_cannot_spend_from_anothers_account(world):
    r = pay(world["shop1"], "steal", world["a2"], world["a1"], 500)
    assert (r.status_code, r.json()["error"]) == (404, "not_found")
    assert world["shop2"].get(f"/accounts/{world['a2']}").json()["balance"] == 1_000


def test_a_shop_can_pay_into_anothers_account(world):
    assert pay(world["shop1"], "p1", world["a1"], world["a2"], 300).status_code == 201
    assert world["shop2"].get(f"/accounts/{world['a2']}").json()["balance"] == 1_300


def test_another_shops_account_answers_404_like_a_missing_one(world):
    shop1 = world["shop1"]
    for path in ("/accounts/{}", "/accounts/{}/statement", "/accounts/{}/balance?at=2026-11-27T00:00:00%2B05:30"):
        theirs, missing = shop1.get(path.format(world["a2"])), shop1.get(path.format(999_999))
        assert theirs.status_code == missing.status_code == 404, path
        assert theirs.json()["error"] == missing.json()["error"] == "not_found"


def test_the_settlement_account_is_spendable_only_with_a_grant(world):
    r = pay(world["shop1"], "mint-myself", world["bank"], world["a1"], 1_000_000)
    assert r.status_code == 404
    assert world["shop1"].get(f"/accounts/{world['a1']}").json()["balance"] == 1_000


def test_only_the_poster_can_reverse_a_transaction(world):
    t = pay(world["shop1"], "p1", world["a1"], world["a2"], 300).json()["id"]
    r = world["shop2"].post(f"/transactions/{t}/reverse", headers={"Idempotency-Key": "undo"})
    assert r.status_code == 404
    assert world["shop1"].post(f"/transactions/{t}/reverse", headers={"Idempotency-Key": "undo"}).status_code == 201


def test_a_transaction_is_visible_to_its_poster_and_its_parties_only(world, api):
    t = pay(world["shop1"], "p1", world["a1"], world["a2"], 300).json()["id"]
    assert world["shop1"].get(f"/transactions/{t}").status_code == 200
    assert world["shop2"].get(f"/transactions/{t}").status_code == 200  # it was paid
    assert api("stranger").get(f"/transactions/{t}").status_code == 404


def test_holds_belong_to_the_client_that_opened_them(world):
    h = world["shop1"].post("/holds", headers={"Idempotency-Key": "h1"},
                            json={"account": world["a1"], "payee": world["a2"], "amount": 200})
    assert h.status_code == 201
    hid = h.json()["id"]
    shop2 = world["shop2"]
    assert shop2.get(f"/holds/{hid}").status_code == 404
    assert shop2.post(f"/holds/{hid}/capture", headers={"Idempotency-Key": "c1"}).status_code == 404
    assert shop2.post(f"/holds/{hid}/void").status_code == 404
    assert world["shop1"].post(f"/holds/{hid}/capture", headers={"Idempotency-Key": "c1"}).status_code == 201


def test_a_shop_cannot_hold_anothers_money(world):
    r = world["shop1"].post("/holds", headers={"Idempotency-Key": "h1"},
                            json={"account": world["a2"], "payee": world["a1"], "amount": 200})
    assert r.status_code == 404


# ------------------------------------------------------------------ admin

def test_ledger_wide_views_are_for_admins(world, api):
    at = "2026-11-27T00:00:00+05:30"
    for path in ("/audit", "/groups/bank:hdfc", f"/trial-balance?at={at.replace('+', '%2B')}"):
        assert world["shop1"].get(path).status_code == 403, path
    ops = api("ops", admin=True)
    assert ops.get("/audit").json()["ok"] is True
    assert ops.get(f"/accounts/{world['a2']}").status_code == 200


def test_the_docs_page_can_send_the_key(pool):
    # Swagger UI drops a header parameter named Authorization, so /docs once
    # sent every call without the key. It must be a security scheme instead.
    with TestClient(create_app(pool)) as c:
        spec = c.get("/openapi.json").json()
    assert spec["components"]["securitySchemes"]["HTTPBearer"]["scheme"] == "bearer"
    transfer = spec["paths"]["/transfers"]["post"]
    assert {"HTTPBearer": []} in transfer["security"]
    assert "authorization" not in {p["name"].lower() for p in transfer.get("parameters", [])}


def test_a_client_lists_only_the_accounts_it_may_use(world, api):
    names = lambda c: {a["name"] for a in c.get("/accounts").json()}
    assert names(world["shop1"]) == {"a1"}
    assert names(world["hooks"]) == {"bank:hdfc"}  # granted, not owned
    assert names(api("ops", admin=True)) == {"a1", "a2", "bank:hdfc"}
    assert world["shop1"].get("/me").json() == {"client_id": "shop-1", "is_admin": False}


def test_an_accounts_holds_are_listed_to_whoever_may_use_it(world):
    h = world["shop1"].post("/holds", headers={"Idempotency-Key": "h1"},
                            json={"account": world["a1"], "payee": world["a2"], "amount": 200}).json()
    mine = world["shop1"].get(f"/accounts/{world['a1']}/holds?status=pending").json()
    assert [x["id"] for x in mine] == [h["id"]]
    assert world["shop2"].get(f"/accounts/{world['a2']}/holds").json()[0]["id"] == h["id"]  # the payee sees it too
    assert world["shop2"].get(f"/accounts/{world['a1']}/holds").status_code == 404
    assert world["shop1"].get(f"/accounts/{world['a1']}/holds?status=bogus").status_code == 422
