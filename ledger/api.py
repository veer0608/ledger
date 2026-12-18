"""HTTP API.

    uvicorn ledger.api:app

Every request carries `Authorization: Bearer <key>`. The key identifies the
client, which scopes its idempotency keys and decides what it may touch:

- an account it opened, or one the owner granted it, it may spend from,
  hold on and read; any other account it may only pay into;
- a transaction it may reverse, and a hold capture or void, only if it made it;
- anything it may not see answers 404, as if it did not exist, so ids
  cannot be probed;
- ledger-wide views (trial balance, groups, the full audit) are for admin
  clients. GET /health is public and says only whether the books are sound.

Clients, keys and grants are the owner's to manage:
`python -m ledger.migrate --client NAME`, `--rotate NAME`, `--revoke NAME`,
`--grant NAME ACCOUNT_OR_GROUP`.

The service connects as ledger_app, which cannot create an account that may
go negative. Settlement accounts and mints are made by the owner with
`python -m ledger.migrate --system-account NAME CURRENCY`.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from pathlib import Path
from datetime import date, timedelta
from typing import Annotated, Literal

from fastapi import Depends, FastAPI, Header, Query, Request, Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.encoders import jsonable_encoder
from fastapi.responses import HTMLResponse, JSONResponse
from psycopg_pool import ConnectionPool
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator

from . import approvals, controls, core, db, disputes, fx, notifications, sandbox, schedules

# The web page, one self-contained file with no build step and nothing loaded from elsewhere.
PAGE = Path(__file__).parent / "static" / "index.html"

# strict: 1.5, "100" and true are all rejected rather than coerced.
Amount = Annotated[int, Field(strict=True, gt=0, le=core.MAX_AMOUNT)]
IdempotencyKey = Annotated[str, Header(min_length=1, max_length=255)]


class AccountIn(BaseModel):
    # forbid: a request asking for allow_negative gets a 422, not a quiet
    # normal account the caller then believes is a mint.
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=200)]
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]


class TransferIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    # Each side is an account id, or a shard group name for a busy system account.
    from_account: int | None = None
    from_group: Annotated[str | None, Field(min_length=1, max_length=200)] = None
    to_account: int | None = None
    to_group: Annotated[str | None, Field(min_length=1, max_length=200)] = None
    amount: Amount
    memo: Annotated[str | None, Field(max_length=500)] = None
    external_ref: Annotated[str | None, Field(max_length=200)] = None

    @model_validator(mode="after")
    def one_per_side(self):
        for side in ("from", "to"):
            if (getattr(self, f"{side}_account") is None) == (getattr(self, f"{side}_group") is None):
                raise ValueError(f"give exactly one of {side}_account or {side}_group")
        return self


class HoldIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    account: int
    payee: int
    amount: Amount
    expires_in_seconds: Annotated[int, Field(strict=True, ge=60, le=int(core.MAX_HOLD_TTL.total_seconds()))] = \
        int(core.DEFAULT_HOLD_TTL.total_seconds())


class QuoteIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    to_currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")]
    sell_amount: Amount


class FxTradeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    quote_id: int
    from_account: int
    to_account: int


class DisputeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    transaction_id: int
    amount: Amount | None = None  # omit to dispute the whole payment
    reason: Annotated[str | None, Field(max_length=200)] = None


class ResolveIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    outcome: Literal["won", "lost"]


class PayeeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: Annotated[str, Field(min_length=1, max_length=100)]
    account_id: int


class ScheduleIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_account: int
    to_account: int
    amount: Amount
    every: Literal["day", "week", "month"]
    start_date: date
    end_date: date | None = None
    memo: Annotated[str | None, Field(max_length=500)] = None


class LimitIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    daily_limit: Amount | None  # null removes the limit (after 24 hours, like any raise)


class ThresholdIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    approval_threshold: Amount | None  # null: no second approval (after 24 hours, like any loosening)


class PaymentRequestIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    from_account: int
    to_account: int
    amount: Amount
    memo: Annotated[str | None, Field(max_length=500)] = None


class ReadIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    ids: list[int] | None = None  # omit to mark everything read


class CaptureIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    amount: Amount | None = None  # omit to capture the whole hold


def create_app(pool: ConnectionPool | None = None) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        owned = pool is None
        app.state.pool = pool or db.make_pool(db.app_url())
        demo = sandbox.start() if sandbox.enabled() and owned else None
        yield
        if demo:
            demo.stop()
        if owned:
            app.state.pool.close()

    app = FastAPI(title="ledger", version="0.1.0", lifespan=lifespan)

    if sandbox.enabled():
        # The public demo hands out keys, so it limits each address instead.
        limiter = sandbox.RateLimit()

        @app.middleware("http")
        async def rate_limit(request: Request, call_next):
            # Behind a proxy (Render) the visitor is the first X-Forwarded-For address.
            address = (request.headers.get("x-forwarded-for", "").split(",")[0].strip()
                       or (request.client.host if request.client else "unknown"))
            kind = "read" if request.method in ("GET", "HEAD", "OPTIONS") else "write"
            if not limiter.allow(address, kind):
                return JSONResponse(status_code=429, headers={"Retry-After": "60"},
                                    content={"error": "rate_limited",
                                             "detail": "too many requests from your address; wait a minute and try again"})
            return await call_next(request)

    @app.get("/demo", include_in_schema=False)
    def demo_info():
        """Demo only: the two demo people's keys, so a visitor can sign in with one click."""
        box = sandbox.get()
        if not sandbox.enabled() or box is None:
            raise core.NotFound("this ledger is not running as a demo")
        return box.public()

    def conn(request: Request):
        with request.app.state.pool.connection() as c:
            yield c

    # A security scheme, not a plain header parameter: Swagger UI drops any
    # parameter named Authorization, so /docs could never send the key. As a
    # scheme it gets an Authorize button and the key goes on every call.
    bearer = HTTPBearer(auto_error=False, description="An API key from `python -m ledger.migrate --client NAME`")

    def client(creds: HTTPAuthorizationCredentials | None = Depends(bearer), c=Depends(conn)) -> dict:
        who = core.authenticate(c, creds.credentials.strip()) if creds else None
        if who is None:
            raise core.Unauthorized("send Authorization: Bearer <key>; the key is missing, unknown or revoked")
        return who

    def usable(c, who: dict, account_id: int) -> None:
        if not core.can_use(c, who, account_id):
            raise core.NotFound(f"account {account_id} not found")

    def admin(who: dict) -> None:
        if not who["is_admin"]:
            raise core.Forbidden("this view is for admin clients")

    def own_hold(c, who: dict, hold_id: int) -> dict:
        hold = core.get_hold(c, hold_id)
        if hold["client_id"] != who["id"] and not who["is_admin"]:
            raise core.NotFound(f"hold {hold_id} not found")
        return hold

    @app.exception_handler(core.LedgerError)
    async def ledger_error(request: Request, exc: core.LedgerError):
        headers = {"WWW-Authenticate": "Bearer"} if exc.status == 401 else None
        return JSONResponse(status_code=exc.status, content={"error": exc.code, "detail": str(exc)},
                            headers=headers)

    def posted(c, result: core.Posted, response: Response) -> dict:
        if result.replayed:
            response.status_code = 200
            response.headers["Idempotent-Replayed"] = "true"
        return core.get_transaction(c, result.transaction_id)

    @app.get("/", include_in_schema=False)
    def home():
        """The web page: sign in with a key, see accounts and statements, send money."""
        return HTMLResponse(PAGE.read_text(encoding="utf-8"))

    @app.get("/me")
    def me(who: dict = Depends(client)):
        """Which client this key belongs to."""
        return {"client_id": who["id"], "is_admin": who["is_admin"]}

    @app.get("/accounts")
    def list_accounts(who: dict = Depends(client), c=Depends(conn)):
        """Every account this key may use, with balances."""
        return core.list_accounts(c, who)

    @app.post("/accounts", status_code=201)
    def create_account(body: AccountIn, who: dict = Depends(client), c=Depends(conn)):
        return core.create_account(c, body.name, body.currency, owner=who["id"])

    @app.get("/accounts/{account_id}")
    def get_account(account_id: int, who: dict = Depends(client), c=Depends(conn)):
        usable(c, who, account_id)
        return core.get_account(c, account_id)

    def controller(c, who: dict, account_id: int) -> None:
        usable(c, who, account_id)
        if core.get_account(c, account_id)["owner_client"] != who["id"] and not who["is_admin"]:
            raise core.Forbidden("only the account's owner can change its controls")

    @app.get("/accounts/{account_id}/controls")
    def get_controls(account_id: int, who: dict = Depends(client), c=Depends(conn)):
        """Frozen or not, the daily limit, a raise waiting out its 24 hours, and what is left today."""
        usable(c, who, account_id)
        return controls.get(c, account_id)

    @app.post("/accounts/{account_id}/freeze")
    def freeze(account_id: int, who: dict = Depends(client), c=Depends(conn)):
        """Stop money leaving the account. Money can still arrive. Takes effect at once."""
        controller(c, who, account_id)
        return controls.set_frozen(c, account_id, True)

    @app.post("/accounts/{account_id}/unfreeze")
    def unfreeze(account_id: int, who: dict = Depends(client), c=Depends(conn)):
        controller(c, who, account_id)
        return controls.set_frozen(c, account_id, False)

    @app.put("/accounts/{account_id}/approval-threshold")
    def set_approval_threshold(account_id: int, body: ThresholdIn, who: dict = Depends(client), c=Depends(conn)):
        """Payments of this much or more need a second person. Lowering is instant; raising or removing waits 24 hours."""
        controller(c, who, account_id)
        return controls.set_approval_threshold(c, account_id, body.approval_threshold)

    @app.post("/payment-requests", status_code=201)
    def create_payment_request(body: PaymentRequestIn, response: Response, idempotency_key: IdempotencyKey,
                               who: dict = Depends(client), c=Depends(conn)):
        """Ask for a payment that needs a second person. Nothing moves until someone else approves it."""
        r, replayed = approvals.request(c, who, key=idempotency_key, from_account=body.from_account,
                                        to_account=body.to_account, amount=body.amount, memo=body.memo)
        if replayed:
            response.status_code = 200
            response.headers["Idempotent-Replayed"] = "true"
        return r

    @app.get("/payment-requests")
    def list_payment_requests(status: Literal["pending", "approved", "rejected", "cancelled", "expired"] | None = None,
                              who: dict = Depends(client), c=Depends(conn)):
        """Requests this key made or may decide, waiting ones first. can_decide / can_cancel say what it may do."""
        return approvals.list_for(c, who, status)

    @app.get("/payment-requests/{request_id}")
    def get_payment_request(request_id: int, who: dict = Depends(client), c=Depends(conn)):
        return approvals.visible(c, who, request_id)

    @app.post("/payment-requests/{request_id}/approve")
    def approve_payment_request(request_id: int, who: dict = Depends(client), c=Depends(conn)):
        """Approve and pay, in one transaction. Not your own request. If the payment fails, it stays pending."""
        return approvals.approve(c, who, request_id)

    @app.post("/payment-requests/{request_id}/reject")
    def reject_payment_request(request_id: int, who: dict = Depends(client), c=Depends(conn)):
        return approvals.reject(c, who, request_id)

    @app.post("/payment-requests/{request_id}/cancel")
    def cancel_payment_request(request_id: int, who: dict = Depends(client), c=Depends(conn)):
        """The maker withdraws their own request."""
        return approvals.cancel(c, who, request_id)

    @app.put("/accounts/{account_id}/daily-limit")
    def set_daily_limit(account_id: int, body: LimitIn, who: dict = Depends(client), c=Depends(conn)):
        """Lowering is instant. Raising, or removing the limit, takes effect after 24 hours."""
        controller(c, who, account_id)
        return controls.set_daily_limit(c, account_id, body.daily_limit)

    @app.get("/accounts/{account_id}/balance")
    def get_balance_at(account_id: int, at: Annotated[AwareDatetime, Query()], who: dict = Depends(client), c=Depends(conn)):
        """Balance at a moment (with a timezone). `final` once the books are closed through it."""
        usable(c, who, account_id)
        return core.balance_at(c, account_id, at)

    @app.get("/accounts/{account_id}/statement")
    def get_statement(account_id: int, who: dict = Depends(client), limit: Annotated[int, Query(ge=1, le=1000)] = 100,
                      c=Depends(conn)):
        usable(c, who, account_id)
        return core.statement(c, account_id, limit)

    @app.get("/trial-balance")
    def get_trial_balance(at: Annotated[AwareDatetime, Query()], who: dict = Depends(client), c=Depends(conn)):
        """Every non-zero balance at a moment, and the total per currency, which must be zero."""
        admin(who)
        return core.trial_balance(c, at)

    @app.get("/periods")
    def get_periods(who: dict = Depends(client), c=Depends(conn)):
        return {"closed_through": core.closed_through(c)}

    @app.get("/groups/{name}")
    def get_group(name: str, who: dict = Depends(client), c=Depends(conn)):
        admin(who)
        return core.group_balance(c, name)

    @app.post("/transfers", status_code=201)
    def create_transfer(body: TransferIn, response: Response, idempotency_key: IdempotencyKey, who: dict = Depends(client),
                        c=Depends(conn)):
        def side(account, group):
            return account if group is None else core.shard_for(c, group, client=who["id"], key=idempotency_key)

        source = side(body.from_account, body.from_group)
        usable(c, who, source)  # spending needs ownership or a grant; paying into an account does not
        result = core.transfer(c, client=who["id"], key=idempotency_key, from_account=source,
                               to_account=side(body.to_account, body.to_group), amount=body.amount,
                               memo=body.memo, external_ref=body.external_ref)
        return posted(c, result, response)

    @app.get("/transactions/{transaction_id}")
    def get_transaction(transaction_id: int, who: dict = Depends(client), c=Depends(conn)):
        txn = core.get_transaction(c, transaction_id)
        if not (txn["client_id"] == who["id"] or who["is_admin"]
                or any(core.can_use(c, who, e["account_id"]) for e in txn["entries"])):
            raise core.NotFound(f"transaction {transaction_id} not found")
        return txn

    @app.post("/transactions/{transaction_id}/reverse", status_code=201)
    def reverse_transaction(transaction_id: int, response: Response, idempotency_key: IdempotencyKey,
                            who: dict = Depends(client), c=Depends(conn)):
        original = core.get_transaction(c, transaction_id)
        if original["client_id"] != who["id"] and not who["is_admin"]:
            raise core.NotFound(f"transaction {transaction_id} not found")
        result = core.reverse(c, client=who["id"], key=idempotency_key, transaction_id=transaction_id)
        return posted(c, result, response)

    @app.post("/holds", status_code=201)
    def create_hold(body: HoldIn, response: Response, idempotency_key: IdempotencyKey, who: dict = Depends(client),
                    c=Depends(conn)):
        usable(c, who, body.account)
        result = core.authorize(c, client=who["id"], key=idempotency_key, account=body.account,
                                payee=body.payee, amount=body.amount,
                                expires_in=timedelta(seconds=body.expires_in_seconds))
        if result.replayed:
            response.status_code = 200
            response.headers["Idempotent-Replayed"] = "true"
        return core.get_hold(c, result.hold_id)

    @app.get("/accounts/{account_id}/holds")
    def list_holds(account_id: int, status: Annotated[str | None, Query(pattern="^(pending|captured|voided|expired)$")] = None,
                   who: dict = Depends(client), c=Depends(conn)):
        """Holds on an account the key may use, as payer or payee, newest first."""
        usable(c, who, account_id)
        return core.list_holds(c, account_id, status)

    @app.get("/holds/{hold_id}")
    def get_hold(hold_id: int, who: dict = Depends(client), c=Depends(conn)):
        return own_hold(c, who, hold_id)

    @app.post("/holds/{hold_id}/capture", status_code=201)
    def capture_hold(hold_id: int, response: Response, idempotency_key: IdempotencyKey, who: dict = Depends(client),
                     body: CaptureIn | None = None, c=Depends(conn)):
        own_hold(c, who, hold_id)
        result = core.capture(c, client=who["id"], key=idempotency_key, hold_id=hold_id,
                              amount=body.amount if body else None)
        return posted(c, result, response)

    @app.post("/holds/{hold_id}/void")
    def void_hold(hold_id: int, who: dict = Depends(client), c=Depends(conn)):
        own_hold(c, who, hold_id)
        return core.void(c, hold_id=hold_id)

    @app.post("/fx/quotes", status_code=201)
    def create_quote(body: QuoteIn, who: dict = Depends(client), c=Depends(conn)):
        """Price an amount in another currency. The database sets the rate; the quote lives 60 seconds."""
        return fx.quote(c, client=who["id"], from_currency=body.from_currency, to_currency=body.to_currency,
                        sell_amount=body.sell_amount)

    @app.post("/fx/trades", status_code=201)
    def create_fx_trade(body: FxTradeIn, response: Response, idempotency_key: IdempotencyKey,
                        who: dict = Depends(client), c=Depends(conn)):
        usable(c, who, body.from_account)
        result = fx.trade(c, client=who["id"], key=idempotency_key, quote_id=body.quote_id,
                          from_account=body.from_account, to_account=body.to_account)
        if result.replayed:
            response.status_code = 200
            response.headers["Idempotent-Replayed"] = "true"
        return fx.get_trade(c, result.trade_id)

    @app.get("/fx/trades/{trade_id}")
    def get_fx_trade(trade_id: int, who: dict = Depends(client), c=Depends(conn)):
        t = fx.get_trade(c, trade_id)
        if t["client_id"] != who["id"] and not who["is_admin"]:
            raise core.NotFound(f"trade {trade_id} not found")
        return t

    @app.post("/disputes", status_code=201)
    def open_dispute(body: DisputeIn, response: Response, idempotency_key: IdempotencyKey,
                     who: dict = Depends(client), c=Depends(conn)):
        """Admin: dispute a settled payment. The amount moves from the merchant into suspense."""
        admin(who)
        result = disputes.open_dispute(c, client=who["id"], key=idempotency_key, transaction_id=body.transaction_id,
                                       amount=body.amount, reason=body.reason)
        if result.replayed:
            response.status_code = 200
            response.headers["Idempotent-Replayed"] = "true"
        return disputes.get_dispute(c, result.dispute_id)

    @app.post("/disputes/{dispute_id}/resolve")
    def resolve_dispute(dispute_id: int, body: ResolveIn, who: dict = Depends(client), c=Depends(conn)):
        """Admin: won returns the money to the merchant, lost pays it to the payer. Once."""
        admin(who)
        return disputes.resolve(c, dispute_id=dispute_id, outcome=body.outcome)

    @app.get("/disputes/{dispute_id}")
    def get_dispute(dispute_id: int, who: dict = Depends(client), c=Depends(conn)):
        d = disputes.get_dispute(c, dispute_id)
        if not (who["is_admin"] or core.can_use(c, who, d["merchant_account"])
                or core.can_use(c, who, d["payer_account"])):
            raise core.NotFound(f"dispute {dispute_id} not found")
        return d

    @app.get("/transactions/{transaction_id}/dispute")
    def get_transaction_dispute(transaction_id: int, who: dict = Depends(client), c=Depends(conn)):
        """The dispute on a payment, or null if it has none. 404 if the key may not see the payment."""
        get_transaction(transaction_id, who, c)
        row = c.execute("SELECT id FROM disputes WHERE transaction_id = %s", (transaction_id,)).fetchone()
        return None if row is None else disputes.get_dispute(c, row[0])

    @app.get("/payees")
    def list_payees(who: dict = Depends(client), c=Depends(conn)):
        """This key's saved payees, each with the account's registered name and whether it is new."""
        return schedules.list_payees(c, who["id"])

    @app.get("/payee-check/{account_id}")
    def check_payee(account_id: int, who: dict = Depends(client), c=Depends(conn)):
        """Confirmation of payee: the name and currency an account is registered under, never its balance."""
        return schedules.check_account(c, account_id)

    @app.post("/payees", status_code=201)
    def add_payee(body: PayeeIn, who: dict = Depends(client), c=Depends(conn)):
        return schedules.add_payee(c, who["id"], body.name, body.account_id)

    @app.delete("/payees/{payee_id}", status_code=204)
    def remove_payee(payee_id: int, who: dict = Depends(client), c=Depends(conn)):
        schedules.remove_payee(c, who["id"], payee_id)
        return Response(status_code=204)

    @app.get("/schedules")
    def list_schedules(who: dict = Depends(client), c=Depends(conn)):
        """This key's recurring payments (every one, for an admin)."""
        return schedules.list_for(c, who)

    @app.post("/schedules", status_code=201)
    def create_schedule(body: ScheduleIn, who: dict = Depends(client), c=Depends(conn)):
        """A recurring payment: the same amount every day, week or month from start_date."""
        usable(c, who, body.from_account)
        return schedules.create(c, who, from_account=body.from_account, to_account=body.to_account,
                                amount=body.amount, every=body.every, start=body.start_date, end=body.end_date,
                                memo=body.memo)

    @app.post("/schedules/{schedule_id}/{action}")
    def change_schedule(schedule_id: int, action: Literal["pause", "resume", "cancel"],
                        who: dict = Depends(client), c=Depends(conn)):
        return schedules.set_status(c, who, schedule_id, action)

    @app.post("/admin/run-schedules")
    def run_schedules(who: dict = Depends(client), c=Depends(conn)):
        """Admin: pay what is due now. In a deployment `python -m ledger.jobs pay-schedules` does this on a timer."""
        admin(who)
        return schedules.run_due(c)

    @app.get("/notifications")
    def get_notifications(unread_only: bool = False, limit: Annotated[int, Query(ge=1, le=200)] = 50,
                          who: dict = Depends(client), c=Depends(conn)):
        """This key's alerts, newest first, each as a sentence, with the unread count."""
        return notifications.inbox(c, who["id"], unread_only=unread_only, limit=limit)

    @app.post("/notifications/read")
    def read_notifications(body: ReadIn | None = None, who: dict = Depends(client), c=Depends(conn)):
        """Mark some (ids) or all of this key's alerts read."""
        changed = notifications.mark_read(c, who["id"], body.ids if body else None)
        return {"marked": changed, "unread": notifications.unread_count(c, who["id"])}

    @app.get("/healthz", include_in_schema=False)
    def alive():
        """For a host's health checks: the process answers. No database, so frequent checks cost nothing."""
        return {"ok": True}

    @app.get("/health")
    def health(c=Depends(conn)):
        """Public: only whether the books are sound. The full report is GET /audit, for admins."""
        ok = core.check_invariants(c)["ok"]
        return JSONResponse(status_code=200 if ok else 500, content={"ok": ok})

    @app.get("/audit")
    def audit(who: dict = Depends(client), c=Depends(conn)):
        admin(who)
        report = core.check_invariants(c)
        report["outbox"] = core.outbox_status(c)
        return JSONResponse(status_code=200 if report["ok"] else 500, content=jsonable_encoder(report))

    return app


app = create_app()
