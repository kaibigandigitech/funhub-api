"""Route tests with a stand-in Supabase client. The SQL functions themselves are
tested against Postgres separately (see README)."""

from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.api import auth as auth_api
from app.api import credits as credits_api
from app.api import cron as cron_api
from app.api import games as games_api
from app.api import leaderboard as leaderboard_api
from app.api import players as players_api
from app.api import progress as progress_api
from app.core.auth import create_session_token
from app.core.config import Settings
from app.core.limiter import limiter
from app.main import app

limiter.enabled = False
client = TestClient(app)

PLAYER = {"id": "p1", "device_id": "dev-1", "account_id": None, "local_credits": 3}


class FakeQuery:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.failing = None

    def __getattr__(self, name):  # select/eq/limit/order/... are chainable no-ops
        def chain(*args, **kwargs):
            if name in ("insert", "update", "upsert"):
                self.db.writes.append((self.table, name, args[0] if args else None))
                if name == "insert" and self.table in self.db.fail_inserts:
                    self.failing = self.db.fail_inserts[self.table]
            return self
        return chain

    def execute(self):
        if self.failing:
            raise self.failing
        return SimpleNamespace(data=self.db.rows.get(self.table, []), count=0)


class FakeDB:
    def __init__(self, rows=None, rpc=None):
        self.rows = rows or {}
        self.rpc_results = rpc or {}
        self.writes, self.rpcs = [], []
        self.fail_inserts = {}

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
    for module in (auth_api, credits_api, cron_api, progress_api, games_api, leaderboard_api, players_api):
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
    r = client.post("/credits/use", json={"action": "mixmo.hint"}, headers={"X-Device-ID": "dev-1"})
    assert r.json() == {"credits": 2, "used": 1, "source": "local", "action": "mixmo.hint"}
    name, params = db.rpcs[0]
    assert name == "change_credits" and params["p_delta"] == -1 and params["p_player_id"] == "p1"
    assert params["p_type"] == "mixmo.hint" and params["p_game_slug"] == "mixmo"


def test_use_credits_ignores_client_amount(db):
    """Older games send an amount; the server's price list decides instead."""
    db.rpc_results["change_credits"] = 2
    r = client.post("/credits/use", json={"amount": 99, "type": "powerup_skip", "game": "quizmo"}, headers={"X-Device-ID": "dev-1"})
    assert r.json()["used"] == 1 and r.json()["action"] == "quizmo.powerup.skip"
    assert db.rpcs[0][1]["p_delta"] == -1 and db.rpcs[0][1]["p_type"] == "quizmo.powerup.skip"


@pytest.mark.parametrize("body", [{"action": "mixmo.free_money"}, {"type": "use_hint_x", "amount": 1}, {}])
def test_use_credits_unknown_action(db, body):
    r = client.post("/credits/use", json=body, headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 400 and r.json()["detail"] == "Unknown action" and not db.rpcs


@pytest.mark.parametrize("earlier,price", [(0, 1), (1, 2), (2, 3)])
def test_revive_gets_dearer_in_one_run(db, earlier, price):
    token, _ = games_api.create_game_session_token("quizmo", "dev-1")
    db.rows["credit_transactions"] = [{"id": f"t{i}"} for i in range(earlier)]
    db.rpc_results["change_credits"] = 10
    r = client.post("/credits/use", json={"action": "quizmo.revive", "session_token": token}, headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 200 and r.json()["used"] == price
    session_id = games_api.verify_game_session_token(token)["session_id"]
    assert db.rpcs[0][1]["p_delta"] == -price and db.rpcs[0][1]["p_metadata"] == {"session_id": session_id}


def test_no_fourth_revive(db):
    token, _ = games_api.create_game_session_token("quizmo", "dev-1")
    db.rows["credit_transactions"] = [{"id": "a"}, {"id": "b"}, {"id": "c"}]
    r = client.post("/credits/use", json={"action": "quizmo.revive", "session_token": token}, headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 400 and r.json()["detail"] == "No revives left in this run" and not db.rpcs


@pytest.mark.parametrize("game,device", [("mixmo", "dev-1"), ("quizmo", "someone-else")])
def test_revive_rejects_other_runs(db, game, device):
    token, _ = games_api.create_game_session_token(game, device)
    r = client.post("/credits/use", json={"action": "quizmo.revive", "session_token": token}, headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 400 and r.json()["detail"] == "Invalid game session" and not db.rpcs


@pytest.mark.parametrize("body", [{"action": "quizmo.revive"}, {"amount": 1, "type": "revive", "game": "quizmo"}])
def test_revive_needs_a_run(db, body):
    r = client.post("/credits/use", json=body, headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 400 and r.json()["detail"] == "A revive needs the current game run" and not db.rpcs


def test_prices():
    body = client.get("/credits/prices").json()
    assert body["actions"]["mixmo.hint"] == 1 and body["revive_prices"] == [1, 2, 3]
    assert [p["id"] for p in body["packs"]] == ["starter", "popular", "value", "mega"]


def test_history(db):
    db.rows["credit_transactions"] = [
        {"amount": -1, "type": "mixmo.hint", "game_slug": "mixmo", "created_at": "2026-12-06T10:00:00Z", "metadata": {"x": 1}},
        {"amount": 15, "type": "purchase", "game_slug": None, "created_at": "2026-12-05T10:00:00Z"},
    ]
    r = client.get("/credits/history", headers={"X-Device-ID": "dev-1"})
    assert r.status_code == 200 and r.json()["source"] == "local"
    assert r.json()["entries"][0] == {"amount": -1, "type": "mixmo.hint", "game_slug": "mixmo", "created_at": "2026-12-06T10:00:00Z"}


def test_history_needs_device(db):
    assert client.get("/credits/history").status_code == 400


def test_use_credits_insufficient(db):
    db.rpc_results["change_credits"] = Exception("insufficient_credits")
    r = client.post("/credits/use", json={"action": "mixmo.hint"}, headers={"X-Device-ID": "dev-1"})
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


def _signed_in(account_id="acc1"):
    return {"Authorization": f"Bearer {create_session_token(account_id)}"}


def test_progress_needs_sign_in(db):
    assert client.get("/progress/mixmo").status_code == 401
    assert client.put("/progress/mixmo", json={"data": {}}).status_code == 401
    bad = {"Authorization": "Bearer not-a-token"}
    assert client.get("/progress/mixmo", headers=bad).status_code == 401


def test_game_session_token_is_not_a_sign_in(db):
    from app.api.games import create_game_session_token
    token, _ = create_game_session_token("mixmo", "dev-1")
    r = client.get("/progress/mixmo", headers={"Authorization": f"Bearer {token}"})
    assert r.status_code == 401


def test_progress_unknown_game(db):
    assert client.get("/progress/chess", headers=_signed_in()).status_code == 404


def test_progress_empty_then_saved(db):
    db.rows["games"] = [{"id": "g1"}]
    r = client.get("/progress/mixmo", headers=_signed_in())
    assert r.status_code == 200 and r.json() == {"data": None, "updated_at": None}

    db.rows["game_progress"] = [{"progress_data": {"discovered": ["Fire"]}, "updated_at": "2026-12-06T00:00:00+00:00"}]
    r = client.get("/progress/mixmo", headers=_signed_in())
    assert r.json()["data"] == {"discovered": ["Fire"]}


def test_progress_save(db):
    db.rpc_results["save_progress"] = "2026-12-06T00:00:00+00:00"
    r = client.put("/progress/mixmo", json={"data": {"discovered": ["Fire"]}}, headers=_signed_in("acc9"))
    assert r.status_code == 200
    assert db.rpcs == [("save_progress", {"p_account_id": "acc9", "p_game_slug": "mixmo", "p_data": {"discovered": ["Fire"]}})]


def test_progress_save_too_large(db):
    r = client.put("/progress/mixmo", json={"data": {"x": "a" * 100_001}}, headers=_signed_in())
    assert r.status_code == 413 and not db.rpcs


def test_progress_save_deleted_account(db):
    db.rpc_results["save_progress"] = Exception("account_not_found")
    r = client.put("/progress/mixmo", json={"data": {}}, headers=_signed_in())
    assert r.status_code == 401


def test_cors_allows_put():
    r = client.options("/progress/mixmo", headers={"Origin": "https://mixmo.byant.dev", "Access-Control-Request-Method": "PUT", "Access-Control-Request-Headers": "authorization,content-type"})
    assert r.status_code == 200 and "PUT" in r.headers["access-control-allow-methods"]


def _game_token(seconds_ago=60, game="quizmo", device="dev-1"):
    import time
    import jwt as pyjwt
    from app.core.config import settings
    now = time.time()
    payload = {"session_id": "s1", "game_slug": game, "device_id": device, "started_at": now - seconds_ago,
               "iat": int(now), "exp": int(now) + 3600}
    return pyjwt.encode(payload, settings.jwt_secret, algorithm=settings.jwt_algorithm)


@pytest.fixture
def board(db):
    db.rows.update(games=[{"id": "g1"}], game_sessions=[], leaderboards=[])
    return db


def test_submit_score_first_time(board):
    r = client.post("/leaderboard/quizmo/submit", json={"score": 10, "session_token": _game_token(), "display_name": "  Ana   B "})
    assert r.status_code == 200 and r.json()["rank"] == 1
    tables = [(t, op) for t, op, _ in board.writes]
    # player saved, then session claimed, then the score
    assert tables.index(("players", "upsert")) < tables.index(("game_sessions", "insert")) < tables.index(("leaderboards", "insert"))
    assert ("players", "upsert", {"device_id": "dev-1", "display_name": "Ana B", "last_active_at": board.writes[0][2]["last_active_at"]}) in board.writes


def test_submit_score_session_reused(board):
    board.rows["game_sessions"] = [{"id": "used"}]
    r = client.post("/leaderboard/quizmo/submit", json={"score": 10, "session_token": _game_token()})
    assert r.status_code == 400 and not any(t == "leaderboards" for t, _, _ in board.writes)


def test_submit_score_session_race(board):
    board.fail_inserts["game_sessions"] = Exception('duplicate key value violates unique constraint (23505)')
    r = client.post("/leaderboard/quizmo/submit", json={"score": 10, "session_token": _game_token()})
    assert r.status_code == 400 and "already been used" in r.json()["detail"]
    assert not any(t == "leaderboards" for t, _, _ in board.writes)


def test_submit_score_too_fast_for_time(board):
    r = client.post("/leaderboard/quizmo/submit", json={"score": 500, "session_token": _game_token(seconds_ago=30)})
    assert r.status_code == 400 and not board.writes


def test_submit_score_wrong_game(board):
    r = client.post("/leaderboard/mixmo/submit", json={"score": 1, "session_token": _game_token(game="quizmo")})
    assert r.status_code == 400


def test_submit_lower_score_keeps_best(board):
    board.rows["leaderboards"] = [{"id": "l1", "score": 50}]
    r = client.post("/leaderboard/quizmo/submit", json={"score": 10, "session_token": _game_token()})
    assert r.status_code == 200
    assert not any(t == "leaderboards" and op in ("update", "insert") for t, op, _ in board.writes)


def test_submit_higher_score_moves_date(board):
    board.rows["leaderboards"] = [{"id": "l1", "score": 5}]
    client.post("/leaderboard/quizmo/submit", json={"score": 10, "session_token": _game_token()})
    update = next(p for t, op, p in board.writes if t == "leaderboards" and op == "update")
    assert update["score"] == 10 and "created_at" in update


def test_register_keeps_saved_name(db):
    client.post("/players/register", json={"device_id": "dev-1"})
    update = next(p for t, op, p in db.writes if t == "players" and op == "update")
    assert "display_name" not in update


# ---------- keep-alive cron ----------

def test_keepalive_reads_database(db):
    db.rows["games"] = [{"id": "g1"}]
    r = client.get("/cron/keepalive")
    assert r.status_code == 200 and r.json() == {"status": "ok"}


def test_keepalive_requires_cron_secret_when_set(db, monkeypatch):
    db.rows["games"] = [{"id": "g1"}]
    monkeypatch.setattr(cron_api.settings, "cron_secret", "s3cret")
    assert client.get("/cron/keepalive").status_code == 401
    assert client.get("/cron/keepalive", headers={"Authorization": "Bearer wrong"}).status_code == 401
    assert client.get("/cron/keepalive", headers={"Authorization": "Bearer s3cret"}).status_code == 200


def test_keepalive_reports_database_failure(monkeypatch):
    def broken():
        raise RuntimeError("paused")
    monkeypatch.setattr(cron_api, "get_supabase_client", broken)
    assert client.get("/cron/keepalive").status_code == 503


# ---------- Shared sign-in cookie ----------

MIXMO = "https://mixmo.byant.dev"


def _signed_in_db(db, account_id="acc1", credits=7):
    db.rows["accounts"] = [{"id": account_id, "email": "a@example.com", "credits": credits}]
    db.rows["players"] = [{**PLAYER, "account_id": None}]


def test_verify_otp_sets_shared_cookie(db):
    db.rpc_results["check_otp"] = "ok"
    db.rows["accounts"] = [{"id": "acc1", "email": "a@example.com", "credits": 0}]
    r = client.post("/auth/verify-otp", json={"email": "a@example.com", "code": "123456", "device_id": "dev-1"})
    cookie = r.headers["set-cookie"]
    assert r.status_code == 200 and cookie.startswith("jbx_session=")
    for part in ("Domain=.byant.dev", "HttpOnly", "Secure", "SameSite=lax", "Path=/"):
        assert part in cookie


def test_cookie_signs_in_from_a_game_site(db):
    _signed_in_db(db)
    token = create_session_token("acc1")
    r = client.get("/credits", headers={"X-Device-ID": "dev-1", "Origin": MIXMO, "Cookie": f"jbx_session={token}"})
    assert r.json() == {"credits": 7, "source": "account"}


@pytest.mark.parametrize("origin", ["https://evil.example", "https://other.byant.dev", None])
def test_cookie_ignored_from_other_sites(db, origin):
    _signed_in_db(db)
    headers = {"X-Device-ID": "dev-1", "Cookie": f"jbx_session={create_session_token('acc1')}"}
    if origin:
        headers["Origin"] = origin
    assert client.get("/credits", headers=headers).json()["source"] == "local"


@pytest.mark.parametrize("value", ["garbage", "a.b.c"])
def test_bad_cookie_is_a_guest(db, value):
    _signed_in_db(db)
    r = client.get("/credits", headers={"X-Device-ID": "dev-1", "Origin": MIXMO, "Cookie": f"jbx_session={value}"})
    assert r.status_code == 200 and r.json()["source"] == "local"


def test_game_session_token_cookie_is_not_a_sign_in(db):
    _signed_in_db(db)
    token, _ = games_api.create_game_session_token("mixmo", "dev-1")
    r = client.get("/credits", headers={"X-Device-ID": "dev-1", "Origin": MIXMO, "Cookie": f"jbx_session={token}"})
    assert r.json()["source"] == "local"


def test_session_links_device_and_renews_cookie(db):
    _signed_in_db(db)
    r = client.post("/auth/session", headers={"X-Device-ID": "dev-1", "Origin": MIXMO, "Cookie": f"jbx_session={create_session_token('acc1')}"})
    assert r.json()["signed_in"] is True and r.json()["account"]["email"] == "a@example.com"
    assert ("link_player_to_account", {"p_player_id": "p1", "p_account_id": "acc1"}) in db.rpcs
    assert r.headers["set-cookie"].startswith("jbx_session=")


def test_session_turns_an_old_token_into_a_cookie(db):
    _signed_in_db(db)
    r = client.post("/auth/session", headers={"Authorization": f"Bearer {create_session_token('acc1')}"})
    assert r.json()["signed_in"] is True and "jbx_session=" in r.headers["set-cookie"]
    assert not db.rpcs  # no device given, nothing to link


@pytest.mark.parametrize("headers", [{}, {"Authorization": "Bearer nope"}, {"Origin": MIXMO, "Cookie": "jbx_session=nope"}])
def test_session_signed_out(db, headers):
    r = client.post("/auth/session", headers=headers)
    assert r.json() == {"signed_in": False, "account": None} and "set-cookie" not in r.headers


def test_sign_out_clears_cookie(db):
    r = client.post("/auth/sign-out")
    cookie = r.headers["set-cookie"]
    assert r.json() == {"signed_out": True} and cookie.startswith('jbx_session=""') and "Max-Age=0" in cookie and "Domain=.byant.dev" in cookie


def test_cors_allows_credentials_for_new_game_sites():
    for origin in ("https://quizmo.byant.dev", "https://jukebox.byant.dev"):
        r = client.options("/auth/session", headers={"Origin": origin, "Access-Control-Request-Method": "POST", "Access-Control-Request-Headers": "x-device-id"})
        assert r.headers.get("access-control-allow-origin") == origin and r.headers.get("access-control-allow-credentials") == "true"
