"""Route tests with a stand-in Supabase client. The SQL functions themselves are
tested against Postgres separately (see README)."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api import auth as auth_api
from app.api import credits as credits_api
from app.core.config import Settings
from app.core.limiter import limiter
from app.main import app

limiter.enabled = False
client = TestClient(app)

PLAYER = {"id": "p1", "device_id": "dev-1", "account_id": None, "local_credits": 3}


class FakeQuery:
    def __init__(self, db, table):
        self.db, self.table = db, table

    def __getattr__(self, name):  # select/eq/limit/order/... are chainable no-ops
        def chain(*args, **kwargs):
            if name in ("insert", "update", "upsert"):
                self.db.writes.append((self.table, name, args[0] if args else None))
            return self
        return chain

    def execute(self):
        return SimpleNamespace(data=self.db.rows.get(self.table, []), count=0)


class FakeDB:
    def __init__(self, rows=None, rpc=None):
        self.rows = rows or {}
        self.rpc_results = rpc or {}
        self.writes, self.rpcs = [], []

    def table(self, name):
        return FakeQuery(self, name)

    def rpc(self, name, params):
        self.rpcs.append((name, params))
        result = self.rpc_results.get(name)
        if isinstance(result, Exception):
            def fail():
                raise result
            return SimpleNamespace(execute=fail)
        return SimpleNamespace(execute=lambda: SimpleNamespace(data=result))


@pytest.fixture
def db(monkeypatch):
    fake = FakeDB(rows={"players": [PLAYER], "used_order_ids": []})
    for module in (auth_api, credits_api):
        monkeypatch.setattr(module, "get_supabase_client", lambda: fake)
    return fake


def test_health():
    r = client.get("/health")
    assert r.status_code == 200 and r.json()["environment"] == "production"


def test_docs_hidden_in_production():
    assert client.get("/docs").status_code == 404


def test_cors_allows_mixmo_and_blocks_others():
    ok = client.options("/credits", headers={"Origin": "https://mixmo.byant.dev", "Access-Control-Request-Method": "GET", "Access-Control-Request-Headers": "x-device-id"})
    assert ok.headers.get("access-control-allow-origin") == "https://mixmo.byant.dev"
    bad = client.options("/credits", headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"})
    assert "access-control-allow-origin" not in bad.headers


def test_weak_secret_refused_in_production():
    with pytest.raises(RuntimeError, match="JWT_SECRET"):
        Settings(environment="production", jwt_secret="short", supabase_url="u", supabase_service_key="k").check()
    Settings(environment="development", jwt_secret="").check()  # fine locally


def test_request_otp_needs_email_service(db):
    r = client.post("/auth/request-otp", json={"email": "A@Example.com", "device_id": "dev-1"})
    assert r.status_code == 503
    assert "debug_code" not in r.text


def test_request_otp_sends_email(db, monkeypatch):
    sent = {}

    async def fake_send(email, code):
        sent.update(email=email, code=code)

    monkeypatch.setattr(auth_api, "send_sign_in_code", fake_send)
    r = client.post("/auth/request-otp", json={"email": "A@Example.com", "device_id": "dev-1"})
    assert r.status_code == 200 and "debug_code" not in r.json()
    assert sent["email"] == "a@example.com" and len(sent["code"]) == 6
    assert db.writes[0][0] == "otp_codes" and db.writes[0][2]["code"] == sent["code"]


@pytest.mark.parametrize("result,message", [("invalid", "Invalid"), ("expired", "expired"), ("locked", "Too many")])
def test_verify_otp_rejections(db, result, message):
    db.rpc_results["check_otp"] = result
    r = client.post("/auth/verify-otp", json={"email": "a@example.com", "code": "123456", "device_id": "dev-1"})
    assert r.status_code == 400 and message in r.json()["detail"]


def test_verify_otp_success_links_player(db):
    db.rpc_results.update(check_otp="ok", link_player_to_account=3)
    db.rows["accounts"] = [{"id": "acc1", "email": "a@example.com", "credits": 3}]
    r = client.post("/auth/verify-otp", json={"email": "a@example.com", "code": "123456", "device_id": "dev-1"})
    assert r.status_code == 200 and r.json()["session_token"]
    assert ("link_player_to_account", {"p_player_id": "p1", "p_account_id": "acc1"}) in db.rpcs


def test_use_credits_atomic(db):
    db.rpc_results["change_credits"] = 2
    r = client.post("/credits/use", json={"amount": 1, "type": "use_hint", "game": "mixmo"}, headers={"X-Device-ID": "dev-1"})
    assert r.json() == {"credits": 2, "used": 1, "source": "local"}
    name, params = db.rpcs[0]
    assert name == "change_credits" and params["p_delta"] == -1 and params["p_player_id"] == "p1"


def test_use_credits_insufficient(db):
    db.rpc_results["change_credits"] = Exception("insufficient_credits")
    r = client.post("/credits/use", json={"amount": 5, "type": "use_hint"}, headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 400 and r.json()["detail"] == "Insufficient credits"


@pytest.mark.parametrize("package", ["premium-24h", "free-stuff"])
def test_purchase_rejects_unknown_packages_before_paypal(db, monkeypatch, package):
    async def paypal(_):
        raise AssertionError("PayPal should not be called")

    monkeypatch.setattr(credits_api, "_verify_paypal_order", paypal)
    r = client.post("/credits/verify-purchase", json={"order_id": "O-1", "package": package}, headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 400 and "Unknown package" in r.json()["detail"]


def _paypal(amount, currency="USD"):
    async def verify(order_id):
        return {"order_id": order_id, "status": "COMPLETED", "amount": amount, "currency": currency}
    return verify


@pytest.mark.parametrize("package,credits,price", [("value", 50, 2.99), ("best-value", 50, 2.99), ("mega", 100, 4.99)])
def test_purchase_grants_credits(db, monkeypatch, package, credits, price):
    monkeypatch.setattr(credits_api, "_verify_paypal_order", _paypal(price))
    db.rpc_results["grant_purchase"] = credits + 3
    r = client.post("/credits/verify-purchase", json={"order_id": "O-1", "package": package}, headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 200 and r.json()["credits_added"] == credits
    assert db.rpcs[0][1]["p_credits"] == credits


@pytest.mark.parametrize("amount,currency", [(0.49, "USD"), (2.99, "PHP")])
def test_purchase_rejects_wrong_amount_or_currency(db, monkeypatch, amount, currency):
    monkeypatch.setattr(credits_api, "_verify_paypal_order", _paypal(amount, currency))
    r = client.post("/credits/verify-purchase", json={"order_id": "O-1", "package": "value"}, headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 400 and not db.rpcs


def test_purchase_replay_race(db, monkeypatch):
    monkeypatch.setattr(credits_api, "_verify_paypal_order", _paypal(1.29))
    db.rpc_results["grant_purchase"] = Exception("order_used")
    r = client.post("/credits/verify-purchase", json={"order_id": "O-1", "package": "popular"}, headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 400 and "already been processed" in r.json()["detail"]


def test_client_ip_trusts_forwarded_only_on_vercel(monkeypatch):
    from starlette.requests import Request
    from app.core.limiter import client_ip

    scope = {"type": "http", "headers": [(b"x-forwarded-for", b"9.9.9.9, 10.0.0.1")], "client": ("127.0.0.1", 1)}
    monkeypatch.delenv("VERCEL", raising=False)
    assert client_ip(Request(scope)) == "127.0.0.1"
    monkeypatch.setenv("VERCEL", "1")
    assert client_ip(Request(scope)) == "9.9.9.9"
